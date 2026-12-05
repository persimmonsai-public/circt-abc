// RUN: circt-abc-opt %s --retime-registers="mode=none witness=true" 2>/dev/null | FileCheck %s --check-prefix=GOLD
// RUN: circt-abc-opt %s --retime-registers="witness=true emit-init=true report=%t.json" 2>/dev/null | FileCheck %s --check-prefix=GATE
// RUN: FileCheck %s --check-prefix=JSON < %t.json
// mode=none moves nothing but exposes every movable register bit as an
// rtw_* output; a retimed run exposes, under the same names, logic over the
// retimed state equal to each original register (here all 16 exist).
// GOLD: hw.module @en({{.*}}out rtw_r1_bit0 : i1{{.*}}out rtw_r2_bit7 : i1)
// GOLD-NOT: _rt0
// GATE: hw.module @en({{.*}}out rtw_r1_bit0 : i1{{.*}}out rtw_r2_bit7 : i1)
// GATE: _rt0
// JSON: "witness_missing": 0
hw.module @en(in %clk : i1, in %en : i1, in %a : i8, in %b : i8, out p : i8) {
  %c = seq.to_clock %clk
  %m = comb.mul %a, %b : i8
  %h1 = comb.mux %en, %m, %r1 : i8
  %r1 = seq.firreg %h1 clock %c : i8
  %h2 = comb.mux %en, %r1, %r2 : i8
  %r2 = seq.firreg %h2 clock %c : i8
  hw.output %r2 : i8
}
