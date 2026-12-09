#!/usr/bin/env python3
"""Monthly data pull for the dollar reserve & debt dashboard.

Fetches official series (FRED, U.S. Treasury Fiscal Data, CFTC, World Bank,
Caldara-Iacoviello GPR), merges hand-entered quarterly figures from
manual/manual_inputs.csv, computes derived metrics, and writes:

  data/history.csv   full history, long format (date, metric, value)
  data/latest.json   latest value, prior value, percentile and source per metric
  data/changes.md    short human-readable summary of this run

Each source is fetched independently: if one fails, the rest still update and
the failure is listed in changes.md. The run exits with an error (so GitHub
emails you) only if more than half of the sources fail.
"""
import datetime as dt
import io
import json
import os
import re
import sys
from urllib.parse import urljoin

import pandas as pd
import requests

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(ROOT, "data")
MANUAL_CSV = os.path.join(ROOT, "manual", "manual_inputs.csv")
FRED_KEY = os.environ.get("FRED_API_KEY", "")
START = "1970-01-01"
HEADERS = {"User-Agent": "dollar-dashboard/1.0 (personal research)"}
TIMEOUT = 90

# ---------------------------------------------------------------------------
# Raw FRED series: id -> (how to make monthly: "mean" for daily rates,
#                         "last" for levels/stocks)
# ---------------------------------------------------------------------------
FRED_SERIES = {
    "FEDFUNDS": "last",        # Effective federal funds rate, monthly avg (%)
    "PCEPI": "last",           # PCE price index
    "PCEPILFE": "last",        # Core PCE price index
    "CPIAUCSL": "last",        # CPI-U
    "DFII10": "mean",          # 10-yr TIPS real yield (%)
    "DGS10": "mean",           # 10-yr nominal Treasury yield (%)
    "T5YIFR": "mean",          # 5y5y forward inflation expectation (%)
    "THREEFYTP10": "mean",     # Kim-Wright 10-yr term premium (%)
    "M2SL": "last",            # M2 money stock ($bn)
    "CES0500000003": "last",   # Average hourly earnings, private ($)
    "TREAST": "last",          # Fed holdings of Treasuries ($mn, weekly)
    "WMTSECL1": "last",        # Treasuries in custody for foreign official accts ($mn, weekly)
    "FDHBFIN": "last",         # Federal debt held by foreign investors ($bn, quarterly)
    "FYGFDPUN": "last",        # Federal debt held by the public ($mn, quarterly)
    "GDP": "last",             # Nominal GDP, SAAR ($bn, quarterly)
    "DTWEXBGS": "mean",        # Broad trade-weighted dollar index
    "MTSR133FMS": "last",      # Federal receipts, monthly ($mn)
    "MTSDS133FMS": "last",     # Federal surplus/deficit, monthly ($mn)
    "SP500": "mean",           # S&P 500 index, daily close (FRED keeps ~10 years)
    "WALCL": "last",           # Fed total assets ($mn, weekly)
}

# ---------------------------------------------------------------------------
# Metric catalogue: id -> (label, panel, unit, source)
# ---------------------------------------------------------------------------
METRICS = {
    # Panel 1: reserve status
    "custody_foreign_official": ("Treasuries held in custody for foreign official accounts", "1 Reserve status", "$bn", "Federal Reserve H.4.1 via FRED WMTSECL1"),
    "foreign_share_public_debt": ("Foreign share of debt held by the public", "1 Reserve status", "%", "Treasury TIC (monthly) and FRED FDHBFIN history / Treasury Debt to the Penny"),
    "foreign_holdings": ("Federal debt held by foreign investors", "1 Reserve status", "$bn", "Treasury TIC Table 5 (monthly); FRED FDHBFIN for history"),
    "foreign_official_holdings": ("Treasuries held by foreign official institutions (central banks etc.)", "1 Reserve status", "$bn", "Treasury TIC Table 5, Major Foreign Holders"),
    "dollar_index": ("Broad trade-weighted dollar index", "1 Reserve status", "index", "Federal Reserve via FRED DTWEXBGS"),
    # Panel 2: fiscal stress
    "net_interest_12m": ("Net interest outlays, trailing 12 months", "2 Fiscal stress", "$bn", "Treasury Monthly Treasury Statement, Table 9"),
    "defense_12m": ("National defense outlays, trailing 12 months", "2 Fiscal stress", "$bn", "Treasury Monthly Treasury Statement, Table 9"),
    "ferguson_ratio": ("Ferguson ratio: net interest / defense, trailing 12 months", "2 Fiscal stress", "ratio", "Derived from Treasury MTS"),
    "interest_to_revenue": ("Net interest as % of receipts, trailing 12 months", "2 Fiscal stress", "%", "Derived from Treasury MTS and FRED MTSR133FMS"),
    "deficit_12m": ("Federal deficit, trailing 12 months (negative = deficit)", "2 Fiscal stress", "$bn", "Treasury MTS via FRED MTSDS133FMS"),
    "debt_public_pct_gdp": ("Debt held by the public, % of GDP", "2 Fiscal stress", "%", "Derived from FRED FYGFDPUN and GDP"),
    "avg_rate_on_debt": ("Average interest rate on total interest-bearing debt", "2 Fiscal stress", "%", "Treasury Fiscal Data, Average Interest Rates"),
    # Panel 3: inflating it away
    "r_minus_g": ("Average rate on debt minus nominal GDP growth (negative = debt eroding)", "3 Inflating it away", "pp", "Derived from Treasury and BEA (FRED GDP)"),
    "nominal_gdp_yoy": ("Nominal GDP growth, year over year", "3 Inflating it away", "%", "BEA via FRED GDP"),
    "fed_funds": ("Effective federal funds rate", "3 Inflating it away", "%", "Federal Reserve via FRED FEDFUNDS"),
    "core_pce_yoy": ("Core PCE inflation, year over year", "3 Inflating it away", "%", "BEA via FRED PCEPILFE"),
    "pce_yoy": ("PCE inflation, year over year", "3 Inflating it away", "%", "BEA via FRED PCEPI"),
    "cpi_yoy": ("CPI inflation, year over year", "3 Inflating it away", "%", "BLS via FRED CPIAUCSL"),
    "real_policy_rate": ("Real policy rate: fed funds minus core PCE inflation", "3 Inflating it away", "pp", "Derived from FRED"),
    "real_10y": ("10-year real yield (TIPS)", "3 Inflating it away", "%", "Federal Reserve via FRED DFII10"),
    "nominal_10y": ("10-year Treasury yield", "3 Inflating it away", "%", "Federal Reserve via FRED DGS10"),
    "breakeven_5y5y": ("5-year, 5-year-forward inflation expectation", "3 Inflating it away", "%", "FRED T5YIFR"),
    "term_premium_10y": ("10-year term premium (Kim-Wright)", "3 Inflating it away", "%", "Federal Reserve Board via FRED THREEFYTP10"),
    "fed_treasury_holdings": ("Federal Reserve holdings of Treasuries", "3 Inflating it away", "$bn", "Federal Reserve H.4.1 via FRED TREAST"),
    "m2_yoy": ("M2 money supply growth, year over year", "3 Inflating it away", "%", "Federal Reserve H.6 via FRED M2SL"),
    "real_m2_yoy": ("Real M2 growth (M2 growth minus CPI inflation)", "3 Inflating it away", "pp", "Derived from FRED"),
    "real_wage_yoy": ("Real average hourly earnings growth (wages minus CPI)", "3 Inflating it away", "pp", "BLS via FRED"),
    # Panel 6: Karsan watch (crash, then "print and buy")
    "sp500_drawdown": ("S&P 500 drawdown from prior peak, monthly average", "6 Karsan watch", "%", "S&P Dow Jones Indices via FRED SP500 (about 10 years of history)"),
    "fed_balance_sheet": ("Federal Reserve total assets", "6 Karsan watch", "$bn", "Federal Reserve H.4.1 via FRED WALCL"),
    # Gold panel
    "gold_price": ("Gold price, monthly average", "5 Gold", "$/troy oz", "World Bank Commodity Price Data (Pink Sheet)"),
    "gold_cot_net_spec": ("COMEX gold: non-commercial net long, % of open interest", "5 Gold", "%", "CFTC Commitments of Traders (legacy, futures only)"),
    "gpr_index": ("Geopolitical Risk Index", "5 Gold", "index", "Caldara and Iacoviello, matteoiacoviello.com"),
}


# ---------------------------------------------------------------------------
# Fetchers
# ---------------------------------------------------------------------------
def get(url, **kwargs):
    r = requests.get(url, headers=HEADERS, timeout=TIMEOUT, **kwargs)
    r.raise_for_status()
    return r


def fetch_fred(series_id):
    if not FRED_KEY:
        raise RuntimeError("FRED_API_KEY is not set")
    r = get(
        "https://api.stlouisfed.org/fred/series/observations",
        params={"series_id": series_id, "api_key": FRED_KEY,
                "file_type": "json", "observation_start": START},
    )
    obs = r.json()["observations"]
    s = pd.Series({o["date"]: float(o["value"]) for o in obs if o["value"] not in (".", "")})
    s.index = pd.to_datetime(s.index)
    return s.sort_index()


TREASURY = "https://api.fiscaldata.treasury.gov/services/api/fiscal_service"


def fetch_treasury_avg_rate():
    r = get(
        f"{TREASURY}/v2/accounting/od/avg_interest_rates",
        params={"filter": "security_desc:eq:Total Interest-bearing Debt",
                "fields": "record_date,avg_interest_rate_amt",
                "page[size]": 10000, "sort": "record_date"},
    )
    rows = r.json()["data"]
    s = pd.Series({row["record_date"]: float(row["avg_interest_rate_amt"]) for row in rows})
    s.index = pd.to_datetime(s.index)
    return s.sort_index()


def fetch_treasury_mts_function(name):
    """Monthly outlays for one budget function from MTS Table 9, in $bn."""
    r = get(
        f"{TREASURY}/v1/accounting/mts/mts_table_9",
        params={"filter": f"classification_desc:eq:{name}",
                "fields": "record_date,classification_desc,current_month_rcpt_outly_amt",
                "page[size]": 10000, "sort": "record_date"},
    )
    rows = r.json()["data"]
    if not rows:
        raise RuntimeError(f"MTS Table 9 returned no rows for '{name}'")
    s = pd.Series({row["record_date"]: float(row["current_month_rcpt_outly_amt"]) / 1e9 for row in rows})
    s.index = pd.to_datetime(s.index)
    s = s.groupby(s.index).sum().sort_index()
    return s


def fetch_treasury_debt_public():
    """Debt held by the public, month-end, $bn (Debt to the Penny, daily since 1993)."""
    r = get(
        f"{TREASURY}/v2/accounting/od/debt_to_penny",
        params={"fields": "record_date,debt_held_public_amt",
                "page[size]": 10000, "sort": "-record_date"},
    )
    rows = r.json()["data"]
    s = pd.Series({row["record_date"]: float(row["debt_held_public_amt"]) / 1e9
                   for row in rows if row.get("debt_held_public_amt") not in (None, "null", "")})
    s.index = pd.to_datetime(s.index)
    return s.sort_index()


TIC_TABLE5_URL = "https://ticdata.treasury.gov/resource-center/data-chart-center/tic/Documents/slt_table5.txt"
_tic_cache = {}


def fetch_tic_row(label):
    """One row of TIC Table 5 (Major Foreign Holders), $bn, last 13 months.

    label: "Grand Total" (all foreign holders) or "Foreign Official" (central banks etc.).
    """
    if "text" not in _tic_cache:
        _tic_cache["text"] = get(TIC_TABLE5_URL).text
    lines = _tic_cache["text"].splitlines()
    hdr = next(ln for ln in lines if ln.strip().lower().startswith("country")
               and len(re.findall(r"\b(?:19|20)\d\d-\d\d\b", ln)) >= 6)
    months = re.findall(r"\b((?:19|20)\d\d-\d\d)\b", hdr)
    pattern = re.compile(r"^\W*(?:of which:?\s*)?" + re.escape(label) + r"[\s:,]+(?=[-\d(])", re.I)
    row = next((ln for ln in lines if pattern.match(ln)), None)
    if row is None:
        raise RuntimeError(f"TIC Table 5: no row labelled '{label}'")
    nums = [float(x.replace(",", "")) for x in re.findall(r"-?\d[\d,]*\.?\d*", row[len(label):])]
    nums = nums[-len(months):]
    if len(nums) != len(months):
        raise RuntimeError(f"TIC Table 5 '{label}': {len(months)} months but {len(nums)} values")
    s = pd.Series(nums, index=pd.to_datetime([m + "-01" for m in months])).sort_index()
    if (pd.Timestamp(dt.date.today()) - s.index[-1]).days > 400:
        raise RuntimeError(f"TIC Table 5 looks frozen (latest {s.index[-1].date()})")
    return s


def fetch_cftc_gold():
    """Non-commercial net long as % of open interest, COMEX gold (code 088691)."""
    r = get(
        "https://publicreporting.cftc.gov/resource/6dca-aqww.json",
        params={"cftc_contract_market_code": "088691",
                "$select": "report_date_as_yyyy_mm_dd,noncomm_positions_long_all,"
                           "noncomm_positions_short_all,open_interest_all",
                "$order": "report_date_as_yyyy_mm_dd", "$limit": 50000},
    )
    rows = r.json()
    out = {}
    for row in rows:
        oi = float(row["open_interest_all"])
        if oi:
            net = float(row["noncomm_positions_long_all"]) - float(row["noncomm_positions_short_all"])
            out[row["report_date_as_yyyy_mm_dd"][:10]] = net / oi * 100
    s = pd.Series(out)
    s.index = pd.to_datetime(s.index)
    return s.sort_index()


WORLD_BANK_PAGE = "https://www.worldbank.org/en/research/commodity-markets"
# Fallback only: the World Bank moves this file, so the current link is read from the page above.
WORLD_BANK_URL = ("https://thedocs.worldbank.org/en/doc/5d903e848db1d1b83e0ec8f744e55570-"
                  "0350012021/related/CMO-Historical-Data-Monthly.xlsx")


def world_bank_file_url():
    try:
        html = get(WORLD_BANK_PAGE).text
        links = re.findall(r'href="([^"]*CMO-Historical-Data-Monthly[^"]*\.xlsx)"', html, flags=re.I)
        if links:
            return urljoin(WORLD_BANK_PAGE, links[0])
    except Exception as e:  # noqa: BLE001
        print(f"note  World Bank page lookup failed ({e}); using fallback link")
    return WORLD_BANK_URL


def fetch_world_bank_gold():
    url = world_bank_file_url()
    print(f"note  World Bank file: {url}")
    r = get(url)
    raw = pd.read_excel(io.BytesIO(r.content), sheet_name="Monthly Prices", header=None)
    # Find the header row containing "Gold" and the first column of dates like 1960M01.
    header_row = next(i for i in range(15) if raw.iloc[i].astype(str).str.strip().eq("Gold").any())
    gold_col = raw.iloc[header_row].astype(str).str.strip().tolist().index("Gold")
    out = {}
    for _, row in raw.iloc[header_row + 1:].iterrows():
        label = str(row.iloc[0]).strip()
        if len(label) == 7 and label[4] == "M":
            try:
                out[f"{label[:4]}-{label[5:]}-01"] = float(row.iloc[gold_col])
            except (TypeError, ValueError):
                pass
    s = pd.Series(out)
    s.index = pd.to_datetime(s.index)
    return s.sort_index()


GPR_URL = "https://www.matteoiacoviello.com/gpr_files/data_gpr_export.xls"


def fetch_gpr():
    r = get(GPR_URL)
    df = pd.read_excel(io.BytesIO(r.content))
    s = pd.Series(df["GPR"].values, index=pd.to_datetime(df["month"])).dropna()
    return s.sort_index()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def to_monthly(s, how):
    s = s.resample("MS").mean() if how == "mean" else s.resample("MS").last()
    return s.dropna()


def yoy(s):
    """Year-over-year % change, works for monthly or quarterly series."""
    prior = s.reindex(s.index - pd.DateOffset(years=1))
    prior.index = s.index
    return ((s / prior - 1) * 100).dropna()


def roll12(s):
    """Trailing 12-month sum, only where 12 consecutive months exist."""
    s = s.asfreq("MS")
    return s.rolling(12, min_periods=12).sum().dropna()


def sub(a, b):
    a, b = a.align(b, join="inner")
    return (a - b).dropna()


# Days after which a metric's latest point counts as stale (default 150).
# Quarterly series published with a long lag get more room. Manual figures are not checked.
STALE_DAYS = {
    "debt_public_pct_gdp": 270, "nominal_gdp_yoy": 270, "r_minus_g": 270,
}


def percentile(s):
    s = s[s.index >= START].dropna()
    if len(s) < 24:
        return None
    return round(float((s <= s.iloc[-1]).mean() * 100), 0)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    failures = {}
    raw = {}

    def attempt(key, fn, *args):
        try:
            raw[key] = fn(*args)
            print(f"ok    {key}: {len(raw[key])} obs, last {raw[key].index[-1].date()}")
        except Exception as e:  # noqa: BLE001 - keep going on any source failure
            failures[key] = f"{type(e).__name__}: {e}"[:300]
            print(f"FAIL  {key}: {failures[key]}")

    for sid in FRED_SERIES:
        attempt(sid, fetch_fred, sid)
    attempt("TSY_AVG_RATE", fetch_treasury_avg_rate)
    attempt("MTS_NET_INTEREST", fetch_treasury_mts_function, "Net Interest")
    attempt("MTS_DEFENSE", fetch_treasury_mts_function, "National Defense")
    attempt("TSY_DEBT_PUBLIC", fetch_treasury_debt_public)
    attempt("TIC_TOTAL", fetch_tic_row, "Grand Total")
    attempt("TIC_OFFICIAL", fetch_tic_row, "Foreign Official")
    attempt("CFTC_GOLD", fetch_cftc_gold)
    attempt("WB_GOLD", fetch_world_bank_gold)
    attempt("GPR", fetch_gpr)

    m = {k: to_monthly(v, FRED_SERIES.get(k, "last")) for k, v in raw.items()}
    metrics = {}

    def build(mid, fn):
        try:
            s = fn()
            if s is not None and len(s):
                metrics[mid] = s.round(4)
        except KeyError:
            pass  # an input source failed; already listed in failures
        except Exception as e:  # noqa: BLE001
            failures[f"derive:{mid}"] = f"{type(e).__name__}: {e}"[:300]

    # Panel 1
    build("custody_foreign_official", lambda: m["WMTSECL1"] / 1000)
    def foreign_holdings():
        # Quarterly FRED history, with monthly TIC figures taking over where they exist.
        hist = m.get("FDHBFIN", pd.Series(dtype=float))
        tic = m.get("TIC_TOTAL", pd.Series(dtype=float))
        if not tic.empty:  # TIC (checked current) covers its 13-month window; FRED fills earlier history
            hist = hist[hist.index < tic.index[0]]
        s = pd.concat([hist, tic]).sort_index()
        if s.empty:
            raise KeyError("foreign holdings")
        return s

    def public_debt():
        monthly = m.get("TSY_DEBT_PUBLIC", pd.Series(dtype=float))
        quarterly = m.get("FYGFDPUN", pd.Series(dtype=float)) / 1000
        s = monthly.combine_first(quarterly)
        if s.empty:
            raise KeyError("public debt")
        return s

    build("foreign_holdings", foreign_holdings)
    build("foreign_official_holdings", lambda: m["TIC_OFFICIAL"])
    build("foreign_share_public_debt", lambda: (foreign_holdings() / public_debt() * 100).dropna())
    build("dollar_index", lambda: m["DTWEXBGS"])
    # Panel 2
    build("net_interest_12m", lambda: roll12(m["MTS_NET_INTEREST"]))
    build("defense_12m", lambda: roll12(m["MTS_DEFENSE"]))
    build("ferguson_ratio", lambda: (roll12(m["MTS_NET_INTEREST"]) / roll12(m["MTS_DEFENSE"])).dropna())
    build("interest_to_revenue", lambda: (roll12(m["MTS_NET_INTEREST"]) / (roll12(m["MTSR133FMS"]) / 1000) * 100).dropna())
    build("deficit_12m", lambda: roll12(m["MTSDS133FMS"]) / 1000)
    build("debt_public_pct_gdp", lambda: ((m["FYGFDPUN"] / 1000) / m["GDP"] * 100).dropna())
    build("avg_rate_on_debt", lambda: m["TSY_AVG_RATE"])
    # Panel 3
    build("nominal_gdp_yoy", lambda: yoy(m["GDP"]))
    build("r_minus_g", lambda: sub(m["TSY_AVG_RATE"], yoy(m["GDP"])))
    build("fed_funds", lambda: m["FEDFUNDS"])
    build("core_pce_yoy", lambda: yoy(m["PCEPILFE"]))
    build("pce_yoy", lambda: yoy(m["PCEPI"]))
    build("cpi_yoy", lambda: yoy(m["CPIAUCSL"]))
    build("real_policy_rate", lambda: sub(m["FEDFUNDS"], yoy(m["PCEPILFE"])))
    build("real_10y", lambda: m["DFII10"])
    build("nominal_10y", lambda: m["DGS10"])
    build("breakeven_5y5y", lambda: m["T5YIFR"])
    build("term_premium_10y", lambda: m["THREEFYTP10"])
    build("fed_treasury_holdings", lambda: m["TREAST"] / 1000)
    build("m2_yoy", lambda: yoy(m["M2SL"]))
    build("real_m2_yoy", lambda: sub(yoy(m["M2SL"]), yoy(m["CPIAUCSL"])))
    build("real_wage_yoy", lambda: sub(yoy(m["CES0500000003"]), yoy(m["CPIAUCSL"])))
    # Panel 6: Karsan watch
    build("sp500_drawdown", lambda: (m["SP500"] / m["SP500"].cummax() - 1) * 100)
    build("fed_balance_sheet", lambda: m["WALCL"] / 1000)
    # Gold
    build("gold_price", lambda: m["WB_GOLD"])
    build("gold_cot_net_spec", lambda: m["CFTC_GOLD"])
    build("gpr_index", lambda: m["GPR"])

    catalogue = dict(METRICS)

    # Flag fetched metrics whose latest point is older than expected.
    today = pd.Timestamp(dt.date.today())
    stale = {}
    for mid, s in metrics.items():
        age = (today - s.index[-1]).days
        if age > STALE_DAYS.get(mid, 150):
            stale[mid] = f"latest point {s.index[-1].date()} is {age} days old"

    # Hand-entered figures (COFER, SWIFT, WGC, ECB, BIS ...)
    if os.path.exists(MANUAL_CSV):
        man = pd.read_csv(MANUAL_CSV, comment="#", dtype={"metric": str})
        man["date"] = pd.to_datetime(man["date"])
        for mid, g in man.groupby("metric"):
            first = g.iloc[0]
            catalogue[mid] = (first["label"], first["panel"], first["unit"], first["source"])
            metrics[mid] = pd.Series(g["value"].astype(float).values, index=g["date"]).sort_index()

    # ---- write outputs ----
    os.makedirs(DATA_DIR, exist_ok=True)
    rows = [(d.date().isoformat(), mid, v) for mid, s in metrics.items() for d, v in s.items()]
    hist = pd.DataFrame(rows, columns=["date", "metric", "value"]).sort_values(["metric", "date"])
    hist.to_csv(os.path.join(DATA_DIR, "history.csv"), index=False)

    latest = {}
    for mid, s in metrics.items():
        label, panel, unit, source = catalogue[mid]
        latest[mid] = {
            "label": label, "panel": panel, "unit": unit, "source": source,
            "date": s.index[-1].date().isoformat(),
            "value": round(float(s.iloc[-1]), 3),
            "prior_date": s.index[-2].date().isoformat() if len(s) > 1 else None,
            "prior_value": round(float(s.iloc[-2]), 3) if len(s) > 1 else None,
            "percentile_since_1970": percentile(s),
            "history_start": s.index[0].date().isoformat(),
        }
    run_time = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    with open(os.path.join(DATA_DIR, "latest.json"), "w") as f:
        json.dump({"updated": run_time, "failures": failures, "stale": stale,
                   "metrics": latest}, f, indent=2)

    lines = [f"# Data update {run_time}", "",
             "| Panel | Metric | Latest | Date | Prior | Percentile (history from) |",
             "| --- | --- | --- | --- | --- | --- |"]
    for mid, d in sorted(latest.items(), key=lambda kv: (kv[1]["panel"], kv[0])):
        pct = "" if d["percentile_since_1970"] is None else \
            f"{d['percentile_since_1970']:.0f} (since {max(d['history_start'][:4], START[:4])})"
        prior = "" if d["prior_value"] is None else d["prior_value"]
        lines.append(f"| {d['panel']} | {d['label']} | {d['value']} {d['unit']} | {d['date']} | "
                     f"{prior} | {pct} |")
    lines += ["", "## Failed sources", ""]
    lines += [f"- {k}: {v}" for k, v in failures.items()] or ["- None"]
    lines += ["", "## Stale data", ""]
    lines += [f"- {k}: {v}" for k, v in stale.items()] or ["- None"]
    with open(os.path.join(DATA_DIR, "changes.md"), "w") as f:
        f.write("\n".join(lines) + "\n")

    sources = len(FRED_SERIES) + 9
    fetch_failures = [k for k in failures if not k.startswith("derive:")]
    print(f"\n{len(metrics)} metrics written; {len(fetch_failures)} of {sources} sources failed.")
    if len(fetch_failures) > sources / 2:
        sys.exit("More than half of the sources failed; see data/changes.md")


if __name__ == "__main__":
    main()
