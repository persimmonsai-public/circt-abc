// RUN: circt-abc-opt --lower-scf-if-to-mux %s | FileCheck %s

// A side-effect-free scf.if yielding a struct becomes a mux of its bits.
// CHECK-LABEL: hw.module @struct_if
// CHECK-NOT: scf.if
// CHECK: comb.mux
// CHECK: hw.output
hw.module @struct_if(in %c : i1, in %a : i13, in %b : i13, out y : i13) {
  %sb = hw.bitcast %b : (i13) -> !hw.struct<row: i5, f: i1, g: i1, sel: i2, bank: i1, fmt: i2, v: i1>
  %r = scf.if %c -> (!hw.struct<row: i5, f: i1, g: i1, sel: i2, bank: i1, fmt: i2, v: i1>) {
    %sa = hw.bitcast %a : (i13) -> !hw.struct<row: i5, f: i1, g: i1, sel: i2, bank: i1, fmt: i2, v: i1>
    scf.yield %sa : !hw.struct<row: i5, f: i1, g: i1, sel: i2, bank: i1, fmt: i2, v: i1>
  } else {
    scf.yield %sb : !hw.struct<row: i5, f: i1, g: i1, sel: i2, bank: i1, fmt: i2, v: i1>
  }
  %o = hw.bitcast %r : (!hw.struct<row: i5, f: i1, g: i1, sel: i2, bank: i1, fmt: i2, v: i1>) -> i13
  hw.output %o : i13
}

// Nested, integer results: innermost first, no scf.if left.
// CHECK-LABEL: hw.module @nested
// CHECK-NOT: scf.if
// CHECK: comb.mux
hw.module @nested(in %c : i1, in %d : i1, in %a : i8, in %b : i8, out y : i8) {
  %r = scf.if %c -> (i8) {
    %s = scf.if %d -> (i8) {
      %x = comb.add %a, %b : i8
      scf.yield %x : i8
    } else {
      scf.yield %a : i8
    }
    scf.yield %s : i8
  } else {
    scf.yield %b : i8
  }
  hw.output %r : i8
}
