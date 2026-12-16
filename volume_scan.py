#!/usr/bin/env python3
"""One-off, read-only volume scan. For every coin in PAIRS: how big the last
closed 15m candle's volume is against the 20 candles before it, the price move
on that candle, and where the 4h trend points. Prints a ranked list. No alerts,
no trades, public data only."""
import time
import scanner as S
import backtest as B

rows = []
for ws, key in B.resolve_pairs():
    try:
        c = S.ohlc(key, 15)[:-1]
        time.sleep(1.1)
        h = S.ohlc(key, 240)
        time.sleep(1.1)
    except Exception as e:
        print("[warn] %s: %s" % (ws, e))
        continue
    if len(c) < 30:
        continue
    for back in (1, 2, 3):                 # last three closed candles
        x = c[-back]
        prev = [y[6] for y in c[-back - 20:-back]]
        avg = sum(prev) / 20.0
        if avg <= 0:
            continue
        ratio = x[6] / avg
        move = 100.0 * (x[4] - x[1]) / x[1]
        rng = x[2] - x[3]
        pos = (x[4] - x[3]) / rng if rng > 0 else 0.5
        tr = {1: "up", -1: "down", 0: "flat"}[S.trend_4h(h)]
        rows.append((ratio, ws.replace("XBT/", "BTC/").replace("XDG/", "DOGE/"), back,
                     time.strftime("%H:%M", time.gmtime(x[0] + 900)), move, pos, tr,
                     x[6] * x[4]))
rows.sort(reverse=True)
print("\nRANKED: volume vs 20-candle average, last 3 closed 15m candles (close time UTC)")
for r in rows[:30]:
    print("%-11s %5.1fx  candle closed %s  move %+5.2f%%  closed at %3.0f%% of its range  4h trend %-4s  $%s traded"
          % (r[1], r[0], r[3], r[4], 100 * r[5], r[6], "{:,.0f}".format(r[7])))
btc = [r for r in rows if r[1].startswith("BTC/")]
print("\nBTC:")
for r in sorted(btc, key=lambda r: r[2]):
    print("%-11s %5.1fx  candle closed %s  move %+5.2f%%  closed at %3.0f%% of its range  4h trend %s"
          % (r[1], r[0], r[3], r[4], 100 * r[5], r[6]))
