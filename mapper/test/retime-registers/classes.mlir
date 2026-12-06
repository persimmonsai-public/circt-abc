// RUN: circt-abc-opt %s --retime-registers 2>&1 >/dev/null | FileCheck %s
// RUN: circt-abc-opt %s --retime-registers=dont-touch=keep 2>&1 >/dev/null | FileCheck %s --check-prefix=DT
// RUN: circt-abc-opt %s --retime-registers=resets=none 2>&1 >/dev/null | FileCheck %s --check-prefix=NORST
// Two clocks and an async reset make three classes; each is retimed with the
// others fixed. dont-touch keeps the matching registers in place; with
// resets=none the async-reset class is not retimed at all.
// CHECK: [retime-registers] three | retimed regs 16->40 levels 23->8 | retimed {{.*}} | retimed
// DT: [retime-registers] three |
// NORST: [retime-registers] three | {{[^|]*}} | {{[^|]*$}}
hw.module @three(in %clk1 : i1, in %clk2 : i1, in %rst : i1, in %a : i8, in %b : i8,
                 out p : i8, out q : i8, out r : i8) {
  %c1 = seq.to_clock %clk1
  %c2 = seq.to_clock %clk2
  %zero = hw.constant 0 : i8
  %m1 = comb.mul %a, %b : i8
  %p1 = seq.firreg %m1 clock %c1 : i8
  %p2 = seq.firreg %p1 clock %c1 : i8
  %m2 = comb.mul %a, %a : i8
  %q1 = seq.firreg %m2 clock %c2 : i8
  %keep = seq.firreg %q1 clock %c2 : i8
  %m3 = comb.mul %b, %b : i8
  %r1 = seq.firreg %m3 clock %c1 reset async %rst, %zero : i8
  %r2 = seq.firreg %r1 clock %c1 reset async %rst, %zero : i8
  hw.output %p2, %keep, %r2 : i8, i8, i8
}
