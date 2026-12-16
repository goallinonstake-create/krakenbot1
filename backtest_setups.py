#!/usr/bin/env python3
"""
Replay different entry setups on Kraken history and compare them.

- 1h candles: Kraken returns the last 720, about 30 days (the main test).
- 15m candles: the last 720, about 7.5 days (the scanner's own timeframe).
Every setup gets the same rules: stop hit first if both levels touch in one
candle, fees both ways, a cooldown per coin and side, and at most 2 open
trades per side across all coins. Public market data only, no keys.
"""
import time

import scanner as S
import backtest as B

FEE = S.FEE_RATE


def atr_at(c, i, n=14):
    s = 0.0
    for k in range(i - n + 1, i + 1):
        h, l, pc = c[k][2], c[k][3], c[k - 1][4]
        s += max(h - l, abs(h - pc), abs(l - pc))
    return s / n


def ema_series(c, n):
    return S.ema([x[4] for x in c], n)


def rsi_series(c, n=14):
    return S.rsi([x[4] for x in c], n)


def trend_at(c4h, t, price):
    return S.trend_4h(B.four_h_at(c4h, t, price))


# ----------------------------- setups -----------------------------
# Each returns (side, stop) or None for bar i. Entry is bar i's close.

def make_setups(c, c4h, bar):
    closes = [x[4] for x in c]
    e21 = ema_series(c, 21)
    e50 = ema_series(c, 50)
    e200 = ema_series(c, 200)
    r14 = rsi_series(c, 14)
    vols = [x[6] for x in c]

    def ctx(i):
        t = c[i][0] + bar
        return t, trend_at(c4h, t, closes[i])

    def breakout(i, n=20, vol_mult=1.3, k=1.5):
        """Close breaks the last n bars' range in the 4h trend's direction, on volume."""
        t, tr = ctx(i)
        if tr == 0:
            return None
        hi = max(x[2] for x in c[i - n:i])
        lo = min(x[3] for x in c[i - n:i])
        avgv = sum(vols[i - 20:i]) / 20.0
        if vols[i] < vol_mult * avgv:
            return None
        a = atr_at(c, i)
        if tr == 1 and closes[i] > hi:
            return "LONG", closes[i] - k * a
        if tr == -1 and closes[i] < lo:
            return "SHORT", closes[i] + k * a
        return None

    def meanrev(i, k=1.5, sdk=2.5, rlo=30):
        """Stretched 2.5 std devs away from the 20-bar mean with RSI extreme,
        only in the direction of the bigger trend (EMA200 on this timeframe)."""
        w = closes[i - 19:i + 1]
        m = sum(w) / 20.0
        sd = (sum((x - m) ** 2 for x in w) / 20.0) ** 0.5
        a = atr_at(c, i)
        if closes[i] > e200[i] and closes[i] < m - sdk * sd and r14[i] < rlo:
            return "LONG", closes[i] - k * a
        if closes[i] < e200[i] and closes[i] > m + sdk * sd and r14[i] > 100 - rlo:
            return "SHORT", closes[i] + k * a
        return None

    def trendpull(i, k=1.5):
        """EMA21 above EMA50 (or below) with the 4h trend agreeing; price dips to
        EMA21 and the bar closes back past it. Stop by ATR, not the swing."""
        t, tr = ctx(i)
        a = atr_at(c, i)
        if tr == 1 and e21[i] > e50[i] and c[i][3] <= e21[i] < closes[i] and closes[i] > closes[i - 1]:
            return "LONG", closes[i] - k * a
        if tr == -1 and e21[i] < e50[i] and c[i][2] >= e21[i] > closes[i] and closes[i] < closes[i - 1]:
            return "SHORT", closes[i] + k * a
        return None

    def mr_loose(i):
        return meanrev(i, sdk=2.0, rlo=35)

    def mr_tight(i):
        return meanrev(i, sdk=3.0, rlo=25)

    def mr_wide_stop(i):
        return meanrev(i, k=2.5)

    def mr_no_trend(i):
        """Mean reversion without the EMA200 direction rule."""
        w = closes[i - 19:i + 1]
        m = sum(w) / 20.0
        sd = (sum((x - m) ** 2 for x in w) / 20.0) ** 0.5
        a = atr_at(c, i)
        if closes[i] < m - 2.5 * sd and r14[i] < 30:
            return "LONG", closes[i] - 1.5 * a
        if closes[i] > m + 2.5 * sd and r14[i] > 70:
            return "SHORT", closes[i] + 1.5 * a
        return None

    return {"breakout": breakout, "meanrev": meanrev, "trendpull": trendpull,
            "mr_loose": mr_loose, "mr_tight": mr_tight, "mr_wide_stop": mr_wide_stop,
            "mr_no_trend": mr_no_trend}


def candidates(data, which, bar, setup):
    out = []
    for ws, d in data.items():
        c, c4h = d[which], d["4h"]
        if len(c) < 260:
            continue
        fns = make_setups(c, c4h, bar)
        f = fns[setup]
        for i in range(210, len(c)):
            r = f(i)
            if not r:
                continue
            side, stop = r
            entry = c[i][4]
            if stop <= 0 or abs(entry - stop) / entry < 0.002:
                continue
            out.append({"pair": ws, "side": side, "i": i, "t": c[i][0] + bar,
                        "entry": entry, "stop": stop, "c": c})
    out.sort(key=lambda x: x["t"])
    return out


def outcome(tr, tp_r, bar, expire):
    c, short = tr["c"], tr["side"] == "SHORT"
    risk = abs(tr["entry"] - tr["stop"])
    tp = tr["entry"] + (-1 if short else 1) * tp_r * risk
    last = None
    for x in c[tr["i"] + 1:]:
        if x[0] - tr["t"] >= expire:
            break
        last = x
        if (x[2] >= tr["stop"]) if short else (x[3] <= tr["stop"]):
            return "loss", -1.0, x[0] + bar
        if (x[3] <= tp) if short else (x[2] >= tp):
            return "win", tp_r, x[0] + bar
    # Expired: value the trade at the close of the last candle inside the expiry
    # window. (Before Dec 16 this used the last candle of the whole data set,
    # which mis-scored expired trades on long histories.)
    if last is not None and last[0] + bar - tr["t"] >= expire:
        r = ((tr["entry"] - last[4]) if short else (last[4] - tr["entry"])) / risk
        return "expired", r, last[0] + bar
    return "open", 0.0, None


def run(cands, name, tp_r, bar, cooldown, expire, cap=2, t_from=None, t_to=None, quiet=False):
    last, trades = {}, []
    for c in cands:
        if t_from is not None and c["t"] < t_from:
            continue
        if t_to is not None and c["t"] >= t_to:
            continue
        key = (c["pair"], c["side"])
        if c["t"] - last.get(key, -1e18) < cooldown:
            continue
        if cap:
            live = [x for x in trades if x["side"] == c["side"]
                    and (x["closed"] is None or x["closed"] > c["t"])]
            if len(live) >= cap:
                continue
        res, r, closed = outcome(c, tp_r, bar, expire)
        rp = abs(c["entry"] - c["stop"]) / c["entry"]
        net = (r - 2 * FEE / rp) if res != "open" else 0.0
        trades.append(dict(c, res=res, r=r, net=net, closed=closed))
        last[key] = c["t"]
    done = [x for x in trades if x["res"] != "open"]
    w = sum(x["res"] == "win" for x in done)
    l = sum(x["res"] == "loss" for x in done)
    net = sum(x["net"] for x in done)
    eq = peak = dd = 0.0
    for x in sorted(done, key=lambda x: x["closed"]):
        eq += x["net"]
        peak = max(peak, eq)
        dd = min(dd, eq - peak)
    be = 100.0 / (1 + tp_r)
    if not quiet:
        print("%-38s trades %3d  W %3d  L %3d  win %3.0f%% (need %2.0f%%)  net %+6.1fR  drawdown %+5.1fR"
              % (name, len(done), w, l, 100.0 * w / (w + l) if (w + l) else 0, be, net, dd))
    return net


def main():
    pairs = B.resolve_pairs()
    print("[info] %d pairs" % len(pairs))
    data = {}
    for ws, key in pairs:
        try:
            d = {}
            for name, iv in (("15m", 15), ("1h", 60), ("4h", 240)):
                d[name] = S.ohlc(key, iv)[:-1] if name != "4h" else S.ohlc(key, iv)
                time.sleep(1.1)
            data[ws] = d
        except Exception as e:
            print("[warn] %s: %s" % (ws, e))
            time.sleep(2)

    import os
    if os.environ.get("MR_ONLY"):
        mr_main(data)
        return
    for which, bar, cool, exp in (("1h", 3600, 12 * 3600, 96 * 3600),
                                  ("15m", 900, 6 * 3600, 48 * 3600)):
        any_c = next(iter(data.values()))[which]
        print("\n=== %s candles, about %.1f days replayed, max 2 open per side ==="
              % (which, (any_c[-1][0] - any_c[210][0]) / 86400.0))
        for setup in ("breakout", "meanrev", "trendpull"):
            cands = candidates(data, which, bar, setup)
            if not cands:
                print("%s: no signals" % setup)
                continue
            mid = (cands[0]["t"] + cands[-1]["t"]) / 2
            for tp in (1.0, 1.5, 2.0, 3.0):
                nm = "%s %s TP %.1fR" % (which, setup, tp)
                run(cands, nm, tp, bar, cool, exp)
                a = run(cands, "", tp, bar, cool, exp, t_to=mid, quiet=True)
                b = run(cands, "", tp, bar, cool, exp, t_from=mid, quiet=True)
                print("%38s first half %+6.1fR   second half %+6.1fR" % ("", a, b))
        if which == "15m":
            # old pullback setup on the same footing, for comparison
            cands = []
            for ws, d in data.items():
                c, c4h = d["15m"], d["4h"]
                for i in range(210, len(c)):
                    win = c[i - 199:i + 1]
                    t = win[-1][0] + 900
                    s = S.evaluate(ws, win, B.four_h_at(c4h, t, win[-1][4]))
                    if s:
                        cands.append({"pair": ws, "side": s["side"], "i": i, "t": t,
                                      "entry": s["entry"], "stop": s["invalid"], "c": c})
            cands.sort(key=lambda x: x["t"])
            run(cands, "15m old pullback (v2 cap) TP 1.5R", 1.5, 900, cool, exp)



def mr_main(data):
    """Stress test of mean reversion: other settings, no cap, and 4h history."""
    for which, bar, cool, exp in (("4h", 14400, 24 * 3600, 10 * 86400),
                                  ("1h", 3600, 12 * 3600, 96 * 3600),
                                  ("15m", 900, 6 * 3600, 48 * 3600)):
        any_c = next(iter(data.values()))[which]
        print("\n=== mean reversion on %s candles, about %.1f days replayed ==="
              % (which, (any_c[-1][0] - any_c[210][0]) / 86400.0))
        for setup in ("meanrev", "mr_loose", "mr_tight", "mr_wide_stop", "mr_no_trend"):
            cands = candidates(data, which, bar, setup)
            if not cands:
                print("%s %s: no signals" % (which, setup))
                continue
            mid = (cands[0]["t"] + cands[-1]["t"]) / 2
            for tp, cap in ((1.5, 2), (2.0, 2), (2.0, None)):
                nm = "%s %s TP %.1fR %s" % (which, setup, tp, "cap 2" if cap else "no cap")
                run(cands, nm, tp, bar, cool, exp, cap=cap)
                a = run(cands, "", tp, bar, cool, exp, cap=cap, t_to=mid, quiet=True)
                b = run(cands, "", tp, bar, cool, exp, cap=cap, t_from=mid, quiet=True)
                print("%38s first half %+6.1fR   second half %+6.1fR" % ("", a, b))


if __name__ == "__main__":
    main()
