// RUN: circt-abc-opt %s --retime-registers="rounds=4" 2>&1 >/dev/null | FileCheck %s
// RUN: circt-abc-opt %s --retime-registers="rounds=4 emit-init=true witness=true" 2>&1 >/dev/null | FileCheck %s --check-prefix=WITNESS
// RUN: circt-abc-opt %s --retime-registers="rounds=4" 2>/dev/null | FileCheck %s --check-prefix=IR

// An enabled input rank (hold muxes) and a free-running output rank around
// a multiplier: two classes. Round one leaves the enabled class at 10
// levels; the later rounds re-balance both to 7 and 6. With emit-init the
// first round's registers carry presets, which do not fix them in place in
// a later round (they move the same); witness ports come from the first
// round only. scripts/circt_flow/tests/test_retime.py proves the result
// equivalent (seq_equiv.py) where Yosys is built. No marker attribute is
// left behind.

// CHECK: [retime-registers] top | retimed regs 12->23 levels 19->10 | retimed regs 6->12 levels 10->5 | retimed regs 23->22 levels 9->7 | retimed regs 12->12 levels 7->6 | unchanged: no shorter period regs 22->22 levels 7->7 | unchanged: no shorter period regs 12->12 levels 6->6{{$}}
// WITNESS: retimed regs 23->22 levels 9->7 | retimed regs 12->12 levels 7->6
// IR-NOT: circt_abc.retimed
// IR-NOT: circt_abc.retime_enable

hw.module @top(in %clk : i1, in %en : i1, in %a : i6, in %b : i6, out p : i6) {
  %c = seq.to_clock %clk
  %ra = seq.firreg %ma clock %c : i6
  %rb = seq.firreg %mb clock %c : i6
  %ma = comb.mux %en, %a, %ra : i6
  %mb = comb.mux %en, %b, %rb : i6
  %m = comb.mul %ra, %rb : i6
  %x = comb.xor %m, %ra : i6
  %rp = seq.firreg %x clock %c : i6
  hw.output %rp : i6
}
