// RUN: circt-abc-opt %s --retime-registers 2>&1 >/dev/null | FileCheck %s
// RUN: circt-abc-opt %s --retime-registers=report=%t.json >/dev/null 2>&1 && FileCheck %s --check-prefix=JSON < %t.json

// @ones: output registers reset to 1, moved backward into the logic: the
// new registers' reset values are justified (a stationary input exists that
// makes the logic produce all ones).
// @conflict: one signal feeds two registers with reset values 1 and 0 --
// no history produces both, so the class is not moved backward (forward
// moves only, here none) and the report says why.
// CHECK: [retime-registers] ones | retimed
// CHECK: [retime-registers] conflict | unchanged: initial values not justified
// JSON: "justified": true
// JSON: "justified": false
hw.module @ones(in %clk : i1, in %rst : i1, in %a : i8, in %b : i8, out p : i8) {
  %c = seq.to_clock %clk
  %ones = hw.constant -1 : i8
  %m = comb.mul %a, %b : i8
  %x = comb.xor %m, %ones : i8
  %r1 = seq.firreg %x clock %c reset async %rst, %ones : i8
  %r2 = seq.firreg %r1 clock %c reset async %rst, %ones : i8
  hw.output %r2 : i8
}
hw.module @conflict(in %clk : i1, in %rst : i1, in %a : i8, in %b : i8,
                    out p : i8, out q : i8) {
  %c = seq.to_clock %clk
  %ones = hw.constant -1 : i8
  %zero = hw.constant 0 : i8
  %m = comb.mul %a, %b : i8
  %r1 = seq.firreg %m clock %c reset async %rst, %ones : i8
  %r2 = seq.firreg %r1 clock %c reset async %rst, %ones : i8
  %s1 = seq.firreg %m clock %c reset async %rst, %zero : i8
  %s2 = seq.firreg %s1 clock %c reset async %rst, %zero : i8
  hw.output %r2, %s2 : i8, i8
}
