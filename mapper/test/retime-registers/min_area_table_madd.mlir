// RUN: circt-abc-opt %s --retime-registers 2>&1 >/dev/null | FileCheck %s --check-prefix=MP
// RUN: circt-abc-opt %s --retime-registers="min-area=true" 2>&1 >/dev/null | FileCheck %s --check-prefix=MA
// RUN: circt-abc-opt %s --retime-registers="min-area=true" 2>/dev/null | FileCheck %s

// A table lookup followed by a multiply-add, y = T[i] * x + T[i], with two
// registers at the output and an async reset (T[0] = 0, so the reset
// state is a fixed point and backward moves are justified): the shape of a table-plus-
// polynomial function unit. The narrow points are the table index and the
// table word; min-area keeps the period and needs fewer registers than the
// minimum-period solution.

// MP: [retime-registers] top | retimed regs 24->56 levels 34->12{{$}}
// MA: [retime-registers] top | retimed regs 24->47 levels 34->12 (min-area 56->47: ok)

// CHECK-LABEL: hw.module @top
// CHECK: seq.firreg {{.*}} clock %{{.*}} reset async %rst, %{{.*}} : i1
// CHECK-NOT: synth.aig

hw.module @top(in %clk : i1, in %rst : i1, in %i : i3, in %x : i6, out y : i12) {
  %c = seq.to_clock %clk
  %t0 = hw.constant 0 : i6
  %t1 = hw.constant 11 : i6
  %t2 = hw.constant 18 : i6
  %t3 = hw.constant 26 : i6
  %t4 = hw.constant 35 : i6
  %t5 = hw.constant 45 : i6
  %t6 = hw.constant 52 : i6
  %t7 = hw.constant 63 : i6
  %tab = hw.array_create %t7, %t6, %t5, %t4, %t3, %t2, %t1, %t0 : i6
  %t = hw.array_get %tab[%i] : !hw.array<8xi6>, i3
  %z = hw.constant 0 : i6
  %tw = comb.concat %z, %t : i6, i6
  %xw = comb.concat %z, %x : i6, i6
  %m = comb.mul %tw, %xw : i12
  %y = comb.add %m, %tw : i12
  %zero = hw.constant 0 : i12
  %r1 = seq.firreg %y clock %c reset async %rst, %zero : i12
  %r2 = seq.firreg %r1 clock %c reset async %rst, %zero : i12
  hw.output %r2 : i12
}
