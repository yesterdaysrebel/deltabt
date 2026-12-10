"""Owner 2026-12-10: "run backtests with wallet topped up, 15% margin, 5-7 leverage" (after "my target per trade is
200$"; wallet $3,311.91 + a planned $1,000 deposit = $4,312).

The live spike rule as it runs (resting sell 5% above the 00:02 close, stop 10% above, 10% trail from the fill on
finished 1m lows, ladder 50% at -5% / 25% at -10%, rest trails, out after 24 h; the bot's day rules: one trade a day,
first fill wins, no orders on a day that starts with a position open) at:
  now     10% margin x 5x   (what runs today, on the topped-up wallet)
  15% x 5 / 15% x 6 / 15% x 7
Position = margin x balance / (1 / leverage + 0.0012), as live/spike_live.spike_size. The trade itself (entry, exits,
% result) is the same in every cell: margin and leverage change only the SIZE and how far away liquidation is.
Liquidation: extra margin of 25/49 of the trade margin as live, so the margin behind a position is (1 + 25/49) /
leverage of it, and liquidation sits about that less 3.2% above the entry (5x ~+27%, 6x ~+22%, 7x ~+18.4%). A loss is
capped at the margin; "liq touched" counts trades whose stop minute traded at or above the liquidation price, and the
"worst case" line books every one of them as a full liquidation of what was still open.

History: out/careful/picks.csv (2025-01-15 .. 2026-11-14), Delta's own 1m candles re-fetched (the frozen
dataset.npz is gitignored and was lost with the container). STRICT / LENIENT fills as scripts/spike_ladder.py, whose
loop this file repeats in plain Python (no numpy in this container); the PARITY line must reproduce
out/careful/spike_ladder.txt row "L6" (369 trades, win 66%, +$12.2 / +$16.7 a trade on a $1,439 position).
Live: the account's own 14 closed trades under these rules (2026-11-20 .. 12-10), each real result rescaled to the
cell's size. Fees: maker in, maker on each step, taker on the rest. Funding not counted.

    python3 scripts/spike_topup.py      # -> out/careful/spike_topup.txt   (run from the repo root)
"""
import csv
import json
import random
import statistics
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

API = "https://api.india.delta.exchange/v2/history/candles"
OUT = Path("out/careful")
CACHE = OUT / "candles"
N = 2881
MAKER, TAKER = 0.000212, 0.000531
STOP, TRAIL, MINS = 0.10, 0.10, 1440
STEPS = ((0.05, 0.50), (0.10, 0.25))
FEE_RESERVE = 0.0012
EXTRA = 25 / 49
MM = 0.032
FLOOR = 1000.0
WALLET = 3311.91 + 1000.0
CELLS = (("now 10% x 5", 0.10, 5), ("15% x 5", 0.15, 5), ("15% x 6", 0.15, 6), ("15% x 7", 0.15, 7))
LIMITS = json.load(open("out/delta_margin/product_limits_live_all.json"))
#: fade_live_positions, read 2026-12-10 18:2x UTC: (symbol, contracts, contract value, entry, pnl after fees, balance before)
LIVE = (("IRYSUSD", 575, 100.0, 0.02413, 72.27, 2792), ("EVAAUSD", 222, 1.0, 6.4063, 26.59, 2865),
        ("SKYAIUSD", 3568, 10.0, 0.04027, 74.84, 2891), ("LISTAUSD", 1280, 10.0, 0.11515, 89.39, 2966),
        ("BTWUSD", 122, 10.0, 1.2376, -121.99, 3056), ("BTWUSD", 91, 10.0, 1.5908, 87.08, 2934),
        ("RIVERUSD", 1777, 1.0, 0.845, 30.20, 3022), ("BTWUSD", 61, 10.0, 2.4494, 8.46, 3052),
        ("STRKUSD", 170, 100.0, 0.03633, 55.36, 3061), ("BTWUSD", 51, 10.0, 2.9789, 11.11, 3116),
        ("STRKUSD", 237, 100.0, 0.06539, 107.80, 3127), ("SKYAIUSD", 4083, 10.0, 0.03937, 79.93, 3235),
        ("EDENUSD", 1820, 10.0, 0.09052, -94.49, 3315), ("SKYAIUSD", 3223, 10.0, 0.04965, 91.44, 3220))


def get(url):
    for attempt in range(5):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "deltabt-research"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r).get("result") or []
        except Exception:                                            # noqa: BLE001
            time.sleep(2 + 3 * attempt)
    raise RuntimeError(f"fetch failed {url}")


def candles(sym, t0):
    f = CACHE / f"{sym}_{t0}.json"
    if not f.exists():
        f.write_text(json.dumps(get(f"{API}?resolution=1m&symbol={sym}&start={t0}&end={t0 + 2 * 86400}")))
        time.sleep(0.15)
    return json.loads(f.read_text())


def prev_close(sym, t0):
    f = CACHE / f"{sym}_{t0}_prev.json"
    if not f.exists():
        f.write_text(json.dumps(get(f"{API}?resolution=1m&symbol={sym}&start={t0 - 3600}&end={t0 - 60}")))
        time.sleep(0.15)
    rows = sorted((c for c in json.loads(f.read_text()) if int(c["time"]) < t0), key=lambda c: c["time"])
    return float(rows[-1]["close"]) if rows else None


def series(sym, t0):
    """-> (H, L, Cl, minutes traded): None where no trade; Cl forward-filled, and a pick with no trade in minutes 0-2
    gets the previous day's last close carried in (careful_dataset.py + careful_dataset_prevclose.py)."""
    H, L, Cl = [None] * N, [None] * N, [None] * N
    for c in candles(sym, t0):
        k = (int(c["time"]) - t0) // 60
        if 0 <= k < N:
            H[k], L[k], Cl[k] = float(c["high"]), float(c["low"]), float(c["close"])
    have = sum(x is not None for x in Cl)
    if have and Cl[2] is None and Cl[1] is None and Cl[0] is None:
        pc = prev_close(sym, t0)
        if pc is not None:
            first = next(i for i, x in enumerate(Cl) if x is not None)
            for i in range(first):
                Cl[i] = pc
    last = None
    for i in range(N):
        if Cl[i] is None:
            Cl[i] = last
        last = Cl[i]
    return H, L, Cl, have


def trade(H, L, Cl, strict):
    """scripts/spike_ladder.py `loop` on its "live" entry, L6, no break-even. -> None (no fill) or
    dict(k, j, ret, fee, booked, rem, top): `rem` of the position was closed by the stop in a minute whose high was
    `top` x the entry (rem 0: no stop)."""
    if Cl[2] is None:
        return None
    e = Cl[2] * 1.05
    k = next((i for i in range(3, 1440) if H[i] is not None and H[i] >= e * 1.0005), None)
    if k is None:
        return None
    sp = e * (1 + STOP)
    last = min(N - 1, k + MINS)
    s = 0.999 if strict else 1.0

    def stopped(j):
        return -((max(sp, Cl[j]) * 1.001 if strict else sp) / e - 1)
    if H[k] >= sp:
        return dict(k=k, j=k, ret=stopped(k), fee=MAKER + TAKER, booked=0.0, rem=1.0, top=H[k] / e)
    rem, res, fee, done, low = 1.0, 0.0, MAKER, [False] * len(STEPS), float("inf")
    for j in range(k + 1, last + 1):
        if H[j] is None:
            continue
        hs = H[j] >= sp
        hit = [i for i, (lv, fr) in enumerate(STEPS) if not done[i] and L[j] <= e * (1 - lv) * s]
        if hs and (strict or not hit):
            return dict(k=k, j=j, ret=res + rem * stopped(j), fee=fee + rem * TAKER, booked=res, rem=rem, top=H[j] / e)
        for i in hit:
            done[i] = True
            res += STEPS[i][1] * STEPS[i][0]
            fee += STEPS[i][1] * MAKER
            rem -= STEPS[i][1]
        if hs:
            return dict(k=k, j=j, ret=res + rem * stopped(j), fee=fee + rem * TAKER, booked=res, rem=rem, top=H[j] / e)
        low = min(low, L[j])
        sp = min(sp, low * (1 + TRAIL))
    x = Cl[last]
    return dict(k=k, j=last, ret=res + rem * -((x * 1.0005 if strict else x) / e - 1), fee=fee + rem * TAKER,
                booked=res, rem=0.0, top=0.0)


def live_select(rows):
    """the bot's day rules: no orders if a position is open at 00:00; the day's first fill wins (ties by rank)"""
    keep, open_until, seen = [], -1, set()
    for r in sorted(rows, key=lambda r: (r["t0"], r["k"], r["rank"])):
        if r["t0"] in seen or open_until >= r["t0"]:
            continue
        seen.add(r["t0"])
        keep.append(r)
        open_until = r["t0"] + 60 * r["j"]
    return keep


def liq(lev):
    """(loss of a liquidated position as a share of it, how far above the entry liquidation sits)"""
    loss = (1 + EXTRA) / lev
    return loss, loss - MM


def rets(taken, lev, worst=False):
    """per trade: (result, fee) as shares of the position, at this leverage's liquidation"""
    loss, up = liq(lev)
    out = []
    for r in taken:
        x = max(r["ret"], -loss)
        if worst and r["rem"] > 0 and r["top"] >= 1 + up:
            x = max(r["booked"] - r["rem"] * loss, -loss)
        out.append((x, r["fee"]))
    return out


def notional(bal, m, lev, sym=None):
    n = m * bal / (1.0 / lev + FEE_RESERVE)
    cap = LIMITS.get(sym, {}).get("max_lev_notional") if sym else None
    return min(n, cap) if cap else n


def path(net, m, lev, syms=None, start=WALLET):
    """compounding account: -> (end, lowest, worst fall, index of the first trade that left it under the floor)"""
    bal, peak, mdd, lo, under = start, start, 0.0, start, None
    for i, x in enumerate(net):
        if bal < FLOOR:
            under = i if under is None else under
            break                                          # STOPPED: no entries under the floor
        bal += notional(bal, m, lev, syms[i] if syms else None) * x
        peak, lo = max(peak, bal), min(lo, bal)
        mdd = max(mdd, 1 - bal / peak)
    if under is None and bal < FLOOR:
        under = len(net)
    return bal, lo, mdd, under


def q(xs, p):
    xs = sorted(xs)
    i = p * (len(xs) - 1)
    a = int(i)
    return xs[a] + (xs[min(a + 1, len(xs) - 1)] - xs[a]) * (i - a)


def per_trade(usd):
    w = [u for u in usd if u > 0]
    l = [u for u in usd if u <= 0]
    cum = peak = dd = 0.0
    for u in usd:
        cum += u
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    return (f"{len(usd):3d} tr  win {100 * len(w) / len(usd):3.0f}%  avg win ${statistics.mean(w):+5.0f}  avg loss "
            f"${statistics.mean(l) if l else 0:+5.0f}  per trade ${statistics.mean(usd):+6.1f}  worst run ${-dd:,.0f}")


def main():
    CACHE.mkdir(parents=True, exist_ok=True)
    P = list(csv.DictReader(open(OUT / "picks.csv")))
    key = [(p["symbol"], int(datetime.strptime(p["day"], "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())) for p in P]
    with ThreadPoolExecutor(3) as ex:                                 # fill the cache; the pass below reads it
        for i, _ in enumerate(ex.map(lambda a: candles(*a) and None, key)):
            if i % 100 == 0:
                print(f"  candles {i}/{len(P)}", file=sys.stderr, flush=True)
    fills = {"STRICT": [], "LENIENT": []}
    used = differ = 0
    for p, (sym, t0) in zip(P, key):
        H, L, Cl, have = series(sym, t0)
        differ += have != int(p["minutes"])
        if have == 0 or Cl[2] is None:
            continue
        used += 1
        for f in fills:
            t = trade(H, L, Cl, f == "STRICT")
            if t:
                fills[f].append(dict(t, t0=t0, rank=int(p["rank"]), sym=sym, year=p["day"][:4]))
    out = [__doc__.split("\n\n")[0], "",
           f"picks {len(P)}, with a price at 00:02 {used}; traded-minute count differs from picks.csv on {differ} picks", ""]
    w = out.append
    rng = random.Random(20261210)
    for f, rows in fills.items():
        taken = live_select(rows)
        syms = [r["sym"] for r in taken]
        par = [1439.0 * x for x, _ in rets(taken, 5)]
        w(f"===== {f}: {len(rows)} fills, {len(taken)} taken under the bot's day rules")
        w(f"  PARITY with spike_ladder.txt L6 ($1,439 position, before fees): {per_trade(par)}  total ${sum(par):+,.0f}")
        for nm, m, lev in CELLS:
            loss, up = liq(lev)
            n0 = notional(WALLET, m, lev)
            rr = rets(taken, lev)
            net = [x - fee for x, fee in rr]
            usd = [n0 * x for x in net]
            wc = [n0 * (x - fee) for x, fee in rets(taken, lev, worst=True)]
            touched = sum(1 for r in taken if r["rem"] > 0 and r["top"] >= 1 + up)
            yr = "  ".join(f"{y} ${statistics.mean([u for u, r in zip(usd, taken) if r['year'] == y]):+.1f}" for y in ("2025", "2026"))
            w(f"  {nm}: position ${n0:,.0f} ({n0 / WALLET:.2f}x the wallet), full 10% stop ${-0.1 * n0:,.0f} "
              f"({100 * 0.1 * n0 / WALLET:.1f}% of it), liquidation ~+{100 * up:.1f}%")
            w(f"      fixed size, after fees: {per_trade(usd)}  [{yr}]")
            w(f"      wins of $200 or more: {100 * sum(u >= 200 for u in usd) / len(usd):.0f}% of trades; best ${max(usd):+,.0f}, "
              f"worst ${min(usd):+,.0f}; median win ${statistics.median([u for u in usd if u > 0]):+,.0f}, "
              f"median loss ${statistics.median([u for u in usd if u <= 0]):+,.0f}")
            w(f"      liq touched in {touched} trades; worst case (each a full liquidation): per trade ${statistics.mean(wc):+.1f}, "
              f"worst ${min(wc):+,.0f}")
            end, lo, mdd, under = path(net, m, lev, syms)
            sh = [path(rng.sample(net, len(net)), m, lev) for _ in range(5000)]
            falls = [x[2] for x in sh]
            w(f"      compounding from ${WALLET:,.0f}, actual order: ends ${end:,.0f}, lowest ${lo:,.0f}, worst fall {100 * mdd:.0f}%"
              + (f", UNDER ${FLOOR:,.0f} at trade {under}" if under is not None else f", never under ${FLOOR:,.0f}")
              + f" | 5,000 random orders: worst fall median {100 * statistics.median(falls):.0f}%, 1-in-10 bad luck "
              f"{100 * q(falls, 0.9):.0f}%, under ${FLOOR:,.0f} in {100 * sum(x[3] is not None for x in sh) / len(sh):.0f}%")
            nxt = [path(rng.sample(net, 30), m, lev)[0] - WALLET for _ in range(5000)]
            w(f"      the next 30 trades (5,000 draws of 30 from this history): 1-in-10 bad ${q(nxt, 0.1):+,.0f}, middle "
              f"${q(nxt, 0.5):+,.0f}, 1-in-10 good ${q(nxt, 0.9):+,.0f}; ends down in {100 * sum(x < 0 for x in nxt) / len(nxt):.0f}%")
        w("")
    w("===== LIVE: the account's 14 closed trades under these rules, 2026-11-20 .. 12-10, real results rescaled")
    # a trade Delta sized well under 10% x 5x of the balance (STRKUSD 12-04: $618 of ~$1,520) keeps its real size
    real = [(pnl / (c * cv * e), c * cv * e if c * cv * e < 0.8 * notional(bal, 0.10, 5) else None) for _, c, cv, e, pnl, bal in LIVE]
    for nm, m, lev in CELLS:
        n0 = notional(WALLET, m, lev)
        usd = [(held or n0) * x for x, held in real]
        w(f"  {nm}: position ${n0:,.0f}: {per_trade(usd)}  total ${sum(usd):+,.0f}; wins of $200 or more: "
          f"{sum(u >= 200 for u in usd)} of {len(usd)}; best ${max(usd):+,.0f}, worst ${min(usd):+,.0f}")
    txt = "\n".join(out)
    print(txt)
    (OUT / "spike_topup.txt").write_text(txt + "\n")


if __name__ == "__main__":
    main()
