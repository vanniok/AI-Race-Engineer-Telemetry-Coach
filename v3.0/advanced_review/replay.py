"""Two synchronized cursors over one pair of clipped, continuous lap windows."""
from bisect import bisect_left, bisect_right

from .analysis import interpolate
from .model import Sample


def _sample_at(samples, key, value):
    i = bisect_left(samples, value, key=lambda s: getattr(s, key))
    if i == 0:
        return samples[0]
    if i == len(samples):
        return samples[-1]
    a, b = samples[i - 1:i + 1]
    x, y = getattr(a, key), getattr(b, key)
    if y == value:
        return b
    return interpolate(a, b, (value - x) / (y - x))


class Replay:
    def __init__(self, detail, *, delta_start=None):
        self.reference = tuple(Sample(**row) for row in detail["reference"])
        self.customer = tuple(Sample(**row) for row in detail["customer"])
        self.start, self.end = self.reference[0].p, self.reference[-1].p
        self.span = self.end - self.start
        self.delta_start = self.start if delta_start is None else delta_start
        self.delta_ref_t = _sample_at(self.reference, "p", self.delta_start).t
        self.delta_own_t = _sample_at(self.customer, "p", self.delta_start).t
        self.ref_time = self.reference[-1].t - self.reference[0].t
        self.own_time = self.customer[-1].t - self.customer[0].t
        self.max_time = max(self.ref_time, self.own_time)
        self.position_frames = sorted({0., 1., *(self.progress(s.p) for s in self.reference + self.customer)})
        clocks = ((lap, lap[0].t) for lap in (self.reference, self.customer))
        self.time_frames = sorted({0., self.max_time, *(s.t - offset for lap, offset in clocks for s in lap)})

    def progress(self, p):
        return min(1., max(0., (p - self.start) / self.span))

    def duration(self, mode):
        return self.max_time if mode == "time" else self.ref_time

    def read(self, mode, value):
        """Value is elapsed seconds in time mode and a position fraction otherwise."""
        if mode == "time":
            ref, own = (_sample_at(lap, "t", lap[0].t + value) for lap in (self.reference, self.customer))
            p = min(ref.p, own.p)
        else:
            p = self.end if value >= 1 else self.start + value * self.span
            ref, own = (_sample_at(lap, "p", p) for lap in (self.reference, self.customer))
        p = max(p, self.delta_start)
        offset = (_sample_at(self.customer, "p", p).t - self.delta_own_t
                  - (_sample_at(self.reference, "p", p).t - self.delta_ref_t))
        return ref, own, offset

    def to_clock(self, mode, value):
        if mode == "time":
            return value
        if value >= 1:
            return self.ref_time
        return _sample_at(self.reference, "p", self.start + value * self.span).t - self.reference[0].t

    def from_clock(self, mode, elapsed):
        if mode == "time":
            return min(max(0., elapsed), self.max_time)
        if elapsed >= self.ref_time:
            return 1.
        return self.progress(_sample_at(self.reference, "t", self.reference[0].t + elapsed).p)

    def step(self, mode, value, direction):
        frames = self.time_frames if mode == "time" else self.position_frames
        i = bisect_right(frames, value + 1e-9) if direction > 0 else bisect_left(frames, value - 1e-9) - 1
        return frames[min(len(frames) - 1, max(0, i))]

