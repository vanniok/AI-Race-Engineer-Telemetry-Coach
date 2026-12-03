# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
import unittest
from live_delta import ReferenceDelta

class DeltaTests(unittest.TestCase):
    def test_interpolates_same_progress_and_no_extrapolation(self):
        d=ReferenceDelta([{'distance_pct':i/100,'elapsed_time':i*.9} for i in range(101)])
        self.assertAlmostEqual(d.value(.255,24),1.05)
        self.assertIsNone(d.value(1.001,90))
    def test_rejects_bad_reference_and_missing_time(self):
        with self.assertRaises((ValueError,KeyError)):
            ReferenceDelta([{'distance_pct':0,'elapsed_time':0},{'distance_pct':1}])
        with self.assertRaises(ValueError):
            ReferenceDelta([{'distance_pct':0,'elapsed_time':0},{'distance_pct':1,'elapsed_time':-1}])
    def test_gaps_do_not_interpolate(self):
        d=ReferenceDelta([{'distance_pct':0,'elapsed_time':0},{'distance_pct':1,'elapsed_time':90}])
        self.assertIsNone(d.value(.5,45))

if __name__=='__main__':unittest.main()
