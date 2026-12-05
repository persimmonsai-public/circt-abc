// RUN: circt-abc-opt %s --retime-registers 2>&1 >/dev/null | FileCheck %s --check-prefix=SUM
// RUN: circt-abc-opt %s --retime-registers 2>/dev/null | FileCheck %s
// RUN: circt-abc-opt %s --retime-registers="mode=target target-ps=200 node-delay-ps=20" 2>&1 >/dev/null | FileCheck %s --check-prefix=TGT
// RUN: circt-abc-opt %s --retime-registers="max-reg-growth=1.0" 2>&1 >/dev/null | FileCheck %s --check-prefix=GROW

// A 2-stage pipelined 6x6 multiplier written as "logic, then two registers at
// the output" (the ip-lib's cip_pipe_reg shape), in a child module: the pass
// inlines the child, splits the i24 register into bits and moves them into
// the multiplier array. Port latency stays two cycles.

// SUM: [retime-registers] top | retimed regs 24->53 levels 23->8
// TGT: [retime-registers] top | retimed regs 24->41 levels 23->10
// GROW: [retime-registers] top | unchanged: no shorter period regs 24->24 levels 23->23

// The child module is gone, every register is a single bit on the clock.
// CHECK-NOT: hw.module private @pipe
// CHECK-LABEL: hw.module @top
// CHECK-NOT: hw.instance
// CHECK: seq.firreg {{.*}} clock %{{.*}} : i1
// CHECK-NOT: synth.aig

hw.module private @pipe(in %clk : !seq.clock, in %d : i12, out q : i12) {
  %r = seq.firreg %d1 clock %clk : i24
  %lo = comb.extract %r from 0 : (i24) -> i12
  %hi = comb.extract %r from 12 : (i24) -> i12
  %d1 = comb.concat %lo, %d : i12, i12
  hw.output %hi : i12
}

hw.module @top(in %clk : i1, in %a : i6, in %b : i6, out p : i12) {
  %c = seq.to_clock %clk
  %z = hw.constant 0 : i6
  %aw = comb.concat %z, %a : i6, i6
  %bw = comb.concat %z, %b : i6, i6
  %m = comb.mul %aw, %bw : i12
  %q = hw.instance "u_pipe" @pipe(clk: %c: !seq.clock, d: %m: i12) -> (q: i12)
  hw.output %q : i12
}
