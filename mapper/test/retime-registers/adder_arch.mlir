// RUN: circt-abc-opt %s --retime-registers="min-area=true" 2>&1 >/dev/null | FileCheck %s --check-prefix=DEF
// RUN: circt-abc-opt %s --retime-registers="min-area=true adder-arch=KOGGE-STONE" 2>&1 >/dev/null | FileCheck %s --check-prefix=DEF
// RUN: circt-abc-opt %s --retime-registers="min-area=true adder-arch=BRENT-KUNG" 2>&1 >/dev/null | FileCheck %s --check-prefix=BK
// RUN: circt-abc-opt %s --retime-registers="min-area=true adder-arch=SKLANSKEY" 2>&1 >/dev/null | FileCheck %s --check-prefix=SK
// RUN: circt-abc-opt %s --retime-registers="min-area=true adder-arch=BRENT-KUNG" 2>/dev/null | FileCheck %s

// A 40-bit add followed by two registers. The bit-blaster builds the add's
// prefix network with comb-to-synth's width heuristic (Kogge-Stone above 32
// bits) unless adder-arch names one: Brent-Kung has fewer prefix nodes and
// two more and-inverter levels per doubling, so fewer registers are needed
// across it (the cut is narrower) at a longer period.

// DEF: [retime-registers] top | retimed regs 80->228 levels 15->5 (min-area 283->228: ok)
// BK: [retime-registers] top | retimed regs 80->150 levels 20->7 (min-area 159->150: ok)
// SK: [retime-registers] top | retimed regs 80->153 levels 16->6 (min-area 195->153: ok)

// The attribute steers the lowering only; none is left behind.
// CHECK-LABEL: hw.module @top
// CHECK-NOT: synth.test.arch
// CHECK: hw.output

hw.module @top(in %clk : i1, in %a : i40, in %b : i40, out s : i40) {
  %c = seq.to_clock %clk
  %m = comb.add %a, %b : i40
  %r1 = seq.firreg %m clock %c : i40
  %r2 = seq.firreg %r1 clock %c : i40
  hw.output %r2 : i40
}
