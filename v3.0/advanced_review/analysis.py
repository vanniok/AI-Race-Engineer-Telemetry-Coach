"""Position-based comparisons shared by the recorder and offline review.

All interpolation is bounded by a single continuously observed visit. The time
and position gap limits match the project's original six-channel CSV reader.
"""
from bisect import bisect_left, bisect_right
from collections import Counter
from dataclasses import asdict
import math
from statistics import median

from .model import Corner, Sample


MAX_TIME_GAP = 0.5
MAX_POSITION_GAP = 0.02
EPS = 1e-8


def _continuous(a, b):
    dt = b.t - a.t
    if not (0 < dt <= MAX_TIME_GAP + EPS and 0 <= b.p - a.p <= MAX_POSITION_GAP + EPS):
        return False
    if None in (a.x, a.z, b.x, b.z):
        return True
    # Allow sampled motion and noise, while rejecting resets that leave p nearly unchanged.
    travel = math.hypot(b.x - a.x, b.z - a.z)
    return travel <= 8 + max(a.speed, b.speed) / 3.6 * dt * 2


def complete_coverage(samples):
    return (len(samples) >= 2 and 0 <= samples[0].p <= .002 + EPS
            and .998 - EPS <= samples[-1].p <= 1
            and all(_continuous(a, b) for a, b in zip(samples, samples[1:])))


def _runs(samples):
    """Split at missing packets, rollback or a teleport."""
    runs = []
    current = None
    for s in samples:
        if s.pit:
            current = None
            continue
        if current is None or not _continuous(current[-1], s):
            current = []
            runs.append(current)
        current.append(s)
    return runs


def _mix(a, b, f):
    return None if a is None or b is None else a + f * (b - a)


def interpolate(a, b, f):
    h = None
    if a.heading is not None and b.heading is not None:
        h = a.heading + f * math.remainder(b.heading - a.heading, math.tau)
    return Sample(_mix(a.t, b.t, f), _mix(a.p, b.p, f), _mix(a.speed, b.speed, f),
                  _mix(a.gas, b.gas, f), _mix(a.brake, b.brake, f), _mix(a.steer, b.steer, f),
                  _mix(a.x, b.x, f), _mix(a.y, b.y, f), _mix(a.z, b.z, f), h)


def _point(run, p):
    i = bisect_left(run, p, key=lambda s: s.p)
    if i < len(run) and abs(run[i].p - p) < 1e-12:
        return run[i]
    if not 0 < i < len(run):
        return None
    a, b = run[i - 1], run[i]
    f = (p - a.p) / (b.p - a.p)
    return interpolate(a, b, f)


def _window(runs, start, end):
    # Multiple passages over any interior position make the split ambiguous.
    hits = [r for r in runs if r[-1].p > start and r[0].p < end]
    if len(hits) != 1:
        return None
    run = hits[0]
    if run[0].p > start or run[-1].p < end:
        return None
    lo = bisect_right(run, start, key=lambda s: s.p)
    hi = bisect_left(run, end, key=lambda s: s.p)
    return [_point(run, start), *run[lo:hi], _point(run, end)]


def _bends(run):
    """A sustained direction change in X/Z supplements quiet steering traces."""
    positions = [s.p for s in run]
    active = []
    for s in run:
        lo = bisect_left(positions, s.p - .003) - 1
        hi = bisect_left(positions, s.p + .003)
        if lo < 0 or hi >= len(run):
            active.append(False)
            continue
        a, b = run[lo], run[hi]
        if any(v is None for v in (s.x, s.z, a.x, a.z, b.x, b.z)):
            active.append(False)
            continue
        u, v = (s.x - a.x, s.z - a.z), (b.x - s.x, b.z - s.z)
        span = (math.hypot(*u) + math.hypot(*v)) * .5
        angle = abs(math.atan2(u[0]*v[1] - u[1]*v[0], u[0]*v[0] + u[1]*v[1]))
        active.append(span > 1 and angle > .12 and angle / span > .006)
    return active


def _corners_on_run(run):
    if len(run) < 3:
        return []
    steering = sorted(abs(s.steer) for s in run)
    steer_threshold = max(.055, steering[int((len(run) - 1) * .92)] * .18)
    bends = _bends(run) if any(s.x is not None and s.z is not None for s in run) else [False] * len(run)
    active = [s.brake >= .08 or abs(s.steer) >= steer_threshold or bend
              for s, bend in zip(run, bends)]
    windows = []
    i = 0
    while i < len(run):
        if not active[i]:
            i += 1
            continue
        first = i
        while i + 1 < len(run) and active[i + 1]:
            i += 1
        last = i
        i += 1
        if run[last].t - run[first].t < .18:
            continue
        # Pre- and post-roll include preparation and throttle recovery.
        left = max(0, bisect_right(run, run[first].t - .65, key=lambda s: s.t) - 1)
        right = min(len(run) - 1, bisect_left(run, run[last].t + .90, key=lambda s: s.t))
        # Look for actual lift/deceleration and for throttle recovery under
        # acceleration close to the steering/braking event.
        prep = bisect_left(run, run[first].t - 1.15, key=lambda s: s.t)
        for j in range(prep + 1, left + 1):
            a, b = run[j - 1], run[j]
            if a.gas - b.gas >= .10 or b.speed < a.speed - 4 * (b.t - a.t):
                left = j - 1
                break
        after = min(len(run) - 1, bisect_left(run, run[last].t + 1.8, key=lambda s: s.t))
        for j in range(last + 1, after + 1):
            a, b = run[j - 1], run[j]
            if b.gas >= .35 and (b.gas - a.gas >= .06 or b.speed > a.speed + 3 * (b.t - a.t)):
                right = max(right, min(after, j + 1))
        start, end, action = run[left].p, run[right].p, run[first].p
        if end <= start:
            continue
        if windows and windows[-1][1] >= start:
            windows[-1] = (windows[-1][0], end, windows[-1][2])
        else:
            windows.append((start, end, action))
    return windows


def prepare_corners(samples):
    indexes = {id(sample): i for i, sample in enumerate(samples)}
    windows = []
    for run in _runs(samples):
        for start, end, action in _corners_on_run(run):
            lo = bisect_left(run, start, key=lambda s: s.p)
            hi = bisect_right(run, end, key=lambda s: s.p) - 1
            windows.append((start, end, action, indexes[id(run[lo])], indexes[id(run[hi])]))
    return [Corner(i, *window) for i, window in enumerate(sorted(windows), 1)]


def indexed_reference(samples, corner):
    if corner.start_index is None or corner.end_index is None:
        return samples
    return samples[corner.start_index:corner.end_index + 1]


def resample_window(samples, hz=30):
    """Downsample a continuous high-frequency window, retaining its exact endpoints."""
    if len(samples) < 3 or median(b.t - a.t for a, b in zip(samples, samples[1:])) >= 1 / hz:
        return samples
    start, end = samples[0].t, samples[-1].t
    output = [samples[0]]
    for i in range(1, math.ceil((end - start) * hz)):
        t = start + i / hz
        if t >= end - EPS:
            break
        j = bisect_left(samples, t, key=lambda s: s.t)
        a, b = samples[j - 1], samples[j]
        output.append(interpolate(a, b, (t - a.t) / (b.t - a.t)))
    return [*output, samples[-1]]


def _sustained_onset(samples, predicate, hold, after=0):
    onset = None
    previously_inactive = False
    for s in samples[after:]:
        if not predicate(s):
            previously_inactive = True
            onset = None
        elif previously_inactive:
            if onset is None:
                onset = s
            if s.t - onset.t >= hold - EPS:
                return onset.p
    return None


def _metrics(window):
    if window is None:
        return dict(brake_start=None, throttle_recovery=None, exit_speed=None, peak_steer=None)
    # Recoveries must follow lifting the throttle. When the driver opens it
    # just before minimum speed, include that transition as well.
    slowest = min(range(len(window)), key=lambda i: window[i].speed)
    recovery_from = slowest
    while recovery_from > 0 and window[recovery_from].gas >= .8:
        recovery_from -= 1
    return dict(brake_start=_sustained_onset(window, lambda s: s.brake >= .08, .12),
                throttle_recovery=_sustained_onset(window, lambda s: s.gas >= .80, .18, recovery_from),
                exit_speed=window[-1].speed,
                peak_steer=max(window, key=lambda s: abs(s.steer)).steer)


def _advice(loss, current, reference):
    if loss < -.05:
        return "keep_exit"
    if loss >= .10:
        for metric, action in (("brake_start", "earlier_brake"),
                               ("throttle_recovery", "earlier_throttle")):
            a, b = current[metric], reference[metric]
            if a is not None and b is not None and a - b >= .002 - EPS:
                return action
    return "review"


def _compare(ref_runs, cur_runs, corner):
    ref = _window(ref_runs, corner.start, corner.end)
    cur = _window(cur_runs, corner.start, corner.end)
    metrics = dict(reference=_metrics(ref), customer=_metrics(cur))
    result = dict(corner_id=corner.id, loss=None, advice_id="review", metrics=metrics, reason="")
    if cur is None or ref is None:
        missing = "客户圈" if cur is None else "基准圈"
        result["reason"] = f"{missing}未连续覆盖整个弯段，无法比较区间用时。"
    else:
        loss = (cur[-1].t - cur[0].t) - (ref[-1].t - ref[0].t)
        result.update(loss=loss, advice_id=_advice(loss, metrics["customer"], metrics["reference"]))
    return result


def compare_corner(reference_samples, customer_samples, corner):
    return _compare(_runs(reference_samples), _runs(customer_samples), corner)


def analyze_lap(reference_samples, customer_samples, corners):
    ref_runs, cur_runs = _runs(reference_samples), _runs(customer_samples)
    return [_compare(ref_runs, cur_runs, corner) for corner in corners]


def replay_windows(reference_samples, customer_samples, corner, *, resample_reference=False):
    """Original samples clipped at the same interpolated progress boundaries."""
    ref = _window(_runs(reference_samples), corner.start, corner.end) or []
    cur = _window(_runs(customer_samples), corner.start, corner.end) or []
    if resample_reference:
        ref = resample_window(ref)
    return dict(reference=[asdict(s) for s in ref], customer=[asdict(s) for s in cur])


def repeated_focus(recent):
    """Input is chronological, already scoped to comparable valid laps."""
    if len(recent) < 3:
        return None
    laps = list(recent)[-3:]
    by_lap = [{r["corner_id"]: r for r in lap["results"] if r["loss"] is not None}
              for lap in laps]
    candidates = []
    for corner_id in set.intersection(*(set(table) for table in by_lap)):
        results = [table[corner_id] for table in by_lap]
        qualifying = [r for r, lap in zip(results, laps)
                      if lap["delta"] is not None and lap["delta"] > 0 and r["loss"] >= .20 - EPS]
        if len(qualifying) < 2:
            continue
        votes = Counter(r["advice_id"] for r in qualifying)
        action, count = votes.most_common(1)[0]
        candidates.append(dict(corner_id=corner_id,
                               advice_id=action if count >= 2 else "review",
                               median_loss=median(r["loss"] for r in results)))
    return max(candidates, key=lambda c: (c["median_loss"], -c["corner_id"]), default=None)


def synced_detail(reference_samples, customer_samples, corner, steps=101):
    if steps < 2:
        raise ValueError("回放至少需要两个进度位置。")
    ref_runs, cur_runs = _runs(reference_samples), _runs(customer_samples)

    def at(runs, p):
        matches = [run for run in runs if run[0].p <= p <= run[-1].p]
        s = _point(matches[0], p) if len(matches) == 1 else None
        return asdict(s) if s is not None else None

    data = []
    for i in range(steps):
        p = corner.end if i == steps - 1 else corner.start + (corner.end - corner.start) * i / (steps - 1)
        data.append(dict(p=p, reference=at(ref_runs, p), customer=at(cur_runs, p)))
    return data
