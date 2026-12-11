// RUN: circt-abc-opt %s --retime-registers 2>&1 >/dev/null | FileCheck %s --check-prefix=SEP
// RUN: circt-abc-opt %s --retime-registers=merge-enables=true 2>&1 >/dev/null | FileCheck %s --check-prefix=MERGE
// RUN: circt-abc-opt %s --retime-registers=merge-enables=true 2>/dev/null | FileCheck %s --check-prefix=IR
// RUN: circt-abc-opt %s --retime-registers="merge-enables=true report=%t.json" >/dev/null 2>&1 && FileCheck %s --check-prefix=REPORT < %t.json
//
// An input stage that loads when %en is high (a hold mux, or a clock-gate
// cell's gated clock), a multiplier, and a free-running output stage. One
// class at a time, the output stage is retimed first with the input stage
// fixed at the ports, then the input stage with the output stage fixed:
// the last segment keeps half the logic. With merge-enables both are one
// graph: the moved input registers keep their enable (hold mux / gated
// clock), the output stage stays free-running, and the depth is split in
// three.
//
// SEP: [retime-registers] hold | retimed regs 16->34 levels 23->12 | retimed regs 8->18 levels 12->6{{$}}
// SEP: [retime-registers] gated | retimed regs 16->34 levels 23->12 | retimed regs 8->18 levels 12->6{{$}}
// MERGE: [retime-registers] hold | retimed regs 24->53 levels 23->8{{$}}
// MERGE: [retime-registers] gated | retimed regs 24->53 levels 23->8{{$}}
//
// Two gated classes at one register position (the words of a FIFO after
// the pipeline): they stay out of the merge, the input stage joins it.
// MERGE: [retime-registers] fifo | retimed regs 24->53 levels 23->8 | unchanged: {{[^|]*}} | unchanged: {{[^|]*$}}
//
// A gated register that also holds through logic (a loop): its class stays
// out; the free-running register after it joins the merge.
// MERGE: [retime-registers] loop | retimed regs 32->68 levels 23->9 | unchanged: {{[^|]*$}}
//
// A loop inside the free-running class itself (a register that holds
// through logic): those registers stay put, the rest merges.
// SEP: [retime-registers] floop | retimed regs 16->33 levels 25->13 | retimed regs 16->29 levels 13->7{{$}}
// MERGE: [retime-registers] floop | retimed regs 24->57 levels 25->9{{$}}
//
// IR-LABEL: hw.module @hold
// IR: comb.mux %en
// IR-LABEL: hw.module @gated
// IR-NOT: comb.mux %en
// IR: %[[G:.+]] = seq.to_clock %clock_gate_0.ECK
// IR: seq.firreg {{.*}} clock %[[G]]
// IR-LABEL: hw.module @fifo
//
// (The report's keys are sorted: a module's classes come before its name.)
// REPORT: "merged": [
// REPORT-NEXT: {
// REPORT-NEXT: "enable": false,
// REPORT-NEXT: "gated": false,
// REPORT-NEXT: "registers_before": 8
// REPORT: "enable": true,
// REPORT-NEXT: "gated": false,
// REPORT-NEXT: "registers_before": 16
// REPORT: "module": "hold"
// REPORT: "gated": true,
// REPORT-NEXT: "registers_before": 16
// REPORT: "module": "gated"
// REPORT: "merge_dropped": [
// REPORT: "why": "shares a register position with another class"
// REPORT: "why": "shares a register position with another class"
// REPORT: "module": "fifo"
// REPORT: "first": "t0_bit0"
// REPORT: "why": "has registers on a loop"
// REPORT: "module": "loop"
// REPORT: "merge_pinned_on_loops": 8
// REPORT: "module": "floop"

hw.module.extern @ICG(in %CK : i1, in %E : i1, in %SE : i1, out ECK : i1)

hw.module @hold(in %clk : i1, in %en : i1, in %a : i8, in %b : i8, out p : i8) {
  %c = seq.to_clock %clk
  %ha = comb.mux %en, %a, %ra : i8
  %ra = seq.firreg %ha clock %c : i8
  %hb = comb.mux %en, %b, %rb : i8
  %rb = seq.firreg %hb clock %c : i8
  %m = comb.mul %ra, %rb : i8
  %p = seq.firreg %m clock %c : i8
  hw.output %p : i8
}

hw.module @gated(in %clk : i1, in %en : i1, in %a : i8, in %b : i8, out p : i8) {
  %false = hw.constant false
  %c = seq.to_clock %clk
  %clock_gate_0.ECK = hw.instance "clock_gate_0" @ICG(CK: %clk: i1, E: %en: i1, SE: %false: i1) -> (ECK: i1)
  %g = seq.to_clock %clock_gate_0.ECK
  %ra = seq.firreg %a clock %g : i8
  %rb = seq.firreg %b clock %g : i8
  %m = comb.mul %ra, %rb : i8
  %p = seq.firreg %m clock %c : i8
  hw.output %p : i8
}

hw.module @fifo(in %clk : i1, in %en : i1, in %w0 : i1, in %w1 : i1, in %sel : i1,
                in %a : i8, in %b : i8, out p : i8) {
  %false = hw.constant false
  %c = seq.to_clock %clk
  %clock_gate_0.ECK = hw.instance "clock_gate_0" @ICG(CK: %clk: i1, E: %en: i1, SE: %false: i1) -> (ECK: i1)
  %g = seq.to_clock %clock_gate_0.ECK
  %clock_gate_1.ECK = hw.instance "clock_gate_1" @ICG(CK: %clk: i1, E: %w0: i1, SE: %false: i1) -> (ECK: i1)
  %g0 = seq.to_clock %clock_gate_1.ECK
  %clock_gate_2.ECK = hw.instance "clock_gate_2" @ICG(CK: %clk: i1, E: %w1: i1, SE: %false: i1) -> (ECK: i1)
  %g1 = seq.to_clock %clock_gate_2.ECK
  %ra = seq.firreg %a clock %g : i8
  %rb = seq.firreg %b clock %g : i8
  %m = comb.mul %ra, %rb : i8
  %p = seq.firreg %m clock %c : i8
  %q0 = seq.firreg %p clock %g0 : i8
  %q1 = seq.firreg %p clock %g1 : i8
  %o = comb.mux %sel, %q1, %q0 : i8
  hw.output %o : i8
}

hw.module @loop(in %clk : i1, in %en : i1, in %a : i8, in %b : i8, in %t : i8,
                out p : i8, out tq : i8) {
  %false = hw.constant false
  %c = seq.to_clock %clk
  %clock_gate_0.ECK = hw.instance "clock_gate_0" @ICG(CK: %clk: i1, E: %en: i1, SE: %false: i1) -> (ECK: i1)
  %g = seq.to_clock %clock_gate_0.ECK
  %clock_gate_1.ECK = hw.instance "clock_gate_1" @ICG(CK: %clk: i1, E: %en: i1, SE: %false: i1) -> (ECK: i1)
  %g1 = seq.to_clock %clock_gate_1.ECK
  %ra = seq.firreg %a clock %g : i8
  %rb = seq.firreg %b clock %g : i8
  %m = comb.mul %ra, %rb : i8
  %p = seq.firreg %m clock %c : i8
  // a gated register that also holds through logic: t0 = en2 ? t : t0
  %x = comb.xor %t, %t0 : i8
  %y = comb.and %x, %t : i8
  %n = comb.xor %y, %t0 : i8
  %t0 = seq.firreg %n clock %g1 : i8
  %t1 = seq.firreg %t0 clock %c : i8
  %pt = comb.xor %p, %t1 : i8
  hw.output %pt, %t1 : i8, i8
}

hw.module @floop(in %clk : i1, in %en : i1, in %a : i8, in %b : i8, in %t : i8,
                 out p : i8) {
  %false = hw.constant false
  %c = seq.to_clock %clk
  %clock_gate_0.ECK = hw.instance "clock_gate_0" @ICG(CK: %clk: i1, E: %en: i1, SE: %false: i1) -> (ECK: i1)
  %g = seq.to_clock %clock_gate_0.ECK
  %ra = seq.firreg %a clock %g : i8
  %rb = seq.firreg %b clock %g : i8
  %m = comb.mul %ra, %rb : i8
  // a free-running register that holds through logic (a loop in the
  // free-running class itself), combined with the datapath
  %x = comb.xor %t, %t0 : i8
  %y = comb.and %x, %t : i8
  %n = comb.xor %y, %t0 : i8
  %t0 = seq.firreg %n clock %c : i8
  %mt = comb.xor %m, %t0 : i8
  %p = seq.firreg %mt clock %c : i8
  hw.output %p : i8
}
