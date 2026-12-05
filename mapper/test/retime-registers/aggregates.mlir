// RUN: circt-abc-opt %s --retime-registers 2>&1 >/dev/null | FileCheck %s
// RUN: circt-abc-opt %s --retime-registers 2>/dev/null | FileCheck %s --check-prefix=IR
// What a real core brings along (ibex): a struct-typed register with an
// aggregate reset value, an aggregate constant on an output port, and a
// wildcard equality. The struct register is retimed as bits; the port
// keeps its type.
// CHECK: [retime-registers] agg | retimed
// IR-LABEL: hw.module @agg
// IR-SAME: out cfg : !hw.array<2xstruct<rsp: i1>>
// IR-NOT: comb.icmp weq
hw.module @agg(in %clk : i1, in %rst : i1, in %a : i8, in %b : i8,
               out p : !hw.struct<lo: i8, hi: i8>, out cfg : !hw.array<2xstruct<rsp: i1>>,
               out hit : i1) {
  %c = seq.to_clock %clk
  %m = comb.mul %a, %b : i8
  %n = comb.add %a, %b : i8
  %s = hw.struct_create (%m, %n) : !hw.struct<lo: i8, hi: i8>
  %zero = hw.aggregate_constant [0 : i8, 0 : i8] : !hw.struct<lo: i8, hi: i8>
  %r1 = seq.firreg %s clock %c reset async %rst, %zero : !hw.struct<lo: i8, hi: i8>
  %r2 = seq.firreg %r1 clock %c reset async %rst, %zero : !hw.struct<lo: i8, hi: i8>
  %k = hw.aggregate_constant [[false], [true]] : !hw.array<2xstruct<rsp: i1>>
  %h = comb.icmp weq %a, %b : i8
  hw.output %r2, %k, %h : !hw.struct<lo: i8, hi: i8>, !hw.array<2xstruct<rsp: i1>>, i1
}
