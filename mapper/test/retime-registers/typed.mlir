// RUN: circt-abc-opt %s --retime-registers="report=%t.lv.json" 2>&1 >/dev/null | FileCheck %s --check-prefix=LEVELS
// RUN: FileCheck %s --check-prefix=LVJSON < %t.lv.json
// RUN: circt-abc-opt %s --retime-registers="delay-model=typed and-delay-ps=10 xor-delay-ps=30 report=%t.ty.json" 2>&1 >/dev/null | FileCheck %s --check-prefix=TYPED
// RUN: FileCheck %s --check-prefix=TYJSON < %t.ty.json
// RUN: circt-abc-opt %s --retime-registers="delay-model=typed and-delay-ps=10 xor-delay-ps=15 fanout-delay-ps=5 report=%t.fo.json" >/dev/null 2>&1 && FileCheck %s --check-prefix=FANOUT < %t.fo.json
// RUN: circt-abc-opt %s --retime-registers="delay-model=typed and-delay-ps=10 xor-delay-ps=15 fanout-delay-ps=5 fanout-limit=2 report=%t.tree.json" >/dev/null 2>&1 && FileCheck %s --check-prefix=TREE < %t.tree.json
// RUN: circt-abc-opt %s --retime-registers="mode=target target-ps=80 delay-model=typed and-delay-ps=10 xor-delay-ps=30 report=%t.tg.json" >/dev/null 2>&1 && FileCheck %s --check-prefix=TARGET < %t.tg.json

// A chain of XORs into a wide AND, two registers behind it. Bit-blasted,
// each XOR is three ANDs on two levels and the AND is a balanced tree: 3
// XOR levels + 4 AND levels = 10 levels. delay-model=levels balances
// levels; delay-model=typed balances ps: an XOR pattern (the top AND of
// two inverted ANDs over the same pair, opposite polarities) costs
// xor-delay-ps, an AND and-delay-ps, so the XORs weigh 3x here, the period
// before is 3*30 + 4*10 = 130 ps and the registers sit differently (period
// 50 ps where the level balance would leave 60). A fanout term adds
// fanout-delay-ps per load beyond the first (x1 drives three outputs and
// the next XOR); fanout-limit caps it as a buffer tree. mode=target stops
// at the first solution within the target in ps (target 80 ps: period 70
// with 7 registers, against 12 at the minimum period).

// LEVELS: [retime-registers] top | retimed regs 2->9 levels 10->4
// LVJSON: "nodes_xor": 0,
// LVJSON: "period_after_levels": 4,
// LVJSON: "period_after_ps": 80,
// LVJSON: "period_before_levels": 10,
// LVJSON: "period_before_ps": 200,

// TYPED: [retime-registers] top | retimed regs 2->12 levels 13->5
// TYJSON: "nodes_xor": 4,
// TYJSON: "period_after_levels": 5,
// TYJSON: "period_after_ps": 50,
// TYJSON: "period_before_levels": 13,
// TYJSON: "period_before_ps": 130,

// FANOUT: "period_after_ps": 40,
// FANOUT: "period_before_ps": 110,
// TREE: "period_after_ps": 40,
// TREE: "period_before_ps": 105,

// TARGET: "period_after_ps": 70,
// TARGET: "registers_after": 7,

hw.module @top(in %clk : i1, in %a : i1, in %b : i1, in %c : i1, in %d : i1,
               in %e : i1, in %f : i1, in %g : i1, in %h : i1, in %i : i1,
               in %j : i1, in %k : i1, in %l : i1, in %m : i1,
               out q : i1, out o1 : i1, out o2 : i1, out o3 : i1) {
  %ck = seq.to_clock %clk
  %x1 = comb.xor %a, %b : i1
  %x2 = comb.xor %x1, %c : i1
  %x3 = comb.xor %x2, %d : i1
  %x4 = comb.xor %x3, %e : i1
  %y1 = comb.and %x4, %f : i1
  %y2 = comb.and %y1, %g : i1
  %y3 = comb.and %y2, %h : i1
  %y4 = comb.and %y3, %i : i1
  %y5 = comb.and %y4, %j : i1
  %y6 = comb.and %y5, %k : i1
  %y7 = comb.and %y6, %l : i1
  %y8 = comb.and %y7, %m : i1
  %r1 = seq.firreg %y8 clock %ck : i1
  %r2 = seq.firreg %r1 clock %ck : i1
  hw.output %r2, %x1, %x1, %x1 : i1, i1, i1, i1
}
