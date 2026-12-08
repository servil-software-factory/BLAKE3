#!/usr/bin/env python3
"""Planted-fault unit tests for tools/gen_chain_sme2.py static invariants."""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
TOOLS = os.path.dirname(HERE)
sys.path.insert(0, TOOLS)

import gen_chain_sme2 as gen


class TestGenChainSme2Invariants(unittest.TestCase):
    def test_valid_step_insns_pass(self):
        sme = gen.sme2_step_insns(pred_sel=None, nwords=8, hoisted_r0=True)
        sme_p2 = gen.sme2_step_insns(pred_sel="p2", nwords=8, hoisted_r0=True)
        int_ins = gen.int_lane_step_insns(0, nwords=8)
        gen.check_step_invariants(sme, int_ins)
        gen.check_step_invariants(sme_p2, int_ins)

    def test_rejects_clobbered_pinned_za_selector(self):
        sme = gen.sme2_step_insns(pred_sel=None, nwords=8, hoisted_r0=True)
        for bad in (
            ["mov w12, #0"],
            ["add x13, x13, #4"],
            ["ldp w0, w14, [x25, #0]"],
            ["ldr w0, [x15, #4]!"],
            ["str w0, [x15, #4]!"],
            ["ldr w0, [x12], #4"],
        ):
            with self.assertRaises(AssertionError, msg=f"should reject {bad}"):
                gen.check_step_invariants(sme, bad)

    def test_rejects_overwritten_hoisted_za0h(self):
        int_ins = gen.int_lane_step_insns(0, nwords=8)
        for bad in (
            ["mov za0h.s[w12, 0:3], { z0.s - z3.s }"],
            ["ld1w { za0h.s[w12, 0] }, p1/z, [x8]"],
            ["zero { za0 }"],
        ):
            with self.assertRaises(AssertionError, msg=f"should reject {bad}"):
                gen.check_step_invariants(bad, int_ins)


if __name__ == "__main__":
    unittest.main()
