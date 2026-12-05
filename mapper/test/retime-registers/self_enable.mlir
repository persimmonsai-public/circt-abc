// RUN: circt-abc-opt %s --retime-registers 2>&1 >/dev/null | FileCheck %s
// RUN: circt-abc-opt %s --retime-registers 2>/dev/null | FileCheck %s --check-prefix=IR
// An accumulator whose enable reads the register it gates (it stops when the
// top bit is set), behind a pipelined multiplier. Two things this needs:
// the enable must not be a clock gate (a loop through the clock pin), and
// the adder's word-level lowering, which reaches itself through extracts
// and concats, must be bit-blasted op by op. The temporary enable outputs
// are gone afterwards.
// CHECK: [retime-registers] macc | retimed
// IR-LABEL: hw.module @macc(in %clk : i1, in %a : i8, in %b : i8, out acc : i16)
// IR-NOT: __rt_en
// IR-NOT: seq.clock_gate
hw.module @macc(in %clk : i1, in %a : i8, in %b : i8, out acc : i16) {
  %c = seq.to_clock %clk
  %z = hw.constant 0 : i8
  %aw = comb.concat %z, %a : i8, i8
  %bw = comb.concat %z, %b : i8, i8
  %m = comb.mul %aw, %bw : i16
  %p1 = seq.firreg %m clock %c : i16
  %p2 = seq.firreg %p1 clock %c : i16
  %top = comb.extract %acc from 15 : (i16) -> i1
  %s = comb.add %acc, %p2 : i16
  %n = comb.mux %top, %acc, %s : i16
  %acc = seq.firreg %n clock %c : i16
  hw.output %acc : i16
}
