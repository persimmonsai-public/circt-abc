// RUN: circt-abc-opt %s --retime-registers 2>&1 >/dev/null | FileCheck %s
// RUN: circt-abc-opt %s --retime-registers 2>/dev/null | FileCheck %s --check-prefix=IR
// A combinational input-to-output path shares logic with a registered one:
// nothing on the unregistered path may get a register (the host's lag is
// pinned), so o stays combinational.
// CHECK: [retime-registers] mixed |
// IR-LABEL: hw.module @mixed
// IR: hw.output
hw.module @mixed(in %clk : i1, in %a : i8, in %b : i8, out o : i8, out q : i8) {
  %c = seq.to_clock %clk
  %s = comb.add %a, %b : i8
  %m = comb.mul %s, %b : i8
  %r1 = seq.firreg %m clock %c : i8
  %r2 = seq.firreg %r1 clock %c : i8
  hw.output %s, %r2 : i8, i8
}
