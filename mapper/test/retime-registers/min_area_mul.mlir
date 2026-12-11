// RUN: circt-abc-opt %s --retime-registers 2>&1 >/dev/null | FileCheck %s --check-prefix=MP
// RUN: circt-abc-opt %s --retime-registers="min-area=true" 2>&1 >/dev/null | FileCheck %s --check-prefix=MA
// RUN: circt-abc-opt %s --retime-registers="mode=target target-ps=240 node-delay-ps=20 min-area=true" 2>&1 >/dev/null | FileCheck %s --check-prefix=TGT
// RUN: circt-abc-opt %s --retime-registers="min-area=true" 2>/dev/null | FileCheck %s

// A 3-stage pipelined 8x8 multiplier written as "logic, then three registers
// at the output". The minimum-period retiming cuts the compressor tree where
// the period allows, with no regard to how many bits are live there;
// min-area keeps the period and moves the cuts to where the fewest bits are
// live (fanout-shared chains count once per driver).

// MP: [retime-registers] top | retimed regs 48->109 levels 28->7{{$}}
// MA: [retime-registers] top | retimed regs 48->100 levels 28->7 (min-area 109->100: ok)
// TGT: [retime-registers] top | retimed regs 48->73 levels 28->12 (min-area 78->73: ok)

// CHECK-LABEL: hw.module @top
// CHECK: seq.firreg {{.*}} clock %{{.*}} : i1
// CHECK-NOT: synth.aig

hw.module @top(in %clk : i1, in %a : i8, in %b : i8, out p : i16) {
  %c = seq.to_clock %clk
  %z = hw.constant 0 : i8
  %aw = comb.concat %z, %a : i8, i8
  %bw = comb.concat %z, %b : i8, i8
  %m = comb.mul %aw, %bw : i16
  %r1 = seq.firreg %m clock %c : i16
  %r2 = seq.firreg %r1 clock %c : i16
  %r3 = seq.firreg %r2 clock %c : i16
  hw.output %r3 : i16
}
