// RUN: circt-abc-opt --lower-comb-divmod %s | FileCheck %s

// Each division op becomes a restoring divider; none survives.
// CHECK-LABEL: hw.module @divmod
// CHECK-NOT: comb.divu
// CHECK-NOT: comb.modu
// CHECK-NOT: comb.divs
// CHECK-NOT: comb.mods
// CHECK: comb.icmp bin uge
// CHECK: hw.output
hw.module @divmod(in %a : i6, in %b : i6, out q : i6, out r : i6, out qs : i6, out rs : i6) {
  %0 = comb.divu %a, %b : i6
  %1 = comb.modu %a, %b : i6
  %2 = comb.divs %a, %b : i6
  %3 = comb.mods %a, %b : i6
  hw.output %0, %1, %2, %3 : i6, i6, i6, i6
}

// A one-bit division.
// CHECK-LABEL: hw.module @one_bit
// CHECK-NOT: comb.divu
hw.module @one_bit(in %a : i1, in %b : i1, out q : i1) {
  %0 = comb.divu %a, %b : i1
  hw.output %0 : i1
}
