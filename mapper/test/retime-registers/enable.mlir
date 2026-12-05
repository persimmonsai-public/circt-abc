// RUN: circt-abc-opt %s --retime-registers 2>&1 >/dev/null | FileCheck %s
// RUN: circt-abc-opt %s --retime-registers 2>/dev/null | FileCheck %s --check-prefix=IR
// RUN: circt-abc-opt %s --retime-registers=enables=false 2>&1 >/dev/null | FileCheck %s --check-prefix=NOEN
// Pipeline registers that hold when %en is low, and a folded sync reset
// (register-legalize's mux(rst, 0, mux(en, d, q))): one enable class with
// enable rst|en, retimed as a group; the hold muxes come back afterwards and
// no marker clock gate is left. Without enable recognition the hold muxes
// are plain logic on a loop: each loop keeps its one register, and the
// registers can still move along it, but less far (10 levels, not 9).
// CHECK: [retime-registers] en | retimed regs 16->39 levels 24->9
// IR-LABEL: hw.module @en
// IR-NOT: seq.clock_gate
// IR: comb.mux
// NOEN: [retime-registers] en | retimed regs 16->44 levels 26->10
hw.module @en(in %clk : i1, in %en : i1, in %rst : i1, in %a : i8, in %b : i8, out p : i8) {
  %c = seq.to_clock %clk
  %zero = hw.constant 0 : i8
  %m = comb.mul %a, %b : i8
  %h1 = comb.mux %en, %m, %r1 : i8
  %n1 = comb.mux %rst, %zero, %h1 : i8
  %r1 = seq.firreg %n1 clock %c : i8
  %h2 = comb.mux %en, %r1, %r2 : i8
  %n2 = comb.mux %rst, %zero, %h2 : i8
  %r2 = seq.firreg %n2 clock %c : i8
  hw.output %r2 : i8
}
