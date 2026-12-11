// RUN: circt-abc-opt %s --retime-registers="mode=target target-ps=200 node-delay-ps=20" 2>&1 >/dev/null | FileCheck %s --check-prefix=ZERO
// RUN: circt-abc-opt %s --retime-registers="mode=target target-ps=200 node-delay-ps=20 input-arrival-ps=100" 2>&1 >/dev/null | FileCheck %s --check-prefix=LATE
// RUN: circt-abc-opt %s --retime-registers="mode=target target-ps=200 node-delay-ps=20 input-arrivals=^b$=100,^a$=40" 2>&1 >/dev/null | FileCheck %s --check-prefix=PORT
// RUN: circt-abc-opt %s --retime-registers="mode=target target-ps=200 node-delay-ps=20 input-arrival-ps=100 report=%t.json" >/dev/null 2>&1 && FileCheck %s --check-prefix=JSON < %t.json

// The pipelined multiplier of pipeline.mlir, its operands arriving late in
// the cycle (logic outside the module drives them). A path from an input
// port starts at the port's arrival, so the period before counts it (23
// levels of logic + 5 levels of arrival) and the first registers end up
// nearer the inputs, at the cost of more registers than with arrival 0.
// Per port, the first matching regex wins; the latest port sets the max.

// ZERO: [retime-registers] top | retimed regs 24->41 levels 23->10
// LATE: [retime-registers] top | retimed regs 24->52 levels 28->10
// PORT: [retime-registers] top | retimed regs 24->52 levels 28->10
// JSON: "input_arrival_levels_max": 5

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
