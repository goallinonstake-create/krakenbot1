#!/usr/bin/env python3
"""
Backtest volume setups (all coins) and BTC-only 5m scalp setups.

Data, all public, no keys:
- Kraken (what the live bot sees): 15m (~7 days), 1h (~30 days), 4h (~120 days)
  for every coin in PAIRS, and BTC 5m (~2.5 days).
- Coinbase, for longer history: BTC-USD 5m for ~60 days, and 1h for ~120 days on
  the coins Coinbase also lists. Volume there is Coinbase's own, so it checks
  whether a pattern holds up over more time, not the exact Kraken numbers.

Same footing as the other backtests: entry at the signal candle's close, stop hit
first if stop and target touch in the same candle, fees both ways, a cooldown per
coin and side, and a cap on open trades per side. Each line prints the full
result plus the first and second half on their own.
"""
import json
import os
import time
import urllib.request
from datetime import datetime, timezone

import scanner as S
import backtest as B
import backtest_setups as BS

CB = "https://api.exchange.coinbase.com"
CB_DAYS_5M = int(os.environ.get("CB_DAYS_5M", "60"))
CB_DAYS_1H = int(os.environ.get("CB_DAYS_1H", "120"))


# ----------------------------- data -----------------------------

def cb_get(path):
    req = urllib.request.Request(CB + path, headers={"User-Agent": S.UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def cb_candles(product, gran, days):
    """Coinbase candles oldest first, as [time, open, high, low, close, close, volume]."""
    end = int(time.time()) // gran * gran          # drop the forming candle
    start = end - days * 86400
    rows = {}
    t = start
    while t < end:
        t2 = min(end, t + 300 * gran)
        for _ in range(3):
            try:
                data = cb_get("/products/%s/candles?granularity=%d&start=%s&end=%s"
                              % (product, gran, iso(t), iso(t2)))
                break
            except Exception as e:
                last_err = e
                time.sleep(2)
        else:
            raise RuntimeError(str(last_err))
        for x in data:          # [time, low, high, open, close, volume]
            if x[0] < end:
                rows[int(x[0])] = [int(x[0]), float(x[3]), float(x[2]), float(x[1]),
                                   float(x[4]), float(x[4]), float(x[5])]
        t = t2
        time.sleep(0.35)
    return [rows[k] for k in sorted(rows)]


def aggregate(c, step):
    """Roll candles up into bigger ones (e.g. 5m into 1h)."""
    out, cur = [], None
    for x in c:
        b = x[0] // step * step
        if cur is None or cur[0] != b:
            if cur:
                out.append(cur)
            cur = [b, x[1], x[2], x[3], x[4], x[4], x[6]]
        else:
            cur[2] = max(cur[2], x[2])
            cur[3] = min(cur[3], x[3])
            cur[4] = cur[5] = x[4]
            cur[6] += x[6]
    if cur:
        out.append(cur)      # the last one may be partial: htf_at treats it as forming
    return out


def htf_at(h, step, t, price):
    """Higher-timeframe candles as the live bot sees them at time t: closed ones
    plus the one still forming (its close is the latest price)."""
    rows = [x for x in h if x[0] <= t - 1]
    if not rows:
        return []
    last = list(rows[-1])
    if last[0] + step > t:
        last[4] = price
        rows = rows[:-1] + [last]
    return rows[-260:]


# ----------------------------- setups -----------------------------

def build(c, h, bar, hstep, pair):
    """Return {setup name: fn(i) -> (side, stop) or None} for one coin's candles."""
    n = len(c)
    closes = [x[4] for x in c]
    vols = [x[6] for x in c]
    e200 = S.ema(closes, 200)
    r14 = S.rsi(closes, 14)
    atrs = [0.0] * n
    for i in range(15, n):
        atrs[i] = BS.atr_at(c, i)
    avgv = [0.0] * n
    run_sum = sum(vols[:20]) if n >= 20 else 0
    for i in range(20, n):
        avgv[i] = run_sum / 20.0           # average of the 20 bars before i
        run_sum += vols[i] - vols[i - 20]
    tcache = {}

    def trend(i):
        if i not in tcache:
            t = c[i][0] + bar
            tcache[i] = S.trend_4h(htf_at(h, hstep, t, closes[i])) if h else 0
        return tcache[i]

    def vr(i):
        return vols[i] / avgv[i] if avgv[i] > 0 else 0.0

    def vol_break(i, m=3.0, nb=20, need_trend=True, k=1.5):
        """Volume spike candle closes through the last nb candles' range,
        closing near its own high (low)."""
        if vr(i) < m:
            return None
        hi = max(x[2] for x in c[i - nb:i])
        lo = min(x[3] for x in c[i - nb:i])
        rng = c[i][2] - c[i][3]
        if rng <= 0:
            return None
        pos = (closes[i] - c[i][3]) / rng
        a = atrs[i]
        tr = trend(i) if need_trend else 0
        if closes[i] > hi and pos >= 0.67 and (not need_trend or tr == 1):
            return "LONG", closes[i] - k * a
        if closes[i] < lo and pos <= 0.33 and (not need_trend or tr == -1):
            return "SHORT", closes[i] + k * a
        return None

    def vol_climax(i, m=3.0, ema_side=True, nb=20):
        """Capitulation: a volume spike candle makes a new nb-candle low (high)
        but closes back in its upper (lower) half. Fade it, stop past the wick."""
        if vr(i) < m:
            return None
        rng = c[i][2] - c[i][3]
        a = atrs[i]
        if rng < 1.2 * a or rng <= 0:
            return None
        pos = (closes[i] - c[i][3]) / rng
        lo = min(x[3] for x in c[i - nb:i])
        hi = max(x[2] for x in c[i - nb:i])
        if c[i][3] < lo and pos >= 0.5 and (not ema_side or closes[i] > e200[i]):
            return "LONG", c[i][3] - 0.1 * a
        if c[i][2] > hi and pos <= 0.5 and (not ema_side or closes[i] < e200[i]):
            return "SHORT", c[i][2] + 0.1 * a
        return None

    def vol_exhaust(i, m=3.0, k=1.5):
        """Big volume plus stretched RSI against the EMA200 side: a mean reversion
        entry that needs a volume climax to fire."""
        if vr(i) < m:
            return None
        a = atrs[i]
        if closes[i] > e200[i] and r14[i] < 30:
            return "LONG", closes[i] - k * a
        if closes[i] < e200[i] and r14[i] > 70:
            return "SHORT", closes[i] + k * a
        return None

    def pullback(i):
        """The live fast-BTC rule: 5m pullback with the 1h trend (FOCUS settings)."""
        win = c[max(0, i - 199):i + 1]
        t = c[i][0] + bar
        s = S.evaluate(pair, win, htf_at(h, hstep, t, closes[i]),
                       S.FOCUS_PULLBACK_PCT, S.FOCUS_VOLUME_MULT, tf="5m")
        return (s["side"], s["invalid"]) if s else None

    def meanrev(i, sdk=2.5, rlo=30, k=1.5):
        w = closes[i - 19:i + 1]
        m = sum(w) / 20.0
        sd = (sum((x - m) ** 2 for x in w) / 20.0) ** 0.5
        a = atrs[i]
        if closes[i] > e200[i] and closes[i] < m - sdk * sd and r14[i] < rlo:
            return "LONG", closes[i] - k * a
        if closes[i] < e200[i] and closes[i] > m + sdk * sd and r14[i] > 100 - rlo:
            return "SHORT", closes[i] + k * a
        return None

    return {
        "vol_break x3 trend": lambda i: vol_break(i, 3.0),
        "vol_break x2.5 trend": lambda i: vol_break(i, 2.5),
        "vol_break x4 trend": lambda i: vol_break(i, 4.0),
        "vol_break x3 no trend": lambda i: vol_break(i, 3.0, need_trend=False),
        "vol_climax x3 ema200": lambda i: vol_climax(i, 3.0),
        "vol_climax x2.5 ema200": lambda i: vol_climax(i, 2.5),
        "vol_climax x4 ema200": lambda i: vol_climax(i, 4.0),
        "vol_climax x3 any side": lambda i: vol_climax(i, 3.0, ema_side=False),
        "vol_exhaust x3": lambda i: vol_exhaust(i, 3.0),
        "vol_exhaust x2": lambda i: vol_exhaust(i, 2.0),
        "pullback (live fast BTC)": pullback,
        "meanrev 2.5sd": meanrev,
        "meanrev 2.0sd rsi35": lambda i: meanrev(i, 2.0, 35),
    }


VOLUME_SETUPS = ["vol_break x3 trend", "vol_break x2.5 trend", "vol_break x4 trend",
                 "vol_break x3 no trend", "vol_climax x3 ema200", "vol_climax x2.5 ema200",
                 "vol_climax x4 ema200", "vol_climax x3 any side", "vol_exhaust x3",
                 "vol_exhaust x2"]
BTC_SETUPS = VOLUME_SETUPS + ["pullback (live fast BTC)", "meanrev 2.5sd", "meanrev 2.0sd rsi35"]


def candidates(series, bar, hstep, setup, min_stop):
    """series = {pair: (candles, higher-tf candles)}"""
    out = []
    for pair, (c, h) in series.items():
        if len(c) < 260:
            continue
        f = build(c, h, bar, hstep, pair)[setup]
        for i in range(210, len(c)):
            r = f(i)
            if not r:
                continue
            side, stop = r
            entry = c[i][4]
            if stop <= 0 or abs(entry - stop) / entry < min_stop:
                continue
            if (side == "LONG" and stop >= entry) or (side == "SHORT" and stop <= entry):
                continue
            out.append({"pair": pair, "side": side, "i": i, "t": c[i][0] + bar,
                        "entry": entry, "stop": stop, "c": c})
    out.sort(key=lambda x: x["t"])
    return out


def report(title, series, bar, hstep, setups, cool, exp, cap, tps, min_stop=0.002):
    any_c = next(iter(series.values()))[0]
    if len(any_c) < 260:
        print("\n=== %s: not enough candles (%d)" % (title, len(any_c)))
        return
    print("\n=== %s: %d coins, about %.1f days replayed, cap %s per side, min stop %.2f%% ==="
          % (title, len(series), (any_c[-1][0] - any_c[210][0]) / 86400.0, cap, 100 * min_stop))
    for setup in setups:
        try:
            cands = candidates(series, bar, hstep, setup, min_stop)
        except Exception as e:
            print("%s: failed (%s)" % (setup, e))
            continue
        if not cands:
            print("%-40s no signals" % setup)
            continue
        mid = (cands[0]["t"] + cands[-1]["t"]) / 2
        for tp in tps:
            nm = "%s TP %.1fR" % (setup, tp)
            BS.run(cands, nm, tp, bar, cool, exp, cap=cap)
            a = BS.run(cands, "", tp, bar, cool, exp, cap=cap, t_to=mid, quiet=True)
            b = BS.run(cands, "", tp, bar, cool, exp, cap=cap, t_from=mid, quiet=True)
            print("%38s first half %+6.1fR   second half %+6.1fR" % ("", a, b))


# ----------------------------- main -----------------------------

def cb_product(ws, products):
    base = ws.split("/")[0].upper()
    base = {"XBT": "BTC", "XDG": "DOGE"}.get(base, base)
    p = base + "-USD"
    return p if p in products else None


def extra(pairs):
    """Second check: Coinbase 4h (rolled up from 1h) for all coins, and BTC 15m
    (rolled up from 5m) for a slower BTC scalp."""
    products = {p["id"] for p in cb_get("/products")}
    cb1h = {}
    for ws, _ in pairs:
        p = cb_product(ws, products)
        if p:
            try:
                cb1h[ws] = cb_candles(p, 3600, CB_DAYS_1H)
            except Exception as e:
                print("[warn] Coinbase %s: %s" % (p, e))
    print("[info] Coinbase 1h: %d coins" % len(cb1h))
    report("Coinbase 4h volume, from %d days of 1h" % CB_DAYS_1H,
           {w: (aggregate(c, 14400)[:-1], aggregate(c, 14400)) for w, c in cb1h.items()},
           14400, 14400, VOLUME_SETUPS, 24 * 3600, 10 * 86400, 2, (1.5, 2.0))
    btc5 = cb_candles("BTC-USD", 300, CB_DAYS_5M)
    b15 = aggregate(btc5, 900)[:-1]
    print("\n################ BTC ONLY, 15m ################")
    report("Coinbase BTC 15m, %d days (4h trend)" % CB_DAYS_5M,
           {"XBT/USD": (b15, aggregate(btc5, 14400))}, 900, 14400,
           VOLUME_SETUPS + ["meanrev 2.5sd", "meanrev 2.0sd rsi35"],
           2 * 3600, 12 * 3600, 1, (1.0, 1.5, 2.0), min_stop=0.002)


def main():
    pairs = B.resolve_pairs()
    if os.environ.get("VOL_EXTRA"):
        extra(pairs)
        return
    print("[info] %d Kraken pairs" % len(pairs))
    btc_key = next((k for ws, k in pairs if ws.startswith("XBT/")), "XXBTZUSD")

    # ---- Kraken data ----
    kr = {}
    for ws, key in pairs:
        try:
            d = {}
            for name, iv in (("15m", 15), ("1h", 60), ("4h", 240)):
                c = S.ohlc(key, iv)
                d[name] = c if name == "4h" else c[:-1]
                time.sleep(1.1)
            kr[ws] = d
        except Exception as e:
            print("[warn] %s: %s" % (ws, e))
            time.sleep(2)
    try:
        btc5 = S.ohlc(btc_key, 5)[:-1]
        time.sleep(1.1)
    except Exception as e:
        print("[warn] BTC 5m: %s" % e)
        btc5 = []

    # ---- Coinbase data ----
    cb1h, cb_btc5 = {}, []
    try:
        products = {p["id"] for p in cb_get("/products")}
        cb_btc5 = cb_candles("BTC-USD", 300, CB_DAYS_5M)
        print("[info] Coinbase BTC-USD 5m: %d candles" % len(cb_btc5))
        for ws, _ in pairs:
            p = cb_product(ws, products)
            if not p:
                continue
            try:
                cb1h[ws] = cb_candles(p, 3600, CB_DAYS_1H)
            except Exception as e:
                print("[warn] Coinbase %s: %s" % (p, e))
        print("[info] Coinbase 1h: %d coins" % len(cb1h))
    except Exception as e:
        print("[warn] Coinbase data unavailable: %s" % e)

    # ---- Part 1: volume setups across all coins ----
    print("\n################ PART 1: VOLUME SETUPS, ALL COINS ################")
    report("Kraken 1h volume (4h trend)",
           {w: (d["1h"], d["4h"]) for w, d in kr.items()}, 3600, 14400,
           VOLUME_SETUPS, 12 * 3600, 96 * 3600, 2, (1.5, 2.0))
    report("Kraken 15m volume (4h trend)",
           {w: (d["15m"], d["4h"]) for w, d in kr.items()}, 900, 14400,
           VOLUME_SETUPS, 6 * 3600, 48 * 3600, 2, (1.5, 2.0))
    report("Kraken 4h volume (4h trend = own candles)",
           {w: (d["4h"][:-1], d["4h"]) for w, d in kr.items()}, 14400, 14400,
           VOLUME_SETUPS, 24 * 3600, 10 * 86400, 2, (1.5, 2.0))
    if cb1h:
        report("Coinbase 1h volume, %d days (4h trend from 1h)" % CB_DAYS_1H,
               {w: (c, aggregate(c, 14400)) for w, c in cb1h.items()}, 3600, 14400,
               VOLUME_SETUPS, 12 * 3600, 96 * 3600, 2, (1.5, 2.0))

    # ---- Part 2: BTC only, 5m scalps ----
    print("\n################ PART 2: BTC ONLY, 5m SCALPS ################")
    if cb_btc5:
        report("Coinbase BTC 5m, %d days (1h trend)" % CB_DAYS_5M,
               {"XBT/USD": (cb_btc5, aggregate(cb_btc5, 3600))}, 300, 3600,
               BTC_SETUPS, 3600, 6 * 3600, 1, (1.0, 1.5, 2.0), min_stop=0.0015)
        report("Coinbase BTC 5m, min stop 0.30%",
               {"XBT/USD": (cb_btc5, aggregate(cb_btc5, 3600))}, 300, 3600,
               BTC_SETUPS, 3600, 6 * 3600, 1, (1.5, 2.0), min_stop=0.003)
        saved = BS.FEE
        BS.FEE = 0.001
        report("Coinbase BTC 5m at 0.10% fee per side (stress)",
               {"XBT/USD": (cb_btc5, aggregate(cb_btc5, 3600))}, 300, 3600,
               BTC_SETUPS, 3600, 6 * 3600, 1, (1.5, 2.0), min_stop=0.0015)
        BS.FEE = saved
    if btc5 and "XBT/USD" in kr:
        report("Kraken BTC 5m (~2.5 days, live data check)",
               {"XBT/USD": (btc5, kr["XBT/USD"]["1h"])}, 300, 3600,
               BTC_SETUPS, 3600, 6 * 3600, 1, (1.5,), min_stop=0.0015)


if __name__ == "__main__":
    main()
