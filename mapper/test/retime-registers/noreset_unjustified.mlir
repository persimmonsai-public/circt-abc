// RUN: circt-abc-opt %s --retime-registers 2>&1 >/dev/null | FileCheck %s --check-prefix=SUM
// RUN: circt-abc-opt %s --retime-registers=report=%t.json >/dev/null 2>&1 && FileCheck %s --check-prefix=JSON < %t.json

// "Logic, then two registers at the output" with no reset, where no input
// makes every register's next state 0: the registers hold a product and its
// complement, so the all-zero state the justification search looks for does
// not exist. A class without a reset has no initial state to keep, so it still
// retimes backward into the multiplier (the class is reported unjustified;
// its new registers get no initial value).

// SUM: [retime-registers] top | retimed regs
// JSON: "justified": false
// JSON: "reset": "none"
// JSON: "status": "retimed"

hw.module @top(in %clk : i1, in %a : i6, in %b : i6, out p : i12, out n : i12) {
  %c = seq.to_clock %clk
  %z = hw.constant 0 : i6
  %ones = hw.constant -1 : i12
  %aw = comb.concat %z, %a : i6, i6
  %bw = comb.concat %z, %b : i6, i6
  %m = comb.mul %aw, %bw : i12
  %nm = comb.xor %m, %ones : i12
  %d = comb.concat %nm, %m : i12, i12
  %r1 = seq.firreg %d clock %c : i24
  %r2 = seq.firreg %r1 clock %c : i24
  %p = comb.extract %r2 from 0 : (i24) -> i12
  %n = comb.extract %r2 from 12 : (i24) -> i12
  hw.output %p, %n : i12, i12
}
