# CEF Connect Scraping
[![run CEF_Scraper.py](https://github.com/Bennett-Thrasher-DV-F/CEF-Connect/actions/workflows/actions.yml/badge.svg)](https://github.com/Bennett-Thrasher-DV-F/CEF-Connect/actions/workflows/actions.yml)

Gathering data from [cefconnect.com] to track the daily per-share prices, NAVs, and premiums or discounts at which closed-end funds have traded.

[cefconnect.com]: https://www.cefconnect.com/closed-end-funds-daily-pricing

## How the daily capture works
- The workflow runs 4x each weekday (13:17, 15:43, 18:29, 21:11 UTC) plus Saturday, because GitHub can start scheduled runs hours late.
- `CEF_Scraper.py` is idempotent. It saves `Daily_Pricing/DailyPricing-<date>.csv` once per NYSE trading session, only after at least 85% of NAVs for that date are published. It skips exchange holidays and never overwrites a complete file.
- The 21:11 UTC run is the final check. If the previous session still isn't captured, it saves the best available snapshot and fails the run, so GitHub emails an alert.
- Each run's summary page lists any trading sessions from the last 30 days without a complete file.
- Dependabot opens monthly PRs to keep Python packages and Actions current.
