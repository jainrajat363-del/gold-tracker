#!/usr/bin/env python3
"""
Daily gold macro tracker.

What it does, in order:
  1. Downloads yesterday's numbers (gold, silver, dollar index from Yahoo Finance;
     real yield, breakeven inflation and 2-year yield from FRED).
  2. Checks the alert rules in the RULES section below.
  3. Sends a phone notification (via ntfy) for any rule that has JUST switched on.
  4. Saves everything to docs/data.json, which docs/index.html displays.

Run it on your own computer to test:
    python fetch_and_alert.py --demo      (fake data, no keys needed)
    FRED_API_KEY=xxxx python fetch_and_alert.py   (real data, no alerts unless NTFY_TOPIC is set)
"""
import datetime as dt
import json
import os
import sys
from pathlib import Path

import requests

# ----------------------------------------------------------------------------
# SETTINGS: change these numbers to change your alerts
# ----------------------------------------------------------------------------
GOLD_FLOOR = 3870         # alert if gold closes below this (the Oct 30, 2026 low)
RATIO_CEILING = 80        # alert if gold/silver ratio goes above this
DXY_LOW, DXY_HIGH = 100, 105   # alert if the dollar index closes outside this band
TIPS_WEEK_MOVE = 0.25     # alert if 10-yr real yield moves this many points in a week
TWO_YEAR_WEEK_MOVE = 0.15 # alert if 2-yr Treasury yield moves this much in a week
                          # (stand-in for "Fed hike odds": free live odds data does not exist)

OUT_FILE = Path(__file__).parent / "docs" / "data.json"
HISTORY_DAYS = 130        # how many days of history the page keeps for its charts


# ----------------------------------------------------------------------------
# DATA DOWNLOADS
# ----------------------------------------------------------------------------
def fetch_fred(series_id, api_key):
    """Returns a list of (date, value) from FRED, oldest first."""
    start = (dt.date.today() - dt.timedelta(days=HISTORY_DAYS * 2)).isoformat()
    resp = requests.get(
        "https://api.stlouisfed.org/fred/series/observations",
        params={"series_id": series_id, "api_key": api_key,
                "file_type": "json", "observation_start": start},
        timeout=30,
    )
    resp.raise_for_status()
    return [(o["date"], float(o["value"]))
            for o in resp.json()["observations"] if o["value"] != "."]


def fetch_yahoo(ticker):
    """Returns a list of (date, close) from Yahoo Finance, oldest first."""
    import yfinance as yf
    df = yf.download(ticker, period="1y", interval="1d",
                     progress=False, auto_adjust=True)
    close = df["Close"].squeeze().dropna()
    return [(d.strftime("%Y-%m-%d"), float(v)) for d, v in close.items()]


def demo_series():
    """Fake data so you can test without any keys. Triggers a few alerts on purpose."""
    import math
    today = dt.date.today()
    days = [(today - dt.timedelta(days=i)).isoformat() for i in range(HISTORY_DAYS, -1, -1)]
    n = len(days)
    def wave(base, amp, drift=0.0):
        return [(d, base + drift * i / n + amp * math.sin(i / 9)) for i, d in enumerate(days)]
    series = {
        "gold": wave(4100, 120, -230),
        "silver": wave(50, 2, -1),
        "dxy": wave(101.5, 1.2),
        "tips10": wave(1.85, 0.12, 0.3),
        "breakeven": wave(2.35, 0.05),
        "dgs2": wave(4.5, 0.1, 0.2),
    }
    # Force the last day to trip some rules, so you can see alerts working.
    series["gold"][-1] = (days[-1], 3850.0)
    series["silver"][-1] = (days[-1], 46.0)
    series["tips10"][-1] = (days[-1], series["tips10"][-6][1] + 0.30)
    return series


# ----------------------------------------------------------------------------
# RULES
# ----------------------------------------------------------------------------
def week_change(series):
    """Change between the latest value and the value 5 trading days earlier."""
    if len(series) < 6:
        return None
    return series[-1][1] - series[-6][1]


def evaluate(data):
    """Returns (readings, rules). Each rule says whether it is currently active."""
    gold, silver = data["gold"][-1][1], data["silver"][-1][1]
    ratio = gold / silver
    dxy = data["dxy"][-1][1]
    tips, tips_chg = data["tips10"][-1][1], week_change(data["tips10"])
    dgs2, dgs2_chg = data["dgs2"][-1][1], week_change(data["dgs2"])
    be = data["breakeven"][-1][1]

    readings = {
        "gold": round(gold, 2), "silver": round(silver, 2), "ratio": round(ratio, 1),
        "dxy": round(dxy, 2), "tips10": round(tips, 2),
        "tips10_week_change": None if tips_chg is None else round(tips_chg, 2),
        "dgs2": round(dgs2, 2),
        "dgs2_week_change": None if dgs2_chg is None else round(dgs2_chg, 2),
        "breakeven": round(be, 2),
        "gold_date": data["gold"][-1][0],
    }

    rules = [
        {"id": "gold_floor", "name": f"Gold closes below ${GOLD_FLOOR:,}",
         "active": gold < GOLD_FLOOR,
         "detail": f"Gold is ${gold:,.0f}. Below this level the next support is roughly $3,400-3,500."},
        {"id": "ratio_high", "name": f"Gold/silver ratio above {RATIO_CEILING}",
         "active": ratio > RATIO_CEILING,
         "detail": f"Ratio is {ratio:.1f}. High readings mean risk-off conditions."},
        {"id": "dxy_band", "name": f"Dollar index outside {DXY_LOW}-{DXY_HIGH}",
         "active": dxy < DXY_LOW or dxy > DXY_HIGH,
         "detail": f"DXY is {dxy:.2f}. Below {DXY_LOW} is bullish for gold, above {DXY_HIGH} is bearish."},
        {"id": "tips_move", "name": f"10-yr real yield moved {TIPS_WEEK_MOVE:.2f}+ points in a week",
         "active": tips_chg is not None and abs(tips_chg) >= TIPS_WEEK_MOVE,
         "detail": f"Real yield is {tips:.2f}% ({'n/a' if tips_chg is None else f'{tips_chg:+.2f}'} in 5 days). Falling is bullish for gold, rising is bearish."},
        {"id": "two_year_move", "name": f"2-yr Treasury yield moved {TWO_YEAR_WEEK_MOVE:.2f}+ points in a week",
         "active": dgs2_chg is not None and abs(dgs2_chg) >= TWO_YEAR_WEEK_MOVE,
         "detail": f"2-yr yield is {dgs2:.2f}% ({'n/a' if dgs2_chg is None else f'{dgs2_chg:+.2f}'} in 5 days). It tracks expected Fed hikes."},
    ]
    return readings, rules


# ----------------------------------------------------------------------------
# NOTIFICATIONS
# ----------------------------------------------------------------------------
def send_ntfy(topic, title, message):
    """Sends a phone notification through ntfy.sh (free, no account needed)."""
    try:
        requests.post(f"https://ntfy.sh/{topic}", data=message.encode("utf-8"),
                      headers={"Title": title, "Priority": "high", "Tags": "warning"},
                      timeout=20)
    except requests.RequestException as err:
        print("Could not send notification:", err)


# ----------------------------------------------------------------------------
# MAIN
# ----------------------------------------------------------------------------
def main():
    demo = "--demo" in sys.argv
    if demo:
        data = demo_series()
    else:
        key = os.environ.get("FRED_API_KEY")
        if not key:
            sys.exit("FRED_API_KEY is missing. See SETUP.md step 3.")
        data = {
            "gold": fetch_yahoo("GC=F"),
            "silver": fetch_yahoo("SI=F"),
            "dxy": fetch_yahoo("DX-Y.NYB"),
            "tips10": fetch_fred("DFII10", key),
            "breakeven": fetch_fred("T10YIE", key),
            "dgs2": fetch_fred("DGS2", key),
        }

    readings, rules = evaluate(data)

    # Load yesterday's results so we only alert on rules that JUST switched on.
    previous = {}
    log = []
    if OUT_FILE.exists():
        try:
            old = json.loads(OUT_FILE.read_text())
            if not old.get("demo") or demo:
                previous = {r["id"]: r["active"] for r in old.get("rules", [])}
                log = old.get("alert_log", [])
        except (json.JSONDecodeError, KeyError):
            pass

    today = dt.date.today().isoformat()
    topic = os.environ.get("NTFY_TOPIC")
    for r in rules:
        if r["active"] and not previous.get(r["id"], False):
            log.insert(0, {"date": today, "rule": r["name"], "detail": r["detail"]})
            print("NEW ALERT:", r["name"])
            if topic and not demo:
                send_ntfy(topic, "Gold tracker: " + r["name"], r["detail"])

    output = {
        "demo": demo,
        "updated": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "readings": readings,
        "rules": rules,
        "alert_log": log[:40],
        "history": {k: v[-HISTORY_DAYS:] for k, v in data.items()},
    }
    OUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    OUT_FILE.write_text(json.dumps(output, indent=1))
    print("Saved", OUT_FILE)


if __name__ == "__main__":
    main()
