# Dollar reserve status and debt dashboard: data

Monthly data for a dashboard tracking the US dollar's reserve-currency status, US fiscal stress, signs of the debt being inflated away, and gold.

## How it works

- `fetch.py` pulls official series from FRED, US Treasury Fiscal Data, the CFTC, the World Bank and the Caldara–Iacoviello Geopolitical Risk Index. It then computes derived metrics such as the Ferguson ratio, the real policy rate and r − g.
- `.github/workflows/monthly.yml` runs it at 10:00 Toronto time on the 20th of each month and commits the results.
- `manual/manual_inputs.csv` holds figures that have no data feed (IMF COFER, SWIFT, BIS, ECB, World Gold Council). Add a row whenever a new figure is published.

## Outputs (in `data/`)

| File | Contents |
| --- | --- |
| `history.csv` | Full history of every metric, one row per date and metric |
| `latest.json` | Latest value, prior value, percentile since 1970 and source for each metric |
| `changes.md` | One-page summary of the latest run, including any sources that failed |

## Running it by hand

Actions tab › Monthly data update › Run workflow.

## Manual update schedule

| Figure | Publisher | When |
| --- | --- | --- |
| Dollar share of FX reserves | IMF COFER | Quarterly, about 3 months after quarter end |
| SWIFT currency shares | SWIFT Global Currency Tracker | Monthly |
| Central bank gold purchases | World Gold Council, Gold Demand Trends | Quarterly |
| Gold and Treasuries shares of reserves | ECB, The international role of the euro | Annually, June |
| Dollar share of FX turnover | BIS Triennial Survey | Every 3 years (next 2028) |
