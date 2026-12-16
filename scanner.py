#!/usr/bin/env python3
"""
Kraken Prop signal scanner (v1).

Scans the top ~60 liquid USD pairs on Kraken, looks for 15m pullback setups in
the direction of the 4h trend, and pings Discord when one lines up.

- Read-only: uses Kraken's PUBLIC market data only. No API keys, no account access.
- You place every long/short yourself on Kraken Pro. This only alerts.
- Stdlib only. No pip installs. Run with: python3 scanner.py

Config comes from a local .env file next to this script (see .env.example).
Your Discord webhook stays in that file; this script never prints or logs it.
"""

import json
import os
import sys
import time
import math
import urllib.request
import urllib.error
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HERE, "state.json")

KRAKEN = "https://api.kraken.com/0/public"
UA = "kraken-signal-scanner/1.0"


# ----------------------------- config -----------------------------

def load_env():
    cfg = {}
    path = os.path.join(HERE, ".env")
    if os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip().strip('"').strip("'")
    # environment overrides the file
    for k in list(cfg) + ["DISCORD_WEBHOOK", "PAIRS", "SCAN_INTERVAL_MIN",
                           "TOP_N", "PULLBACK_PCT", "VOLUME_MULT",
                           "RSI_LONG", "RSI_SHORT", "MIN_NOTIONAL_24H",
                           "COOLDOWN_HOURS", "RISK_USD", "ACCOUNT_USD", "FOCUS_PAIRS",
                           "FOCUS_PULLBACK_PCT", "FOCUS_VOLUME_MULT",
                           "FOCUS_COOLDOWN_HOURS"]:
        if os.environ.get(k) is not None:
            cfg[k] = os.environ[k]
    return cfg


CFG = load_env()

WEBHOOK = CFG.get("DISCORD_WEBHOOK", "").strip()
SCAN_INTERVAL_MIN = int(CFG.get("SCAN_INTERVAL_MIN", "15"))
TOP_N = int(CFG.get("TOP_N", "60"))
PULLBACK_PCT = float(CFG.get("PULLBACK_PCT", "0.6")) / 100.0   # closeness to EMA21
VOLUME_MULT = float(CFG.get("VOLUME_MULT", "1.5"))             # last vol vs avg
RSI_LONG = float(CFG.get("RSI_LONG", "45"))                    # cross up through this
RSI_SHORT = float(CFG.get("RSI_SHORT", "55"))                  # cross down through this
MIN_NOTIONAL_24H = float(CFG.get("MIN_NOTIONAL_24H", "1000000"))
COOLDOWN_HOURS = float(CFG.get("COOLDOWN_HOURS", "6"))
# Optional hard override of the pair list: comma-separated Kraken wsnames e.g. "BTC/USD,ETH/USD"
# Focus pairs get a faster, looser check: 5m candles with the 1h trend. Off by
# default since Dec 16: on 60 days of BTC 5m it lost 36.6R over 361 trades.
# Set FOCUS_PAIRS=BTC to turn it back on.
FOCUS_PAIRS = [p.strip().upper() for p in CFG.get("FOCUS_PAIRS", "").split(",") if p.strip()]
FOCUS_PULLBACK_PCT = float(CFG.get("FOCUS_PULLBACK_PCT", "0.4")) / 100.0
FOCUS_VOLUME_MULT = float(CFG.get("FOCUS_VOLUME_MULT", "1.2"))
FOCUS_COOLDOWN_HOURS = float(CFG.get("FOCUS_COOLDOWN_HOURS", "2"))
# Rules v2 (Dec 15): the v1 rules lost 121R in a 5.4-day backtest, mostly from
# many coins firing the same side at once. v2 caps open paper trades per side and
# skips signals that chase a big BTC move. Trades are tagged with "rules" so the
# v1 and v2 records stay separate.
RULES_VERSION = 2
MAX_OPEN_PER_SIDE = int(CFG.get("MAX_OPEN_PER_SIDE", "2"))
BTC_MOVE_LIMIT = float(CFG.get("BTC_MOVE_LIMIT_PCT", "4")) / 100.0
RISK_USD = float(CFG.get("RISK_USD", "30"))          # dollars you lose if the stop hits
ACCOUNT_USD = float(CFG.get("ACCOUNT_USD", "5000"))  # account size, for the leverage line
# RUN_MINUTES=N keeps scanning right after each 15m candle closes for N minutes, then exits.
RUN_MINUTES = float(os.environ.get("RUN_MINUTES", CFG.get("RUN_MINUTES", "0")) or 0)
# RUN_ONCE=1 does one scan and exits (for GitHub Actions or any scheduler).
RUN_ONCE = os.environ.get("RUN_ONCE", CFG.get("RUN_ONCE", "")).strip() in ("1", "true", "yes")
PAIRS_OVERRIDE = [p.strip() for p in CFG.get("PAIRS", "").split(",") if p.strip()]


# ----------------------------- http -----------------------------

def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = json.load(r)
    if data.get("error"):
        raise RuntimeError("Kraken error: %s" % data["error"])
    return data["result"]


# ----------------------------- indicators -----------------------------

def ema(values, period):
    if not values:
        return []
    k = 2.0 / (period + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def rsi(closes, period=14):
    if len(closes) < period + 1:
        return [50.0] * len(closes)
    gains, losses = [], []
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        gains.append(max(d, 0.0))
        losses.append(max(-d, 0.0))
    avg_g = sum(gains[:period]) / period
    avg_l = sum(losses[:period]) / period
    out = [50.0] * (period + 1)
    for i in range(period, len(gains)):
        avg_g = (avg_g * (period - 1) + gains[i]) / period
        avg_l = (avg_l * (period - 1) + losses[i]) / period
        if avg_l < 1e-12:
            rs = 999.0 if avg_g > 1e-12 else 1.0   # both flat -> neutral 50
        else:
            rs = avg_g / avg_l
        out.append(100.0 - 100.0 / (1.0 + rs))
    return out


# ----------------------------- pair universe -----------------------------

def top_usd_pairs(n):
    """Top n online spot pairs quoted in USD, ranked by 24h notional volume.
    Returns list of (wsname, kraken_pair_key)."""
    assets = get(KRAKEN + "/AssetPairs")
    ticker = get(KRAKEN + "/Ticker")
    rows = []
    for key, info in assets.items():
        if info.get("status") != "online":
            continue
        if info.get("quote") not in ("ZUSD",):   # USD only
            continue
        ws = info.get("wsname") or info.get("altname") or key
        t = ticker.get(key)
        if not t:
            continue
        last = float(t["c"][0])
        vol24 = float(t["v"][1])
        notional = last * vol24
        if notional < MIN_NOTIONAL_24H:
            continue
        rows.append((notional, ws, key))
    rows.sort(reverse=True)
    return [(ws, key) for _, ws, key in rows[:n]]


def ohlc(pair_key, interval, since=None):
    """Returns list of candles [time, open, high, low, close, vwap, volume]."""
    url = KRAKEN + "/OHLC?pair=%s&interval=%d" % (pair_key, interval)
    if since:
        url += "&since=%d" % int(since)
    res = get(url)
    # result has the data under the pair key plus a 'last' field
    for k, v in res.items():
        if k == "last":
            continue
        return [[float(x) if i else int(x) for i, x in enumerate(row[:7])] for row in v]
    return []


# ----------------------------- signal logic -----------------------------

def trend_4h(candles):
    closes = [c[4] for c in candles]
    if len(closes) < 55:
        return 0
    e = ema(closes, 50)
    price = closes[-1]
    rising = e[-1] > e[-5]
    falling = e[-1] < e[-5]
    if price > e[-1] and rising:
        return 1      # up
    if price < e[-1] and falling:
        return -1     # down
    return 0


def evaluate(ws, c15, c4h, pullback=None, vol_mult=None, tf="15m"):
    pullback = PULLBACK_PCT if pullback is None else pullback
    vol_mult = VOLUME_MULT if vol_mult is None else vol_mult
    """Return a signal dict or None."""
    if len(c15) < 40 or len(c4h) < 55:
        return None
    direction = trend_4h(c4h)
    if direction == 0:
        return None

    closes = [c[4] for c in c15]
    highs = [c[2] for c in c15]
    lows = [c[3] for c in c15]
    vols = [c[6] for c in c15]

    e21 = ema(closes, 21)
    r = rsi(closes, 14)

    price = closes[-1]
    near_ema = abs(price - e21[-1]) / price <= pullback * 2
    vol_ok = vols[-1] >= vol_mult * (sum(vols[-21:-1]) / 20.0)
    rsi_prev, rsi_now = r[-2], r[-1]

    if direction == 1:
        # trend up: price dipped into the EMA21 zone, RSI reset and is turning up,
        # the turn candle is green, and volume confirms.
        touched = min(lows[-5:]) <= max(e21[-5:]) * (1 + pullback)
        reset_turn = (RSI_LONG - 5) <= rsi_now <= 62 and rsi_now > rsi_prev
        green = closes[-1] > closes[-2]
        if touched and reset_turn and green and near_ema and vol_ok:
            invalid = min(lows[-10:])
            return sig(ws, "LONG", price, invalid, rsi_now, tf)
    else:
        touched = max(highs[-5:]) >= min(e21[-5:]) * (1 - pullback)
        reset_turn = 38 <= rsi_now <= (RSI_SHORT + 5) and rsi_now < rsi_prev
        red = closes[-1] < closes[-2]
        if touched and reset_turn and red and near_ema and vol_ok:
            invalid = max(highs[-10:])
            return sig(ws, "SHORT", price, invalid, rsi_now, tf)
    return None


def sig(ws, side, entry, invalid, rsi_now, tf="15m"):
    risk = abs(entry - invalid)
    d = 1 if side == "LONG" else -1
    risk_frac = risk / entry if entry else 0
    notional = RISK_USD / risk_frac if risk_frac else 0
    return {
        "pair": ws,
        "side": side,
        "tf": tf,
        "entry": entry,
        "invalid": invalid,
        "tp1": entry + d * 1.5 * risk,
        "tp2": entry + d * 2.0 * risk,
        "skip_past": entry + d * 0.5 * risk,   # don't chase past this
        "notional": notional,
        "coins": notional / entry if entry else 0,
        "lev": max(1, math.ceil(notional / ACCOUNT_USD)) if ACCOUNT_USD else 1,
        "rsi": round(rsi_now, 1),
        "risk_pct": round(100.0 * risk_frac, 2),
    }


# ----------------------------- alerts + state -----------------------------

def load_state():
    if os.path.exists(STATE_FILE):
        try:
            return json.load(open(STATE_FILE))
        except Exception:
            return {}
    return {}


def save_state(s):
    json.dump(s, open(STATE_FILE, "w"))


def recently_alerted(state, pair, side, hours=None):
    key = "%s:%s" % (pair, side)
    ts = state.get(key)
    if not ts:
        return False
    return (time.time() - ts) < (COOLDOWN_HOURS if hours is None else hours) * 3600


def mark_alerted(state, pair, side):
    state["%s:%s" % (pair, side)] = time.time()


LOG_FILE = os.path.join(HERE, "signals.json")
FEE_RATE = float(CFG.get("FEE_RATE", "0.0004"))     # per side, of notional
EXPIRE_HOURS = float(CFG.get("EXPIRE_HOURS", "48"))


def post_text(text):
    if not WEBHOOK:
        print("[discord] " + text)
        return
    payload = json.dumps({"content": text}).encode("utf-8")
    req = urllib.request.Request(WEBHOOK, data=payload,
                                 headers={"Content-Type": "application/json",
                                          "User-Agent": UA})
    try:
        urllib.request.urlopen(req, timeout=20)
    except urllib.error.HTTPError as e:
        print("[warn] discord post failed: %s" % e.code)


def load_log():
    try:
        return json.load(open(LOG_FILE))
    except Exception:
        return []


def save_log(log):
    json.dump(log, open(LOG_FILE, "w"), indent=1)


def log_signal(s, key, candle_time):
    """Record a sent signal as a paper trade, filled at the alert's entry."""
    log = load_log()
    log.append({
        "id": "%s-%s-%s-v%d-%d" % (s["pair"], s.get("tf", "15m"), s["side"],
                                    s.get("rules", RULES_VERSION), int(candle_time)),
        "pair": s["pair"], "key": key, "tf": s.get("tf", "15m"), "side": s["side"],
        "time": int(candle_time), "entry": s["entry"], "stop": s["invalid"],
        "tp1": s["tp1"], "tp2": s["tp2"], "risk_pct": s["risk_pct"],
        "status": "open", "rules": s.get("rules", RULES_VERSION),
        "tp_r": s.get("tp_r", 1.5), "expire_h": s.get("expire_h", EXPIRE_HOURS),
    })
    save_log(log)


def _fee_r(t):
    # round-trip fees expressed in R (1R = the distance to the stop)
    return 2 * FEE_RATE / (t["risk_pct"] / 100.0) if t["risk_pct"] else 0


def check_outcomes():
    """Walk 5m candles after each open paper trade. Stop first if both hit in one
    candle (the cautious read). TP1 at 1.5R is the 'win' line."""
    log = load_log()
    changed = []
    for t in log:
        if t.get("status") != "open":
            continue
        try:
            # 5m candles only reach back ~2.5 days, so slower trades use 15m (~7.5 days)
            iv = 15 if t.get("tf") in ("1h", "4h") else 5
            candles = ohlc(t["key"], iv, since=t["time"])
            time.sleep(1.1)
        except Exception as e:
            print("[warn] outcome check %s failed: %s" % (t["pair"], e))
            continue
        short = t["side"] == "SHORT"
        result = None
        for c in candles[:-1]:              # closed candles only
            if c[0] < t["time"]:
                continue
            hi, lo = c[2], c[3]
            hit_stop = hi >= t["stop"] if short else lo <= t["stop"]
            hit_tp1 = lo <= t["tp1"] if short else hi >= t["tp1"]
            if hit_stop:
                result = ("loss", -1.0, c[0])
                break
            if hit_tp1:
                result = ("win", t.get("tp_r", 1.5), c[0])
                break
        if not result and time.time() - t["time"] > t.get("expire_h", EXPIRE_HOURS) * 3600 and candles:
            last = candles[-1][4]
            risk = abs(t["entry"] - t["stop"])
            r = ((t["entry"] - last) if short else (last - t["entry"])) / risk if risk else 0
            result = ("expired", round(r, 2), candles[-1][0])
        if result:
            t["status"], t["r"], t["closed"] = result[0], result[1], int(result[2])
            t["net_r"] = round(result[1] - _fee_r(t), 2)
            changed.append(t)
    if changed:
        save_log(log)
        for t in changed:
            post_result(t, log)
    return len(changed)


def tally(log, rules=None):
    if rules is not None:
        log = [t for t in log if t.get("rules", 1) == rules]
    done = [t for t in log if t.get("status") in ("win", "loss", "expired")]
    wins = sum(1 for t in done if t["status"] == "win")
    losses = sum(1 for t in done if t["status"] == "loss")
    net_r = sum(t.get("net_r", 0) for t in done)
    open_n = sum(1 for t in log if t.get("status") == "open")
    return wins, losses, len(done), net_r, open_n


def post_result(t, log):
    icon = {"win": "\u2705 WIN", "loss": "\u274C LOSS", "expired": "\u23F3 EXPIRED"}[t["status"]]
    pair = t["pair"].replace("XBT/", "BTC/").replace("XDG/", "DOGE/")
    mins = (t["closed"] - t["time"]) // 60
    v = t.get("rules", 1)
    w, l, n, net_r, open_n = tally(log, v)
    rate = (100.0 * w / (w + l)) if (w + l) else 0
    post_text(
        "%s  %s %s (%s)  %+.2fR after fees = %+.0f USD  ·  took %dh%02dm\n"
        "Rules v%d paper record: %d trades, %dW %dL (%.0f%% wins), net %+.2fR = %+.0f USD at $%.0f risk  ·  %d open"
        % (icon, pair, t["side"].lower(), t["tf"], t["net_r"], t["net_r"] * RISK_USD,
           mins // 60, mins % 60, v, n, w, l, rate, net_r, net_r * RISK_USD, RISK_USD, open_n))


def send_discord(s):
    if not WEBHOOK:
        print("[warn] no DISCORD_WEBHOOK set; printing instead")
        print("  ", s)
        return
    arrow = "\U0001F7E2 LONG" if s["side"] == "LONG" else "\U0001F534 SHORT"
    s = dict(s, pair=s["pair"].replace("XBT/", "BTC/").replace("XDG/", "DOGE/"))
    win1 = RISK_USD * s.get("tp_r", 1.5)
    win2 = RISK_USD * (s.get("tp_r", 1.5) + 0.5)
    body = (
        "**%s  %s**\n"
        "Entry `%s` (limit order there; skip if price is already past `%s`)\n"
        "Stop loss `%s`  (%.2f%% away)\n"
        "Take profit `%s` (+$%.0f)  or  `%s` (+$%.0f)\n"
        "Size for $%.0f risk: **$%s** of %s, about %s coins, %dx leverage\n"
        "RSI %.1f  ·  %s  ·  rules v%d paper test, no proven edge yet  ·  sent %s UTC"
    ) % (arrow, s["pair"], fmt(s["entry"]), fmt(s["skip_past"]),
         fmt(s["invalid"]), s["risk_pct"],
         fmt(s["tp1"]), win1, fmt(s["tp2"]), win2,
         RISK_USD, "{:,.0f}".format(s["notional"]), s["pair"].split("/")[0],
         "{:,.0f}".format(s["coins"]) if s["coins"] >= 10 else "%.4f" % s["coins"],
         s["lev"], s["rsi"],
         s.get("label") or ("5m pullback with 1h trend (fast BTC check)" if s.get("tf") == "5m"
         else "15m pullback with 4h trend"), s.get("rules", RULES_VERSION),
         datetime.now(timezone.utc).strftime("%H:%M"))
    payload = json.dumps({"content": body}).encode("utf-8")
    req = urllib.request.Request(WEBHOOK, data=payload,
                                 headers={"Content-Type": "application/json",
                                          "User-Agent": UA})
    try:
        urllib.request.urlopen(req, timeout=20)
    except urllib.error.HTTPError as e:
        print("[warn] discord post failed: %s" % e.code)


def fmt(x):
    if x >= 100:
        return "%.2f" % x
    if x >= 1:
        return "%.4f" % x
    return "%.6f" % x


# ----------------------------- main loop -----------------------------

_C4H = {}   # pair key -> (fetched_at, candles); the 4h trend only needs a refresh hourly


_C1H = {}


def is_focus(ws):
    base = ws.split("/")[0].upper()
    return base in FOCUS_PAIRS or (base == "XBT" and "BTC" in FOCUS_PAIRS)


_BTC = {"t": 0, "change": 0.0}


def btc_change_24h(pairs):
    """BTC's move over the last 24h of closed 15m candles, refreshed every 5 min."""
    if time.time() - _BTC["t"] < 300:
        return _BTC["change"]
    key = next((k for ws, k in pairs if ws.split("/")[0].upper() in ("XBT", "BTC")), "XXBTZUSD")
    try:
        c = ohlc(key, 15)[:-1]
        time.sleep(1.1)
        if len(c) > 97:
            _BTC["change"] = (c[-1][4] - c[-97][4]) / c[-97][4]
        _BTC["t"] = time.time()
    except Exception as e:
        print("[warn] BTC 24h check failed: %s" % e)
    return _BTC["change"]


def blocked(s, pairs):
    """v2 gates. Returns a reason string, or None if the signal may go out."""
    ch = btc_change_24h(pairs)
    if s["side"] == "SHORT" and ch <= -BTC_MOVE_LIMIT:
        return "BTC already down %.1f%% in 24h" % (-100 * ch)
    if s["side"] == "LONG" and ch >= BTC_MOVE_LIMIT:
        return "BTC already up %.1f%% in 24h" % (100 * ch)
    open_same = sum(1 for t in load_log() if t.get("status") == "open"
                    and t.get("rules", 1) == RULES_VERSION and t["side"] == s["side"])
    if open_same >= MAX_OPEN_PER_SIDE:
        return "already %d open %s trades" % (open_same, s["side"].lower())
    return None


def scan_focus(pairs, state):
    """Fast check for focus pairs (BTC by default): 5m candles, 1h trend, looser rules."""
    hits = 0
    for ws, key in pairs:
        if not is_focus(ws):
            continue
        try:
            c5 = ohlc(key, 5)[:-1]
            time.sleep(1.1)
            cached = _C1H.get(key)
            if cached and time.time() - cached[0] < 900:
                c1h = cached[1]
            else:
                c1h = ohlc(key, 60)
                _C1H[key] = (time.time(), c1h)
                time.sleep(1.1)
        except Exception as e:
            print("[warn] %s 5m fetch failed: %s" % (ws, e))
            continue
        s = evaluate(ws, c5, c1h, FOCUS_PULLBACK_PCT, FOCUS_VOLUME_MULT, tf="5m")
        if s and not recently_alerted(state, s["pair"] + ":5m", s["side"],
                                      FOCUS_COOLDOWN_HOURS):
            why = blocked(s, pairs)
            if why:
                print("[skip] %s %s 5m: %s" % (ws, s["side"], why))
                continue
            send_discord(s)
            log_signal(s, key, c5[-1][0] + 300)
            mark_alerted(state, s["pair"] + ":5m", s["side"])
            hits += 1
    return hits


# ----------------------------- rules v3: mean reversion -----------------------------
# Added Dec 15 beside v2 as a separate paper test. In the replay it was the only
# setup that held up: 4h (85 days) 14 trades +12.7R, 1h (21 days) 19 trades +7.0R.
# A coin closes stretched past 2.5 standard deviations from its 20-candle mean with
# RSI below 30 (above 70), on the side of its 200 EMA: buy the dip in an uptrend,
# short the spike in a downtrend. Stop 1.5 ATR, target 2R, max 2 open per side.
MR_RULES = 3
MR_MAX_OPEN_PER_SIDE = int(CFG.get("MR_MAX_OPEN_PER_SIDE", "2"))
# (interval min, label, cooldown h, expire h, latest a candle close may be, in s)
MR_TFS = ((60, "1h", 12, 96, 30 * 60), (240, "4h", 24, 168, 90 * 60))
_MR_DONE = {}


def atr(c, n=14):
    trs = [max(c[i][2] - c[i][3], abs(c[i][2] - c[i - 1][4]), abs(c[i][3] - c[i - 1][4]))
           for i in range(len(c) - n, len(c))]
    return sum(trs) / n


def mr_signal(c):
    """c = closed candles. Returns (side, atr, rsi) or None."""
    closes = [x[4] for x in c]
    e200 = ema(closes, 200)[-1]
    r = rsi(closes, 14)[-1]
    w = closes[-20:]
    m = sum(w) / 20.0
    sd = (sum((x - m) ** 2 for x in w) / 20.0) ** 0.5
    price = closes[-1]
    if price > e200 and price < m - 2.5 * sd and r < 30:
        return "LONG", atr(c), r
    if price < e200 and price > m + 2.5 * sd and r > 70:
        return "SHORT", atr(c), r
    return None


# ----------------------------- rules v4: volume exhaustion -----------------------------
# Added Dec 16 as its own paper test. A candle closes on at least 2x its 20-candle
# average volume with RSI14 below 30 while price is above its 200 EMA (buy the
# panic dip in an uptrend), or RSI above 70 below the 200 EMA (short the spike in
# a downtrend). Stop 1.5 ATR, target 2R, max 2 open per side. Backtest with fees
# and stop-first: Coinbase 1h, 111 days, 82 trades, 38% wins, +8.2R (halves
# +3.7R / +4.5R); Kraken 4h, 85 days, 21 trades, +11.5R; Coinbase 4h 17 trades,
# +12.6R. Volume breakouts and
# every BTC 5m scalp setup tested lost money, so they are not in the bot.
VOL_RULES = 4
VOL_MULT_EXH = float(CFG.get("VOL_EXHAUST_MULT", "2"))
VOL_MAX_OPEN_PER_SIDE = int(CFG.get("VOL_MAX_OPEN_PER_SIDE", "2"))
VOL_EXPIRE = {"1h": 96, "4h": 240}


def vol_signal(c):
    """c = closed candles. Returns (side, atr, rsi, volume ratio) or None."""
    vols = [x[6] for x in c]
    avg = sum(vols[-21:-1]) / 20.0
    if avg <= 0 or vols[-1] < VOL_MULT_EXH * avg:
        return None
    closes = [x[4] for x in c]
    e200 = ema(closes, 200)[-1]
    r = rsi(closes, 14)[-1]
    price = closes[-1]
    if price > e200 and r < 30:
        return "LONG", atr(c), r, vols[-1] / avg
    if price < e200 and r > 70:
        return "SHORT", atr(c), r, vols[-1] / avg
    return None


def vol_open_counts():
    n = {"LONG": 0, "SHORT": 0}
    for t in load_log():
        if t.get("status") == "open" and t.get("rules") == VOL_RULES:
            n[t["side"]] += 1
    return n


def check_vol(ws, key, tf, closed, forming, state, cool, open_n):
    """Rules v4 on candles scan_mr already fetched. Returns 1 if it alerted."""
    try:
        r = vol_signal(closed)
    except Exception as e:
        print("[warn] %s %s volume check failed: %s" % (ws, tf, e))
        return 0
    if not r:
        return 0
    side, a, rv, ratio = r
    if recently_alerted(state, ws + ":vol" + tf, side, cool):
        return 0
    if open_n[side] >= VOL_MAX_OPEN_PER_SIDE:
        print("[skip] %s %s volume %s: already %d open" % (ws, side, tf, open_n[side]))
        return 0
    entry = forming[4]
    d = 1 if side == "LONG" else -1
    risk = 1.5 * a
    s = sig(ws, side, entry, entry - d * risk, rv, tf)
    s.update(tp1=entry + d * 2.0 * risk, tp2=entry + d * 2.5 * risk,
             tp_r=2.0, rules=VOL_RULES, expire_h=VOL_EXPIRE[tf],
             label="volume spike %.1fx normal on %s candles with RSI stretched" % (ratio, tf))
    send_discord(s)
    log_signal(s, key, int(time.time()))
    mark_alerted(state, ws + ":vol" + tf, side)
    open_n[side] += 1
    return 1


# ----------------------------- rules v5: 4h volume climax -----------------------------
# Added Dec 16 as its own paper test. A 4h candle on at least 3x its 20-candle
# average volume, at least 1.2 ATR tall, makes a new 20-candle low but closes in
# its upper half (or a new high, closing in its lower half): a flush that got
# bought (or a spike that got sold). Fade it with the stop just past the wick,
# target 1.5R, max 2 open per side. Backtest with fees and stop-first, 85 days of
# 4h: Kraken 82 trades, 47% wins, +14.9R (halves +8.9R / +4.7R); Coinbase 88
# trades, 45% wins, +11.1R (halves +2.7R / +8.9R). On 1h and 15m it lost.
CLX_RULES = 5
CLX_MULT = float(CFG.get("CLIMAX_VOLUME_MULT", "3"))
CLX_MAX_OPEN_PER_SIDE = int(CFG.get("CLIMAX_MAX_OPEN_PER_SIDE", "2"))


def climax_signal(c):
    """c = closed 4h candles. Returns (side, wick stop, atr, volume ratio) or None."""
    if len(c) < 22:
        return None
    x = c[-1]
    avg = sum(y[6] for y in c[-21:-1]) / 20.0
    if avg <= 0 or x[6] < CLX_MULT * avg:
        return None
    a = atr(c)
    rng = x[2] - x[3]
    if rng <= 0 or rng < 1.2 * a:
        return None
    pos = (x[4] - x[3]) / rng
    lo = min(y[3] for y in c[-21:-1])
    hi = max(y[2] for y in c[-21:-1])
    if x[3] < lo and pos >= 0.5:
        return "LONG", x[3] - 0.1 * a, a, x[6] / avg
    if x[2] > hi and pos <= 0.5:
        return "SHORT", x[2] + 0.1 * a, a, x[6] / avg
    return None


def check_climax(ws, key, closed, forming, state, open_n):
    try:
        r = climax_signal(closed)
    except Exception as e:
        print("[warn] %s climax check failed: %s" % (ws, e))
        return 0
    if not r:
        return 0
    side, stop, a, ratio = r
    entry = forming[4]
    d = 1 if side == "LONG" else -1
    risk = d * (entry - stop)
    if risk <= 0 or risk / entry < 0.002:
        print("[skip] %s %s 4h volume climax: price already at the stop" % (ws, side))
        return 0
    if recently_alerted(state, ws + ":clx4h", side, 24):
        return 0
    if open_n[side] >= CLX_MAX_OPEN_PER_SIDE:
        print("[skip] %s %s 4h volume climax: already %d open" % (ws, side, open_n[side]))
        return 0
    s = sig(ws, side, entry, stop, rsi([x[4] for x in closed], 14)[-1], "4h")
    s.update(tp1=entry + d * 1.5 * risk, tp2=entry + d * 2.0 * risk,
             tp_r=1.5, rules=CLX_RULES, expire_h=240,
             label="4h volume climax %.1fx normal, wick %s then reversed"
             % (ratio, "flushed lows" if side == "LONG" else "spiked highs"))
    send_discord(s)
    log_signal(s, key, int(time.time()))
    mark_alerted(state, ws + ":clx4h", side)
    open_n[side] += 1
    return 1


def scan_mr(pairs, state):
    """Check each coin once per new 1h and 4h close. Entry is the live price when
    the alert goes out, so the paper result is one you could actually take."""
    hits = 0
    now = time.time()
    for iv, tf, cool, exp, max_age in MR_TFS:
        step = iv * 60
        last_close = int(now // step) * step
        if _MR_DONE.get(tf, 0) >= last_close:
            continue
        _MR_DONE[tf] = last_close
        if now - last_close > max_age:
            continue          # that close is too old to act on in this run
        open_n = {"LONG": 0, "SHORT": 0}
        for t in load_log():
            if t.get("status") == "open" and t.get("rules") == MR_RULES:
                open_n[t["side"]] += 1
        vol_n = vol_open_counts()
        clx_n = {"LONG": 0, "SHORT": 0}
        for t in load_log():
            if t.get("status") == "open" and t.get("rules") == CLX_RULES:
                clx_n[t["side"]] += 1
        for ws, key in pairs:
            try:
                c = ohlc(key, iv)
                time.sleep(1.1)
            except Exception as e:
                print("[warn] %s %s fetch failed: %s" % (ws, tf, e))
                time.sleep(2)
                continue
            if len(c) < 261:
                continue
            forming, closed = c[-1], c[:-1]
            if closed[-1][0] + step != last_close:
                continue      # Kraken hasn't published this close yet
            hits += check_vol(ws, key, tf, closed, forming, state, cool, vol_n)
            if tf == "4h":
                hits += check_climax(ws, key, closed, forming, state, clx_n)
            r = mr_signal(closed)
            if not r:
                continue
            side, a, rv = r
            if recently_alerted(state, ws + ":mr" + tf, side, cool):
                continue
            if open_n[side] >= MR_MAX_OPEN_PER_SIDE:
                print("[skip] %s %s mean reversion %s: already %d open"
                      % (ws, side, tf, open_n[side]))
                continue
            entry = forming[4]
            d = 1 if side == "LONG" else -1
            risk = 1.5 * a
            s = sig(ws, side, entry, entry - d * risk, rv, tf)
            s.update(tp1=entry + d * 2.0 * risk, tp2=entry + d * 2.5 * risk,
                     tp_r=2.0, rules=MR_RULES, expire_h=exp,
                     label="mean reversion on %s candles (stretched past 2.5 std dev)" % tf)
            send_discord(s)
            log_signal(s, key, int(time.time()))
            mark_alerted(state, ws + ":mr" + tf, side)
            open_n[side] += 1
            hits += 1
        print("[info] mean reversion + volume (v3/v4/v5) %s: checked %d coins at the %s UTC close"
              % (tf, len(pairs), time.strftime("%H:%M", time.gmtime(last_close))))
    return hits


def scan_once(pairs, state):
    hits = 0
    for ws, key in pairs:
        try:
            # Kraken's last OHLC row is the candle still forming. Drop it so a
            # signal only fires on a closed 15m candle and can't repaint.
            c15 = ohlc(key, 15)[:-1]
            time.sleep(1.1)          # stay under Kraken's public rate limit
            cached = _C4H.get(key)
            if cached and time.time() - cached[0] < 3600:
                c4h = cached[1]
            else:
                c4h = ohlc(key, 240)
                _C4H[key] = (time.time(), c4h)
                time.sleep(1.1)
        except Exception as e:
            print("[warn] %s fetch failed: %s" % (ws, e))
            time.sleep(2)
            continue
        s = evaluate(ws, c15, c4h)
        if s and not recently_alerted(state, s["pair"], s["side"]):
            why = blocked(s, pairs)
            if why:
                print("[skip] %s %s: %s" % (ws, s["side"], why))
                continue
            send_discord(s)
            log_signal(s, key, c15[-1][0] + 900)
            mark_alerted(state, s["pair"], s["side"])
            hits += 1
    return hits


START = time.time()


def main():
    print("Kraken signal scanner starting. Interval %d min, top %d USD pairs."
          % (SCAN_INTERVAL_MIN, TOP_N))
    print("[info] fast 5m check: %s" % (", ".join(FOCUS_PAIRS) if FOCUS_PAIRS else "off"))
    state = load_state()
    pairs = []
    last_universe = 0
    ran_full = False
    while True:
        try:
            if PAIRS_OVERRIDE:
                if not pairs:
                    # resolve wsnames to kraken keys once
                    assets = get(KRAKEN + "/AssetPairs")
                    byws = {}
                    for k, v in assets.items():
                        if v.get("status", "online") == "online":
                            byws[v.get("wsname", "")] = k
                    alias = {"BTC/USD": "XBT/USD", "DOGE/USD": "XDG/USD"}
                    pairs, skipped = [], []
                    for w in PAIRS_OVERRIDE:
                        w = w.upper()
                        if "/" not in w:
                            w += "/USD"
                        w = alias.get(w, w)
                        if w in byws:
                            pairs.append((w, byws[w]))
                        else:
                            skipped.append(w)
                    print("[info] watching %d pairs" % len(pairs))
                    if skipped:
                        print("[info] no Kraken spot USD pair, skipped: %s"
                              % ", ".join(skipped))
            elif time.time() - last_universe > 3600:   # refresh list hourly
                pairs = top_usd_pairs(TOP_N)
                last_universe = time.time()
                print("[info] universe: %d pairs" % len(pairs))
        except Exception as e:
            print("[warn] universe refresh failed: %s" % e)

        if pairs:
            # Full 15m scan on the first pass and on every 15m close; the fast
            # focus (BTC) check runs on every 5m close.
            if not ran_full or int(time.time() // 300) % 3 == 0:
                n = scan_once(pairs, state)
                ran_full = True
            else:
                n = 0
            n += scan_focus(pairs, state)
            try:
                n += scan_mr(pairs, state)
            except Exception as e:
                print("[warn] mean reversion scan failed: %s" % e)
            save_state(state)
            try:
                check_outcomes()
            except Exception as e:
                print("[warn] outcome check failed: %s" % e)
            print("[%s] scan done, %d new signal(s)"
                  % (datetime.now(timezone.utc).strftime("%H:%M"), n))
        if RUN_ONCE:
            return
        if RUN_MINUTES:
            # Wait for the next 5m candle close (+20 s for Kraken to publish it).
            now = time.time()
            nxt = (int(now // 300) + 1) * 300 + 20
            if nxt + 30 - START > RUN_MINUTES * 60:
                print("[info] run window over, exiting")
                return
            time.sleep(max(0, nxt - now))
            continue
        time.sleep(SCAN_INTERVAL_MIN * 60)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nstopped")
        sys.exit(0)
