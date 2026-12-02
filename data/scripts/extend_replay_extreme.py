"""Extend the `extreme` replay path past the crash, from data already in the repo.

Why this exists
---------------
`compute_calibration_targets.extract_replay_paths` builds each replay path with
a hardcoded `[:600]`, and for the extreme regime it starts at 12:00 on
2025-10-10. The worst minute of BTC's 10 October deleveraging lands at minute
559 of that window, so the stored path stops about 40 minutes after it.

That is the wrong 40 minutes to be missing. A cascade's SECOND round -- the
accounts put under water by the first round of forced selling -- happens in the
minutes after the worst tick, so the window was long enough to see the trigger
and too short to measure the consequence.

Lowering `replay_offset` does not help, which is worth stating because it looks
like it should: the offset decides where in the stored path a run begins, so it
buys pre-crash calm and leaves the post-crash minutes exactly as scarce.
The only fix is more data.

There was no need to download any. `data/reference/` already holds 1-minute
bars through 2025-10-13, so the aftermath was in the repository the whole time;
only the `[:600]` slice hid it. This script rewrites the `extreme` entry of
`data/processed/replay_prices.json` with a window long enough to hold the
cascade and its aftermath, and leaves `normal` and `stress` untouched.

    python data/scripts/extend_replay_extreme.py            # 1440 minutes
    python data/scripts/extend_replay_extreme.py --minutes 2880

Re-running is safe: it rebuilds the entry from the reference CSV each time.
"""

import argparse
import csv
import json
import math
import os

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.normpath(os.path.join(HERE, ".."))
REFERENCE = os.path.join(DATA, "reference", "binance_aggTrades_BTCUSDT_1min.csv")
REPLAY = os.path.join(DATA, "processed", "replay_prices.json")

START = "2025-10-10 12:00:00"      # unchanged from extract_replay_paths
DEFAULT_MINUTES = 1440             # 24h: crash at ~minute 559, ~880 after it


def load_prices(start_ts: str, minutes: int) -> list:
    with open(REFERENCE, newline="") as handle:
        rows = sorted(csv.DictReader(handle), key=lambda r: r["ts_utc"])
    out, started = [], False
    for row in rows:
        if not started:
            if row["ts_utc"] < start_ts:
                continue
            started = True
        out.append((row["ts_utc"], float(row["close"])))
        if len(out) >= minutes:
            break
    return out


def worst_minute(prices: list) -> tuple:
    returns = [prices[i] / prices[i - 1] - 1.0 for i in range(1, len(prices))]
    worst = min(range(len(returns)), key=lambda i: returns[i])
    return worst + 1, returns[worst]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--minutes", type=int, default=DEFAULT_MINUTES)
    parser.add_argument("--start", default=START)
    args = parser.parse_args()

    rows = load_prices(args.start, args.minutes)
    if len(rows) < args.minutes:
        raise SystemExit(
            f"only {len(rows)} minutes available from {args.start}; the reference "
            f"CSV does not reach {args.minutes}. Download more days first.")
    stamps = [ts for ts, _ in rows]
    prices = [price for _, price in rows]

    # A gap would make "minute i" mean different things in different places.
    gaps = [stamps[i] for i in range(1, len(stamps))
            if (_minutes_between(stamps[i - 1], stamps[i])) != 1]
    if gaps:
        raise SystemExit(f"the window has {len(gaps)} gaps, first at {gaps[0]}")

    with open(REPLAY) as handle:
        paths = json.load(handle)
    before = paths.get("extreme", {})
    old_n = before.get("n_steps")
    if old_n:
        old_worst, _ = worst_minute(before["prices"])
        print(f"before: {old_n} minutes, worst at {old_worst}, "
              f"{old_n - 1 - old_worst} minutes after it")

    step, ret = worst_minute(prices)
    paths["extreme"] = {
        "date": args.start[:10],
        "start_utc": stamps[0],
        "end_utc": stamps[-1],
        "n_steps": len(prices),
        "start_price": prices[0],
        "end_price": prices[-1],
        "worst_minute": step,
        "worst_minute_return": ret,
        "minutes_after_worst": len(prices) - 1 - step,
        "source": os.path.relpath(REFERENCE, DATA),
        "prices": prices,
    }
    with open(REPLAY, "w") as handle:
        json.dump(paths, handle, indent=2)

    drawdown = min(prices) / max(prices[:max(1, step)]) - 1.0
    print(f"after:  {len(prices)} minutes, worst at {step} ({ret:+.2%}), "
          f"{len(prices) - 1 - step} minutes after it")
    print(f"        {stamps[0]} -> {stamps[-1]}, peak-to-trough {drawdown:+.2%}")
    print(f"wrote {REPLAY} (normal and stress untouched)")


def _minutes_between(a: str, b: str) -> int:
    from datetime import datetime
    fmt = "%Y-%m-%d %H:%M:%S"
    return round((datetime.strptime(b, fmt) - datetime.strptime(a, fmt)).total_seconds() / 60)


if __name__ == "__main__":
    main()
