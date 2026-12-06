// RUN: circt-abc-opt %s --retime-registers 2>&1 >/dev/null | FileCheck %s
// An accumulator: the register on the feedback cycle cannot leave it (a
// cycle keeps its register count), and the input register in front of the
// adder may only move forward into it. Port latency stays one cycle on the
// input path.
// CHECK: [retime-registers] acc | {{retimed|unchanged}}{{.*}}regs 16->{{[0-9]+}}
hw.module @acc(in %clk : i1, in %x : i8, out s : i8) {
  %c = seq.to_clock %clk
  %xr = seq.firreg %x clock %c : i8
  %n = comb.add %acc, %xr : i8
  %acc = seq.firreg %n clock %c : i8
  hw.output %acc : i8
}
