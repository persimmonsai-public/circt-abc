// RUN: circt-abc-opt "--map-compressor-cells=enable-compressor-cells=true liberty=%S/adders.lib" %s 2>&1 >/dev/null | FileCheck %s --check-prefix=DEF
// RUN: circt-abc-opt "--map-compressor-cells=enable-compressor-cells=true liberty=%S/adders.lib booth=radix4" %s 2>&1 >/dev/null | FileCheck %s --check-prefix=R4
// RUN: circt-abc-opt "--map-compressor-cells=enable-compressor-cells=true liberty=%S/adders.lib booth=radix4 booth-min-width=9" %s 2>&1 >/dev/null | FileCheck %s --check-prefix=AND
// RUN: circt-abc-opt "--map-compressor-cells=enable-compressor-cells=true liberty=%S/adders.lib booth=radix4" %s 2>/dev/null | FileCheck %s
// RUN: not circt-abc-opt "--map-compressor-cells=enable-compressor-cells=true liberty=%S/adders.lib booth=radix8" %s 2>&1 >/dev/null | FileCheck %s --check-prefix=ERR
//
// A zero-extended 16 x 8 multiply and a multiply by a constant. booth=radix4
// encodes the 8-bit operand (5 rows of 17 bits; CIRCT's lowering takes an AND
// array of 8 rows here, as the operand is under its 16-bit Booth threshold),
// keeps each row's sign as one complemented bit plus one constant row instead
// of sign-extending every row to 24 bits, and multiplies by the constant
// 46811 = 2^16 - 2^14 - 2^11 - 2^8 - 2^5 - 2^2 - 1 with 7 rows (CSD) instead
// of its 11 one bits. Function: random simulation against comb.mul (1M
// vectors, 0 mismatches) of these and other shapes, including an 8x8 set
// (sign-extended operand, modular product, constants) checked on 1M random
// vectors over its 2^16 inputs.

// DEF: [map-compressor-cells] 2 compressor tree(s), 285 input bit(s) -> 189 TFA + 19 THA
// R4: [map-compressor-cells] booth=radix4: 2 multiplier(s) given their own partial products
// R4: [map-compressor-cells] 2 compressor tree(s), 187 input bit(s) -> 105 TFA + 24 THA
// AND: [map-compressor-cells] 2 compressor tree(s), 223 input bit(s) -> 140 TFA + 21 THA
// ERR: map-compressor-cells: booth= takes radix4 or nothing

// CHECK-LABEL: hw.module @top
// CHECK-NOT: comb.mul
// CHECK-NOT: datapath.
// CHECK: hw.instance "cmp_fa_0" @TFA
// CHECK: hw.output

hw.module @top(in %a : i16, in %b : i8, out p : i24, out q : i24) {
  %z8 = hw.constant 0 : i8
  %z16 = hw.constant 0 : i16
  %aw = comb.concat %z8, %a : i8, i16
  %bw = comb.concat %z16, %b : i16, i8
  %m = comb.mul %aw, %bw : i24
  %k = hw.constant 46811 : i24
  %n = comb.mul %aw, %k : i24
  hw.output %m, %n : i24, i24
}
