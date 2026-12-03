// RUN: circt-abc-opt "--map-compressor-cells=enable-compressor-cells=true liberty=%S/adders.lib min-width=8 flatten-adds=true" --canonicalize %s 2>&1 | FileCheck %s
//
// flatten-adds beyond 256 bits. Whether a zero-extended inner add may be merged
// is decided on the sum of its terms' upper bounds, a natural number that was
// once held in a 256-bit word.
// @wide_chain: an add of 300-bit leaves indexed past that word (an APInt
// assertion).
// @wide_zext_ok / @wide_zext_wrap: @zext_ok and @zext_wrap of flatten_adds.mlir
// at 300 bits: the test still tells the inner add that cannot wrap from the one
// that can.
// @wrap255: no value is wider than 256 bits and nothing asserted. The bounds of
// three free 255-bit addends sum to 3*(2^255-1), which is 2^255-3 modulo 2^256
// and so read as "below 2^255, cannot wrap": the inner add was merged through
// its zero-extension, which changes the function (a = b = 2^254, c = d = 0
// gives 0 before and 2^255 after). It must stay.
// @mul8 only switches the pass on: it runs on a design that holds a multiplier
// of min-width or more, so a wide adder alone never reached this code.
// All are proven equal to the original by a Yosys miter
// (scripts/circt_flow/tests/test_arith_lowering.py).
//
// CHECK: flatten-adds:
// CHECK-LABEL: hw.module @wide_chain
// CHECK: comb.add %a, %b, %c : i300
// The inner 299-bit add cannot wrap and is merged: one add is left.
// CHECK-LABEL: hw.module @wide_zext_ok
// CHECK-NOT: comb.add {{.*}} : i299
// CHECK: comb.add {{.*}} : i301
// The inner 300-bit add can wrap and stays.
// CHECK-LABEL: hw.module @wide_zext_wrap
// CHECK: comb.add %a, %b : i300
// CHECK: comb.add {{.*}} : i301
// The inner 255-bit add can wrap and stays.
// CHECK-LABEL: hw.module @wrap255
// CHECK: comb.add {{.*}} : i255
// CHECK: comb.add {{.*}} : i256
// CHECK-LABEL: hw.module @mul8

hw.module @wide_chain(in %a : i300, in %b : i300, in %c : i300, out o : i300) {
  %0 = comb.add %a, %b : i300
  %1 = comb.add %0, %c : i300
  hw.output %1 : i300
}

hw.module @wide_zext_ok(in %a : i298, in %b : i298, in %c : i301, in %d : i301, out o : i301) {
  %z = hw.constant 0 : i1
  %z2 = hw.constant 0 : i2
  %ae = comb.concat %z, %a : i1, i298
  %be = comb.concat %z, %b : i1, i298
  %0 = comb.add %ae, %be : i299
  %1 = comb.concat %z2, %0 : i2, i299
  %3 = comb.add %1, %c, %d : i301
  hw.output %3 : i301
}

hw.module @wide_zext_wrap(in %a : i300, in %b : i300, in %c : i301, in %d : i301, out o : i301) {
  %z = hw.constant 0 : i1
  %0 = comb.add %a, %b : i300
  %1 = comb.concat %z, %0 : i1, i300
  %2 = comb.add %1, %c : i301
  %3 = comb.add %2, %d : i301
  hw.output %3 : i301
}

hw.module @wrap255(in %a : i255, in %b : i255, in %c : i255, in %d : i256, out o : i256) {
  %z = hw.constant 0 : i1
  %0 = comb.add %a, %b, %c : i255
  %1 = comb.concat %z, %0 : i1, i255
  %2 = comb.add %1, %d : i256
  hw.output %2 : i256
}

hw.module @mul8(in %a : i8, in %b : i8, out o : i8) {
  %0 = comb.mul %a, %b : i8
  hw.output %0 : i8
}
