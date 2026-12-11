// RUN: circt-abc-opt %s --retime-registers 2>&1 >/dev/null | FileCheck %s --check-prefix=ONE
// RUN: circt-abc-opt %s --retime-registers="rounds=4 report=%t.json" 2>&1 >/dev/null | FileCheck %s --check-prefix=FOUR
// RUN: FileCheck %s --check-prefix=JSON < %t.json

// Two register classes on one path: a clock-gated input rank (ra, rb) and a
// free-running output rank (rp) around a multiplier (23 levels). One round
// retimes each class once with the other fixed: the gated class (larger,
// first) splits 23 into 12 + 11, then the output class splits its 11 + the
// fixed tail, leaving the 12 levels in front of the input rank. Later rounds
// re-balance each class against where the other moved, until a round moves
// nothing: every class ends at 8 levels (23 / 3, rounded up).

// ONE: [retime-registers] top | retimed regs 16->34 levels 23->12 | retimed regs 8->18 levels 12->6{{$}}
// FOUR: [retime-registers] top | retimed regs 16->34 levels 23->12 | retimed regs 8->18 levels 12->6 | retimed regs 34->34 levels 11->9 | retimed regs 18->19 levels 8->7 | retimed regs 34->34 levels 9->8 | unchanged: no shorter period regs 19->19 levels 8->8 | unchanged: no shorter period regs 34->34 levels 8->8 | unchanged: no shorter period regs 19->19 levels 8->8{{$}}
// JSON: "period_after_levels": 8,
// JSON: "round": 3,
// JSON-NOT: "round": 4,

hw.module @top(in %clk : i1, in %en : i1, in %a : i8, in %b : i8, out p : i8) {
  %c = seq.to_clock %clk
  %g = seq.clock_gate %c, %en
  %ra = seq.firreg %a clock %g : i8
  %rb = seq.firreg %b clock %g : i8
  %m = comb.mul %ra, %rb : i8
  %rp = seq.firreg %m clock %c : i8
  hw.output %rp : i8
}
