# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""V1.0 input landmark contract; not a geometric apex or roadside marker."""
import unittest
import numpy as np
from brake_cues import _brake_turn_reference

class BrakeInputLandmarkTests(unittest.TestCase):
    def setUp(self):
        self.m=np.arange(201,dtype=float)
        self.x=self.m/1000
        self.brake=np.interp(self.m,[0,40,100,140,200],[.6,.6,.2,0,0])
        self.turn=np.full_like(self.m,.1)
    def find(self,brake=None,turn=None,x=None):
        return _brake_turn_reference(self.x if x is None else x,self.brake if brake is None else brake,
                                    self.turn if turn is None else turn,0,1000)
    def test_release_turn_candidate_precedes_ten_percent_confirmation(self):
        self.assertAlmostEqual(self.find(),67,delta=1)
        self.assertLess(self.find(),120)
    def test_no_ten_percent_confirmation(self):
        self.assertIsNone(self.find(brake=np.maximum(self.brake,.2)))
    def test_peak_below_fifteen_percent(self):
        self.assertIsNone(self.find(brake=self.brake*.2))
    def test_insufficient_release(self):
        self.assertIsNone(self.find(brake=np.linspace(.6,.5,len(self.m))))
    def test_no_turn(self):
        self.assertIsNone(self.find(turn=np.zeros_like(self.turn)))
    def test_steering_below_threshold(self):
        self.assertIsNone(self.find(turn=np.full_like(self.turn,.05)))
    def test_left_and_right_turn_symmetry(self):
        self.assertEqual(self.find(),self.find(turn=-self.turn))
    def test_alternating_turn_cannot_hold_six_metres(self):
        self.assertIsNone(self.find(turn=np.where(self.m.astype(int)%4<2,.1,-.1)))
    def test_reapplication_blocks_later_confirmation(self):
        pressure=np.interp(self.m,[0,30,60,75,100,140,200],[.6,.6,.25,.6,.6,0,0])
        self.assertIsNone(self.find(brake=pressure))
    def test_nonfinite_signal(self):
        pressure=self.brake.copy();pressure[90]=np.nan
        self.assertIsNone(self.find(brake=pressure))
    def test_duplicate_progress(self):
        x=self.x.copy();x[80]=x[79]
        self.assertIsNone(self.find(x=x))
    def test_confirmation_does_not_shift_to_final_sample(self):
        self.assertLess(self.find(),self.m[-1]-100)

if __name__=='__main__':unittest.main()
