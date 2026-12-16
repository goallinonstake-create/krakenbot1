#!/usr/bin/env python3
"""
Replay the last ~7 days of Kraken 15m candles and score the scanner's signals
under the old rules and a few new rule sets. Public market data only, no keys.

Run: python backtest.py   (PAIRS env var = same coin list the scanner uses)
Prints one line per rule set: trades, wins, losses, win rate, net R after fees,
worst losing streak and worst drawdown in R.
"""
import os
import sys
import time

import scanner as S

COOLDOWN = 6 * 3600
EXPIRE = 48 * 3600
BAR = 900


def atr(c, n=14):
    trs = []
    for i in range(1, len(c)):
        h, l, pc = c[i][2], c[i][3], c[i - 1][4]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    if len(trs) < n:
        return 0
    return sum(trs[-n:]) / n


def resolve_pairs():
    assets = S.get(S.KRAKEN + "/AssetPairs")
    byws = {v.get("wsname", ""): k for k, v in assets.items()
            if v.get("status", "online") == "online"}
    alias = {"BTC/USD": "XBT/USD", "DOGE/USD": "XDG/USD"}
    out = []
    for w in S.PAIRS_OVERRIDE:
        w = w.upper()
        if "/" not in w:
            w += "/USD"
        w = alias.get(w, w)
        if w in byws:
            out.append((w, byws[w]))
    return out


def fetch(pairs):
    data = {}
    for ws, key in pairs:
        try:
            c15 = S.ohlc(key, 15)[:-1]
            time.sleep(1.1)
            c4h = S.ohlc(key, 240)
            time.sleep(1.1)
            data[ws] = (c15, c4h)
        except Exception as e:
            print("[warn] %s: %s" % (ws, e))
            time.sleep(2)
    return data


def four_h_at(c4h, t, price):
    """4h candles as the live scanner sees them at time t: closed ones plus the
    one still forming, whose close is the latest price."""
    rows = [c for c in c4h if c[0] <= t - 1]
    if not rows:
        return []
    last = list(rows[-1])
    if last[0] + 14400 > t:          # still forming at t
        last[4] = price
        rows = rows[:-1] + [last]
    return rows


def candidates(data):
    """Every raw signal the old rules would fire, with extra facts for filters."""
    out = []
    for ws, (c15, c4h) in data.items():
        for i in range(200, len(c15)):
            win = c15[i - 199:i + 1]
            t = win[-1][0] + BAR            # signal time = candle close
            price = win[-1][4]
            h4 = four_h_at(c4h, t, price)
            s = S.evaluate(ws, win, h4)
            if not s:
                continue
            e50 = S.ema([c[4] for c in h4], 50)[-1]
            out.append({
                "pair": ws, "side": s["side"], "t": t, "i": i,
                "entry": s["entry"], "swing": s["invalid"],
                "atr": atr(win), "ext": (price - e50) / price,
            })
    out.sort(key=lambda x: x["t"])
    return out


def btc_change(data, t, hours=24):
    btc = data.get("XBT/USD")
    if not btc:
        return 0.0
    c = [x for x in btc[0] if x[0] + BAR <= t]
    if len(c) < hours * 4 + 1:
        return 0.0
    return (c[-1][4] - c[-1 - hours * 4][4]) / c[-1 - hours * 4][4]


_BT = {}


def btc_trend(data, t):
    if t in _BT:
        return _BT[t]
    btc = data.get("XBT/USD")
    v = 0
    if btc:
        c = [x for x in btc[0] if x[0] + BAR <= t]
        if c:
            v = S.trend_4h(four_h_at(btc[1], t, c[-1][4]))
    _BT[t] = v
    return v


def outcome(data, tr, tp_r=1.5):
    c15 = data[tr["pair"]][0]
    short = tr["side"] == "SHORT"
    risk = abs(tr["entry"] - tr["stop"])
    tp1 = tr["entry"] + (-1 if short else 1) * tp_r * risk
    last = None
    for c in c15[tr["i"] + 1:]:
        if c[0] - tr["t"] >= EXPIRE:
            break
        last = c
        hi, lo = c[2], c[3]
        if (hi >= tr["stop"]) if short else (lo <= tr["stop"]):
            return "loss", -1.0, c[0] + BAR
        if (lo <= tp1) if short else (hi >= tp1):
            return "win", tp_r, c[0] + BAR
    # value an expired trade at the last candle inside the expiry window
    if last is not None and last[0] + BAR - tr["t"] >= EXPIRE:
        r = ((tr["entry"] - last[4]) if short else (last[4] - tr["entry"])) / risk
        return "expired", r, last[0] + BAR
    return "open", 0.0, None


def run(data, cands, name, btc_limit=None, cap=None, atr_mult=None, max_ext=None,
        btc_align=False, tp_r=1.5, t_from=None, t_to=None):
    last_alert = {}
    trades = []
    for c in cands:
        if t_from is not None and c["t"] < t_from:
            continue
        if t_to is not None and c["t"] >= t_to:
            continue
        key = (c["pair"], c["side"])
        if c["t"] - last_alert.get(key, -1e18) < COOLDOWN:
            continue
        if btc_limit is not None:
            ch = btc_change(data, c["t"])
            if c["side"] == "SHORT" and ch <= -btc_limit:
                continue
            if c["side"] == "LONG" and ch >= btc_limit:
                continue
        if btc_align and not c["pair"].startswith("XBT/"):
            bt = btc_trend(data, c["t"])
            if bt != (1 if c["side"] == "LONG" else -1):
                continue
        if max_ext is not None and abs(c["ext"]) > max_ext:
            continue
        if cap is not None:
            live = [x for x in trades if x["side"] == c["side"]
                    and (x["closed"] is None or x["closed"] > c["t"])]
            if len(live) >= cap:
                continue
        stop = c["swing"]
        if atr_mult:
            d = max(abs(c["entry"] - c["swing"]), atr_mult * c["atr"])
            stop = c["entry"] + d if c["side"] == "SHORT" else c["entry"] - d
        tr = dict(c, stop=stop)
        res, r, closed = outcome(data, tr, tp_r)
        risk_pct = abs(tr["entry"] - stop) / tr["entry"]
        fee_r = 2 * S.FEE_RATE / risk_pct if risk_pct else 0
        tr.update(res=res, r=r, net=(r - fee_r) if res != "open" else 0.0, closed=closed)
        trades.append(tr)
        last_alert[key] = c["t"]

    done = [x for x in trades if x["res"] != "open"]
    w = sum(1 for x in done if x["res"] == "win")
    l = sum(1 for x in done if x["res"] == "loss")
    net = sum(x["net"] for x in done)
    eq = peak = dd = 0.0
    streak = worst = 0
    for x in sorted(done, key=lambda x: x["closed"]):
        eq += x["net"]
        peak = max(peak, eq)
        dd = min(dd, eq - peak)
        streak = streak + 1 if x["res"] == "loss" else 0
        worst = max(worst, streak)
    sides = {}
    for x in done:
        s = sides.setdefault(x["side"], [0, 0, 0.0])
        s[0] += x["res"] == "win"
        s[1] += x["res"] == "loss"
        s[2] += x["net"]
    rate = 100.0 * w / (w + l) if (w + l) else 0
    print("%-34s trades %3d  W %3d  L %3d  win %3.0f%%  net %+6.1fR  "
          "worst streak %2d  worst drawdown %+5.1fR  | %s"
          % (name, len(done), w, l, rate, net, worst, dd,
             "  ".join("%s %dW/%dL %+.1fR" % (k, v[0], v[1], v[2]) for k, v in sorted(sides.items()))))
    return trades


def main():
    pairs = resolve_pairs()
    print("[info] backtest on %d pairs" % len(pairs))
    data = fetch(pairs)
    btc = data.get("XBT/USD")
    if btc:
        span = (btc[0][-1][0] - btc[0][200][0]) / 86400.0
        print("[info] replay window about %.1f days of 15m candles" % span)
    cands = candidates(data)
    print("[info] %d raw signals before cooldown and filters" % len(cands))
    print("Breakeven win rate at 1.5R is 40%, a bit higher after fees.")
    run(data, cands, "A old rules")
    run(data, cands, "C max 2 open per side", cap=2)
    run(data, cands, "F = BTC 4% filter + max 2", btc_limit=0.04, cap=2)
    run(data, cands, "K max 1 open per side", cap=1)
    run(data, cands, "L BTC 4h trend agrees", btc_align=True)
    run(data, cands, "M = L + max 2", btc_align=True, cap=2)
    run(data, cands, "N = F + BTC trend agrees", btc_limit=0.04, cap=2, btc_align=True)
    run(data, cands, "O = F with TP at 1R", btc_limit=0.04, cap=2, tp_r=1.0)
    run(data, cands, "P = F with TP at 2R", btc_limit=0.04, cap=2, tp_r=2.0)
    run(data, cands, "Q = N with stop >= 2x ATR", btc_limit=0.04, cap=2, btc_align=True, atr_mult=2.0)
    if cands:
        mid = (cands[0]["t"] + cands[-1]["t"]) / 2
        print("Same rules, first half of the week vs second half:")
        for nm, kw in (("A old", {}), ("F", dict(btc_limit=0.04, cap=2)),
                       ("M", dict(btc_align=True, cap=2)),
                       ("N", dict(btc_limit=0.04, cap=2, btc_align=True))):
            run(data, cands, nm + " first half", t_to=mid, **kw)
            run(data, cands, nm + " second half", t_from=mid, **kw)

if __name__ == "__main__":
    main()
