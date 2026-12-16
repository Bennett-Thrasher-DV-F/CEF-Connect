"""Capture the CEF Connect daily pricing snapshot.

Safe to run several times a day. A file is written only when the snapshot is
for an NYSE trading session and its NAVs have been published, and a complete
file is never overwritten. This lets the workflow run on several schedules,
because GitHub can delay any one of them by hours.

Exit codes: 0 = saved, already saved, or not ready yet (a later run retries).
1 = fetch failed or bad payload, or the final run of the day found the
previous session still missing.
"""

from __future__ import annotations

import html
import json
import os
import sys
import time
from datetime import date, datetime, timedelta
from io import StringIO
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

URL = "https://www.cefconnect.com/api/v3/DailyPricing"
RAW_TXT = Path("Raw_JSON/DailyPricing.txt")
RAW_JSON = Path("Raw_JSON/DailyPricing_dataset.json")
OUT_DIR = Path("Daily_Pricing")

# Share of funds whose NAVPublished date matches the snapshot date. Complete
# snapshots run ~92-93% (a few funds publish NAV weekly or monthly); snapshots
# captured before NAVs are published run ~0-35%.
MIN_NAV_COVERAGE = 0.85
GAP_LOOKBACK_DAYS = 30
ET = ZoneInfo("America/New_York")

FINAL_RUN = os.getenv("FINAL_RUN", "").lower() == "true"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://www.cefconnect.com/closed-end-funds-daily-pricing",
}


# --------------------------------------------------------------------------
# Logging / GitHub Actions helpers
# --------------------------------------------------------------------------
def log(msg: str) -> None:
    print(msg, flush=True)


def summary(md: str) -> None:
    path = os.getenv("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(md + "\n")


def set_output(key: str, value: str) -> None:
    path = os.getenv("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{key}={value}\n")


# --------------------------------------------------------------------------
# Trading calendar (NYSE). Falls back to weekdays if the package is missing.
# --------------------------------------------------------------------------
try:
    import exchange_calendars as xcals

    _XNYS = xcals.get_calendar("XNYS", start="2023-01-01")
except Exception as exc:  # pragma: no cover - defensive
    log(f"::warning::exchange_calendars unavailable ({exc}); using weekdays only")
    _XNYS = None


def is_session(d: date) -> bool:
    if _XNYS is not None:
        return bool(_XNYS.is_session(pd.Timestamp(d)))
    return d.weekday() < 5


def sessions_between(start: date, end: date) -> list[date]:
    if _XNYS is not None:
        return [s.date() for s in _XNYS.sessions_in_range(pd.Timestamp(start), pd.Timestamp(end))]
    return [d.date() for d in pd.bdate_range(start, end)]


# --------------------------------------------------------------------------
# Fetch
# --------------------------------------------------------------------------
def extract_json_array(text: str) -> str:
    if "request was blocked" in text.lower():
        raise ValueError("CEF Connect bot protection blocked the request")
    start, end = text.find("["), text.rfind("]")
    if start == -1 or end <= start:
        raise ValueError(f"No JSON array in response (first 200 chars: {text[:200]!r})")
    return text[start : end + 1]


def fetch_with_requests() -> str:
    session = requests.Session()
    retry = Retry(total=4, backoff_factor=10, status_forcelist=(429, 500, 502, 503, 504))
    session.mount("https://", HTTPAdapter(max_retries=retry))
    resp = session.get(URL, headers=HEADERS, timeout=60)
    resp.raise_for_status()
    resp.encoding = "utf-8"
    return resp.text


def fetch_with_browser() -> str:
    """Primary: headless Chrome (preinstalled on GitHub's Ubuntu runners).

    CEF Connect's bot protection blocks plain HTTP clients, so a real browser
    is needed. Selenium Manager matches the driver to the installed Chrome.
    """
    from selenium import webdriver
    from selenium.webdriver.common.by import By

    options = webdriver.ChromeOptions()
    options.add_argument("--headless=new")
    options.add_argument("--no-sandbox")
    driver = webdriver.Chrome(options=options)
    try:
        driver.set_page_load_timeout(90)
        driver.get(URL)
        for attempt in range(3):  # body can be empty for a moment after load
            text = driver.find_element(By.TAG_NAME, "body").text
            if text.strip():
                return text
            time.sleep(5)
        return text
    finally:
        driver.quit()


def fetch() -> tuple[str, list[dict]]:
    errors = []
    for name, fn in (("browser", fetch_with_browser), ("requests", fetch_with_requests)):
        try:
            raw = fn()
            records = json.loads(extract_json_array(raw))
            if not records or "Ticker" not in records[0] or "LastUpdated" not in records[0]:
                raise ValueError("Payload missing expected fields (Ticker / LastUpdated)")
            log(f"[25%] Fetched {len(records)} funds via {name}")
            return raw, records
        except Exception as exc:
            errors.append(f"{name}: {exc}")
            log(f"Fetch via {name} failed: {exc}")
    raise RuntimeError("All fetch methods failed -> " + " | ".join(errors))


# --------------------------------------------------------------------------
# Clean (output format unchanged from the original script)
# --------------------------------------------------------------------------
def clean(dataset_json: str) -> pd.DataFrame:
    df = pd.read_json(StringIO(dataset_json), dtype={"Cusip": str})
    df["LastUpdated"] = df["LastUpdated"].astype(str).str.split("T").str[0]
    df["Discount"] = df["Discount"] / 100
    df = df.rename(
        columns={
            "LastUpdated": "Date",
            "Name": "Fund Name",
            "CategoryName": "Category",
            "Price": "Share Price",
            "Discount": "Premium / Discount",
        }
    )
    df["Fund Name"] = (
        df["Fund Name"]
        .apply(lambda x: html.unescape(str(x)))
        .str.replace("Â", "", regex=False)
        .str.strip()
    )
    return df


def nav_coverage(df: pd.DataFrame, snap_date: str) -> float:
    if "NAVPublished" not in df.columns or df.empty:
        return 0.0
    return float((df["NAVPublished"].astype(str).str[:10] == snap_date).mean())


def file_coverage(path: Path) -> float:
    try:
        df = pd.read_csv(path, usecols=["Date", "NAVPublished"], dtype=str)
    except (ValueError, FileNotFoundError):
        return 1.0  # legacy layout without NAVPublished: treat as complete
    return nav_coverage(df, str(df["Date"].iloc[0]))


# --------------------------------------------------------------------------
# Gap report
# --------------------------------------------------------------------------
def missing_sessions(today_et: date) -> list[date]:
    """Sessions in the lookback window, before today, with no complete file."""
    end = today_et - timedelta(days=1)
    start = today_et - timedelta(days=GAP_LOOKBACK_DAYS)
    missing = []
    for s in sessions_between(start, end):
        p = OUT_DIR / f"DailyPricing-{s.isoformat()}.csv"
        if not p.exists() or file_coverage(p) < MIN_NAV_COVERAGE:
            missing.append(s)
    return missing


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def main() -> int:
    now_et = datetime.now(ET)
    summary(f"### CEF Connect capture - {now_et:%Y-%m-%d %H:%M} ET" + (" (final run)" if FINAL_RUN else ""))

    try:
        raw, records = fetch()
    except Exception as exc:
        log(f"::error::{exc}")
        summary(f"- **Fetch failed:** {exc}")
        return 1

    dataset_json = json.dumps(records, ensure_ascii=False)
    df = clean(dataset_json)
    snap_date = df["Date"].mode().iloc[0]
    coverage = nav_coverage(df, snap_date)
    out = OUT_DIR / f"DailyPricing-{snap_date}.csv"
    set_output("data_date", snap_date)
    log(f"[50%] Snapshot date {snap_date}; NAVs published for {coverage:.0%} of funds")
    summary(f"- Snapshot date **{snap_date}**, {len(df)} funds, NAV coverage {coverage:.0%}")

    status = ""
    if not is_session(date.fromisoformat(snap_date)):
        status = f"{snap_date} is not an NYSE trading session (holiday/weekend) - nothing saved"
    elif out.exists() and file_coverage(out) >= MIN_NAV_COVERAGE:
        status = f"{out.name} already captured - nothing to do"
    elif coverage < MIN_NAV_COVERAGE and not (FINAL_RUN and not out.exists()):
        status = (
            f"NAVs not yet published ({coverage:.0%} < {MIN_NAV_COVERAGE:.0%}) - "
            "not saved; a later scheduled run will retry"
        )
    else:
        OUT_DIR.mkdir(exist_ok=True)
        RAW_TXT.parent.mkdir(exist_ok=True)
        RAW_TXT.write_text(raw, encoding="utf-8")
        RAW_JSON.write_text(extract_json_array(raw), encoding="utf-8")
        df.to_csv(out)
        status = f"Saved {out}"
        if coverage < MIN_NAV_COVERAGE:
            status += f" (partial: only {coverage:.0%} of NAVs published - best available on final run)"
            log(f"::warning::{status}")
        set_output("saved", "true")
    log(f"[100%] {status}")
    summary(f"- {status}")

    gaps = missing_sessions(now_et.date())
    if gaps:
        listed = ", ".join(d.isoformat() for d in gaps)
        summary(f"- Sessions in last {GAP_LOOKBACK_DAYS} days without a complete file: {listed}")
        log(f"Missing/partial sessions (last {GAP_LOOKBACK_DAYS} days): {listed}")

    if FINAL_RUN:
        prev = sessions_between(now_et.date() - timedelta(days=10), now_et.date() - timedelta(days=1))
        if prev and prev[-1] in gaps:
            msg = f"Final run: previous session {prev[-1]} still has no complete file"
            log(f"::error::{msg}")
            summary(f"- **{msg}**")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
