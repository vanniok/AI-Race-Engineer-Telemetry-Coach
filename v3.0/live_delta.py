# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Time delta from original, monotonic reference samples; no timing extrapolation."""
from bisect import bisect_left
import math

class ReferenceDelta:
    def __init__(self, points):
        self.positions=[];self.times=[]
        for p in points:
            x=float(p['distance_pct']);t=float(p['elapsed_time'])
            if not math.isfinite(x) or not math.isfinite(t) or not 0<=x<=1 or t<0:raise ValueError('无效参考圈时间或进度')
            if self.positions and (x<self.positions[-1] or t<self.times[-1]):raise ValueError('参考圈时间或进度回退')
            if self.positions and x==self.positions[-1]:continue
            self.positions.append(x);self.times.append(t)
        if len(self.positions)<2 or self.positions[0]>.002 or self.positions[-1]<.98:raise ValueError('参考圈覆盖不完整')
        self.origin=self.times[0]
    def value(self, position, elapsed):
        if not math.isfinite(position) or not math.isfinite(elapsed) or elapsed<0:return None
        i=bisect_left(self.positions,position)
        if i==0:
            return elapsed-(self.times[0]-self.origin) if position==self.positions[0] else None
        if i==len(self.positions):return None
        a,b=self.positions[i-1],self.positions[i]
        if b-a>.02:return None
        reference=self.times[i-1]+(position-a)/(b-a)*(self.times[i]-self.times[i-1])-self.origin
        return elapsed-reference
