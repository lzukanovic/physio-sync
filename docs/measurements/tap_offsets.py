"""Tap offsets between BITalino and Tobii, and what they say about the BITalino start time.

    python docs/measurements/tap_offsets.py DATA_ROOT TAKE [TAKE ...]

In each take the PPG clip was tapped on the glasses frame, five times after each of two cues. A tap
is a step in the accelerometer; the offset is when the PPG first reaches 0, relative to that step
(negative: PPG first). Tobii is placed on host time with its time events (ADR 0018), BITalino with

    lower bound   t = t_start + nSeq / f                       as written
    upper bound   t + min(arrival_ts - t)                      over the first WINDOW_S of arrivals

Standard library only. Reads the takes, writes nothing.
"""

import gzip
import json
import random
import statistics as st
import sys
from itertools import pairwise
from pathlib import Path

WINDOW_S = 60.0  # fixed, so the bound does not depend on take length or clock drift
STEP_ON = 1.0  # m/s2 between two samples on any axis: a candidate starts here
STEP_PEAK = 3.0  # m/s2: largest step a candidate must reach to count as a tap
MERGE_S = 0.5  # steps closer than this are one candidate
PPG_ZERO = 5  # raw A1 value at or below which the PPG counts as 0
MATCH_S = 0.150  # the PPG must reach 0 within this of the step
CUED = 5  # taps asked for at each of the two cues
LAST_CUE_S = 62.0  # takes over 2 min: the second cue came 60 s before the end
VARIANTS = (  # STEP_PEAK, STEP_ON, PPG_ZERO, MATCH_S
    (3, 1, 5, 0.15), (2, 1, 5, 0.15), (1.5, 1, 5, 0.15), (4, 1, 5, 0.15),
    (3, 1, 5, 0.10), (2, 1, 50, 0.15), (2, 1.5, 5, 0.15),
)  # fmt: skip


def rows(take, stream):
    with gzip.open(take / "raw" / f"{stream}.jsonl.gz", "rt") as f:
        return [json.loads(line) for line in f]


def glasses_to_host(clock, seconds):
    """Function device_ts -> host time. Drift is only measurable on a long take."""
    if seconds < 600:
        low = max(r["host_before"] - r["device_ts"] for r in clock)
        high = min(r["host_after"] - r["device_ts"] for r in clock)
        return lambda t: t + (low + high) / 2
    fast = sorted(clock, key=lambda r: r["host_after"] - r["host_before"])[: len(clock) // 2]
    x = [r["device_ts"] for r in fast]
    y = [(r["host_before"] + r["host_after"]) / 2 - r["device_ts"] for r in fast]
    mx, my = st.mean(x), st.mean(y)
    k = sum((a - mx) * (b - my) for a, b in zip(x, y)) / sum((a - mx) ** 2 for a in x)
    return lambda t: t + my + k * (t - mx)


class Take:
    def __init__(self, path):
        self.name = path.name[:8]
        ppg = rows(path, "bitalino.main")
        t0 = ppg[0]["t"] - ppg[0]["nseq"] / 100
        self.seconds = ppg[-1]["t"] - t0
        self.ppg = [(r["t"] - t0, r["A1"]) for r in ppg]
        lag = [(r["arrival_ts"] - t0, (r["arrival_ts"] - r["t"]) * 1e3) for r in ppg]
        self.distance = min(v for t, v in lag if t <= WINDOW_S)
        self.distance_whole = min(v for _, v in lag)
        host = glasses_to_host(rows(path, "tobii.clock"), self.seconds)
        imu = [(host(r["device_ts"]) - t0, r) for r in rows(path, "tobii.imu")]
        axes = ("accel_x", "accel_y", "accel_z")
        self.steps = [(t, max(abs(b[a] - c[a]) for a in axes)) for (_, c), (t, b) in pairwise(imu)]
        long = self.seconds > 120
        self.cues = (
            ("first cue", 0.0, 60.0 if long else self.seconds / 2),
            ("second cue", self.seconds - LAST_CUE_S if long else self.seconds / 2, 1e9),
        )

    def candidates(self, peak, on, zero, match):
        """(cue, time, largest step, offset or None, reason for exclusion or None)"""
        groups = []
        for t, v in self.steps:
            cue = next((c for c, a, b in self.cues if a <= t < b), None)
            if v <= on or cue is None:
                continue
            if groups and t - groups[-1][2] < MERGE_S:
                groups[-1][2], groups[-1][3] = t, max(v, groups[-1][3])
            else:
                groups.append([cue, t, t, v])
        at_zero = [t for t, v in self.ppg if v <= zero]
        out = []
        for cue, t, _, v in groups:
            near = [(z - t) * 1e3 for z in at_zero if abs(z - t) <= match]
            reason = None
            if v < peak:
                reason = f"step only {v:.1f} m/s2"
            elif not near:
                later = [(z - t) * 1e3 for z in at_zero if match < z - t <= 0.5]
                reason = f"PPG not at 0 within {match * 1e3:.0f} ms"
                reason += f", first at {later[0]:+.0f} ms" if later else ""
            elif near[0] < -match * 1e3 + 10:
                reason = "PPG already at 0 before the tap"
            out.append((cue, t, v, near[0] if near else None, reason))
        return out


def offsets(take, *settings):
    return [c[3] for c in take.candidates(*settings) if c[4] is None]


def spread(takes, taps, share):
    """Standard deviation between takes of the median offset; share 0 lower bound, 1 upper."""
    return st.stdev(st.median(taps[t.name]) + share * t.distance for t in takes)


def main(root, names):
    random.seed(1)
    paths = [
        next(p for p in (Path(root) / "takes").iterdir() if p.name.startswith(n)) for n in names
    ]
    takes = [Take(p) for p in paths]
    base = (STEP_PEAK, STEP_ON, PPG_ZERO, MATCH_S)
    print(
        f"Settings: step starts above {STEP_ON:g} m/s2 and reaches {STEP_PEAK:g} m/s2; steps within "
        f"{MERGE_S:g} s are one; PPG at or below {PPG_ZERO} within {MATCH_S * 1e3:.0f} ms; "
        f"upper bound from the first {WINDOW_S:.0f} s of arrivals.\n"
    )
    taps = {t.name: offsets(t, *base) for t in takes}
    print("take      distance (whole take)  taps  lower: median (range)     upper: median (range)")
    for t in takes:
        v, d = taps[t.name], t.distance
        print(
            f"{t.name}  {d:5.1f} ms ({t.distance_whole:5.1f})      {len(v):2}/10  "
            f"{st.median(v):+6.1f} ({min(v):+.0f} to {max(v):+.0f})   "
            f"{st.median(v) + d:+6.1f} ({min(v) + d:+.0f} to {max(v) + d:+.0f})"
        )
    print("\nExcluded (times in s from the first BITalino sample):")
    for t in takes:
        for cue, _, _ in t.cues:
            found = [c for c in t.candidates(*base) if c[0] == cue]
            for _, at, v, _, reason in found:
                if reason:
                    print(f"  {t.name} {cue}, {at:.2f} s, step {v:.1f}: {reason}")
            if len(found) < CUED:
                print(
                    f"  {t.name} {cue}: {CUED - len(found)} of {CUED} cued taps without any step "
                    f"above {STEP_ON:g} m/s2, so no time can be given"
                )
    print("\nSpread between takes (standard deviation of the medians):")
    for s in VARIANTS:
        v = {t.name: offsets(t, *s) for t in takes}
        again = [{k: random.choices(x, k=len(x)) for k, x in v.items()} for _ in range(4000)]
        wins = sum(spread(takes, a, 1) < spread(takes, a, 0) for a in again) / len(again)
        print(
            f"  peak {s[0]:g}, start {s[1]:g}, PPG <= {s[2]}, within {s[3] * 1e3:.0f} ms: "
            f"lower {spread(takes, v, 0):.1f}, upper {spread(takes, v, 1):.1f} ms; "
            f"upper smaller in {wins:.0%} of resamplings"
        )
    for t in takes:
        rest = [o for o in takes if o is not t]
        print(
            f"  without {t.name}: lower {spread(rest, taps, 0):.1f}, upper {spread(rest, taps, 1):.1f} ms"
        )
    noise = st.mean(
        st.stdev(st.median(random.choices(v, k=len(v))) for _ in range(2000)) for v in taps.values()
    )
    print(f"  expected from the scatter of single taps alone: {noise:.1f} ms")


if __name__ == "__main__":
    if len(sys.argv) < 5:
        raise SystemExit(__doc__)
    main(sys.argv[1], sys.argv[2:])
