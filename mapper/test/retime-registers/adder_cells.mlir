// RUN: circt-abc-opt %s --map-compressor-cells="enable-compressor-cells=true liberty=%S/../extract-adder-cells/adders.lib" --retime-registers="adder-cells=true liberty=%S/../extract-adder-cells/adders.lib min-area=true" 2>&1 >/dev/null | FileCheck %s --check-prefix=SUM
// RUN: circt-abc-opt %s --map-compressor-cells="enable-compressor-cells=true liberty=%S/../extract-adder-cells/adders.lib" --retime-registers="min-area=true" 2>&1 >/dev/null | FileCheck %s --check-prefix=HOST
// RUN: circt-abc-opt %s --map-compressor-cells="enable-compressor-cells=true liberty=%S/../extract-adder-cells/adders.lib" --retime-registers="adder-cells=true liberty=%S/../extract-adder-cells/adders.lib min-area=true" 2>/dev/null | FileCheck %s
// RUN: circt-abc-opt %s --map-compressor-cells="enable-compressor-cells=true liberty=%S/../extract-adder-cells/adders.lib" --retime-registers="adder-cells=true liberty=%S/../extract-adder-cells/adders.lib min-area=true" 2>/dev/null | FileCheck %s --check-prefixes=NOSYN,REG
// RUN: circt-abc-opt %s --map-compressor-cells="enable-compressor-cells=true liberty=%S/../extract-adder-cells/adders.lib" --retime-registers="adder-cells=true liberty=%S/../extract-adder-cells/adders.lib min-area=true report=%t.json" > /dev/null 2>&1 && FileCheck %s --check-prefix=REP < %t.json
// RUN: not circt-abc-opt %s --retime-registers="adder-cells=true" 2>&1 >/dev/null | FileCheck %s --check-prefix=ERR

// A 3-stage pipelined 8x8 multiplier written as "logic, then three registers
// at the output", with its compressor tree already built from adder cells
// (map-compressor-cells). With adder-cells each cell is a sum node and a
// carry node held at one lag: the registers move into the tree, between
// cells, and every cell is a cell instance again afterwards. Without it the
// cells are fixed (host) and only the logic around them moves, so the
// period estimate ignores the tree (12 levels against 28).

// SUM: [retime-registers] top | retimed regs 48->107 levels 28->8 (min-area 117->107: ok) | adder cells 35 full + 7 half (0 split)
// HOST: [retime-registers] top | retimed regs 48->96 levels 12->3 (min-area 111->96: ok){{$}}

// CHECK-LABEL: hw.module @top
// CHECK-COUNT-35: hw.instance "cmp_fa_{{[0-9]+}}" @TFA
// CHECK: hw.output

// Registers inside the tree: a register holds a cell output.
// REG: seq.firreg %cmp_{{[fh]}}a_{{[0-9]+}}.{{S|CO}} clock
// NOSYN-NOT: synth.
// NOSYN-NOT: circt_abc.retime_cell_levels

// REP: "adder_cells": {
// REP-NEXT: "full": 35,
// REP-NEXT: "half": 7,
// REP-NEXT: "split": 0

// ERR: retime-registers: adder-cells needs liberty=

hw.module @top(in %clk : i1, in %a : i8, in %b : i8, out p : i16) {
  %c = seq.to_clock %clk
  %z = hw.constant 0 : i8
  %aw = comb.concat %z, %a : i8, i8
  %bw = comb.concat %z, %b : i8, i8
  %m = comb.mul %aw, %bw : i16
  %r1 = seq.firreg %m clock %c : i16
  %r2 = seq.firreg %r1 clock %c : i16
  %r3 = seq.firreg %r2 clock %c : i16
  hw.output %r3 : i16
}
