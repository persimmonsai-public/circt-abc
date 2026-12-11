// RUN: circt-abc-opt "--extract-adder-cells=enable=true liberty=%S/adders.lib" %s 2>&1 | FileCheck %s
// RUN: circt-abc-opt "--extract-adder-cells=enable=true liberty=%S/adders.lib half-adders=true" %s 2>&1 | FileCheck %s --check-prefix=HA
// RUN: circt-abc-opt "--extract-adder-cells=enable=true liberty=%S/adders.lib" %s | circt-abc-opt --canonicalize | FileCheck %s --check-prefix=IR
//
// Single-bit logic as the retimer leaves it. @fa: a full adder written as
// xor/and/or bits. @sub: a full subtractor bit (the carry is the majority of
// a, !b, c), so the cell reads !b and the sum comes out directly. @ha: a half
// adder, replaced only with half-adders=true. @reg: the sum's and the
// carry's leaves differ (the carry reads a register in place of c): no cell.
//
// CHECK: [extract-adder-cells] 2 full adder(s) -> TFA, 0 half adder(s), 1 inverter(s)
// HA: [extract-adder-cells] 2 full adder(s) -> TFA, 2 half adder(s)
// IR-LABEL: hw.module @fa
// IR: %[[F:.+]], %[[S:.+]] = hw.instance "xfa_{{[0-9]+}}" @TFA(A: %{{.+}}: i1, B: %{{.+}}: i1, CI: %{{.+}}: i1)
// IR-NEXT: hw.output %[[S]], %[[F]]
// IR-LABEL: hw.module @sub
// IR: comb.xor bin %b, %true
// IR: hw.instance "xfa_{{[0-9]+}}" @TFA
// IR-LABEL: hw.module @ha
// IR-NOT: hw.instance
// IR-LABEL: hw.module @reg
// IR-NOT: hw.instance

hw.module @fa(in %a : i1, in %b : i1, in %c : i1, out s : i1, out co : i1) {
  %x = comb.xor %a, %b : i1
  %s = comb.xor %x, %c : i1
  %g = comb.and %a, %b : i1
  %p = comb.and %x, %c : i1
  %co = comb.or %g, %p : i1
  hw.output %s, %co : i1, i1
}

hw.module @sub(in %a : i1, in %b : i1, in %c : i1, out d : i1, out bo : i1) {
  %true = hw.constant true
  %nb = comb.xor %b, %true : i1
  %x = comb.xor %a, %nb : i1
  %d = comb.xor %x, %c : i1
  %g = comb.and %a, %nb : i1
  %t = comb.or %a, %nb : i1
  %p = comb.and %t, %c : i1
  %bo = comb.or %g, %p : i1
  hw.output %d, %bo : i1, i1
}

hw.module @ha(in %a : i1, in %b : i1, out s : i1, out co : i1) {
  %s = comb.xor %a, %b : i1
  %co = comb.and %a, %b : i1
  hw.output %s, %co : i1, i1
}

hw.module @reg(in %clk : !seq.clock, in %a : i1, in %b : i1, in %c : i1, out s : i1, out co : i1) {
  %r = seq.firreg %c clock %clk : i1
  %x = comb.xor %a, %b : i1
  %s = comb.xor %x, %c : i1
  %g = comb.and %a, %b : i1
  %p = comb.and %x, %r : i1
  %co = comb.or %g, %p : i1
  hw.output %s, %co : i1, i1
}
