#!/usr/bin/env python3
"""
FX Day-Trade Signal Bot  |  USD/ZAR + EUR/USD  |  4H / 1H / 15m (+5m execution advice)

Posts BUY / SELL signals to a Discord channel through a webhook.
A signal is only sent when the 7-point confluence score is >= MIN_SCORE (default 4)
AND no safety veto applies (see CONFIG["VETOES"]).

Usage
  python signal_bot.py --test      # send a test message to Discord
  python signal_bot.py --once      # scan once (used by GitHub Actions every 5 min)
  python signal_bot.py --loop      # fast polling on your own PC (every POLL_SECONDS)
  python signal_bot.py --status    # post the current WAIT/score summary for each pair

This is a tool/framework, NOT financial advice. Demo-test first.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import requests
import yfinance as yf

# =============================================================================
# CONFIG  -- edit this section (or set the matching environment variables)
# =============================================================================
CONFIG = {
    # --- Discord (webhook = simplest; see README) ---
    "DISCORD_WEBHOOK_URL": os.getenv("DISCORD_WEBHOOK_URL", ""),  # NEVER commit this
    "BOT_NAME": "FX Signals",

    # --- Account & risk (in ZAR) ---
    "ACCOUNT_BALANCE_ZAR": float(os.getenv("ACCOUNT_BALANCE_ZAR", "350")),  # R200-R500 range
    "MAX_RISK_PCT": 5.0,          # safe cap per trade (2-5% of balance = R7-R17 on R350)
    "MIN_LOT": 0.01,
    "LOT_STEP": 0.01,
    # Units per 1.00 lot. Standard broker = 100000. Many cent/micro accounts = 1000
    # (check your broker's contract specs). This changes the Rand risk A LOT on USD/ZAR.
    "CONTRACT_SIZE": float(os.getenv("CONTRACT_SIZE", "100000")),
    "SKIP_IF_OVER_RISK_CAP": False,   # True = don't post signals whose min-lot risk > cap

    # --- Signal rules ---
    "MIN_SCORE": 4,               # out of 7
    "VETOES": {                   # extra safety rules on top of the 4/7 gate
        "REQUIRE_ALIGNMENT": True,    # no trading against the 4H+1H trend
        "REQUIRE_SESSION": True,      # only inside the pair's active session
        "NEWS_HARD_BLOCK": True,      # no signal right before/after high-impact news
    },
    "COOLDOWN_MIN": 90,           # don't repeat a signal on the same pair within this time
    "PACE_FACTOR": 0.5,           # share of 1H ATR that becomes net directional move per hour

    # --- News ---
    "NEWS_URL": "https://nfs.faireconomy.media/ff_calendar_thisweek.json",
    "MANUAL_NEWS_FILE": "manual_news.json",   # fallback / SARB & SA events
    "NEWS_BEFORE_MIN": 60,        # flag events starting within this many minutes ahead
    "NEWS_AFTER_MIN": 30,         # ...or that started this many minutes ago
    "NEWS_HARD_BEFORE_MIN": 30,   # veto window before an event
    "NEWS_HARD_AFTER_MIN": 15,    # veto window after an event
    "HEADSUP_MIN": 60,            # "major news coming" ping this long before an event
    "BRIEFING_HOUR_UTC": 5,       # daily briefing (05:00 UTC = 07:00 SAST)

    # --- Timeframe advice (5m vs 15m) ---
    "OVERLAP_UTC": (12.0, 16.0),  # London/New York overlap (approx.)
    "MAX_SPREAD_TO_ATR5": 0.15,   # 5m only if spread <= 15% of the 5m ATR

    "POLL_SECONDS": 60,           # --loop polling speed
    "STATE_FILE": "state.json",
}

# Spread values are ASSUMPTIONS -- set them to what your broker really charges.
PAIRS = {
    "EURUSD": {"symbol": "EURUSD=X", "label": "EUR/USD", "pip": 0.0001, "digits": 5,
               "spread_pips": 1.0, "currencies": ["EUR", "USD"], "session_utc": (7, 17)},
    "USDZAR": {"symbol": "USDZAR=X", "label": "USD/ZAR", "pip": 0.0001, "digits": 4,
               "spread_pips": 40.0, "currencies": ["USD", "ZAR"], "session_utc": (6, 16)},
}

SAST = timezone(timedelta(hours=2))
CHECK_NAMES = [
    "4H & 1H alignment", "Pullback / level reaction", "Momentum confirmation",
    "Volatility & cost OK", "Active session", "RR room (>=1:2.5)", "News clear",
]

# =============================================================================
# Helpers
# =============================================================================
def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def sast(dt: datetime) -> str:
    return dt.astimezone(SAST).strftime("%a %H:%M SAST")


def px(pk: str, v: float) -> str:
    return f"{v:.{PAIRS[pk]['digits']}f}"


def bias_name(b: int) -> str:
    return {1: "Bullish", -1: "Bearish", 0: "Neutral"}[b]


# ----------------------------- indicators ------------------------------------
def ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False).mean()


def rsi(s: pd.Series, n: int = 14) -> pd.Series:
    d = s.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return (100 - 100 / (1 + up / dn.replace(0, np.nan))).fillna(50)


def atr(df: pd.DataFrame, n: int = 14) -> pd.Series:
    pc = df["close"].shift()
    tr = pd.concat([df["high"] - df["low"], (df["high"] - pc).abs(),
                    (df["low"] - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False).mean()


def macd_hist(s: pd.Series) -> pd.Series:
    line = ema(s, 12) - ema(s, 26)
    return line - ema(line, 9)


def swings(df: pd.DataFrame, k: int = 3):
    """Fractal swing highs/lows -> (list_of_highs, list_of_lows)."""
    h, l = df["high"].values, df["low"].values
    highs, lows = [], []
    for i in range(k, len(df) - k):
        if h[i] == h[i - k:i + k + 1].max():
            highs.append(float(h[i]))
        if l[i] == l[i - k:i + k + 1].min():
            lows.append(float(l[i]))
    return highs, lows


def trend_bias(df: pd.DataFrame) -> int:
    c = df["close"]
    e20, e50 = ema(c, 20), ema(c, 50)
    if c.iloc[-1] > e50.iloc[-1] and e20.iloc[-1] > e50.iloc[-1] and e20.iloc[-1] > e20.iloc[-4]:
        return 1
    if c.iloc[-1] < e50.iloc[-1] and e20.iloc[-1] < e50.iloc[-1] and e20.iloc[-1] < e20.iloc[-4]:
        return -1
    return 0


# ----------------------------- market data -----------------------------------
def fetch(symbol: str, interval: str, period: str) -> pd.DataFrame:
    last_err = None
    for attempt in range(3):
        try:
            df = yf.download(symbol, interval=interval, period=period, progress=False,
                             auto_adjust=False, threads=False)
            if df is not None and len(df):
                if isinstance(df.columns, pd.MultiIndex):
                    df.columns = df.columns.get_level_values(0)
                df = df.rename(columns=str.lower)[["open", "high", "low", "close"]].dropna()
                df.index = pd.to_datetime(df.index, utc=True)
                return df
        except Exception as e:  # network / rate-limit
            last_err = e
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"No data for {symbol} {interval}: {last_err}")


def closed_only(df: pd.DataFrame, minutes: int) -> pd.DataFrame:
    """Drop the still-forming candle so signals only use closed candles."""
    return df[df.index <= now_utc() - timedelta(minutes=minutes)]


def get_frames(symbol: str) -> dict:
    h1_raw = fetch(symbol, "1h", "60d")
    h4_raw = h1_raw.resample("4h").agg({"open": "first", "high": "max",
                                        "low": "min", "close": "last"}).dropna()
    return {
        "m5": closed_only(fetch(symbol, "5m", "5d"), 5),
        "m15": closed_only(fetch(symbol, "15m", "10d"), 15),
        "h1": closed_only(h1_raw, 60),
        "h4": closed_only(h4_raw, 240),
    }


# ----------------------------- news ------------------------------------------
def load_news(state: dict, now: datetime) -> dict:
    """High-impact events (USD/EUR from the free calendar + anything in manual file)."""
    raw, feed_ok = None, False
    cache = state.get("news")
    if cache and now - datetime.fromisoformat(cache["fetched_at"]) < timedelta(minutes=60):
        raw, feed_ok = cache["raw"], True
    else:
        try:
            r = requests.get(CONFIG["NEWS_URL"], timeout=15, headers={"User-Agent": "fx-signal-bot"})
            r.raise_for_status()
            raw, feed_ok = r.json(), True
            state["news"] = {"fetched_at": now.isoformat(), "raw": raw}
        except Exception as e:
            print(f"[news] feed unavailable: {e}")
            if cache:
                raw, feed_ok = cache["raw"], True
    events = []
    for e in raw or []:
        if e.get("impact") == "High":
            try:
                t = datetime.fromisoformat(e["date"]).astimezone(timezone.utc)
                events.append({"time": t, "currency": e.get("country", "?"), "title": e.get("title", "?")})
            except Exception:
                pass
    p = Path(CONFIG["MANUAL_NEWS_FILE"])
    if p.exists():
        try:
            for e in json.loads(p.read_text()):
                t = datetime.fromisoformat(e["time_utc"]).replace(tzinfo=timezone.utc)
                events.append({"time": t, "currency": e["currency"].upper(), "title": e["title"]})
        except Exception as ex:
            print(f"[news] manual file problem: {ex}")
    events.sort(key=lambda x: x["time"])
    return {"events": events, "feed_ok": feed_ok}


def sensitivity(title: str) -> str:
    t = title.lower()
    if any(k in t for k in ("cpi", "non-farm", "nfp", "fomc", "interest rate", "rate decision",
                            "mpc", "sarb", "ecb", "press conference")):
        return "VERY HIGH - spikes/whipsaws likely; stand aside"
    return "HIGH - widen stops or cut size"


def relevant(events: list, currencies: list) -> list:
    return [e for e in events if e["currency"] in currencies]


# =============================================================================
# Analysis: 7-point confluence for one direction
# =============================================================================
def evaluate_direction(d: int, pk: str, fr: dict, news: dict, now: datetime) -> dict:
    cfg = PAIRS[pk]
    pip, spread = cfg["pip"], cfg["spread_pips"] * cfg["pip"]
    m15, h1, h4 = fr["m15"], fr["h1"], fr["h4"]
    c = m15["close"]
    atr_s = atr(m15)
    atr15, entry = float(atr_s.iloc[-1]), float(c.iloc[-1])
    h1_hi, h1_lo = swings(h1.iloc[-200:])
    h4_hi, h4_lo = swings(h4.iloc[-120:])
    checks, warnings = [], []

    # -- plan: SL beyond last 10 x 15m structure + 0.3 ATR buffer --
    recent = m15.iloc[-10:]
    if d == 1:
        risk = entry - (float(recent["low"].min()) - 0.3 * atr15)
    else:
        risk = (float(recent["high"].max()) + 0.3 * atr15) - entry
    risk = max(risk, 0.8 * atr15)                 # never tighter than 0.8 ATR
    sl = entry - d * risk
    tp1 = entry + d * 2 * risk                    # 1:2

    # 1 -- 4H & 1H alignment
    b4, b1 = trend_bias(h4), trend_bias(h1)
    checks.append((b4 == d and b1 == d, f"4H {bias_name(b4)}, 1H {bias_name(b1)}"))

    # 2 -- pullback / level reaction (1H EMA20-50 zone or 1H/4H swing level)
    e20, e50 = float(ema(h1["close"], 20).iloc[-1]), float(ema(h1["close"], 50).iloc[-1])
    z_hi, z_lo = max(e20, e50), min(e20, e50)
    tol, last8 = 0.25 * atr15, m15.iloc[-8:]
    ema15 = float(ema(c, 20).iloc[-1])
    if d == 1:
        ext = float(last8["low"].min())
        near_zone = z_lo - 2 * atr15 <= ext <= z_hi + tol
        near_lvl = any(abs(ext - lv) <= 2 * tol for lv in h1_lo + h4_lo)
        react = entry > float(m15["open"].iloc[-1]) and entry > ema15
    else:
        ext = float(last8["high"].max())
        near_zone = z_lo - tol <= ext <= z_hi + 2 * atr15
        near_lvl = any(abs(ext - lv) <= 2 * tol for lv in h1_hi + h4_hi)
        react = entry < float(m15["open"].iloc[-1]) and entry < ema15
    checks.append(((near_zone or near_lvl) and react,
                   f"{'zone' if near_zone else 'level' if near_lvl else 'no'} touch, "
                   f"{'rejection candle' if react else 'no rejection'}"))

    # 3 -- momentum (RSI side + MACD histogram side or improving)
    r = float(rsi(c).iloc[-1])
    mh = macd_hist(c)
    h_now, h_prev = float(mh.iloc[-1]), float(mh.iloc[-2])
    mom = (r - 50) * d > 0 and (h_now * d > 0 or (h_now - h_prev) * d > 0)
    checks.append((mom, f"RSI {r:.0f}, MACD hist {'rising' if h_now > h_prev else 'falling'}"))

    # 4 -- volatility & cost
    ratio = atr15 / float(atr_s.iloc[-100:].median())
    vol_ok, wide_ok, cost_ok = 0.7 <= ratio <= 2.0, risk <= 2.5 * atr15, spread <= 0.2 * risk
    checks.append((vol_ok and wide_ok and cost_ok,
                   f"ATR x{ratio:.2f} of normal, SL {risk / atr15:.1f} ATR, "
                   f"spread {spread / risk * 100:.0f}% of SL"))

    # 5 -- active session
    s0, s1 = cfg["session_utc"]
    hr = now.hour + now.minute / 60
    in_win = now.weekday() < 5 and s0 <= hr < s1
    mins_left = max(0.0, (s1 - hr) * 60) if in_win else 0.0
    checks.append((in_win and mins_left >= 45,
                   f"{mins_left:.0f} min of session left" if in_win else "outside active session"))

    # 6 -- RR room before opposing 1H/4H level
    if d == 1:
        opp = [x for x in h1_hi + h4_hi if x > entry + 0.1 * risk]
        nearest = min(opp) if opp else None
    else:
        opp = [x for x in h1_lo + h4_lo if x < entry - 0.1 * risk]
        nearest = max(opp) if opp else None
    room = abs(nearest - entry) / risk if nearest is not None else 99.0
    tp2_r = 3.0 if room >= 3 else 2.5
    tp2 = entry + d * tp2_r * risk
    checks.append((room >= 2.5, f"{'clear' if room > 50 else f'{room:.1f}R'} to next level"))
    if room < 2.5:
        warnings.append(f"TP2 sits beyond the nearest 1H/4H level ({room:.1f}R away) - consider closing at TP1.")

    # 7 -- news
    rel = relevant(news["events"], cfg["currencies"])
    deltas = [(e, (e["time"] - now).total_seconds() / 60) for e in rel]
    near = [e for e, m in deltas if -CONFIG["NEWS_AFTER_MIN"] <= m <= CONFIG["NEWS_BEFORE_MIN"]]
    hard = [e for e, m in deltas if -CONFIG["NEWS_HARD_AFTER_MIN"] <= m <= CONFIG["NEWS_HARD_BEFORE_MIN"]]
    checks.append((not near, "clear" if not near else f"{near[0]['currency']} {near[0]['title']} close"))
    if not news["feed_ok"]:
        warnings.append("News feed unavailable - check the calendar manually before entering.")

    vetoes, V = [], CONFIG["VETOES"]
    if V["REQUIRE_ALIGNMENT"] and not checks[0][0]:
        vetoes.append("4H/1H not aligned with this direction")
    if V["REQUIRE_SESSION"] and not checks[4][0]:
        vetoes.append("outside active session / too late in session")
    if V["NEWS_HARD_BLOCK"] and hard:
        vetoes.append(f"high-impact news imminent ({hard[0]['currency']} {hard[0]['title']})")

    return {"d": d, "pk": pk, "score": sum(1 for ok, _ in checks if ok), "checks": checks,
            "entry": entry, "sl": sl, "tp1": tp1, "tp2": tp2, "tp2_r": tp2_r, "risk": risk,
            "room": room, "atr15": atr15, "mins_left": mins_left, "vetoes": vetoes,
            "warnings": warnings, "b4": b4, "b1": b1, "near_news": near}


def analyse(pk: str, fr: dict, news: dict, now: datetime) -> dict:
    a, b = evaluate_direction(1, pk, fr, news, now), evaluate_direction(-1, pk, fr, news, now)
    best = max((a, b), key=lambda x: (x["score"], x["checks"][0][0]))
    best["is_signal"] = best["score"] >= CONFIG["MIN_SCORE"] and not best["vetoes"]
    return best


# =============================================================================
# Sizing, hold time, timeframe advice
# =============================================================================
_usdzar_cache: dict = {}


def usdzar_rate(fr_by_pair: dict) -> float:
    if "USDZAR" in fr_by_pair:
        return float(fr_by_pair["USDZAR"]["m15"]["close"].iloc[-1])
    if "r" not in _usdzar_cache:
        _usdzar_cache["r"] = float(closed_only(fetch("USDZAR=X", "15m", "2d"), 15)["close"].iloc[-1])
    return _usdzar_cache["r"]


def size_position(sig: dict, rate: float) -> dict:
    cfg = PAIRS[sig["pk"]]
    pip_val_quote = cfg["pip"] * CONFIG["CONTRACT_SIZE"]        # per 1.00 lot, quote currency
    pip_val_zar = pip_val_quote * (rate if sig["pk"] == "EURUSD" else 1.0)
    sl_pips = sig["risk"] / cfg["pip"]
    cap = CONFIG["ACCOUNT_BALANCE_ZAR"] * CONFIG["MAX_RISK_PCT"] / 100
    step = CONFIG["LOT_STEP"]
    lot = math.floor(cap / (sl_pips * pip_val_zar) / step) * step
    over = False
    if lot < CONFIG["MIN_LOT"]:
        lot = CONFIG["MIN_LOT"]
        over = lot * sl_pips * pip_val_zar > cap
    lot = round(lot, 2)
    return {"lot": lot, "sl_pips": sl_pips, "cap": cap, "over_cap": over,
            "risk_zar": lot * sl_pips * pip_val_zar,
            "tp1_zar": lot * sl_pips * 2 * pip_val_zar,
            "tp2_zar": lot * sl_pips * sig["tp2_r"] * pip_val_zar,
            "pip_val_zar_per_lot": pip_val_zar}


def fmt_hold(lo: float, hi: float) -> str:
    def part(h, unit):
        if h < 1:
            return f"{max(5, round(h * 60 / 5) * 5):.0f} mins"
        return f"{round(h * 2) / 2:g}" + (" hours" if unit else "")
    return f"{part(lo, lo < 1)} – {part(hi, True)}"


def hold_estimate(sig: dict, fr: dict, now: datetime) -> tuple[str, str | None]:
    atr1h = float(atr(fr["h1"]).iloc[-1])
    pace = max(atr1h * CONFIG["PACE_FACTOR"], 1e-9)
    t1, t2 = abs(sig["tp1"] - sig["entry"]) / pace, abs(sig["tp2"] - sig["entry"]) / pace
    lo, hi = max(0.5 * t1, 0.25), 1.3 * t2
    note = None
    if hi * 60 > sig["mins_left"]:
        end = now + timedelta(minutes=sig["mins_left"])
        note = (f"Session ends ~{sast(end)}. Close or trim at/before then - "
                f"TP2 may not be reached today; avoid holding through rollover.")
    return fmt_hold(lo, hi), note


def timeframe_advice(sig: dict, fr: dict, now: datetime) -> tuple[str, str]:
    cfg, d = PAIRS[sig["pk"]], sig["d"]
    m5 = fr["m5"]
    a5 = atr(m5)
    atr5, med5 = float(a5.iloc[-1]), float(a5.iloc[-200:].median())
    spread = cfg["spread_pips"] * cfg["pip"]
    cost = spread / atr5
    hr = now.hour + now.minute / 60
    overlap = CONFIG["OVERLAP_UTC"][0] <= hr < CONFIG["OVERLAP_UTC"][1]
    c5 = m5["close"]
    trig5 = (float(c5.iloc[-1]) - float(ema(c5, 20).iloc[-1])) * d > 0 and (float(rsi(c5).iloc[-1]) - 50) * d > 0
    if cost <= CONFIG["MAX_SPREAD_TO_ATR5"] and overlap and atr5 >= med5 and trig5:
        return "5m", (f"Spread is only {cost * 100:.0f}% of the 5m range, we're in the London/NY overlap, "
                      f"momentum is above normal and 5m already agrees. Time the entry on a 5m candle close; "
                      f"keep SL/TP as shown and trail under 5m swings after TP1.")
    why = []
    if cost > CONFIG["MAX_SPREAD_TO_ATR5"]:
        why.append(f"spread eats {cost * 100:.0f}% of the 5m range")
    if not overlap:
        why.append("outside the London/NY overlap")
    if atr5 < med5:
        why.append("5m momentum below normal")
    if not trig5:
        why.append("5m trigger not confirmed")
    return "15m", "Enter on the 15m candle close. 5m rejected: " + ", ".join(why) + "."


# =============================================================================
# Discord
# =============================================================================
def post_discord(embed: dict, content: str | None = None) -> None:
    payload = {"username": CONFIG["BOT_NAME"], "embeds": [embed]}
    if content:
        payload["content"] = content
    url = CONFIG["DISCORD_WEBHOOK_URL"]
    if not url:
        print("[discord] DISCORD_WEBHOOK_URL not set - printing instead:\n", json.dumps(payload, indent=2))
        return
    for _ in range(3):
        r = requests.post(url, json=payload, timeout=15)
        if r.status_code == 429:
            time.sleep(float(r.json().get("retry_after", 2)))
            continue
        if r.status_code >= 300:
            print(f"[discord] error {r.status_code}: {r.text[:200]}")
        return


def cut(s: str, n: int = 1000) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


def signal_embed(sig: dict, fr: dict, news: dict, now: datetime, rate: float) -> dict:
    pk, cfg = sig["pk"], PAIRS[sig["pk"]]
    buy = sig["d"] == 1
    side = "BUY" if buy else "SELL"
    sz = size_position(sig, rate)
    hold, hold_note = hold_estimate(sig, fr, now)
    tf, tf_why = timeframe_advice(sig, fr, now)
    checklist = "\n".join(f"{'✅' if ok else '❌'} **{CHECK_NAMES[i]}** - {note}"
                          for i, (ok, note) in enumerate(sig["checks"]))

    rel = relevant(news["events"], cfg["currencies"])
    upcoming = [e for e in rel if now - timedelta(minutes=60) <= e["time"] <= now + timedelta(hours=8)]
    if sig["near_news"]:
        n_status = "⚠️ **High-impact news inside the window - reduce size or skip.**"
    else:
        n_status = f"✅ Clear (no high-impact {'/'.join(cfg['currencies'])} event within {CONFIG['NEWS_BEFORE_MIN']} min)."
    if upcoming:
        n_status += "\n" + "\n".join(f"• {sast(e['time'])} **{e['currency']}** {e['title']} - {sensitivity(e['title'])}"
                                     for e in upcoming[:4])
    if not news["feed_ok"]:
        n_status += "\n⚠️ Calendar feed down - verify manually."

    pips = lambda a, b: abs(a - b) / cfg["pip"]
    pull = (f"the 15m shows a {sig['checks'][1][1]}" if sig["checks"][1][0]
            else "no clean pullback entry yet (this point was not scored)")
    why_dir = (f"4H {bias_name(sig['b4'])} and 1H {bias_name(sig['b1'])} agree with a {side}; "
               f"{pull}, momentum: {sig['checks'][2][1]}.")
    why_lvl = (f"SL {px(pk, sig['sl'])} is {pips(sig['entry'], sig['sl']):.0f} pips away, beyond the last "
               f"10 x 15m swing {'low' if buy else 'high'} plus a 0.3 ATR buffer. TP1 = 2R, TP2 = {sig['tp2_r']}R; "
               f"next opposing 1H/4H level is {'clear' if sig['room'] > 50 else str(round(sig['room'], 1)) + 'R away'}.")
    passed = ", ".join(CHECK_NAMES[i] for i, (ok, _) in enumerate(sig["checks"]) if ok)
    why_score = f"Score {sig['score']}/7 ≥ {CONFIG['MIN_SCORE']} (passed: {passed})."

    lot_txt = (f"**{sz['lot']:.2f} lots** | risk ≈ **R{sz['risk_zar']:.2f}** | "
               f"TP1 ≈ +R{sz['tp1_zar']:.2f} | TP2 ≈ +R{sz['tp2_zar']:.2f}\n"
               f"Safe cap = R{sz['cap']:.2f} ({CONFIG['MAX_RISK_PCT']:.0f}% of R{CONFIG['ACCOUNT_BALANCE_ZAR']:.0f})")
    if sz["over_cap"]:
        lot_txt += (f"\n🚨 **Even {CONFIG['MIN_LOT']:.2f} lots risks more than your safe cap.** "
                    f"Skip it, or use a cent/micro-contract account (set CONTRACT_SIZE).")

    fields = [
        {"name": "Timeframes", "inline": False,
         "value": f"4H **{bias_name(sig['b4'])}** • 1H **{bias_name(sig['b1'])}** • 15m trigger ✅\n"
                  f"▶ **Execute on: {tf}** - {tf_why}"},
        {"name": "Entry", "value": f"`{px(pk, sig['entry'])}`", "inline": True},
        {"name": "Stop Loss", "value": f"`{px(pk, sig['sl'])}`\n{pips(sig['entry'], sig['sl']):.0f} pips", "inline": True},
        {"name": "TP1 (1:2)", "value": f"`{px(pk, sig['tp1'])}`\n{pips(sig['entry'], sig['tp1']):.0f} pips", "inline": True},
        {"name": f"TP2 (1:{sig['tp2_r']:g})", "value": f"`{px(pk, sig['tp2'])}`\n{pips(sig['entry'], sig['tp2']):.0f} pips", "inline": True},
        {"name": "Estimated Hold", "value": hold + (f"\n⏰ {hold_note}" if hold_note else ""), "inline": False},
        {"name": "Lot size & Rand risk/reward", "value": lot_txt, "inline": False},
        {"name": "Trade management", "inline": False,
         "value": "At TP1: close ~50% and move SL to breakeven. Let the rest run to TP2. Never widen the SL."},
        {"name": "High-impact news", "value": cut(n_status), "inline": False},
        {"name": "Confluence checklist", "value": cut(checklist), "inline": False},
        {"name": "Reasoning", "value": cut(f"**Direction:** {why_dir}\n**Levels:** {why_lvl}\n**Gate:** {why_score}"), "inline": False},
    ]
    if sig["warnings"]:
        fields.append({"name": "⚠️ Warnings", "value": cut("\n".join(sig["warnings"])), "inline": False})
    return {"title": f"{'🟢' if buy else '🔴'} {cfg['label']} - {side}  |  Score {sig['score']}/7",
            "color": 0x2ECC71 if buy else 0xE74C3C, "fields": fields,
            "timestamp": now.isoformat(),
            "footer": {"text": "Tool/framework, not financial advice. Demo-test first. Spread/slippage on USD/ZAR can be large."}}


def wait_embed(sig: dict, now: datetime) -> dict:
    cfg = PAIRS[sig["pk"]]
    failed = [f"❌ **{CHECK_NAMES[i]}** - {n}" for i, (ok, n) in enumerate(sig["checks"]) if not ok]
    txt = "\n".join(failed) or "-"
    if sig["vetoes"]:
        txt += "\n🛑 Veto: " + "; ".join(sig["vetoes"])
    side = "BUY" if sig["d"] == 1 else "SELL"
    return {"title": f"⏸️ {cfg['label']} - NO TRADE / WAIT", "color": 0x95A5A6, "timestamp": now.isoformat(),
            "description": f"Best candidate: **{side}** at **{sig['score']}/7** (need {CONFIG['MIN_SCORE']}+).",
            "fields": [{"name": "Failed criteria", "value": cut(txt), "inline": False}]}


def briefing_embed(results: dict, news: dict, now: datetime) -> dict:
    lines = []
    for pk, s in results.items():
        status = "SIGNAL READY" if s["is_signal"] else "WAIT"
        failed = ", ".join(CHECK_NAMES[i] for i, (ok, _) in enumerate(s["checks"]) if not ok) or "-"
        lines.append(f"**{PAIRS[pk]['label']}** - 4H {bias_name(s['b4'])}, 1H {bias_name(s['b1'])}. "
                     f"Best idea {'BUY' if s['d'] == 1 else 'SELL'} {s['score']}/7 → **{status}**\nMissing: {failed}")
    day = now.astimezone(SAST).date()
    todays = [e for e in news["events"] if e["time"].astimezone(SAST).date() == day
              and e["currency"] in ("USD", "EUR", "ZAR")]
    ev = "\n".join(f"• {sast(e['time'])} **{e['currency']}** {e['title']} - {sensitivity(e['title'])}"
                   for e in todays) or "No high-impact USD/EUR events found today (add SA events to manual_news.json)."
    return {"title": f"🌅 Daily briefing - {now.astimezone(SAST).strftime('%A %d %b')}", "color": 0x3498DB,
            "timestamp": now.isoformat(),
            "fields": [{"name": "Market read (right now)", "value": cut("\n\n".join(lines)), "inline": False},
                       {"name": "High-impact news today", "value": cut(ev), "inline": False},
                       {"name": "How this works",
                        "value": f"I scan every few minutes and only post trades scoring {CONFIG['MIN_SCORE']}/7+. "
                                 f"Some days there is no valid setup - that's the filter working. "
                                 f"I'll ping you {CONFIG['HEADSUP_MIN']} min before each major event.",
                        "inline": False}]}


# =============================================================================
# State + main loop
# =============================================================================
def load_state() -> dict:
    p = Path(CONFIG["STATE_FILE"])
    base = {"last_signal": {}, "alerted": [], "briefing_date": None, "news": None}
    if p.exists():
        try:
            base.update(json.loads(p.read_text()))
        except Exception:
            pass
    return base


def save_state(state: dict) -> None:
    Path(CONFIG["STATE_FILE"]).write_text(json.dumps(state))


def news_headsup(state: dict, news: dict, now: datetime) -> None:
    for e in news["events"]:
        mins = (e["time"] - now).total_seconds() / 60
        key = f"{e['time'].isoformat()}|{e['currency']}|{e['title']}"
        if e["currency"] in ("USD", "EUR", "ZAR") and 0 < mins <= CONFIG["HEADSUP_MIN"] and key not in state["alerted"]:
            hit = [PAIRS[k]["label"] for k, c in PAIRS.items() if e["currency"] in c["currencies"]]
            post_discord({"title": f"📰 Major news in {mins:.0f} min: {e['currency']} {e['title']}",
                          "color": 0xF39C12, "timestamp": now.isoformat(),
                          "description": f"**When:** {sast(e['time'])}\n**Affects:** {', '.join(hit)}\n"
                                         f"**Sensitivity:** {sensitivity(e['title'])}\n"
                                         f"**Advice:** no new entries until ~{CONFIG['NEWS_HARD_AFTER_MIN']} min after; "
                                         f"close or protect open trades."})
            state["alerted"].append(key)
    state["alerted"] = state["alerted"][-200:]


def run_once(state: dict, status_only: bool = False) -> None:
    now = now_utc()
    if now.weekday() == 5 or (now.weekday() == 4 and now.hour >= 21) or (now.weekday() == 6 and now.hour < 22):
        print("[bot] FX market closed - nothing to do.")
        return
    news = load_news(state, now)
    news_headsup(state, news, now)

    results, frames = {}, {}
    for pk, cfg in PAIRS.items():
        try:
            frames[pk] = get_frames(cfg["symbol"])
            results[pk] = analyse(pk, frames[pk], news, now)
        except Exception as e:
            print(f"[bot] {pk} failed: {e}")
    if not results:
        return

    if status_only:
        for s in results.values():
            post_discord(wait_embed(s, now))
        return

    today = now.astimezone(SAST).date().isoformat()
    if state.get("briefing_date") != today and now.hour >= CONFIG["BRIEFING_HOUR_UTC"]:
        post_discord(briefing_embed(results, news, now))
        state["briefing_date"] = today

    for pk, s in results.items():
        label = PAIRS[pk]["label"]
        print(f"[bot] {label}: {'BUY' if s['d'] == 1 else 'SELL'} {s['score']}/7 "
              f"{'-> SIGNAL' if s['is_signal'] else '-> wait'} {s['vetoes'] or ''}")
        if not s["is_signal"]:
            continue
        last = state["last_signal"].get(pk)
        if last and now - datetime.fromisoformat(last["time"]) < timedelta(minutes=CONFIG["COOLDOWN_MIN"]):
            print(f"[bot] {label}: cooldown active, skipping duplicate.")
            continue
        rate = usdzar_rate(frames)
        if CONFIG["SKIP_IF_OVER_RISK_CAP"] and size_position(s, rate)["over_cap"]:
            print(f"[bot] {label}: skipped, risk above cap even at min lot.")
            continue
        post_discord(signal_embed(s, frames[pk], news, now, rate),
                     content=f"@here {label} {'BUY' if s['d'] == 1 else 'SELL'} signal")
        state["last_signal"][pk] = {"dir": s["d"], "time": now.isoformat()}


def main() -> None:
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--once", action="store_true")
    g.add_argument("--loop", action="store_true")
    g.add_argument("--status", action="store_true")
    g.add_argument("--test", action="store_true")
    a = ap.parse_args()

    if a.test:
        post_discord({"title": "✅ FX Signal Bot connected", "color": 0x2ECC71,
                      "description": "Webhook works. Signals, daily briefings and news heads-ups will appear here."})
        return
    state = load_state()
    if a.loop:
        while True:
            try:
                run_once(state)
                save_state(state)
            except Exception as e:
                print(f"[bot] loop error: {e}")
            time.sleep(CONFIG["POLL_SECONDS"])
    run_once(state, status_only=a.status)
    save_state(state)


if __name__ == "__main__":
    main()
