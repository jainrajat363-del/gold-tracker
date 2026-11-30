#!/usr/bin/env python3
"""
Gold macro tracker, version 2.

What it does each run:
  1. Downloads market data (Yahoo Finance) and rates data (FRED).
  2. Works out the numbers: rupee gold price, trend flags, a live bull/base/bear
     scenario score, and whether gold still follows real yields (regime monitor).
  3. Checks your alert rules, and sends phone notifications (ntfy) for changes.
  4. Saves everything to docs/data.json (shown by docs/index.html) and adds a line
     to docs/history.csv (your own growing record).

All thresholds and settings live in config.json, so you rarely need to edit this file.

Test on your own computer:
    python fetch_and_alert.py --demo            fake data, nothing is sent
    python fetch_and_alert.py --demo --weekly   also shows the weekly summary text
"""
import csv
import datetime as dt
import json
import math
import os
import statistics
import sys
from pathlib import Path

import requests

ROOT = Path(__file__).parent
CONFIG_FILE = ROOT / "config.json"
OUT_FILE = ROOT / "docs" / "data.json"
CSV_FILE = ROOT / "docs" / "history.csv"
MONTHLY_FILE = ROOT / "docs" / "history_monthly.json"

HISTORY_DAYS = 130      # days of history kept in data.json for the page's small charts
FETCH_DAYS = 600        # days of FRED history downloaded (needed for 200-day averages)

# Yahoo Finance tickers
YAHOO = {
    "gold": "GC=F", "silver": "SI=F", "dxy": "DX-Y.NYB", "usdinr": "INR=X",
    "vix": "^VIX", "oil": "CL=F", "spx": "^GSPC", "gdx": "GDX",
}
# FRED series ids
FRED = {
    "tips10": "DFII10", "breakeven": "T10YIE", "dgs2": "DGS2",
    "tips5": "DFII5", "curve": "T10Y2Y", "fedfunds": "DFF",
}
# If any of these cannot be downloaded the run is treated as failed.
REQUIRED = ["gold", "silver", "dxy", "tips10", "breakeven", "dgs2"]

# Dates FRED publishes for big releases: id -> label
FRED_RELEASES = {10: "US CPI inflation report", 50: "US jobs report", 54: "US PCE inflation (Fed's preferred gauge)"}

DEFAULT_CONFIG = {
    "thresholds": {
        "gold_floor": 3870, "ratio_ceiling": 80, "dxy_low": 100, "dxy_high": 105,
        "tips_week_move": 0.25, "two_year_week_move": 0.15, "vix_high": 30,
        "stale_days": 5, "regime_normal_corr": -0.25, "regime_broken_corr": 0.05,
        "scenario_bull_alert_pct": 50, "scenario_bear_alert_pct": 40,
    },
    "alerts": {"notify_on_clear": True, "weekly_summary_day": "Saturday", "event_reminder_days": 3},
    "scenario": {"prior_bull": 0.30, "prior_base": 0.45, "prior_bear": 0.25, "sensitivity": 1.2},
    "manual_inputs": {"central_bank_buying": 1, "geopolitical_risk": 0},
    "events": [],
}


# ----------------------------------------------------------------------------
# SETTINGS
# ----------------------------------------------------------------------------
def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if CONFIG_FILE.exists():
        try:
            user = json.loads(CONFIG_FILE.read_text())
        except json.JSONDecodeError as err:
            sys.exit("config.json has a typo (a missing comma, quote or bracket): " + str(err))
        for key, value in user.items():
            if isinstance(value, dict) and isinstance(cfg.get(key), dict):
                cfg[key].update(value)
            else:
                cfg[key] = value
    return cfg


def load_monthly():
    """The 41-year monthly history built from your spreadsheet."""
    try:
        return json.loads(MONTHLY_FILE.read_text())
    except (OSError, json.JSONDecodeError):
        return None


# ----------------------------------------------------------------------------
# DATA DOWNLOADS
# ----------------------------------------------------------------------------
def fetch_fred(series_id, api_key):
    start = (dt.date.today() - dt.timedelta(days=FETCH_DAYS)).isoformat()
    resp = requests.get(
        "https://api.stlouisfed.org/fred/series/observations",
        params={"series_id": series_id, "api_key": api_key, "file_type": "json",
                "observation_start": start},
        timeout=30)
    resp.raise_for_status()
    out = [(o["date"], float(o["value"])) for o in resp.json()["observations"] if o["value"] != "."]
    if not out:
        raise ValueError("no data returned")
    return out


def fetch_yahoo(ticker):
    import yfinance as yf
    df = yf.download(ticker, period="2y", interval="1d", progress=False, auto_adjust=True)
    close = df["Close"].squeeze().dropna()
    out = [(d.strftime("%Y-%m-%d"), float(v)) for d, v in close.items()]
    if not out:
        raise ValueError("no data returned")
    return out


def fetch_all(api_key):
    """Downloads every series. A failure is recorded and does not stop the others."""
    data, errors = {}, {}
    for name, ticker in YAHOO.items():
        try:
            data[name] = fetch_yahoo(ticker)
        except Exception as err:  # noqa: BLE001 - we want to keep going whatever happens
            errors[name] = str(err)[:120]
    for name, series_id in FRED.items():
        try:
            data[name] = fetch_fred(series_id, api_key)
        except Exception as err:  # noqa: BLE001
            errors[name] = str(err)[:120]
    return data, errors


def fetch_release_events(api_key, horizon_days=45):
    """Upcoming CPI / jobs / PCE dates from FRED. Failure is harmless: returns []."""
    events = []
    today = dt.date.today()
    for release_id, label in FRED_RELEASES.items():
        try:
            resp = requests.get(
                "https://api.stlouisfed.org/fred/release/dates",
                params={"release_id": release_id, "api_key": api_key, "file_type": "json",
                        "realtime_start": today.isoformat(), "realtime_end": "9999-12-31",
                        "include_release_dates_with_no_data": "true",
                        "sort_order": "asc", "limit": 6},
                timeout=30)
            resp.raise_for_status()
            for row in resp.json().get("release_dates", []):
                day = dt.date.fromisoformat(row["date"])
                if today <= day <= today + dt.timedelta(days=horizon_days):
                    events.append({"date": row["date"], "name": label, "note": "Date from FRED"})
        except Exception as err:  # noqa: BLE001
            print("Could not load release dates for", label, "-", str(err)[:80])
    return events


def demo_series():
    """Fake data so you can test without any keys. Trips a few alerts on purpose."""
    today = dt.date.today()
    days = [(today - dt.timedelta(days=i)).isoformat() for i in range(430, -1, -1)]
    n = len(days)

    def wave(base, amp, drift=0.0, period=11.0):
        return [(d, base + drift * i / n + amp * math.sin(i / period)) for i, d in enumerate(days)]

    data = {
        "gold": wave(4000, 160, -120), "silver": wave(52, 3, -4), "dxy": wave(101.5, 1.4),
        "usdinr": wave(88.0, 0.8, 1.5, 17), "vix": wave(20, 4, 0, 6), "oil": wave(62, 4, 0, 9),
        "spx": wave(6700, 120, 150, 13), "gdx": wave(75, 6, -6, 10),
        "tips10": wave(1.85, 0.12, 0.3), "breakeven": wave(2.35, 0.05, 0.0, 14),
        "dgs2": wave(4.5, 0.1, 0.2), "tips5": wave(1.4, 0.1, 0.2), "curve": wave(0.4, 0.1, 0, 15),
        "fedfunds": wave(3.9, 0.02, 0.0),
    }
    data["gold"][-1] = (days[-1], 3850.0)
    data["silver"][-1] = (days[-1], 46.0)
    data["tips10"][-1] = (days[-1], data["tips10"][-6][1] + 0.30)
    data["vix"][-1] = (days[-1], 31.5)
    return data


# ----------------------------------------------------------------------------
# MATHS HELPERS
# ----------------------------------------------------------------------------
def last(series):
    return series[-1][1] if series else None


def ago(series, n):
    return series[-1 - n][1] if series and len(series) > n else None


def change(series, n):
    """Latest value minus the value n observations ago."""
    old = ago(series, n)
    return None if old is None else series[-1][1] - old


def pct_change(series, n):
    old = ago(series, n)
    return None if not old else (series[-1][1] / old - 1) * 100


def moving_average(series, n):
    if len(series) < n:
        return None
    return sum(v for _, v in series[-n:]) / n


def r2(x, digits=2):
    return None if x is None else round(x, digits)


def aligned_changes(a, b, n, a_mode, b_mode):
    """Day-to-day changes of two series on dates they share. mode: 'ret' (percent) or 'diff'."""
    da, db = dict(a), dict(b)
    dates = sorted(set(da) & set(db))[-(n + 1):]
    xs, ys = [], []
    for d0, d1 in zip(dates, dates[1:]):
        xs.append(da[d1] / da[d0] - 1 if a_mode == "ret" else da[d1] - da[d0])
        ys.append(db[d1] / db[d0] - 1 if b_mode == "ret" else db[d1] - db[d0])
    return xs, ys


def correlation(xs, ys):
    if len(xs) < 25:
        return None
    try:
        return statistics.correlation(xs, ys)
    except statistics.StatisticsError:
        return None


def regime_label(c, normal, broken):
    if c is None:
        return "unknown"
    if c <= normal:
        return "normal"
    if c >= broken:
        return "broken"
    return "weak"


def clip(x, lo=-1, hi=1):
    return max(lo, min(hi, x))


# ----------------------------------------------------------------------------
# ANALYSIS
# ----------------------------------------------------------------------------
def score_drivers(data, cfg):
    """Scores each driver -1 (bearish), 0 (neutral) or +1 (bullish) for gold."""
    th, drivers = cfg["thresholds"], []

    def add(name, score, why):
        drivers.append({"name": name, "score": score, "why": why})

    c = change(data["tips10"], 20)
    if c is None:
        add("Real yields", 0, "Not enough history")
    else:
        s = 1 if c <= -0.15 else -1 if c >= 0.15 else 0
        add("Real yields", s, f"10-yr real yield {c:+.2f} points over 20 days (falling is bullish)")

    dxy, p = last(data["dxy"]), pct_change(data["dxy"], 20)
    level = 1 if dxy < th["dxy_low"] else -1 if dxy > th["dxy_high"] else 0
    mom = 0 if p is None else (1 if p <= -1.5 else -1 if p >= 1.5 else 0)
    add("US dollar", clip(level + mom), f"DXY {dxy:.1f}, {0 if p is None else p:+.1f}% over 20 days (weaker is bullish)")

    c = change(data["dgs2"], 20)
    if c is None:
        add("Fed path (2-yr yield)", 0, "Not enough history")
    else:
        s = 1 if c <= -0.15 else -1 if c >= 0.15 else 0
        add("Fed path (2-yr yield)", s, f"2-yr yield {c:+.2f} points over 20 days (falling means fewer hikes, bullish)")

    c = change(data["breakeven"], 20)
    if c is None:
        add("Inflation expectations", 0, "Not enough history")
    else:
        s = 1 if c >= 0.10 else -1 if c <= -0.10 else 0
        add("Inflation expectations", s, f"10-yr breakeven {c:+.2f} points over 20 days (rising is bullish)")

    ma200 = moving_average(data["gold"], 200)
    if ma200 is None:
        add("Price trend", 0, "Not enough history for the 200-day average")
    else:
        g = last(data["gold"])
        add("Price trend", 1 if g > ma200 else -1, f"Gold ${g:,.0f} vs 200-day average ${ma200:,.0f}")

    manual = cfg["manual_inputs"]
    add("Central-bank buying (you set)", int(clip(manual.get("central_bank_buying", 0))),
        "Set in config.json. Update it after each World Gold Council quarterly report")
    add("Geopolitical risk (you set)", int(clip(manual.get("geopolitical_risk", 0))),
        "Set in config.json. +1 if tensions are escalating in a way that lifts inflation or fear")
    return drivers


def probabilities(total, count, cfg):
    sc = cfg["scenario"]
    t = total / count if count else 0
    w_bull = sc["prior_bull"] * math.exp(sc["sensitivity"] * t)
    w_bear = sc["prior_bear"] * math.exp(-sc["sensitivity"] * t)
    w_base = sc["prior_base"]
    s = w_bull + w_bear + w_base
    bull, bear = round(w_bull / s * 100), round(w_bear / s * 100)
    return {"bull": bull, "base": 100 - bull - bear, "bear": bear}


def analyse(data, cfg, monthly, today):
    th = cfg["thresholds"]
    gold, silver = last(data["gold"]), last(data["silver"])
    ratio = gold / silver
    usdinr = last(data["usdinr"]) if "usdinr" in data else None

    readings = {
        "gold": r2(gold), "silver": r2(silver), "ratio": r2(ratio, 1),
        "gold_date": data["gold"][-1][0],
        "gold_day_pct": r2(pct_change(data["gold"], 1)), "gold_week_pct": r2(pct_change(data["gold"], 5)),
        "dxy": r2(last(data["dxy"])), "tips10": r2(last(data["tips10"])),
        "tips10_week_change": r2(change(data["tips10"], 5)),
        "dgs2": r2(last(data["dgs2"])), "dgs2_week_change": r2(change(data["dgs2"], 5)),
        "breakeven": r2(last(data["breakeven"])),
        "usdinr": r2(usdinr),
        "gold_inr_10g": None if usdinr is None else round(gold / 31.1035 * 10 * usdinr),
        "tips5": r2(last(data["tips5"])) if "tips5" in data else None,
        "curve": r2(last(data["curve"])) if "curve" in data else None,
        "fedfunds": r2(last(data["fedfunds"])) if "fedfunds" in data else None,
        "vix": r2(last(data["vix"])) if "vix" in data else None,
        "oil": r2(last(data["oil"])) if "oil" in data else None,
        "spx": r2(last(data["spx"]), 0) if "spx" in data else None,
        "gdx": r2(last(data["gdx"])) if "gdx" in data else None,
    }
    if readings["gold_inr_10g"] is not None and len(data["gold"]) > 5 and len(data["usdinr"]) > 5:
        old_inr = ago(data["gold"], 5) / 31.1035 * 10 * ago(data["usdinr"], 5)
        readings["gold_inr_week_pct"] = r2((readings["gold_inr_10g"] / old_inr - 1) * 100)
    else:
        readings["gold_inr_week_pct"] = None

    # Trend flags
    ma50, ma200 = moving_average(data["gold"], 50), moving_average(data["gold"], 200)
    window = [v for _, v in data["gold"][-253:-1]]
    high52, low52 = (max(window), min(window)) if window else (None, None)
    ath = max(monthly["gold"]) if monthly else None
    trend = {
        "ma50": r2(ma50, 0), "ma200": r2(ma200, 0),
        "above_ma50": None if ma50 is None else gold > ma50,
        "above_ma200": None if ma200 is None else gold > ma200,
        "high52": r2(high52, 0), "low52": r2(low52, 0),
        "drawdown_from_52w_high_pct": None if not high52 else r2((gold / max(high52, gold) - 1) * 100, 1),
        "new_52w_high": bool(high52 and gold > high52), "new_52w_low": bool(low52 and gold < low52),
        "ath_monthly": ath, "drawdown_from_ath_pct": None if not ath else r2((gold / ath - 1) * 100, 1),
    }

    # Context vs history
    context = {}
    if monthly:
        ratios = [g / s for g, s in zip(monthly["gold"], monthly["silver"])]
        context["ratio_percentile"] = round(sum(1 for x in ratios if x < ratio) / len(ratios) * 100)
        context["ratio_mean"] = round(sum(ratios) / len(ratios), 1)
        context["years"] = round(len(ratios) / 12)

    # Regime monitor: does gold still move against real yields and the dollar?
    xs, ys = aligned_changes(data["gold"], data["tips10"], 60, "ret", "diff")
    c_tips = correlation(xs, ys)
    xs, ys = aligned_changes(data["gold"], data["dxy"], 60, "ret", "ret")
    c_dxy = correlation(xs, ys)
    regime = {
        "corr_tips": r2(c_tips), "corr_dxy": r2(c_dxy),
        "label": regime_label(c_tips, th["regime_normal_corr"], th["regime_broken_corr"]),
    }

    # Scenario score
    drivers = score_drivers(data, cfg)
    total = sum(d["score"] for d in drivers)
    score = {"total": total, "max": len(drivers), "drivers": drivers,
             "probs": probabilities(total, len(drivers), cfg)}

    # Alert rules
    tips_chg, dgs2_chg = change(data["tips10"], 5), change(data["dgs2"], 5)
    vix = readings["vix"]
    stale_days = (today - dt.date.fromisoformat(readings["gold_date"])).days
    pr = score["probs"]
    rules = [
        {"id": "gold_floor", "level": "critical", "name": f"Gold closes below ${th['gold_floor']:,}",
         "active": gold < th["gold_floor"],
         "detail": f"Gold is ${gold:,.0f}. Below this the next support is roughly $3,400-3,500."},
        {"id": "tips_move", "level": "critical",
         "name": f"10-yr real yield moved {th['tips_week_move']:.2f}+ points in a week",
         "active": tips_chg is not None and abs(tips_chg) >= th["tips_week_move"],
         "detail": f"Real yield is {last(data['tips10']):.2f}% ({'n/a' if tips_chg is None else f'{tips_chg:+.2f}'} in 5 days). Falling is bullish for gold, rising is bearish."},
        {"id": "ratio_high", "level": "warning", "name": f"Gold/silver ratio above {th['ratio_ceiling']}",
         "active": ratio > th["ratio_ceiling"],
         "detail": f"Ratio is {ratio:.1f}. High readings mean risk-off conditions."},
        {"id": "dxy_band", "level": "warning", "name": f"Dollar index outside {th['dxy_low']}-{th['dxy_high']}",
         "active": last(data["dxy"]) < th["dxy_low"] or last(data["dxy"]) > th["dxy_high"],
         "detail": f"DXY is {last(data['dxy']):.2f}. Below {th['dxy_low']} is bullish for gold, above {th['dxy_high']} is bearish."},
        {"id": "two_year_move", "level": "warning",
         "name": f"2-yr Treasury yield moved {th['two_year_week_move']:.2f}+ points in a week",
         "active": dgs2_chg is not None and abs(dgs2_chg) >= th["two_year_week_move"],
         "detail": f"2-yr yield is {last(data['dgs2']):.2f}% ({'n/a' if dgs2_chg is None else f'{dgs2_chg:+.2f}'} in 5 days). It tracks expected Fed hikes."},
        {"id": "below_ma200", "level": "warning", "name": "Gold below its 200-day average",
         "active": trend["above_ma200"] is False,
         "detail": f"Gold ${gold:,.0f} vs 200-day average ${trend['ma200'] or 0:,.0f}. A long-term trend break."},
        {"id": "vix_high", "level": "warning", "name": f"VIX fear gauge above {th['vix_high']}",
         "active": vix is not None and vix > th["vix_high"],
         "detail": f"VIX is {vix}. In a liquidity scare gold can fall with everything else (as in 2008)."},
        {"id": "regime_break", "level": "warning", "name": "Gold has stopped following real yields",
         "active": regime["label"] == "broken",
         "detail": f"60-day correlation with real yields is {regime['corr_tips']}. Normally it is negative; the rate-driven playbook may not apply."},
        {"id": "scenario_extreme", "level": "warning", "name": "Scenario score is extreme",
         "active": pr["bull"] >= th["scenario_bull_alert_pct"] or pr["bear"] >= th["scenario_bear_alert_pct"],
         "detail": f"Score {total:+d} of +/-{len(drivers)}: bull {pr['bull']}%, base {pr['base']}%, bear {pr['bear']}%."},
        {"id": "data_stale", "level": "warning", "name": "Price data looks out of date",
         "active": stale_days > th["stale_days"],
         "detail": f"Latest gold price is from {readings['gold_date']} ({stale_days} days ago)."},
    ]
    return readings, trend, context, regime, score, rules


# ----------------------------------------------------------------------------
# EVENTS
# ----------------------------------------------------------------------------
def build_events(cfg, auto_events, today):
    seen, events = set(), []
    for e in cfg.get("events", []) + auto_events:
        try:
            day = dt.date.fromisoformat(e["date"])
        except (KeyError, ValueError):
            continue
        key = (e["date"], e["name"])
        if day < today or key in seen:
            continue
        seen.add(key)
        events.append({"date": e["date"], "name": e["name"], "note": e.get("note", ""),
                       "days_until": (day - today).days})
    events.sort(key=lambda e: e["date"])
    return events[:12]


# ----------------------------------------------------------------------------
# NOTIFICATIONS
# ----------------------------------------------------------------------------
PRIORITY = {"critical": ("high", "rotating_light"), "warning": ("default", "warning"),
            "clear": ("low", "white_check_mark"), "info": ("default", "chart_with_upwards_trend")}


def notify(topic, demo, level, title, message):
    """Sends a phone notification through ntfy.sh. In demo mode it only prints."""
    if demo or not topic:
        print(f"[{'demo' if demo else 'no ntfy topic set'}] would send ({level}): {title} | {message}")
        return
    priority, tags = PRIORITY.get(level, PRIORITY["info"])
    try:
        requests.post(f"https://ntfy.sh/{topic}", data=message.encode("utf-8"),
                      headers={"Title": title.encode("ascii", "ignore").decode(),
                               "Priority": priority, "Tags": tags}, timeout=20)
    except requests.RequestException as err:
        print("Could not send notification:", err)


def weekly_text(readings, score, rules, events):
    pr = score["probs"]
    active = [r["name"] for r in rules if r["active"]]
    lines = [
        f"Gold ${readings['gold']:,.0f} ({readings['gold_week_pct']:+.1f}% in 5 days).",
    ]
    if readings.get("gold_inr_10g"):
        lines.append(f"In rupees: about Rs {readings['gold_inr_10g']:,} per 10g before duty and GST.")
    lines.append(f"Scenario score {score['total']:+d} of +/-{score['max']}: bull {pr['bull']}%, base {pr['base']}%, bear {pr['bear']}%.")
    lines.append("Active alerts: " + ("; ".join(active) if active else "none") + ".")
    soon = [e for e in events if e["days_until"] <= 14]
    if soon:
        lines.append("Coming up: " + "; ".join(f"{e['name']} ({e['date']})" for e in soon[:4]) + ".")
    return "\n".join(lines)


# ----------------------------------------------------------------------------
# SAVING
# ----------------------------------------------------------------------------
def append_csv(readings, score):
    columns = ["date", "gold", "silver", "ratio", "dxy", "usdinr", "gold_inr_10g", "tips10",
               "breakeven", "dgs2", "vix", "score", "bull", "base", "bear"]
    row = {"date": readings["gold_date"], **{k: readings.get(k) for k in columns[1:11]},
           "score": score["total"], **score["probs"]}
    CSV_FILE.parent.mkdir(parents=True, exist_ok=True)
    existing = CSV_FILE.read_text().splitlines() if CSV_FILE.exists() else []
    if existing and existing[-1].startswith(row["date"] + ","):
        return
    with CSV_FILE.open("a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        if not existing:
            writer.writeheader()
        writer.writerow(row)


# ----------------------------------------------------------------------------
# MAIN
# ----------------------------------------------------------------------------
def main():
    demo = "--demo" in sys.argv
    cfg = load_config()
    monthly = load_monthly()
    today = dt.date.today()
    topic = os.environ.get("NTFY_TOPIC")
    api_key = os.environ.get("FRED_API_KEY")

    if demo:
        data, errors, auto_events = demo_series(), {}, []
    else:
        if not api_key:
            sys.exit("FRED_API_KEY is missing. See SETUP.md.")
        data, errors = fetch_all(api_key)
        missing = [n for n in REQUIRED if n not in data]
        if missing:
            detail = "; ".join(f"{n}: {errors.get(n, 'unknown error')}" for n in missing)
            print("DOWNLOAD FAILED -", detail)
            notify(topic, False, "critical", "Gold tracker: data download failed",
                   "Could not get: " + ", ".join(missing) + ". Your page was not updated. It usually fixes itself on the next run.")
            sys.exit(1)
        auto_events = fetch_release_events(api_key)

    readings, trend, context, regime, score, rules = analyse(data, cfg, monthly, today)
    events = build_events(cfg, auto_events, today)

    # Yesterday's state, so we only alert on CHANGES.
    old, previous, notified, log = {}, {}, [], []
    if OUT_FILE.exists():
        try:
            old = json.loads(OUT_FILE.read_text())
        except json.JSONDecodeError:
            old = {}
    if demo:
        previous = {r["id"]: False for r in rules}
    elif old and not old.get("demo"):
        previous = {r["id"]: r["active"] for r in old.get("rules", [])}
        notified = old.get("state", {}).get("notified_events", [])
    if old and (demo or not old.get("demo")):
        log = old.get("alert_log", [])
    fresh_install = not previous and not demo

    now = today.isoformat()
    notify_clear = cfg["alerts"]["notify_on_clear"]
    cleared = []
    for r in rules:
        was = previous.get(r["id"])
        if was is None:
            continue                      # first time we see this rule: just record it
        if r["active"] and not was:
            print("NEW ALERT:", r["name"])
            log.insert(0, {"date": now, "level": r["level"], "kind": "alert", "rule": r["name"], "detail": r["detail"]})
            notify(topic, demo, r["level"], "Gold tracker: " + r["name"], r["detail"])
        elif was and not r["active"]:
            print("CLEARED:", r["name"])
            log.insert(0, {"date": now, "level": "clear", "kind": "clear", "rule": r["name"] + " (cleared)", "detail": "Back to normal."})
            cleared.append(r["name"])

    if cleared and notify_clear:           # one message, however many rules cleared
        notify(topic, demo, "clear", "Gold tracker: all clear",
               "Back to normal: " + "; ".join(cleared) + ".")

    if fresh_install:
        active = [r["name"] for r in rules if r["active"]]
        notify(topic, demo, "info", "Gold tracker is running",
               "Alerts are now on. Active right now: " + ("; ".join(active) if active else "nothing") + ". You will only be told about changes from here.")

    # Reminders for events coming up
    window = cfg["alerts"]["event_reminder_days"]
    for e in events:
        key = e["date"] + "|" + e["name"]
        if 0 <= e["days_until"] <= window and key not in notified:
            when = "today" if e["days_until"] == 0 else f"in {e['days_until']} day(s)"
            notify(topic, demo, "info", "Gold tracker: event " + when, f"{e['name']} on {e['date']}. {e['note']}".strip())
            notified.append(key)

    # Saturday weekly summary
    if "--weekly" in sys.argv or today.strftime("%A") == cfg["alerts"]["weekly_summary_day"]:
        notify(topic, demo, "info", "Gold tracker: weekly summary", weekly_text(readings, score, rules, events))

    output = {
        "demo": demo,
        "updated": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "readings": readings, "trend": trend, "context": context, "regime": regime, "score": score,
        "rules": rules, "events": events, "alert_log": log[:60],
        "errors": errors,
        "state": {"notified_events": notified[-60:]},
        "history": {k: v[-HISTORY_DAYS:] for k, v in data.items()},
    }
    OUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    OUT_FILE.write_text(json.dumps(output, indent=1))
    if not demo:
        append_csv(readings, score)
    print("Saved", OUT_FILE)


if __name__ == "__main__":
    main()
