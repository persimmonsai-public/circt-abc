//===- RetimeRegistersPass.cpp ------------------------------*- C++ -*-===//
//
// `--retime-registers` (OFF in the flow by default; `syn.retime.enable`).
//
// Moves `seq.firreg`s through combinational logic to balance the logic
// depth between them (Leiserson-Saxe retiming), on plain registers before
// register-mapper. Everything after it -- flop selection with the right
// clear/preset class, clock gating already applied, multibit banking, ABC
// per stage, P&R -- sees ordinary registers and works unchanged.
//
// Steps, per scope module (the option `modules`, by default every module
// no other module instantiates):
//
//  1. Inline the scope's child instances (private hw.modules with a body),
//     recursively, so registers in one instance and the logic in another
//     (the ip-lib's `cip_pipe_reg` after a combinational block) are one
//     graph. Modules left without an instance are erased when private.
//  2. Enables. A register whose next value is a mux tree over its own
//     output, next = H ? q : D, is rewritten as a register on a marked
//     `seq.clock_gate(clk, !H)` loading D. Registers on one gate form one
//     class (the move of an enabled register is only legal together with
//     registers of the same enable); the hold muxes are restored at the
//     end (step 7). A sync reset folded into logic by register-legalize,
//     mux(rst, rv, mux(en, d, q)), becomes enable `rst | en` with data
//     `mux(rst, rv, d)`: the reset is logic the registers may cross.
//  3. Bit-blast. Multi-bit registers are split into single bits, and the
//     module's logic is lowered to an and-inverter graph (the same pipeline
//     abc-bridge runs: optional datapath compressor trees, comb-to-synth,
//     word-to-bits, lower-variadic), so a register can stop at any AND
//     node, inside a multiplier array. `adder-arch` names the prefix
//     architecture of the carry-propagate adds built here (the flow's
//     set-adder-arch runs after this pass and never reaches them). With
//     `adder-cells`, the liberty's full/half-adder instances a multiplier's
//     tree was built from (map-compressor-cells, run before) are not
//     bit-blasted: each becomes a sum node and a carry node with the cell's
//     delay, tied to one lag, and is the cell instance again after step 7.
//  4. Per register class (clock value, async reset signal), build the
//     retiming graph: a vertex per single-bit logic op (unit delay for an
//     AND, 0 for a constant), the host vertex for everything else (ports,
//     instance pins, registers of other classes or fixed registers, multi-
//     bit ops), edge weights = registers of the class on the connection.
//     Registers with an inner symbol, a preset, or a name matching
//     `dont-touch` are fixed.
//     A path from an input port starts at that port's arrival time
//     (`input-arrival-ps`, per port `input-arrivals`: the time into the
//     cycle the driving logic outside delivers it), in levels of
//     `node-delay-ps`; by default 0, the clock edge.
//     `delay-model=typed` replaces unit levels by delays in ps: an AND
//     node `and-delay-ps`, an XOR / MUX pattern (three ANDs) the XOR / MUX
//     cell's delay, plus `fanout-delay-ps` per extra load on the net a
//     node (or a host register) drives, as a buffer tree beyond
//     `fanout-limit` loads; the graph's unit is then 1 ps.
//     `merge-enables`: one class at a time, an enabled input stage and the
//     free-running pipeline behind it split the logic badly (the pipeline
//     is balanced first with the input stage still at the ports). With the
//     option, the free-running class of a clock (no enable, no reset) is
//     retimed in one graph with that clock's enabled and clock-gated
//     classes without a reset. Every edge says phase(to) = phase(from) + w
//     (host signals and constants get a phase per use); a register's
//     position on its path is its stem's phase plus its depth. Where every
//     position of a connected component holds registers of a single class,
//     the solution is legal with each new register given the class of its
//     position: crossing a node, all registers that cross it sit at the
//     same position, so they share one clock and enable, and a hold (an
//     enable or a gated clock) commutes with the logic it is moved
//     through. Classes that share a position with another class (the
//     words of a FIFO) or have registers on a loop stay out of the merge
//     (part of the host) and are retimed on their own afterwards; the free-
//     running class's own registers on a loop stay where they are.
//  5. Solve. Feasibility of a period c is checked with FEAS-style steps
//     with the host's lag pinned to 0, so port latency never changes:
//     backward steps increment the lag of nodes whose arrival exceeds c
//     (moving registers from their outputs to their inputs) unless a
//     zero-weight path leads to the host; forward steps decrement the lag
//     of nodes whose departure exceeds c unless a zero-weight path leads
//     from the host. Both preserve non-negative edge weights by
//     construction. `mode=min-period` binary-searches the smallest
//     feasible c; `mode=target` uses the period from `target-ps`, and
//     falls back to the minimum when that is infeasible. A solution whose
//     register count exceeds `max-reg-growth` times the original is
//     relaxed towards a longer period. With `min-area`, the reached period
//     is then kept and the register count after fanout sharing minimized
//     (minimum-area retiming as a minimum cut, period constraints added
//     lazily; see minimizeArea), so cuts move to narrow points of the logic.
//     Classes go one at a time, the others fixed; `rounds=N` repeats the
//     pass over the classes (until a round moves nothing), so each is
//     re-balanced against where the others moved.
//  6. Initial and reset values. With the original state s0 (reset values
//     for an async-reset class, the preset or 0 otherwise), a register
//     the retiming moved forward holds a value computed from s0 by
//     ternary simulation; one moved backward needs a pre-history of the
//     original circuit that ends in s0. The pass searches for an input
//     vector under which s0 is a fixed point (64 random lanes per round at
//     several densities, plus all-0 and all-1) and reads the backward
//     values off that stationary history. When none is found for a class
//     with a reset, the class is retimed with forward moves only (its
//     values are then exact) and the report says so; a class without a
//     reset retimes regardless (its values only matter for verification,
//     `emit-init`).
//  7. Rebuild: one register chain per driving signal with taps at each
//     consumer's retimed weight (fanout sharing), original names reused
//     where a register did not move, new ones `<name>_rt<n>`; the hold
//     muxes of enabled classes are restored; the and-inverter graph is
//     converted back to comb.
//
// `report=<file>` writes a JSON summary per module and class: estimated
// period before/after (in AND levels and ps), register counts, locks.
//
//===----------------------------------------------------------------------===//

#include "circt-abc/Passes.h"
#include "../StructuralMapper/LibertyLibrary.h"

#include "circt/Conversion/CombToDatapath.h"
#include "circt/Conversion/CombToSynth.h"
#include "circt/Conversion/DatapathToComb.h"
#include "circt/Conversion/SynthToComb.h"
#include "circt/Dialect/Comb/CombDialect.h"
#include "circt/Dialect/Comb/CombOps.h"
#include "circt/Dialect/Datapath/DatapathDialect.h"
#include "circt/Dialect/HW/HWOps.h"
#include "circt/Dialect/HW/InnerSymbolNamespace.h"
#include "circt/Dialect/Seq/SeqOps.h"
#include "circt/Dialect/HW/HWPasses.h"
#include "circt/Dialect/Synth/SynthDialect.h"
#include "circt/Dialect/Synth/SynthOps.h"
#include "circt/Dialect/Synth/Transforms/SynthPasses.h"
#include "mlir/IR/IRMapping.h"
#include "mlir/IR/SymbolTable.h"
#include "mlir/Pass/PassManager.h"
#include "mlir/Transforms/Passes.h"
#include "llvm/ADT/DenseMap.h"
#include "llvm/ADT/DenseSet.h"
#include "llvm/ADT/SmallVector.h"
#include "llvm/ADT/StringSet.h"
#include "llvm/Support/FormatVariadic.h"
#include "llvm/Support/JSON.h"
#include "llvm/Support/Regex.h"
#include "llvm/Support/raw_ostream.h"

#include <cctype>
#include <chrono>
#include <deque>
#include <functional>
#include <queue>
#include <random>
#include <set>
#include <tuple>

using namespace mlir;
using namespace circt;

namespace circt_abc {
namespace {

static constexpr StringLiteral kEnableMarker = "circt_abc.retime_enable";
// adder-cells: the delay (and-inverter levels) of a node that stands for one
// output of an adder cell.
static constexpr StringLiteral kCellLevels = "circt_abc.retime_cell_levels";
// A register this pass made (rounds > 1): its preset is the emit-init
// value of an earlier round, not a design preset, so it may move again.
static constexpr StringLiteral kRetimedMarker = "circt_abc.retimed";

//===----------------------------------------------------------------------===//
// Retiming graph for one register class
//===----------------------------------------------------------------------===//

struct RtEdge {
  int from;       // driving vertex (0 = host)
  Value stem;     // the signal whose register chain the edge taps
  int to;         // consuming vertex (0 = host)
  OpOperand *use; // the operand to rewire
  int w;          // original register count
  SmallVector<seq::FirRegOp, 2> chain; // regs from the stem (depth 1) on
  int arrival = 0; // from the host: the input port's arrival, in levels
};

struct RtGraph {
  SmallVector<Operation *> nodes; // index i+1 -> vertex i+1
  DenseMap<Operation *, int> vertexOf;
  SmallVector<int> delay; // per vertex, [0] = host
  SmallVector<RtEdge> edges;
  SmallVector<SmallVector<int, 4>> in, out; // edge indices
  SmallVector<seq::FirRegOp> regs;          // movable regs of the class
  DenseMap<Operation *, std::pair<Value, int>> regPos; // reg -> (stem, depth)
  // adder-cells: the vertex held at the same lag as this one (the other
  // output of the same cell), 0 for none.
  SmallVector<int> partner;

  int numVertices() const { return delay.size(); }
};

/// A single-bit logic op the retimer may move registers across.
static bool isLogicNode(Operation *op) {
  if (op->getNumResults() != 1 || op->getNumRegions() != 0)
    return false;
  if (!op->getResult(0).getType().isInteger(1))
    return false;
  if (auto c = dyn_cast<hw::ConstantOp>(op))
    return true;
  bool known = isa<synth::aig::AndInverterOp, synth::XorInverterOp,
                   synth::MuxInverterOp, synth::MajorityOp, comb::AndOp,
                   comb::OrOp, comb::XorOp, comb::MuxOp>(op);
  if (!known)
    return false;
  for (Value v : op->getOperands())
    if (!v.getType().isInteger(1))
      return false;
  return true;
}

static int nodeDelay(Operation *op) {
  if (isa<hw::ConstantOp>(op))
    return 0;
  if (auto lv = op->getAttrOfType<IntegerAttr>(kCellLevels))
    return std::max<int>(1, lv.getInt());
  if (isa<synth::MajorityOp>(op))
    return 2;
  if (isa<synth::XorInverterOp, synth::MuxInverterOp, comb::XorOp,
          comb::MuxOp>(op))
    return 2;
  // and/or: one level per binary node (lower-variadic made them binary).
  unsigned n = std::max<unsigned>(op->getNumOperands(), 2);
  int levels = 0;
  while ((1u << levels) < n)
    ++levels;
  return std::max(levels, 1);
}

/// 64-lane bit-parallel evaluation of a logic node.
static uint64_t evalNode(Operation *op, ArrayRef<uint64_t> ins) {
  if (auto c = dyn_cast<hw::ConstantOp>(op))
    return c.getValue().isZero() ? 0 : ~0ull;
  auto invertible = [&](ArrayRef<bool> inv, unsigned i) {
    return (i < inv.size() && inv[i]) ? ~ins[i] : ins[i];
  };
  if (auto a = dyn_cast<synth::aig::AndInverterOp>(op)) {
    uint64_t r = ~0ull;
    for (unsigned i = 0; i < ins.size(); ++i)
      r &= invertible(a.getInverted(), i);
    return r;
  }
  if (auto x = dyn_cast<synth::XorInverterOp>(op)) {
    uint64_t r = 0;
    for (unsigned i = 0; i < ins.size(); ++i)
      r ^= invertible(x.getInverted(), i);
    return r;
  }
  if (auto m = dyn_cast<synth::MajorityOp>(op)) {
    uint64_t x = invertible(m.getInverted(), 0), y = invertible(m.getInverted(), 1),
             z = invertible(m.getInverted(), 2);
    return (x & y) | (x & z) | (y & z);
  }
  if (auto m = dyn_cast<synth::MuxInverterOp>(op)) {
    uint64_t s = invertible(m.getInverted(), 0), t = invertible(m.getInverted(), 1),
             f = invertible(m.getInverted(), 2);
    return (s & t) | (~s & f);
  }
  if (isa<comb::AndOp>(op)) {
    uint64_t r = ~0ull;
    for (uint64_t v : ins)
      r &= v;
    return r;
  }
  if (isa<comb::OrOp>(op)) {
    uint64_t r = 0;
    for (uint64_t v : ins)
      r |= v;
    return r;
  }
  if (isa<comb::XorOp>(op)) {
    uint64_t r = 0;
    for (uint64_t v : ins)
      r ^= v;
    return r;
  }
  if (isa<comb::MuxOp>(op))
    return (ins[0] & ins[1]) | (~ins[0] & ins[2]);
  llvm_unreachable("not a logic node");
}

/// Ternary (0, 1, X=2) evaluation, used for forward-moved values.
static int evalTernary(Operation *op, ArrayRef<int> ins) {
  // Enumerate the X inputs (few in practice; bounded).
  SmallVector<unsigned> xs;
  for (unsigned i = 0; i < ins.size(); ++i)
    if (ins[i] == 2)
      xs.push_back(i);
  if (xs.size() > 6)
    return 2;
  int result = -1;
  for (unsigned m = 0; m < (1u << xs.size()); ++m) {
    SmallVector<uint64_t> lanes;
    for (int v : ins)
      lanes.push_back(v == 1 ? ~0ull : 0);
    for (unsigned k = 0; k < xs.size(); ++k)
      lanes[xs[k]] = ((m >> k) & 1) ? ~0ull : 0;
    int r = evalNode(op, lanes) & 1;
    if (result == -1)
      result = r;
    else if (result != r)
      return 2;
  }
  return result;
}

//===----------------------------------------------------------------------===//
// The pass
//===----------------------------------------------------------------------===//

struct RetimeRegistersPass
    : public PassWrapper<RetimeRegistersPass, OperationPass<ModuleOp>> {
  MLIR_DEFINE_EXPLICIT_INTERNAL_INLINE_TYPE_ID(RetimeRegistersPass)

  RetimeRegistersPass() = default;
  RetimeRegistersPass(const RetimeRegistersPass &other) : PassWrapper(other) {
    modules = other.modules;
    inlineChildren = other.inlineChildren.getValue();
    mode = other.mode.getValue();
    targetPs = other.targetPs.getValue();
    nodeDelayPs = other.nodeDelayPs.getValue();
    flopOverheadPs = other.flopOverheadPs.getValue();
    useDatapath = other.useDatapath.getValue();
    allowResets = other.allowResets.getValue();
    recognizeEnables = other.recognizeEnables.getValue();
    emitInit = other.emitInit.getValue();
    witness = other.witness.getValue();
    maxRegGrowth = other.maxRegGrowth.getValue();
    dontTouch = other.dontTouch.getValue();
    reportPath = other.reportPath.getValue();
    seed = other.seed.getValue();
    inputArrivalPs = other.inputArrivalPs.getValue();
    inputArrivals = other.inputArrivals;
    delayModel = other.delayModel.getValue();
    andDelayPs = other.andDelayPs.getValue();
    xorDelayPs = other.xorDelayPs.getValue();
    muxDelayPs = other.muxDelayPs.getValue();
    fanoutDelayPs = other.fanoutDelayPs.getValue();
    fanoutLimit = other.fanoutLimit.getValue();
    rounds = other.rounds.getValue();
    mergeEnables = other.mergeEnables.getValue();
    minArea = other.minArea.getValue();
    minAreaWindow = other.minAreaWindow.getValue();
    minAreaRounds = other.minAreaRounds.getValue();
    adderCells = other.adderCells.getValue();
    libertyPath = other.libertyPath.getValue();
    faSumLevels = other.faSumLevels.getValue();
    faCarryLevels = other.faCarryLevels.getValue();
    haSumLevels = other.haSumLevels.getValue();
    haCarryLevels = other.haCarryLevels.getValue();
    adderArch = other.adderArch.getValue();
  }

  StringRef getArgument() const final { return "retime-registers"; }
  StringRef getDescription() const final {
    return "Move seq.firreg registers through bit-blasted combinational "
           "logic to balance logic depth (Leiserson-Saxe), before "
           "register-mapper";
  }

  void getDependentDialects(DialectRegistry &registry) const override {
    registry.insert<hw::HWDialect, comb::CombDialect, seq::SeqDialect,
                    synth::SynthDialect, datapath::DatapathDialect>();
  }

  ListOption<std::string> modules{
      *this, "modules",
      llvm::cl::desc("Modules to retime (default: every module no other "
                     "module instantiates)")};
  Option<bool> inlineChildren{
      *this, "inline",
      llvm::cl::desc("Inline the scope's child instances first"),
      llvm::cl::init(true)};
  Option<std::string> mode{
      *this, "mode",
      llvm::cl::desc("min-period | target (target-ps, falling back to the "
                     "minimum when infeasible) | none (no move: only the "
                     "inlining, bit-splitting and witness ports)"),
      llvm::cl::init("min-period")};
  Option<double> targetPs{*this, "target-ps",
                          llvm::cl::desc("Clock period for mode=target"),
                          llvm::cl::init(0)};
  Option<double> nodeDelayPs{
      *this, "node-delay-ps",
      llvm::cl::desc("Delay of one and-inverter level, for the ps "
                     "estimates and mode=target"),
      llvm::cl::init(20)};
  Option<double> flopOverheadPs{
      *this, "flop-overhead-ps",
      llvm::cl::desc("clk->Q plus setup, subtracted from target-ps"),
      llvm::cl::init(0)};
  Option<bool> useDatapath{
      *this, "use-datapath",
      llvm::cl::desc("Lower arithmetic as compressor trees before "
                     "bit-blasting (as abc-bridge's use-datapath)"),
      llvm::cl::init(true)};
  Option<std::string> allowResets{
      *this, "resets",
      llvm::cl::desc("none: retime only classes without an async reset; "
                     "async: retime async-reset classes too"),
      llvm::cl::init("async")};
  Option<bool> recognizeEnables{
      *this, "enables",
      llvm::cl::desc("Recognize hold-mux enables (and folded sync resets) "
                     "as register classes"),
      llvm::cl::init(true)};
  Option<bool> emitInit{
      *this, "emit-init",
      llvm::cl::desc("Give retimed registers without a reset the computed "
                     "initial value as a preset (for equivalence checks "
                     "only)"),
      llvm::cl::init(false)};
  Option<bool> witness{
      *this, "witness",
      llvm::cl::desc("Equivalence-check aid: aggregate ports become "
                     "integers, and an output port "
                     "rtw_<register> per movable register. mode=none: the "
                     "register itself; retimed: logic over the retimed state "
                     "that equals it (where one exists). A checker proving "
                     "these ports equal too gets an inductive invariant."),
      llvm::cl::init(false)};
  Option<double> maxRegGrowth{
      *this, "max-reg-growth",
      llvm::cl::desc("Largest register count of a class after retiming, "
                     "as a multiple of its count before (0: no limit)"),
      llvm::cl::init(0)};
  Option<std::string> dontTouch{
      *this, "dont-touch",
      llvm::cl::desc("Regex: registers whose name matches never move"),
      llvm::cl::init("")};
  Option<std::string> reportPath{*this, "report",
                                 llvm::cl::desc("JSON report file"),
                                 llvm::cl::init("")};
  Option<double> inputArrivalPs{
      *this, "input-arrival-ps",
      llvm::cl::desc("Arrival of every input port, ps after the clock edge "
                     "(the logic outside that drives it): paths from a port "
                     "start there instead of at 0"),
      llvm::cl::init(0)};
  ListOption<std::string> inputArrivals{
      *this, "input-arrivals",
      llvm::cl::desc("Per-port arrival, regex=ps (the first regex matching "
                     "the port name wins; others get input-arrival-ps)")};
  Option<bool> mergeEnables{
      *this, "merge-enables",
      llvm::cl::desc("Retime the free-running class of a clock together with "
                     "the enabled and clock-gated classes of the same clock "
                     "(no reset) in one graph: a moved register takes the "
                     "class of its position on the path, so an enabled "
                     "register moved into the logic keeps its enable (or "
                     "gated clock). Classes whose positions are ambiguous "
                     "stay separate."),
      llvm::cl::init(false)};
  Option<bool> minArea{
      *this, "min-area",
      llvm::cl::desc("After reaching the period, minimize the register count "
                     "at that period (Leiserson-Saxe minimum-area retiming "
                     "with fanout sharing, as a minimum cut)"),
      llvm::cl::init(false)};
  Option<int> minAreaWindow{
      *this, "min-area-window",
      llvm::cl::desc("min-area: how far a lag may move from the minimum-"
                     "period solution, in cycles"),
      llvm::cl::init(2)};
  Option<int> minAreaRounds{
      *this, "min-area-rounds",
      llvm::cl::desc("min-area: rounds of lazily added period constraints "
                     "before giving up (keeps the minimum-period solution)"),
      llvm::cl::init(100)};
  Option<unsigned> seed{*this, "seed",
                        llvm::cl::desc("Seed of the justification search"),
                        llvm::cl::init(1)};
  Option<std::string> delayModel{
      *this, "delay-model",
      llvm::cl::desc("levels: unit and-inverter levels (XOR/MUX = 2) of "
                     "node-delay-ps; typed: per-node delays in ps by node "
                     "type (and-delay-ps, xor-delay-ps, mux-delay-ps) plus a "
                     "fanout term (fanout-delay-ps, fanout-limit)"),
      llvm::cl::init("levels")};
  Option<double> andDelayPs{
      *this, "and-delay-ps",
      llvm::cl::desc("delay-model=typed: a two-input AND (inverters free) at "
                     "one load (0: node-delay-ps)"),
      llvm::cl::init(0)};
  Option<double> xorDelayPs{
      *this, "xor-delay-ps",
      llvm::cl::desc("delay-model=typed: a two-input XOR at one load (0: two "
                     "AND delays)"),
      llvm::cl::init(0)};
  Option<double> muxDelayPs{
      *this, "mux-delay-ps",
      llvm::cl::desc("delay-model=typed: a 2:1 MUX at one load (0: two AND "
                     "delays)"),
      llvm::cl::init(0)};
  Option<double> fanoutDelayPs{
      *this, "fanout-delay-ps",
      llvm::cl::desc("delay-model=typed: extra delay per load beyond the "
                     "first, on the node (or input / fixed register) that "
                     "drives the net"),
      llvm::cl::init(0)};
  Option<unsigned> fanoutLimit{
      *this, "fanout-limit",
      llvm::cl::desc("delay-model=typed: loads one driver takes before a "
                     "buffer tree is assumed (beyond it the fanout term grows "
                     "with the tree's depth, not the load count; 0: linear)"),
      llvm::cl::init(0)};
  Option<unsigned> rounds{
      *this, "rounds",
      llvm::cl::desc("Passes over the register classes: class by class, the "
                     "others fixed; a later round re-balances a class against "
                     "where the others moved (stops early when a round moves "
                     "nothing)"),
      llvm::cl::init(1)};
  Option<bool> adderCells{
      *this, "adder-cells",
      llvm::cl::desc("Instances of the liberty's full/half-adder cells "
                     "(map-compressor-cells run before this pass) are "
                     "retimed as cells: each becomes a sum node and a carry "
                     "node held at the same lag, and is an instance again "
                     "afterwards (needs liberty=)"),
      llvm::cl::init(false)};
  Option<std::string> libertyPath{
      *this, "liberty",
      llvm::cl::desc("adder-cells: liberty file naming the adder cells"),
      llvm::cl::init("")};
  Option<int> faSumLevels{
      *this, "fa-sum-levels",
      llvm::cl::desc("adder-cells: delay of a full adder's sum, in "
                     "and-inverter levels"),
      llvm::cl::init(4)};
  Option<int> faCarryLevels{
      *this, "fa-carry-levels",
      llvm::cl::desc("adder-cells: delay of a full adder's carry, in "
                     "and-inverter levels"),
      llvm::cl::init(3)};
  Option<int> haSumLevels{
      *this, "ha-sum-levels",
      llvm::cl::desc("adder-cells: delay of a half adder's sum, in "
                     "and-inverter levels"),
      llvm::cl::init(2)};
  Option<int> haCarryLevels{
      *this, "ha-carry-levels",
      llvm::cl::desc("adder-cells: delay of a half adder's carry, in "
                     "and-inverter levels"),
      llvm::cl::init(1)};
  Option<std::string> adderArch{
      *this, "adder-arch",
      llvm::cl::desc("Prefix architecture of the carry-propagate adds the "
                     "bit-blaster builds (RIPPLE-CARRY | SKLANSKEY | "
                     "BRENT-KUNG | KOGGE-STONE; empty: comb-to-synth's width "
                     "heuristic, Kogge-Stone above 32 bits). An add that "
                     "already names one keeps it"),
      llvm::cl::init("")};

  llvm::json::Array report;
  llvm::StringSet<> witnessNames;
  // adder-cells: the liberty's cells, and each expanded cell instance as a
  // (sum, carry) node pair to put back after retiming.
  std::optional<LibertyLibrary> cellLib;
  struct AdderCell {
    hw::HWModuleExternOp decl;
    SmallVector<unsigned, 3> inIdx; // operand slot of node input i
    unsigned sumIdx = 0, carryIdx = 0;
    bool full = true;
  };
  SmallVector<AdderCell, 2> adderCellKinds;
  struct CellPair {
    Operation *sum, *carry;
    unsigned kind;
    StringAttr name;
  };
  SmallVector<CellPair> cellPairs;
  void expandAdderCells(hw::HWModuleOp mod);
  void restoreAdderCells(hw::HWModuleOp mod, llvm::json::Object &out);
  llvm::json::Object cellReport;
  unsigned enBase = 0, enCount = 0; // extractEnables' temporary outputs

  /// A unique port name for register `reg`'s witness.
  StringAttr witnessName(seq::FirRegOp reg) {
    std::string n = "rtw_";
    for (char c : reg.getName())
      n += std::isalnum((unsigned char)c) ? c : '_';
    std::string u = n;
    for (unsigned i = 1; witnessNames.contains(u); ++i)
      u = n + "_" + std::to_string(i);
    witnessNames.insert(u);
    return StringAttr::get(reg.getContext(), u);
  }

  void runOnOperation() override;

  // -- steps --
  void inlineInstances(hw::HWModuleOp top, SymbolTable &symtab);
  void extractEnables(hw::HWModuleOp mod);
  void splitRegisters(hw::HWModuleOp mod);
  LogicalResult bitBlast(hw::HWModuleOp mod);
  bool retimeModule(hw::HWModuleOp mod, llvm::json::Array &classes,
                    unsigned round);
  void restoreEnables(hw::HWModuleOp mod);
  LogicalResult processModule(hw::HWModuleOp m, SymbolTable &symtab,
                              bool instantiated, llvm::json::Array &classes);

  bool isMovable(seq::FirRegOp reg, llvm::Regex *dt) {
    if (!reg.getResult().getType().isInteger(1))
      return false;
    if (reg.getInnerSymAttr() ||
        (reg.getPresetAttr() && !reg->hasAttr(kRetimedMarker)))
      return false;
    if (reg.hasReset()) {
      if (!reg.getIsAsync())
        return false; // register-legalize folds these; leave any survivor
      if (!reg.getResetValue().getDefiningOp<hw::ConstantOp>())
        return false;
    }
    if (dt && dt->match(reg.getName()))
      return false;
    return true;
  }

  /// delay-model=typed: a logic node's own delay in ps at one load (an
  /// n-input AND is a balanced tree of two-input ones).
  double typedNodePs(Operation *op, double andPs) const {
    if (isa<hw::ConstantOp>(op))
      return 0;
    // adder-cells: a cell output's delay is given in and-inverter levels.
    if (auto lv = op->getAttrOfType<IntegerAttr>(kCellLevels))
      return andPs * std::max<int>(1, lv.getInt());
    if (isa<synth::MajorityOp>(op))
      return 2 * andPs;
    if (isa<synth::XorInverterOp, comb::XorOp>(op)) {
      double x = xorDelayPs > 0 ? xorDelayPs.getValue() : 2 * andPs;
      unsigned n = std::max<unsigned>(op->getNumOperands(), 2);
      return x * std::ceil(std::log2((double)n));
    }
    if (isa<synth::MuxInverterOp, comb::MuxOp>(op))
      return muxDelayPs > 0 ? muxDelayPs.getValue() : 2 * andPs;
    return andPs * nodeDelay(op);
  }

  /// delay-model=typed: the fanout term of a net with `loads` loads: linear
  /// up to fanout-limit loads per driver, then one more such stage per
  /// level of the buffer tree P&R would build.
  double fanoutPs(int loads) const {
    if (loads <= 1 || fanoutDelayPs <= 0)
      return 0;
    unsigned lim = fanoutLimit.getValue();
    if (lim < 2 || (unsigned)loads <= lim)
      return fanoutDelayPs * (loads - 1);
    int depth = (int)std::ceil(std::log((double)loads) / std::log((double)lim));
    return fanoutDelayPs * (lim - 1) * depth;
  }
};

//===----------------------------------------------------------------------===//
// 1. Inlining
//===----------------------------------------------------------------------===//

void RetimeRegistersPass::inlineInstances(hw::HWModuleOp top,
                                          SymbolTable &symtab) {
  bool changed = true;
  while (changed) {
    changed = false;
    SmallVector<hw::InstanceOp> insts(top.getBodyBlock()->getOps<hw::InstanceOp>());
    for (hw::InstanceOp inst : insts) {
      auto callee = dyn_cast_or_null<hw::HWModuleOp>(
          symtab.lookup(inst.getModuleNameAttr().getAttr()));
      if (!callee)
        continue; // extern / generated: a black box
      if (callee->hasAttr("circt_abc.keep_hierarchy"))
        continue;
      OpBuilder b(inst);
      IRMapping map;
      for (auto [arg, opnd] :
           llvm::zip(callee.getBodyBlock()->getArguments(), inst.getOperands()))
        map.map(arg, opnd);
      std::string prefix = (inst.getInstanceName() + ".").str();
      SmallVector<Operation *> cloned;
      for (Operation &op : callee.getBodyBlock()->without_terminator())
        cloned.push_back(b.clone(op, map));
      // A graph region uses values before their definition: remap the
      // operands that pointed at the callee once every op is cloned.
      for (Operation *c : cloned)
        for (OpOperand &o : c->getOpOperands())
          if (Value m = map.lookupOrNull(o.get()))
            o.set(m);
      for (Operation *c : cloned) {
        if (auto reg = dyn_cast<seq::FirRegOp>(c)) {
          reg.setNameAttr(b.getStringAttr(prefix + reg.getName().str()));
          if (auto sym = reg.getInnerSymAttr())
            reg.setInnerSymAttr(hw::InnerSymAttr::get(b.getStringAttr(
                prefix + sym.getSymName().getValue().str())));
        } else if (auto ci = dyn_cast<hw::InstanceOp>(c)) {
          ci.setInstanceNameAttr(b.getStringAttr(prefix + ci.getInstanceName().str()));
          if (auto sym = ci.getInnerSymAttr())
            ci.setInnerSymAttr(hw::InnerSymAttr::get(b.getStringAttr(
                prefix + sym.getSymName().getValue().str())));
        } else if (auto inner = c->getAttrOfType<hw::InnerSymAttr>("inner_sym")) {
          c->setAttr("inner_sym",
                     hw::InnerSymAttr::get(b.getStringAttr(
                         prefix + inner.getSymName().getValue().str())));
        }
      }
      auto output = cast<hw::OutputOp>(callee.getBodyBlock()->getTerminator());
      for (auto [res, val] : llvm::zip(inst.getResults(), output.getOperands()))
        res.replaceAllUsesWith(map.lookupOrDefault(val));
      inst.erase();
      changed = true;
    }
  }
}

//===----------------------------------------------------------------------===//
// 2. Enables
//===----------------------------------------------------------------------===//

namespace {
/// next = H ? q : D. H == nullptr with constant `holdConst` stands for a
/// constant hold condition; D == nullptr means "don't care" (q selected).
struct HoldForm {
  Value h;          // i1 or null
  bool holdConst;   // value of H when h is null
  Value d;          // data or null (don't care)
};
} // namespace

static std::optional<HoldForm> decompose(Value x, Value q, OpBuilder &b,
                                         Location loc, unsigned depth) {
  if (x == q)
    return HoldForm{Value(), true, Value()};
  auto mux = x.getDefiningOp<comb::MuxOp>();
  if (!mux || depth == 0) {
    // Any other use of q inside x makes this a data dependency, not a hold.
    return HoldForm{Value(), false, x};
  }
  auto a = decompose(mux.getTrueValue(), q, b, loc, depth - 1);
  auto c = decompose(mux.getFalseValue(), q, b, loc, depth - 1);
  if (!a || !c)
    return std::nullopt;
  // Both sides plain data with no hold: x itself is data.
  if (!a->h && !a->holdConst && !c->h && !c->holdConst)
    return HoldForm{Value(), false, x};
  Value sel = mux.getCond();
  auto asValue = [&](const HoldForm &f) -> Value {
    if (f.h)
      return f.h;
    return hw::ConstantOp::create(b, loc, b.getI1Type(), f.holdConst ? 1 : 0);
  };
  Value h;
  if (!a->h && !c->h && a->holdConst == c->holdConst)
    return HoldForm{Value(), a->holdConst,
                    a->d && c->d ? comb::MuxOp::create(b, loc, sel, a->d, c->d)
                                       .getResult()
                                 : (a->d ? a->d : c->d)};
  h = comb::MuxOp::create(b, loc, sel, asValue(*a), asValue(*c));
  Value d;
  if (a->d && c->d)
    d = comb::MuxOp::create(b, loc, sel, a->d, c->d);
  else
    d = a->d ? a->d : c->d;
  return HoldForm{h, false, d};
}

void RetimeRegistersPass::extractEnables(hw::HWModuleOp mod) {
  SmallVector<std::pair<StringAttr, Value>> anchors;
  enBase = mod.getNumOutputPorts();
  enCount = 0;
  for (auto reg : llvm::make_early_inc_range(
           mod.getBodyBlock()->getOps<seq::FirRegOp>())) {
    if (reg.getInnerSymAttr() || !isa<IntegerType>(reg.getResult().getType()))
      continue;
    if (reg.hasReset() && !reg.getIsAsync())
      continue;
    OpBuilder b(reg);
    auto form = decompose(reg.getNext(), reg.getResult(), b, reg.getLoc(), 16);
    if (!form || !form->h || !form->d)
      continue; // no enable, a pure hold, or not a mux tree
    // The decomposition must not leave q inside D.
    bool qInD = false;
    SmallVector<Value> work{form->d};
    DenseSet<Value> seen;
    while (!work.empty() && !qInD) {
      Value v = work.pop_back_val();
      if (!seen.insert(v).second)
        continue;
      if (v == reg.getResult()) {
        qInD = true;
        break;
      }
      if (Operation *def = v.getDefiningOp())
        if (isa<comb::MuxOp>(def) && seen.size() < 4096)
          for (Value o : def->getOperands())
            work.push_back(o);
    }
    if (qInD)
      continue;
    Value one = hw::ConstantOp::create(b, reg.getLoc(), b.getI1Type(), 1);
    Value en = comb::XorOp::create(b, reg.getLoc(), form->h, one);
    reg->setAttr(kEnableMarker, b.getI32IntegerAttr(anchors.size()));
    anchors.push_back({b.getStringAttr("__rt_en" + Twine(anchors.size())), en});
    reg.getNextMutable().assign(form->d);
  }
  // The enables live on as temporary outputs: they survive bit-blasting
  // (and CSE merges equal ones), and their cones are fixed sinks for the
  // retimer. A marker clock gate would close a loop through the clock pin
  // wherever an enable reads the registers it gates.
  enBase = mod.getNumOutputPorts();
  enCount = anchors.size();
  if (!anchors.empty())
    mod.appendOutputs(anchors);
}

void RetimeRegistersPass::restoreEnables(hw::HWModuleOp mod) {
  if (!enCount)
    return;
  auto term = cast<hw::OutputOp>(mod.getBodyBlock()->getTerminator());
  for (auto reg : mod.getBodyBlock()->getOps<seq::FirRegOp>()) {
    auto idx = reg->getAttrOfType<IntegerAttr>(kEnableMarker);
    if (!idx)
      continue;
    OpBuilder b(reg);
    Value en = term.getOperand(enBase + idx.getInt());
    Value next = comb::MuxOp::create(b, reg.getLoc(), en, reg.getNext(),
                                     reg.getResult());
    reg.getNextMutable().assign(next);
    reg->removeAttr(kEnableMarker);
  }
  SmallVector<unsigned> idxs;
  for (unsigned i = 0; i < enCount; ++i)
    idxs.push_back(enBase + i);
  term->eraseOperands(enBase, enCount);
  mod.erasePorts({}, idxs);
  enCount = 0;
}

//===----------------------------------------------------------------------===//
// 3. Bit-blasting
//===----------------------------------------------------------------------===//

void RetimeRegistersPass::splitRegisters(hw::HWModuleOp mod) {
  for (auto reg : llvm::make_early_inc_range(
           mod.getBodyBlock()->getOps<seq::FirRegOp>())) {
    auto ty = dyn_cast<IntegerType>(reg.getResult().getType());
    if (!ty || ty.getWidth() <= 1 || reg.getInnerSymAttr())
      continue;
    unsigned w = ty.getWidth();
    OpBuilder b(reg);
    Location loc = reg.getLoc();
    APInt resetConst;
    bool hasConstReset = false;
    if (reg.hasReset()) {
      auto c = reg.getResetValue().getDefiningOp<hw::ConstantOp>();
      if (!c)
        continue;
      resetConst = c.getValue();
      hasConstReset = true;
    }
    std::optional<APInt> preset;
    if (auto p = reg.getPresetAttr())
      preset = p.getValue();
    SmallVector<seq::FirRegOp> bits;
    for (unsigned i = 0; i < w; ++i) {
      Value nextBit = comb::ExtractOp::create(b, loc, reg.getNext(), i, 1);
      auto name = b.getStringAttr(reg.getName() + "_bit" + Twine(i));
      seq::FirRegOp bit;
      Attribute presetBit;
      if (preset)
        presetBit = b.getIntegerAttr(b.getI1Type(), (*preset)[i]);
      if (hasConstReset) {
        Value rv = hw::ConstantOp::create(b, loc, b.getI1Type(),
                                          resetConst[i] ? 1 : 0);
        bit = seq::FirRegOp::create(b, loc, nextBit, reg.getClk(), name,
                                    reg.getReset(), rv, hw::InnerSymAttr(),
                                    reg.getIsAsync(), presetBit);
      } else {
        bit = seq::FirRegOp::create(b, loc, nextBit, reg.getClk(), name,
                                    hw::InnerSymAttr(), presetBit);
      }
      if (Attribute en = reg->getAttr(kEnableMarker))
        bit->setAttr(kEnableMarker, en);
      bits.push_back(bit);
    }
    SmallVector<Value> msbFirst;
    for (unsigned i = w; i-- > 0;)
      msbFirst.push_back(bits[i]);
    Value cat = comb::ConcatOp::create(b, loc, msbFirst);
    reg.getResult().replaceAllUsesWith(cat);
    reg.erase();
  }
}

/// Split every multi-bit bitwise op (and-inverter, xor-inverter, comb
/// and/or/xor, mux) into one op per bit over extracts of its operands, with
/// a concat of the bits in its place. LowerWordToBits sorts whole word ops
/// and refuses a word that reaches itself through extracts and concats (a
/// prefix adder's lowering does that), although the bits do not.
static void splitBitwise(hw::HWModuleOp mod) {
  SmallVector<Operation *> work;
  for (Operation &op : mod.getBodyBlock()->without_terminator()) {
    if (op.getNumResults() != 1 || op.getNumRegions() != 0)
      continue;
    auto ty = dyn_cast<IntegerType>(op.getResult(0).getType());
    if (!ty || ty.getWidth() <= 1)
      continue;
    if (isa<synth::aig::AndInverterOp, synth::XorInverterOp, comb::AndOp,
            comb::OrOp, comb::XorOp, comb::MuxOp>(op))
      work.push_back(&op);
  }
  for (Operation *op : work) {
    Type ty = op->getResult(0).getType();
    unsigned w = cast<IntegerType>(ty).getWidth();
    OpBuilder b(op);
    Type i1 = b.getI1Type();
    SmallVector<Value> bits;
    for (unsigned i = 0; i < w; ++i) {
      Operation *c = b.clone(*op);
      for (OpOperand &o : c->getOpOperands())
        if (o.get().getType() == ty)
          o.set(comb::ExtractOp::create(b, op->getLoc(), i1, o.get(), i));
      c->getResult(0).setType(i1);
      bits.push_back(c->getResult(0));
    }
    std::reverse(bits.begin(), bits.end());
    Value cat = comb::ConcatOp::create(b, op->getLoc(), bits);
    op->getResult(0).replaceAllUsesWith(cat);
    op->erase();
  }
}

/// Aggregate constants (an array of structs, which hw-aggregate-to-comb
/// does not take) read through a bitcast to an integer become that integer
/// constant. (A bitcast of an integer constant would fold right back.)
static void flattenAggregateConstants(hw::HWModuleOp mod) {
  for (auto c : llvm::make_early_inc_range(
           mod.getBodyBlock()->getOps<hw::AggregateConstantOp>())) {
    APInt bits;
    if (failed(hw::aggregateAttrToAPInt(c.getType(), c.getFieldsAttr(), bits)))
      continue;
    for (Operation *user : llvm::make_early_inc_range(c->getUsers())) {
      auto cast = dyn_cast<hw::BitcastOp>(user);
      if (!cast || !isa<IntegerType>(cast.getType()))
        continue;
      OpBuilder b(cast);
      cast.getResult().replaceAllUsesWith(
          hw::ConstantOp::create(b, cast.getLoc(), bits));
      cast.erase();
    }
    if (c->use_empty()) {
      c.erase();
      continue;
    }
    // Anything else (an aggregate output port): an integer constant cast
    // to the type, which hw-aggregate-to-comb leaves alone.
    OpBuilder b(c);
    Value k = hw::ConstantOp::create(b, c.getLoc(), bits);
    c.getResult().replaceAllUsesWith(
        hw::BitcastOp::create(b, c.getLoc(), c.getType(), k));
    c.erase();
  }
}

/// A register of an aggregate type becomes a register of the integer of the
/// same width, cast at both ends, so the bit splitting and the retimer see
/// it (its reset value, an aggregate constant, flattened the same way).
static void integerizeRegisters(hw::HWModuleOp mod) {
  for (auto reg : llvm::make_early_inc_range(
           mod.getBodyBlock()->getOps<seq::FirRegOp>())) {
    Type ty = reg.getResult().getType();
    if (isa<IntegerType>(ty) || !isa<hw::ArrayType, hw::StructType>(ty) ||
        reg.getInnerSymAttr() || reg.getPresetAttr())
      continue;
    int64_t w = hw::getBitWidth(ty);
    if (w <= 0)
      continue;
    OpBuilder b(reg);
    Location loc = reg.getLoc();
    Type ity = b.getIntegerType(w);
    Value next = hw::BitcastOp::create(b, loc, ity, reg.getNext());
    seq::FirRegOp nr;
    if (reg.hasReset()) {
      Value rv = reg.getResetValue();
      APInt bits;
      if (auto ac = rv.getDefiningOp<hw::AggregateConstantOp>()) {
        if (failed(hw::aggregateAttrToAPInt(ty, ac.getFieldsAttr(), bits)))
          continue;
        rv = hw::ConstantOp::create(b, loc, bits);
      } else {
        rv = hw::BitcastOp::create(b, loc, ity, rv);
      }
      nr = seq::FirRegOp::create(b, loc, next, reg.getClk(), reg.getNameAttr(),
                                 reg.getReset(), rv, hw::InnerSymAttr(),
                                 reg.getIsAsync());
    } else {
      nr = seq::FirRegOp::create(b, loc, next, reg.getClk(), reg.getNameAttr());
    }
    reg.getResult().replaceAllUsesWith(
        hw::BitcastOp::create(b, loc, ty, nr.getResult()));
    reg.erase();
  }
}

/// Case and wildcard (in)equality are plain (in)equality on two-state
/// logic; comb-to-synth takes only the latter.
static void twoStateCompares(hw::HWModuleOp mod) {
  mod.walk([&](comb::ICmpOp op) {
    using P = comb::ICmpPredicate;
    P p = op.getPredicate();
    if (p == P::ceq || p == P::weq)
      op.setPredicate(P::eq);
    else if (p == P::cne || p == P::wne)
      op.setPredicate(P::ne);
  });
}

LogicalResult RetimeRegistersPass::bitBlast(hw::HWModuleOp mod) {
  twoStateCompares(mod);
  OpPassManager pm(hw::HWModuleOp::getOperationName());
  pm.addPass(circt::hw::createHWAggregateToComb());
  pm.addPass(createCanonicalizerPass());
  if (useDatapath) {
    pm.addPass(circt::createConvertCombToDatapath());
    circt::ConvertDatapathToCombOptions dpOpts;
    dpOpts.lowerCompress = true;
    dpOpts.timingAware = true;
    pm.addPass(circt::createConvertDatapathToComb(dpOpts));
    pm.addPass(createCSEPass());
    pm.addPass(createCanonicalizerPass());
  }
  if (failed(runPipeline(pm, mod)))
    return failure();
  // comb-to-synth refuses aggregate constants; the canonicalizer would
  // fold the casts made here back into them, so none runs in between.
  flattenAggregateConstants(mod);
  if (!adderArch.getValue().empty()) {
    auto arch = StringAttr::get(mod.getContext(), adderArch.getValue());
    mod.walk([&](comb::AddOp add) {
      if (!add->hasAttr("synth.test.arch"))
        add->setAttr("synth.test.arch", arch);
    });
  }
  OpPassManager pm1(hw::HWModuleOp::getOperationName());
  pm1.addPass(circt::hw::createHWAggregateToComb()); // the canonicalizer's
  pm1.addPass(circt::createConvertCombToSynth());    // new array_creates
  pm1.addPass(createCSEPass());
  pm1.addPass(createCanonicalizerPass());
  if (failed(runPipeline(pm1, mod)))
    return failure();
  splitBitwise(mod);
  OpPassManager pm2(hw::HWModuleOp::getOperationName());
  pm2.addPass(createCanonicalizerPass());
  pm2.addPass(circt::synth::createLowerWordToBits());
  pm2.addPass(createCSEPass());
  circt::synth::LowerVariadicOptions lv;
  lv.timingAware = false;
  pm2.addPass(circt::synth::createLowerVariadic(lv));
  pm2.addPass(createCanonicalizerPass());
  pm2.addPass(createCSEPass());
  return runPipeline(pm2, mod);
}

//===----------------------------------------------------------------------===//
// adder-cells: adder cell instances as node pairs
//===----------------------------------------------------------------------===//
//
// map-compressor-cells, run before this pass, builds a multiplier's
// compressor tree from the library's two-output full/half adder instances. Each
// instance becomes two single-output nodes over the same inputs, a sum
// (xor) and a carry (majority / and) with the cell's delay, tied to one lag
// (RtGraph::partner): a register then crosses the cell as a whole, so every
// pair still reads identical inputs afterwards and becomes the same cell
// instance again (restoreAdderCells). Without this the bit-blaster turns
// the tree into xor/and gates and ABC maps it as gates.

void RetimeRegistersPass::expandAdderCells(hw::HWModuleOp mod) {
  if (!adderCells || adderCellKinds.empty())
    return;
  SmallVector<hw::InstanceOp> insts;
  for (auto inst : mod.getBodyBlock()->getOps<hw::InstanceOp>())
    insts.push_back(inst);
  for (auto inst : insts) {
    unsigned kind = ~0u;
    for (unsigned k = 0; k < adderCellKinds.size(); ++k)
      if (inst.getModuleNameAttr().getAttr() ==
          adderCellKinds[k].decl.getModuleNameAttr())
        kind = k;
    if (kind == ~0u)
      continue;
    const AdderCell &ac = adderCellKinds[kind];
    SmallVector<Value, 3> ins;
    bool ok = true;
    for (unsigned i : ac.inIdx) {
      Value v = inst.getOperand(i);
      ok &= v.getType().isInteger(1);
      ins.push_back(v);
    }
    if (!ok)
      continue;
    OpBuilder b(inst);
    Location loc = inst.getLoc();
    Operation *sum, *carry;
    if (ac.full) {
      sum = synth::XorInverterOp::create(
          b, loc, ArrayRef<std::pair<Value, bool>>{
                      {ins[0], false}, {ins[1], false}, {ins[2], false}});
      carry = synth::MajorityOp::create(b, loc, ins[0], ins[1], ins[2]);
    } else {
      sum = synth::XorInverterOp::create(b, loc, ins[0], ins[1]);
      carry = synth::aig::AndInverterOp::create(b, loc, ins[0], ins[1]);
    }
    sum->setAttr(kCellLevels, b.getI32IntegerAttr(ac.full ? faSumLevels
                                                          : haSumLevels));
    carry->setAttr(kCellLevels, b.getI32IntegerAttr(ac.full ? faCarryLevels
                                                            : haCarryLevels));
    inst.getResult(ac.sumIdx).replaceAllUsesWith(sum->getResult(0));
    inst.getResult(ac.carryIdx).replaceAllUsesWith(carry->getResult(0));
    cellPairs.push_back({sum, carry, kind, inst.getInstanceNameAttr()});
    inst.erase();
  }
}

void RetimeRegistersPass::restoreAdderCells(hw::HWModuleOp mod,
                                            llvm::json::Object &out) {
  if (!adderCells || adderCellKinds.empty())
    return;
  int64_t full = 0, half = 0, split = 0;
  for (CellPair &cp : cellPairs) {
    const AdderCell &ac = adderCellKinds[cp.kind];
    bool same = cp.sum->getNumOperands() == cp.carry->getNumOperands();
    for (unsigned i = 0; same && i < cp.sum->getNumOperands(); ++i)
      same = cp.sum->getOperand(i) == cp.carry->getOperand(i);
    if (!same) {
      // Never expected (the pair moves as one); left as logic, correct.
      cp.sum->removeAttr(kCellLevels);
      cp.carry->removeAttr(kCellLevels);
      ++split;
      continue;
    }
    // The later of the two, so every operand is defined above it.
    Operation *at = cp.sum->isBeforeInBlock(cp.carry) ? cp.carry : cp.sum;
    OpBuilder b(at);
    SmallVector<Value, 3> args(ac.inIdx.size());
    for (unsigned i = 0; i < ac.inIdx.size(); ++i)
      args[ac.inIdx[i]] = cp.sum->getOperand(i);
    auto inst = hw::InstanceOp::create(b, at->getLoc(), ac.decl, cp.name,
                                       args);
    cp.sum->getResult(0).replaceAllUsesWith(inst.getResult(ac.sumIdx));
    cp.carry->getResult(0).replaceAllUsesWith(inst.getResult(ac.carryIdx));
    cp.sum->erase();
    cp.carry->erase();
    (ac.full ? full : half) += 1;
  }
  // Witness copies of a pair node are plain logic.
  mod.walk([&](Operation *op) { op->removeAttr(kCellLevels); });
  cellPairs.clear();
  llvm::json::Object o;
  o["full"] = full;
  o["half"] = half;
  o["split"] = split;
  out["adder_cells"] = std::move(o);
}

//===----------------------------------------------------------------------===//
// 4-7. Retiming one module
//===----------------------------------------------------------------------===//

namespace {
struct ClassKey {
  void *clk, *rst, *en;
  bool async;
  bool operator==(const ClassKey &o) const {
    return clk == o.clk && rst == o.rst && en == o.en && async == o.async;
  }
};

/// The clock a register runs on before gating (merge-enables). A plain
/// clock `seq.to_clock %x` gives %x, a clock block argument itself. A clock
/// made by clock-gate-inference, `seq.to_clock` of a `clock_gate_<n>`
/// instance of an external cell, gives the plain clock source among the
/// instance's operands (exactly one), and `gated`. Anything else (a clock
/// out of some other cell, a mux of clocks): no root, never merged.
struct ClockRoot {
  Value root;
  bool gated = false;
};
} // namespace

static ClockRoot clockRoot(Value clk, const DenseSet<Value> &plainSources) {
  if (isa<BlockArgument>(clk))
    return {clk, false};
  auto tc = clk.getDefiningOp<seq::ToClockOp>();
  if (!tc)
    return {};
  Value x = tc.getInput();
  auto inst = x.getDefiningOp<hw::InstanceOp>();
  if (!inst)
    return {x, false};
  StringRef instName = inst.getInstanceName();
  StringRef leaf = instName.contains('.') ? instName.rsplit('.').second
                                          : instName;
  if (inst->getNumResults() != 1 || !leaf.starts_with("clock_gate_"))
    return {};
  Value found;
  for (Value o : inst.getOperands()) {
    Value cand;
    if (auto fc = o.getDefiningOp<seq::FromClockOp>()) {
      ClockRoot r = clockRoot(fc.getInput(), plainSources);
      if (r.root && !r.gated)
        cand = r.root;
    } else if (plainSources.contains(o)) {
      cand = o;
    }
    if (!cand)
      continue;
    if (found && found != cand)
      return {};
    found = cand;
  }
  if (!found)
    return {};
  return {found, true};
}

namespace {
/// Register phases for merge-enables. Every edge of the retiming graph says
/// phase(to) = phase(from) + w (its register count): a register's position
/// on its path is the phase of its stem plus its depth. Host stems, host
/// sinks and constant outputs get a phase node of their own per edge (a
/// host signal never moves, so each of its uses may sit at another depth). A component whose constraints disagree (a loop through
/// registers, or a node that combines signals of different register
/// depth) is marked `bad`: there a position does not tell a register's
/// class. Weighted union-find: phase(x) = phase(parent[x]) + off[x].
struct Phases {
  SmallVector<int> parent, off;
  SmallVector<char> bad;
  SmallVector<int> src; // per edge: the phase node of its source

  int add() {
    parent.push_back(parent.size());
    off.push_back(0);
    bad.push_back(0);
    return parent.size() - 1;
  }
  std::pair<int, int> find(int x) {
    int root = x, acc = 0;
    while (parent[root] != root) {
      acc += off[root];
      root = parent[root];
    }
    int cur = x, curOff = acc;
    while (parent[cur] != cur && parent[cur] != root) {
      int nxt = parent[cur], o = off[cur];
      parent[cur] = root;
      off[cur] = curOff;
      curOff -= o;
      cur = nxt;
    }
    return {root, acc};
  }
  /// phase(b) = phase(a) + w.
  void unite(int a, int b, int w) {
    auto [ra, pa] = find(a);
    auto [rb, pb] = find(b);
    if (ra == rb) {
      if (pb != pa + w)
        bad[ra] = 1;
      return;
    }
    parent[rb] = ra;
    off[rb] = pa + w - pb;
    bad[ra] |= bad[rb];
  }
};
} // namespace

/// Strongly connected components of the graph without the host (the host
/// is fixed, so a path through it is not a loop): comp[v] per vertex, and
/// whether a component is a real loop (more than one vertex, or a self
/// edge). Iterative Tarjan.
static void loopComponents(const RtGraph &g, SmallVector<int> &comp,
                           SmallVector<char> &isLoop) {
  int n = g.numVertices();
  comp.assign(n, -1);
  isLoop.clear();
  SmallVector<int> index(n, -1), low(n, 0), stack;
  SmallVector<char> onStack(n, 0);
  int counter = 0;
  for (int root = 1; root < n; ++root) {
    if (index[root] >= 0)
      continue;
    SmallVector<std::pair<int, unsigned>> dfs{{root, 0}};
    index[root] = low[root] = counter++;
    stack.push_back(root);
    onStack[root] = 1;
    while (!dfs.empty()) {
      auto &[v, i] = dfs.back();
      if (i < g.out[v].size()) {
        int w = g.edges[g.out[v][i++]].to;
        if (w == 0)
          continue;
        if (index[w] < 0) {
          index[w] = low[w] = counter++;
          stack.push_back(w);
          onStack[w] = 1;
          dfs.push_back({w, 0});
        } else if (onStack[w]) {
          low[v] = std::min(low[v], index[w]);
        }
        continue;
      }
      int done = v;
      dfs.pop_back();
      if (!dfs.empty())
        low[dfs.back().first] = std::min(low[dfs.back().first], low[done]);
      if (low[done] == index[done]) {
        int id = isLoop.size();
        int size = 0;
        int x;
        do {
          x = stack.pop_back_val();
          onStack[x] = 0;
          comp[x] = id;
          ++size;
        } while (x != done);
        isLoop.push_back(size > 1);
      }
    }
  }
  for (const RtEdge &e : g.edges)
    if (e.from && e.from == e.to)
      isLoop[comp[e.from]] = 1;
}

/// Solver state for one class.
struct Solver {
  RtGraph &g;
  SmallVector<int> r;
  bool allowBackward = true;
  unsigned iterCap = 0;
  static constexpr int NEG = INT_MIN / 4;

  // Timing of the retimed graph. Only paths that start or end at a register
  // of the class count: a path from the host to the host with no register of
  // the class on it (a combinational port-to-port path, or logic between
  // registers of other classes) is not this class's to fix.
  //   aR/aH: longest zero-weight path ending at v that starts at a register
  //          (an edge with retimed weight > 0) / at the host;
  //   dR/dH: longest zero-weight path starting at v that ends at a register
  //          / at the host. All include d(v).
  SmallVector<int> topo, aR, aH, dR, dH;

  explicit Solver(RtGraph &g) : g(g), r(g.numVertices(), 0) {}

  int wr(const RtEdge &e) const { return e.w + r[e.to] - r[e.from]; }

  static int add(int a, int b) { return (a == NEG || b == NEG) ? NEG : a + b; }

  bool timing() {
    int n = g.numVertices();
    SmallVector<int> indeg(n, 0);
    for (const RtEdge &e : g.edges)
      if (e.from != 0 && e.to != 0 && wr(e) == 0)
        ++indeg[e.to];
    topo.clear();
    std::deque<int> q;
    for (int v = 1; v < n; ++v)
      if (indeg[v] == 0)
        q.push_back(v);
    while (!q.empty()) {
      int v = q.front();
      q.pop_front();
      topo.push_back(v);
      for (int ei : g.out[v]) {
        const RtEdge &e = g.edges[ei];
        if (e.to != 0 && wr(e) == 0 && --indeg[e.to] == 0)
          q.push_back(e.to);
      }
    }
    if ((int)topo.size() != n - 1)
      return false;
    aR.assign(n, NEG);
    aH.assign(n, NEG);
    dR.assign(n, NEG);
    dH.assign(n, NEG);
    for (int v : topo) {
      int d = g.delay[v];
      if (g.in[v].empty())
        aH[v] = d; // a constant: starts a path like a port
      for (int ei : g.in[v]) {
        const RtEdge &e = g.edges[ei];
        int w = wr(e);
        if (w > 0)
          aR[v] = std::max(aR[v], d);
        else if (e.from == 0)
          aH[v] = std::max(aH[v], e.arrival + d);
        else {
          aR[v] = std::max(aR[v], add(aR[e.from], d));
          aH[v] = std::max(aH[v], add(aH[e.from], d));
        }
      }
    }
    for (auto it = topo.rbegin(); it != topo.rend(); ++it) {
      int v = *it, d = g.delay[v];
      for (int ei : g.out[v]) {
        const RtEdge &e = g.edges[ei];
        int w = wr(e);
        if (w > 0)
          dR[v] = std::max(dR[v], d);
        else if (e.to == 0)
          dH[v] = std::max(dH[v], d);
        else {
          dR[v] = std::max(dR[v], add(dR[e.to], d));
          dH[v] = std::max(dH[v], add(dH[e.to], d));
        }
      }
    }
    return true;
  }

  /// Longest relevant path through v.
  int through(int v) const {
    int d = g.delay[v];
    int best = NEG;
    int dAny = std::max(dR[v], dH[v]);
    if (aR[v] != NEG && dAny != NEG)
      best = std::max(best, aR[v] + dAny - d);
    if (aH[v] != NEG && dR[v] != NEG)
      best = std::max(best, aH[v] + dR[v] - d);
    return best;
  }
  /// Relevant arrival / departure (FEAS's violation tests).
  int arrivalAt(int v) const {
    return std::max(aR[v], dR[v] != NEG ? aH[v] : NEG);
  }
  int departureAt(int v) const {
    return std::max(dR[v], aR[v] != NEG ? dH[v] : NEG);
  }

  int period() {
    if (!timing())
      return INT_MAX;
    int p = 0;
    for (int v = 1; v < g.numVertices(); ++v)
      p = std::max(p, through(v));
    return p;
  }

  /// Vertices with a zero-weight path to (toHost) or from the host.
  SmallVector<char> hostReach(bool toHost) {
    int n = g.numVertices();
    SmallVector<char> mark(n, 0);
    std::deque<int> q;
    for (const RtEdge &e : g.edges) {
      if (wr(e) != 0)
        continue;
      if (toHost && e.to == 0 && e.from != 0 && !mark[e.from]) {
        mark[e.from] = 1;
        q.push_back(e.from);
      }
      if (!toHost && e.from == 0 && e.to != 0 && !mark[e.to]) {
        mark[e.to] = 1;
        q.push_back(e.to);
      }
    }
    while (!q.empty()) {
      int v = q.front();
      q.pop_front();
      // A tied vertex cannot move without its partner.
      if (int p = g.partner[v]; p && !mark[p]) {
        mark[p] = 1;
        q.push_back(p);
      }
      for (int ei : (toHost ? g.in[v] : g.out[v])) {
        const RtEdge &e = g.edges[ei];
        if (wr(e) != 0)
          continue;
        int u = toHost ? e.from : e.to;
        if (u != 0 && !mark[u]) {
          mark[u] = 1;
          q.push_back(u);
        }
      }
    }
    return mark;
  }

  /// Close a set of lag changes over zero-weight edges (successors for a
  /// backward step, predecessors for a forward one) so no edge weight goes
  /// negative. A blocked vertex never enters: blocked sets are closed the
  /// other way, so a vertex with a blocked neighbour is blocked itself.
  void close(SmallVector<char> &set, bool successors) {
    std::deque<int> q;
    for (int v = 1; v < g.numVertices(); ++v)
      if (set[v])
        q.push_back(v);
    while (!q.empty()) {
      int v = q.front();
      q.pop_front();
      if (int p = g.partner[v]; p && !set[p]) {
        set[p] = 1;
        q.push_back(p);
      }
      for (int ei : (successors ? g.out[v] : g.in[v])) {
        const RtEdge &e = g.edges[ei];
        int u = successors ? e.to : e.from;
        if (u == 0 || wr(e) != 0 || set[u])
          continue;
        set[u] = 1;
        q.push_back(u);
      }
    }
  }

  /// One backward step (registers move from outputs to inputs).
  bool backwardStep(int c) {
    if (!timing())
      return false;
    auto blocked = hostReach(/*toHost=*/true);
    SmallVector<char> set(g.numVertices(), 0);
    bool any = false;
    for (int v = 1; v < g.numVertices(); ++v)
      if (arrivalAt(v) > c && !blocked[v])
        set[v] = any = true;
    if (!any)
      return false;
    close(set, /*successors=*/true);
    for (int v = 1; v < g.numVertices(); ++v)
      r[v] += set[v];
    return true;
  }

  /// One forward step (registers move from inputs to outputs).
  bool forwardStep(int c) {
    if (!timing())
      return false;
    auto blocked = hostReach(/*toHost=*/false);
    SmallVector<char> set(g.numVertices(), 0);
    bool any = false;
    for (int v = 1; v < g.numVertices(); ++v)
      if (departureAt(v) > c && !blocked[v])
        set[v] = any = true;
    if (!any)
      return false;
    close(set, /*successors=*/false);
    for (int v = 1; v < g.numVertices(); ++v)
      r[v] -= set[v];
    return true;
  }

  bool legal() {
    for (const RtEdge &e : g.edges)
      if (wr(e) < 0)
        return false;
    for (int v = 1; v < g.numVertices(); ++v)
      if (g.partner[v] && r[v] != r[g.partner[v]])
        return false;
    return true;
  }

  /// Try to reach period <= c, from zero lags.
  bool feasible(int c) {
    std::fill(r.begin(), r.end(), 0);
    unsigned iters = 0;
    for (int round = 0; round < 8; ++round) {
      bool moved = false;
      if (allowBackward)
        while (period() > c && iters++ < iterCap && backwardStep(c))
          moved = true;
      if (period() <= c)
        break;
      while (period() > c && iters++ < iterCap && forwardStep(c))
        moved = true;
      if (period() <= c || !moved)
        break;
    }
    return period() <= c && legal();
  }

  /// Registers after sharing: per stem, the deepest tap.
  int registerCount() {
    DenseMap<Value, int> depth;
    for (const RtEdge &e : g.edges) {
      int &d = depth[e.stem];
      d = std::max(d, wr(e));
    }
    int n = 0;
    for (auto &kv : depth)
      n += kv.second;
    return n;
  }
};

//===----------------------------------------------------------------------===//
// Minimum-area retiming at a given period
//===----------------------------------------------------------------------===//
//
// Leiserson-Saxe minimum-area retiming with fanout sharing, solved as a
// minimum cut. The lags are small integers (a pipeline of k ranks has lags
// within [-k, k]), so every variable x with range [lo, hi] becomes a chain
// of hi - lo cut nodes [x >= j] (the closure form of an integer program
// over difference constraints, the dual of the min-cost-flow formulation):
// a difference constraint x_v - x_u >= k is the implication
// [x_u >= j] => [x_v >= j + k], an infinite edge; the linear objective
// sum c_x x puts capacity c_x on each chain node's edge to the sink
// (c_x > 0) or from the source (c_x < 0). One max-flow gives the optimum.
//
// Objective: the register count after sharing, as the rebuild emits it,
// sum over stems of max_i(w_i + r(to_i)) - r(stem). A stem with several
// sinks gets a variable R_s >= w_i + r(to_i) (the mirror vertex of
// Leiserson-Saxe); a single-sink stem needs none. Ties go to the solution
// closest to the starting retiming.
//
// Constraints: legality r(to) - r(from) >= -w per edge, and the period. The
// Leiserson-Saxe period constraints (one per vertex pair with D(u,v) > c)
// are far too many for a bit-blasted datapath, so they are generated
// lazily: solve, time the result, and for each vertex whose arrival
// exceeds c add the constraint of its critical path's shortest suffix
// longer than c (a register somewhere on it); repeat. Every constraint is
// checked against the feasible retiming the pass started from, so that
// retiming stays a solution of every round and the optimum never has more
// registers than it. A round limit, or a violation no valid constraint
// removes, keeps the starting retiming.
namespace {
struct MaxFlow {
  struct Arc {
    int to;
    int64_t cap;
  };
  std::vector<Arc> arcs; // arc i and i^1 are a pair
  std::vector<std::vector<int>> adj;
  std::vector<int> level, it;
  static constexpr int64_t INF = (int64_t)1 << 60;

  explicit MaxFlow(int n) : adj(n) {}
  void addArc(int a, int b, int64_t cap) {
    if (a == b || cap <= 0)
      return;
    adj[a].push_back(arcs.size());
    arcs.push_back({b, cap});
    adj[b].push_back(arcs.size());
    arcs.push_back({a, 0});
  }
  bool bfs(int s, int t) {
    level.assign(adj.size(), -1);
    std::deque<int> q{s};
    level[s] = 0;
    while (!q.empty()) {
      int v = q.front();
      q.pop_front();
      for (int ai : adj[v])
        if (arcs[ai].cap > 0 && level[arcs[ai].to] < 0) {
          level[arcs[ai].to] = level[v] + 1;
          q.push_back(arcs[ai].to);
        }
    }
    return level[t] >= 0;
  }
  // One blocking flow (Dinic), iterative DFS.
  int64_t blocking(int s, int t) {
    it.assign(adj.size(), 0);
    int64_t total = 0;
    std::vector<int> path; // arc indices
    while (true) {
      int v = path.empty() ? s : arcs[path.back()].to;
      if (v == t) {
        int64_t f = INF;
        for (int ai : path)
          f = std::min(f, arcs[ai].cap);
        for (int ai : path) {
          arcs[ai].cap -= f;
          arcs[ai ^ 1].cap += f;
        }
        total += f;
        // Retreat to the tail of the first saturated arc.
        unsigned k = 0;
        while (k < path.size() && arcs[path[k]].cap > 0)
          ++k;
        path.resize(k);
        continue;
      }
      bool advanced = false;
      for (int &i = it[v]; i < (int)adj[v].size(); ++i) {
        int ai = adj[v][i];
        if (arcs[ai].cap > 0 && level[arcs[ai].to] == level[v] + 1) {
          path.push_back(ai);
          advanced = true;
          break;
        }
      }
      if (advanced)
        continue;
      if (v == s)
        break;
      level[v] = -1; // dead end: the parent's scan skips it
      path.pop_back();
    }
    return total;
  }
  int64_t run(int s, int t) {
    int64_t f = 0;
    while (bfs(s, t))
      f += blocking(s, t);
    return f;
  }
  /// Nodes on the source side of a minimum cut.
  std::vector<char> sourceSide(int s) {
    std::vector<char> m(adj.size(), 0);
    std::deque<int> q{s};
    m[s] = 1;
    while (!q.empty()) {
      int v = q.front();
      q.pop_front();
      for (int ai : adj[v])
        if (arcs[ai].cap > 0 && !m[arcs[ai].to]) {
          m[arcs[ai].to] = 1;
          q.push_back(arcs[ai].to);
        }
    }
    return m;
  }
};

struct MinAreaResult {
  bool improved = false;
  int registersBefore = 0, registersAfter = 0;
  int rounds = 0, constraints = 0, skipped = 0;
  std::string status;
};
} // namespace

/// Minimum-area retiming of `s.g` at period `c` (levels), starting from the
/// feasible retiming in `s.r`. On success `s.r` holds a retiming with
/// period <= c and the fewest registers; otherwise it is left unchanged.
static MinAreaResult minimizeArea(Solver &s, int c, int lagWindow,
                                  int maxRounds) {
  RtGraph &g = s.g;
  MinAreaResult res;
  const int n = g.numVertices();
  const SmallVector<int> rf(s.r.begin(), s.r.end());
  res.registersBefore = res.registersAfter = s.registerCount();
  constexpr int BIG = INT_MAX / 4;

  // Lag bounds: legality towards the host (r(host) = 0), the window around
  // the starting retiming, forward moves only when backward ones are off.
  auto shortest = [&](bool fromHost) {
    SmallVector<int> dist(n, BIG);
    using QE = std::pair<int, int>;
    std::priority_queue<QE, std::vector<QE>, std::greater<QE>> pq;
    dist[0] = 0;
    pq.push({0, 0});
    while (!pq.empty()) {
      auto [d, v] = pq.top();
      pq.pop();
      if (d != dist[v])
        continue;
      for (int ei : (fromHost ? g.out[v] : g.in[v])) {
        const RtEdge &e = g.edges[ei];
        int u = fromHost ? e.to : e.from;
        if (u == 0)
          continue;
        if (d + e.w < dist[u]) {
          dist[u] = d + e.w;
          pq.push({dist[u], u});
        }
      }
    }
    return dist;
  };
  SmallVector<int> wFromHost = shortest(true), wToHost = shortest(false);

  // Variables: vertices 1..n-1 (vertex 0, the host, is fixed at 0), then
  // one per multi-sink stem.
  SmallVector<int> lo(n, 0), hi(n, 0);
  for (int v = 1; v < n; ++v) {
    lo[v] = std::max(rf[v] - lagWindow,
                     wFromHost[v] == BIG ? -BIG : -wFromHost[v]);
    hi[v] = std::min(rf[v] + lagWindow, wToHost[v] == BIG ? BIG : wToHost[v]);
    if (!s.allowBackward)
      hi[v] = std::min(hi[v], 0);
    if (lo[v] > rf[v] || hi[v] < rf[v])
      lo[v] = hi[v] = rf[v]; // cannot happen for a legal start; be safe
  }
  SmallVector<int64_t> cost(n, 0);
  struct Cons {
    int u, v, k; // x_v - x_u >= k
  };
  std::vector<Cons> cons;
  DenseMap<Value, SmallVector<int, 4>> stemEdges;
  SmallVector<Value> stems;
  for (int ei = 0; ei < (int)g.edges.size(); ++ei) {
    auto [it, fresh] = stemEdges.try_emplace(g.edges[ei].stem);
    if (fresh)
      stems.push_back(g.edges[ei].stem);
    it->second.push_back(ei);
  }
  SmallVector<int> rfv(rf.begin(), rf.end()); // start value per variable
  for (Value stem : stems) {
    auto &es = stemEdges[stem];
    int from = g.edges[es.front()].from;
    if (from)
      cost[from] -= 1;
    bool oneSink = llvm::all_of(es, [&](int ei) {
      return g.edges[ei].to == g.edges[es.front()].to &&
             g.edges[ei].w == g.edges[es.front()].w;
    });
    if (oneSink) {
      if (int to = g.edges[es.front()].to)
        cost[to] += 1;
      continue;
    }
    int x = lo.size();
    int l = -BIG, h = -BIG, start = -BIG;
    for (int ei : es) {
      const RtEdge &e = g.edges[ei];
      l = std::max(l, e.w + (e.to ? lo[e.to] : 0));
      h = std::max(h, e.w + (e.to ? hi[e.to] : 0));
      start = std::max(start, e.w + (e.to ? rf[e.to] : 0));
    }
    lo.push_back(l);
    hi.push_back(h);
    rfv.push_back(start);
    cost.push_back(1);
    for (int ei : es) {
      const RtEdge &e = g.edges[ei];
      if (e.to)
        cons.push_back({e.to, x, e.w});
    }
  }
  // Legality (edges between two vertices; host edges are in the bounds).
  for (const RtEdge &e : g.edges)
    if (e.from && e.to)
      cons.push_back({e.from, e.to, -e.w});
  // Adder-cell pairs: one lag.
  for (int v = 1; v < n; ++v)
    if (int p = g.partner[v]; p > v) {
      cons.push_back({v, p, 0});
      cons.push_back({p, v, 0});
    }
  const int nv = lo.size();

  // Tie-break: among minimum-register solutions, the one closest to the
  // start (fewest moved nodes). One register outweighs every tie-break.
  int64_t scale = 1;
  for (int x = 1; x < nv; ++x)
    scale += hi[x] - lo[x];

  std::set<std::tuple<int, int, int>> seen;
  for (auto &k : cons)
    seen.insert({k.u, k.v, k.k});

  SmallVector<int> sol;
  for (int round = 1; round <= maxRounds; ++round) {
    res.rounds = round;
    // Bound propagation (every constraint holds at the start, so the
    // bounds keep it inside and the system stays feasible).
    SmallVector<int> L(lo.begin(), lo.end()), H(hi.begin(), hi.end());
    for (int pass = 0; pass < 4 * lagWindow + 8; ++pass) {
      bool ch = false;
      for (auto &k : cons) {
        if (L[k.u] + k.k > L[k.v]) {
          L[k.v] = L[k.u] + k.k;
          ch = true;
        }
        if (H[k.v] - k.k < H[k.u]) {
          H[k.u] = H[k.v] - k.k;
          ch = true;
        }
      }
      if (!ch)
        break;
    }
    bool bad = false;
    for (int x = 1; x < nv; ++x)
      bad |= L[x] > rfv[x] || H[x] < rfv[x];
    if (bad) {
      res.status = "bound propagation excluded the start";
      break;
    }
    // Cut graph.
    SmallVector<int> base(nv, 0); // node of [x >= L+1]
    int nodes = 2;
    for (int x = 1; x < nv; ++x) {
      base[x] = nodes;
      nodes += H[x] - L[x];
    }
    MaxFlow mf(nodes);
    const int S = 0, T = 1;
    auto node = [&](int x, int j) { return base[x] + (j - L[x] - 1); };
    for (int x = 1; x < nv; ++x) {
      for (int j = L[x] + 1; j <= H[x]; ++j) {
        if (j > L[x] + 1)
          mf.addArc(node(x, j), node(x, j - 1), MaxFlow::INF);
        int64_t w = cost[x] * scale + (j > rfv[x] ? 1 : -1);
        if (w > 0)
          mf.addArc(node(x, j), T, w);
        else if (w < 0)
          mf.addArc(S, node(x, j), -w);
      }
    }
    for (auto &k : cons)
      for (int j = L[k.u] + 1; j <= H[k.u]; ++j) {
        int t = j + k.k;
        if (t <= L[k.v])
          continue;
        if (t > H[k.v])
          mf.addArc(node(k.u, j), T, MaxFlow::INF); // not after propagation
        else
          mf.addArc(node(k.u, j), node(k.v, t), MaxFlow::INF);
      }
    mf.run(S, T);
    auto side = mf.sourceSide(S);
    sol.assign(nv, 0);
    for (int x = 1; x < nv; ++x) {
      int v = L[x];
      for (int j = L[x] + 1; j <= H[x]; ++j)
        if (side[node(x, j)])
          v = j;
      sol[x] = v;
    }
    for (int v = 1; v < n; ++v)
      s.r[v] = sol[v];

    // Check legality and the period with the solver's own timing.
    if (!s.legal()) {
      res.status = "illegal solution";
      break;
    }
    if (!s.timing()) {
      res.status = "combinational cycle";
      break;
    }
    int added = 0;
    bool violated = false;
    const int NEG = Solver::NEG;
    for (int v = 1; v < n; ++v) {
      bool kindR = s.aR[v] > c && (s.dR[v] != NEG || s.dH[v] != NEG);
      bool kindH = !kindR && s.aH[v] > c && s.dR[v] != NEG;
      if (!kindR && !kindH)
        continue;
      violated = true;
      // Walk the critical path back to its shortest suffix longer than c.
      SmallVector<int> &a = kindR ? s.aR : s.aH;
      int cur = v, acc = g.delay[v], W = 0;
      bool hostStart = false;
      while (acc <= c) {
        int next = -1, nextW = 0;
        for (int ei : g.in[cur]) {
          const RtEdge &e = g.edges[ei];
          if (s.wr(e) != 0)
            continue;
          if (e.from == 0) {
            if (kindH && e.arrival + g.delay[cur] == a[cur] &&
                acc + e.arrival > c) {
              hostStart = true;
              nextW = e.w;
              break;
            }
            continue;
          }
          if (a[e.from] != NEG && a[e.from] + g.delay[cur] == a[cur]) {
            next = e.from;
            nextW = e.w;
            break;
          }
        }
        if (hostStart) {
          W += nextW;
          break;
        }
        if (next < 0)
          break;
        W += nextW;
        cur = next;
        acc += g.delay[cur];
      }
      if (!hostStart && acc <= c)
        continue; // longer than c only with a host arrival off the path
      int from = hostStart ? 0 : cur;
      // r(v) - r(from) >= 1 - W: a register somewhere on the suffix.
      int k = 1 - W;
      if (rf[v] - (from ? rf[from] : 0) < k) {
        ++res.skipped;
        continue;
      }
      if (from == 0) {
        if (lo[v] < k) {
          lo[v] = k;
          ++added;
        }
        continue;
      }
      if (seen.insert({from, v, k}).second) {
        cons.push_back({from, v, k});
        ++added;
      }
    }
    res.constraints += added;
    if (!violated) {
      res.improved = true;
      res.registersAfter = s.registerCount();
      res.status = "ok";
      break;
    }
    if (!added) {
      res.status = "violation without a valid constraint";
      break;
    }
    res.status = "round limit";
  }
  if (!res.improved || res.registersAfter > res.registersBefore) {
    for (int v = 0; v < n; ++v)
      s.r[v] = rf[v];
    res.improved = false;
    res.registersAfter = res.registersBefore;
  }
  return res;
}

bool RetimeRegistersPass::retimeModule(hw::HWModuleOp mod,
                                       llvm::json::Array &classesOut,
                                       unsigned round) {
  bool anyRetimed = false;
  // Delay unit of the graph: one and-inverter level of node-delay-ps
  // (delay-model=levels) or one picosecond (delay-model=typed).
  const bool typed = delayModel.getValue() == "typed";
  const double andPs = andDelayPs > 0 ? andDelayPs.getValue()
                                      : nodeDelayPs.getValue();
  const double tickPs = typed ? 1.0 : nodeDelayPs.getValue();
  // A later round sees an earlier round's registers; witness ports and
  // presets (emit-init) are made in the first round only.
  const bool firstRound = round == 0;
  std::unique_ptr<llvm::Regex> dtRe;
  if (!dontTouch.getValue().empty())
    dtRe = std::make_unique<llvm::Regex>(dontTouch.getValue());

  auto term = cast<hw::OutputOp>(mod.getBodyBlock()->getTerminator());
  auto enOf = [&](seq::FirRegOp reg) -> void * {
    auto idx = reg->getAttrOfType<IntegerAttr>(kEnableMarker);
    return idx ? term.getOperand(enBase + idx.getInt()).getAsOpaquePointer()
               : nullptr;
  };
  // Group movable registers into classes.
  SmallVector<std::pair<ClassKey, SmallVector<seq::FirRegOp>>> classes;
  for (auto reg : mod.getBodyBlock()->getOps<seq::FirRegOp>()) {
    if (!isMovable(reg, dtRe.get()))
      continue;
    if (reg.hasReset() && allowResets.getValue() == "none")
      continue;
    ClassKey k{reg.getClk().getAsOpaquePointer(),
               reg.hasReset() ? reg.getReset().getAsOpaquePointer() : nullptr,
               enOf(reg), reg.hasReset() && reg.getIsAsync()};
    auto it = llvm::find_if(classes, [&](auto &p) { return p.first == k; });
    if (it == classes.end()) {
      classes.push_back({k, {}});
      it = std::prev(classes.end());
    }
    it->second.push_back(reg);
  }
  // Largest classes first (the others are fixed while one is retimed).
  llvm::stable_sort(classes, [](auto &a, auto &b) {
    return a.second.size() > b.second.size();
  });

  // merge-enables: the clock each class runs on before gating, and the
  // free-running classes (plain clock, no enable, no reset) first: each
  // takes the enabled / gated classes of its clock into its graph.
  SmallVector<ClockRoot> roots;
  if (mergeEnables) {
    DenseSet<Value> plainSources;
    for (Operation &op : mod.getBodyBlock()->without_terminator())
      if (auto tc = dyn_cast<seq::ToClockOp>(op))
        if (!tc.getInput().getDefiningOp<hw::InstanceOp>())
          plainSources.insert(tc.getInput());
    auto isFree = [&](const ClassKey &k, const ClockRoot &r) {
      return r.root && !r.gated && !k.en && !k.rst;
    };
    SmallVector<std::pair<ClassKey, SmallVector<seq::FirRegOp>>> sorted;
    SmallVector<ClockRoot> rootOf;
    for (auto &c : classes)
      rootOf.push_back(clockRoot(c.second.front().getClk(), plainSources));
    for (int pass = 0; pass < 2; ++pass)
      for (unsigned i = 0; i < classes.size(); ++i)
        if (isFree(classes[i].first, rootOf[i]) == (pass == 0)) {
          sorted.push_back(classes[i]);
          roots.push_back(rootOf[i]);
        }
    classes = std::move(sorted);
  }

  // Input port arrivals, in levels of node-delay-ps.
  Block *body = mod.getBodyBlock();
  SmallVector<int> portLevels(body->getNumArguments(), 0);
  {
    SmallVector<std::pair<std::unique_ptr<llvm::Regex>, double>> specs;
    for (const std::string &spec : inputArrivals) {
      size_t eq = spec.rfind('=');
      double ps = 0;
      if (eq == std::string::npos ||
          StringRef(spec).substr(eq + 1).trim().getAsDouble(ps)) {
        mod.emitWarning("retime-registers: input-arrivals entry '")
            << spec << "' is not regex=ps; ignored";
        continue;
      }
      specs.push_back(
          {std::make_unique<llvm::Regex>(spec.substr(0, eq)), ps});
    }
    SmallVector<Attribute> names = mod.getInputNames();
    for (unsigned i = 0; i < portLevels.size() && i < names.size(); ++i) {
      StringRef name = cast<StringAttr>(names[i]).getValue();
      double ps = inputArrivalPs;
      for (auto &sp : specs)
        if (sp.first->match(name)) {
          ps = sp.second;
          break;
        }
      portLevels[i] =
          tickPs > 0 ? std::max(0, (int)std::lround(ps / tickPs)) : 0;
    }
  }
  // The arrival of a host stem: the latest input port it is a bit-select,
  // concatenation or cast of (0 for anything else: instance pins, registers
  // of other classes, multi-bit ops, constants).
  DenseMap<Value, int> arrivalMemo;
  std::function<int(Value, int)> arrivalOf = [&](Value v, int depth) -> int {
    if (auto ba = dyn_cast<BlockArgument>(v))
      return ba.getOwner() == body ? portLevels[ba.getArgNumber()] : 0;
    Operation *def = v.getDefiningOp();
    if (!def || depth > 32 ||
        !isa<comb::ExtractOp, comb::ConcatOp, comb::ReplicateOp,
             hw::BitcastOp, hw::ArrayGetOp, hw::ArraySliceOp,
             hw::ArrayConcatOp, hw::ArrayCreateOp, hw::StructExtractOp,
             hw::StructCreateOp, hw::WireOp>(def))
      return 0;
    auto it = arrivalMemo.find(v);
    if (it != arrivalMemo.end())
      return it->second;
    int a = 0;
    for (Value o : def->getOperands())
      a = std::max(a, arrivalOf(o, depth + 1));
    arrivalMemo[v] = a;
    return a;
  };

  auto keyOf = [&](seq::FirRegOp reg) {
    return ClassKey{reg.getClk().getAsOpaquePointer(),
                    reg.hasReset() ? reg.getReset().getAsOpaquePointer()
                                   : nullptr,
                    enOf(reg), reg.hasReset() && reg.getIsAsync()};
  };
  SmallVector<char> consumed(classes.size(), 0);
  for (unsigned ci = 0; ci < classes.size(); ++ci) {
    if (consumed[ci])
      continue;
    // The classes retimed together: this one, and with merge-enables, when
    // it is a free-running class, every other class of its clock root
    // without a reset (enabled or clock-gated). members[0] is the anchor.
    SmallVector<unsigned> members{ci};
    if (mergeEnables && ci < roots.size() && roots[ci].root &&
        !roots[ci].gated && !classes[ci].first.en && !classes[ci].first.rst)
      for (unsigned cj = 0; cj < classes.size(); ++cj)
        if (cj != ci && !consumed[cj] && !classes[cj].first.rst &&
            roots[cj].root == roots[ci].root)
          members.push_back(cj);

    // Re-collect the registers: an earlier class's rebuild does not touch
    // them, but keep the list exact.
    RtGraph g;
    DenseSet<Operation *> inClass;
    DenseMap<Operation *, unsigned> regMember; // reg -> index in members
    bool bad = false;
    // merge-enables: registers of the anchor class on a loop stay where
    // they are (part of the host) while the merge is tried.
    DenseSet<Operation *> pinned;
    auto build = [&]() {
      g = RtGraph();
      inClass.clear();
      regMember.clear();
      bad = false;
      for (auto reg : mod.getBodyBlock()->getOps<seq::FirRegOp>()) {
        if (!isMovable(reg, dtRe.get()) || pinned.count(reg))
          continue;
        ClassKey k = keyOf(reg);
        for (unsigned mi = 0; mi < members.size(); ++mi)
          if (k == classes[members[mi]].first) {
            g.regs.push_back(reg);
            inClass.insert(reg);
            regMember[reg] = mi;
            break;
          }
      }
      if (g.regs.empty())
        return;

      // Vertices.
      g.delay.push_back(0); // host
      for (Operation &op : mod.getBodyBlock()->without_terminator())
        if (isLogicNode(&op)) {
          g.vertexOf[&op] = g.delay.size();
          g.nodes.push_back(&op);
          g.delay.push_back(nodeDelay(&op));
        }
      g.in.resize(g.delay.size());
      g.out.resize(g.delay.size());
      g.partner.assign(g.delay.size(), 0);
      for (CellPair &cp : cellPairs) {
        auto a = g.vertexOf.find(cp.sum), c = g.vertexOf.find(cp.carry);
        if (a != g.vertexOf.end() && c != g.vertexOf.end()) {
          g.partner[a->second] = c->second;
          g.partner[c->second] = a->second;
        }
      }

      // Edge tracing through registers of the class.
      auto trace = [&](Value v, RtEdge &e) {
        int w = 0;
        SmallVector<seq::FirRegOp, 4> rev;
        while (auto reg = v.getDefiningOp<seq::FirRegOp>()) {
          if (!inClass.count(reg))
            break;
          rev.push_back(reg);
          if (++w > (int)g.regs.size()) {
            bad = true; // a register-only loop
            return;
          }
          v = reg.getNext();
        }
        e.stem = v;
        e.w = w;
        e.chain.assign(rev.rbegin(), rev.rend());
        Operation *def = v.getDefiningOp();
        auto it = def ? g.vertexOf.find(def) : g.vertexOf.end();
        e.from = it == g.vertexOf.end() ? 0 : it->second;
        e.arrival = e.from == 0 ? arrivalOf(v, 0) : 0;
      };
      auto addEdge = [&](RtEdge e) {
        int idx = g.edges.size();
        g.out[e.from].push_back(idx);
        g.in[e.to].push_back(idx);
        g.edges.push_back(std::move(e));
      };
      for (unsigned i = 0; i < g.nodes.size(); ++i) {
        Operation *op = g.nodes[i];
        for (OpOperand &opnd : op->getOpOperands()) {
          RtEdge e;
          trace(opnd.get(), e);
          e.to = i + 1;
          e.use = &opnd;
          addEdge(std::move(e));
        }
      }
      auto addSinks = [&](Value v) {
        for (OpOperand &use : v.getUses()) {
          Operation *owner = use.getOwner();
          if (g.vertexOf.count(owner))
            continue;
          if (auto r = dyn_cast<seq::FirRegOp>(owner))
            if (inClass.count(r) && use.getOperandNumber() ==
                                        r.getNextMutable().getOperandNumber())
              continue;
          RtEdge e;
          trace(v, e);
          e.to = 0;
          e.use = &use;
          addEdge(std::move(e));
        }
      };
      for (Operation *op : g.nodes)
        addSinks(op->getResult(0));
      for (auto reg : g.regs)
        addSinks(reg.getResult());
      for (auto reg : g.regs) {
        RtEdge e;
        trace(reg.getResult(), e);
        g.regPos[reg] = {e.stem, e.w};
      }
    };

    // merge-enables: register positions. A merge is kept only where every
    // position in a component holds registers of one class (in a `bad`
    // component: the whole component one class); a class that shares a
    // position with another is dropped from the merge (it stays where it
    // is as part of the host, and is retimed on its own later), and the
    // graph is built again without it.
    Phases P;
    std::map<std::pair<int, int>, SmallVector<unsigned, 2>> posClasses;
    DenseMap<int, SmallVector<unsigned, 2>> compClasses;
    auto isConstVertex = [&](int v) {
      return v && isa<hw::ConstantOp>(g.nodes[v - 1]);
    };
    auto analyze = [&]() {
      P = Phases();
      posClasses.clear();
      compClasses.clear();
      for (int v = 0; v < g.numVertices(); ++v)
        P.add();
      for (auto &e : g.edges) {
        int s;
        // A host stem never moves: each use has a phase of its own.
        if (e.from == 0 || isConstVertex(e.from)) {
          s = P.add();
        } else {
          s = e.from;
        }
        int t = e.to ? e.to : P.add();
        P.src.push_back(s);
        P.unite(s, t, e.w);
      }
      auto addUnique = [](SmallVector<unsigned, 2> &v, unsigned m) {
        if (!llvm::is_contained(v, m))
          v.push_back(m);
      };
      for (unsigned i = 0; i < g.edges.size(); ++i) {
        const RtEdge &e = g.edges[i];
        if (!e.w)
          continue;
        auto [r, p] = P.find(P.src[i]);
        for (int d = 1; d <= e.w; ++d) {
          unsigned m = regMember.lookup(e.chain[d - 1]);
          addUnique(compClasses[r], m);
          addUnique(posClasses[{r, p + d}], m);
        }
      }
    };
    unsigned mergeDropped = 0;
    llvm::json::Array dropInfo;
    if (members.size() > 1) {
      bool settled = false;
      for (int iter = 0; iter < 16 && members.size() > 1; ++iter) {
        build();
        if (bad || g.regs.empty())
          break;
        analyze();
        DenseMap<unsigned, const char *> drop; // member -> why
        auto resolve = [&](ArrayRef<unsigned> S, bool keepLargest) {
          if (S.size() < 2)
            return;
          const char *why = keepLargest
                                ? "shares a register loop with another class"
                                : "shares a register position with another "
                                  "class";
          if (llvm::is_contained(S, 0u)) {
            for (unsigned m : S)
              if (m)
                drop.try_emplace(m, why);
            return;
          }
          unsigned keep = S.front();
          for (unsigned m : S)
            if (classes[members[m]].second.size() >
                classes[members[keep]].second.size())
              keep = m;
          for (unsigned m : S)
            if (!keepLargest || m != keep)
              drop.try_emplace(m, why);
        };
        // Registers on a loop first: a loop has no position (an enable
        // left as logic, a state machine). Another class with one is
        // dropped; the anchor's own are pinned (they stay put, as part of
        // the host). Without them the rest of a component usually has
        // consistent positions.
        unsigned newlyPinned = 0;
        {
          SmallVector<int> scc;
          SmallVector<char> isLoop;
          loopComponents(g, scc, isLoop);
          for (const RtEdge &e : g.edges)
            if (e.w && e.from && e.to && scc[e.from] == scc[e.to] &&
                isLoop[scc[e.from]])
              for (auto reg : e.chain) {
                if (unsigned m = regMember.lookup(reg))
                  drop.try_emplace(m, "has registers on a loop");
                else if (pinned.insert(reg).second)
                  ++newlyPinned;
              }
        }
        if (drop.empty() && newlyPinned)
          continue; // build again without them
        if (drop.empty())
          for (auto &kv : compClasses)
            if (P.bad[kv.first])
              resolve(kv.second, /*keepLargest=*/true);
        if (drop.empty())
          for (auto &kv : posClasses)
            if (!P.bad[kv.first.first])
              resolve(kv.second, /*keepLargest=*/false);
        if (drop.empty()) {
          settled = true;
          break;
        }
        SmallVector<unsigned> kept;
        for (unsigned i = 0; i < members.size(); ++i) {
          auto it = drop.find(i);
          if (it == drop.end()) {
            kept.push_back(members[i]);
            continue;
          }
          llvm::json::Object d;
          d["registers"] = (int64_t)classes[members[i]].second.size();
          d["first"] = classes[members[i]].second.front().getName().str();
          d["why"] = it->second;
          dropInfo.push_back(std::move(d));
        }
        mergeDropped += members.size() - kept.size();
        members = std::move(kept);
      }
      if (!settled || members.size() < 2) {
        members.resize(1);
        pinned.clear();
      }
    }
    const bool merged = members.size() > 1;
    if (!merged)
      build();
    for (unsigned m : members)
      consumed[m] = 1;
    if (g.regs.empty())
      continue;
    seq::FirRegOp sample = g.regs.front();
    for (auto reg : g.regs)
      if (regMember.lookup(reg) == 0) {
        sample = reg;
        break;
      }
    Value clk = sample.getClk();
    Value rst = sample.hasReset() ? sample.getReset() : Value();
    bool async = sample.hasReset() && sample.getIsAsync();
    // Per member: the clock, enable marker and a name for new registers.
    SmallVector<seq::FirRegOp> memberSample(members.size());
    for (auto reg : g.regs) {
      unsigned m = regMember.lookup(reg);
      if (!memberSample[m])
        memberSample[m] = reg;
    }

    // delay-model=typed: per-vertex delays in ps, by node type plus the
    // fanout term of the net it drives; an edge from the host (an input
    // port, a fixed register or one of another class) starts at the port
    // arrival plus the fanout term of the register that drives it.
    int64_t nXorPat = 0, nMuxPat = 0;
    if (typed) {
      DenseMap<Value, int> loadMemo;
      std::function<int(Value, int)> loads = [&](Value v, int depth) -> int {
        auto it = loadMemo.find(v);
        if (it != loadMemo.end())
          return it->second;
        int n = 0;
        for (OpOperand &use : v.getUses()) {
          auto r = dyn_cast<seq::FirRegOp>(use.getOwner());
          // A register passes the net on: its own loads count (a register
          // the retiming moves drives what the logic it replaces drove).
          if (r && depth < 64 &&
              use.getOperandNumber() == r.getNextMutable().getOperandNumber())
            n += std::max(1, loads(r.getResult(), depth + 1));
          else
            ++n;
        }
        loadMemo[v] = n;
        return n;
      };
      auto ticks = [&](double ps) {
        return std::max(0, (int)std::lround(ps / tickPs));
      };
      for (unsigned i = 0; i < g.nodes.size(); ++i) {
        Operation *op = g.nodes[i];
        if (isa<hw::ConstantOp>(op)) {
          g.delay[i + 1] = 0;
          continue;
        }
        double own = typedNodePs(op, andPs);
        // comb-to-synth leaves XOR and MUX as three ANDs, two levels: the
        // top AND of !AND(p,q) & !AND(p',q') where the inner pairs share a
        // signal of opposite polarity (the select of a MUX; both signals for
        // an XOR) is one XOR / MUX cell, so the pair through it costs that
        // cell's delay, not two AND delays.
        if (auto top = dyn_cast<synth::aig::AndInverterOp>(op);
            top && top->getNumOperands() == 2 && top.isInverted(0) &&
            top.isInverted(1)) {
          auto u = top->getOperand(0).getDefiningOp<synth::aig::AndInverterOp>();
          auto w = top->getOperand(1).getDefiningOp<synth::aig::AndInverterOp>();
          if (u && w && u->getNumOperands() == 2 && w->getNumOperands() == 2) {
            int opposite = 0, same = 0;
            for (unsigned a = 0; a < 2; ++a)
              for (unsigned b = 0; b < 2; ++b)
                if (u->getOperand(a) == w->getOperand(b)) {
                  if (u.isInverted(a) != w.isInverted(b))
                    ++opposite;
                  else
                    ++same;
                }
            double cell = 0;
            if (opposite == 2)
              cell = xorDelayPs > 0 ? xorDelayPs.getValue() : 2 * andPs;
            else if (opposite == 1 && same == 0)
              cell = muxDelayPs > 0 ? muxDelayPs.getValue() : 2 * andPs;
            if (cell > 0) {
              own = std::max(0.0, cell - andPs);
              ++(opposite == 2 ? nXorPat : nMuxPat);
            }
          }
        }
        g.delay[i + 1] =
            std::max(1, ticks(own + fanoutPs(loads(op->getResult(0), 0))));
      }
      for (auto &e : g.edges)
        if (e.from == 0 && e.stem.getDefiningOp<seq::FirRegOp>())
          e.arrival += ticks(fanoutPs(loads(e.stem, 0)));
    }

    // Witness ports of registers that stay where they are.
    auto exposeRegs = [&]() {
      if (!witness || !firstRound)
        return;
      SmallVector<std::pair<StringAttr, Value>> outs;
      for (auto reg : g.regs)
        outs.push_back({witnessName(reg), reg.getResult()});
      mod.appendOutputs(outs);
    };

    llvm::json::Object cls;
    cls["registers_before"] = (int64_t)g.regs.size();
    cls["reset"] = rst ? (async ? "async" : "sync") : "none";
    Attribute enAttr = sample->getAttr(kEnableMarker);
    cls["enable"] = (bool)enAttr;
    cls["nodes"] = (int64_t)g.nodes.size();
    if (merged) {
      llvm::json::Array parts;
      for (unsigned mi = 0; mi < members.size(); ++mi) {
        int64_t n = 0;
        for (auto reg : g.regs)
          n += regMember.lookup(reg) == mi;
        llvm::json::Object part;
        part["registers_before"] = n;
        part["enable"] = memberSample[mi] &&
                         memberSample[mi]->hasAttr(kEnableMarker);
        part["gated"] = roots[members[mi]].gated;
        parts.push_back(std::move(part));
      }
      cls["merged"] = std::move(parts);
    }
    if (mergeDropped)
      cls["merge_dropped"] = std::move(dropInfo);
    if (!pinned.empty())
      cls["merge_pinned_on_loops"] = (int64_t)pinned.size();
    {
      int64_t nx = 0, nm = 0;
      for (Operation *op : g.nodes) {
        nx += isa<synth::XorInverterOp, comb::XorOp>(op);
        nm += isa<synth::MuxInverterOp, comb::MuxOp>(op);
      }
      cls["nodes_xor"] = nx + nXorPat;
      cls["nodes_mux"] = nm + nMuxPat;
    }
    {
      int maxArr = 0;
      for (auto &e : g.edges)
        maxArr = std::max(maxArr, e.arrival);
      cls["input_arrival_levels_max"] = maxArr;
    }
    if (bad) {
      cls["status"] = "skipped: register-only loop";
      exposeRegs();
      classesOut.push_back(std::move(cls));
      continue;
    }

    Solver s(g);
    int p0 = s.period();
    if (p0 == INT_MAX) {
      cls["status"] = "skipped: combinational cycle";
      exposeRegs();
      classesOut.push_back(std::move(cls));
      continue;
    }
    int maxW = 0;
    for (auto &e : g.edges)
      maxW = std::max(maxW, e.w);
    // Periods in the report: ps, and and-inverter levels (delay-model=typed:
    // the period over the AND delay).
    auto setPeriod = [&](StringRef key, int ticks) {
      cls[(key + "_levels").str()] =
          typed ? (int64_t)std::lround(ticks * tickPs / andPs) : (int64_t)ticks;
      cls[(key + "_ps").str()] = std::round(ticks * tickPs * 10) / 10;
    };
    int p0Levels = typed ? (int)std::lround(p0 * tickPs / andPs) : p0;
    s.iterCap = std::min<unsigned>(std::max<unsigned>(g.numVertices(), 64),
                                   64 + 4u * p0Levels * (maxW + 1));
    int regs0 = s.registerCount();
    if (round > 0)
      cls["round"] = (int64_t)round;
    setPeriod("period_before", p0);
    if (mode.getValue() == "none") {
      cls["status"] = "unchanged: mode=none";
      setPeriod("period_after", p0);
      cls["registers_after"] = (int64_t)g.regs.size();
      exposeRegs();
      classesOut.push_back(std::move(cls));
      continue;
    }

    // Original state s0 per register.
    DenseMap<Operation *, int> s0;
    for (auto reg : g.regs) {
      int v = 0;
      if (reg.hasReset())
        v = reg.getResetValue().getDefiningOp<hw::ConstantOp>().getValue().isZero()
                ? 0
                : 1;
      else if (auto p = reg.getPresetAttr()) // an earlier round's emit-init
        v = p.getValue().isZero() ? 0 : 1;
      s0[reg] = v;
    }

    // Stationary history search: sources get lane values, registers s0.
    // Topological order over original zero-weight edges.
    SmallVector<int> topo;
    {
      SmallVector<int> indeg(g.numVertices(), 0);
      for (auto &e : g.edges)
        if (e.from && e.to && e.w == 0)
          ++indeg[e.to];
      std::deque<int> q;
      for (int v = 1; v < g.numVertices(); ++v)
        if (!indeg[v])
          q.push_back(v);
      while (!q.empty()) {
        int v = q.front();
        q.pop_front();
        topo.push_back(v);
        for (int ei : g.out[v]) {
          auto &e = g.edges[ei];
          if (e.to && e.w == 0 && --indeg[e.to] == 0)
            q.push_back(e.to);
        }
      }
    }
    DenseMap<Value, uint64_t> histSource; // per host stem
    SmallVector<uint64_t> histNode;
    int histLane = -1;
    {
      std::mt19937_64 rng(seed.getValue() * 7919 + ci);
      const double densities[] = {0.0, 1.0, 0.5, 0.1, 0.9, 0.25, 0.75, 0.03};
      DenseMap<Value, uint64_t> src;
      // A host register's own initial value (preset, else constant reset
      // value; 0 if neither): round 0 holds every host register at it and
      // every port at 0. The registers of a class retimed earlier are host
      // here, and their presets are what makes the logic they feed produce
      // this class's initial values; random values rarely do.
      auto initOf = [&](Value v) -> uint64_t {
        auto reg = v.getDefiningOp<seq::FirRegOp>();
        if (!reg)
          return 0;
        if (auto p = reg.getPresetAttr())
          return p.getValue().isZero() ? 0 : ~0ull;
        if (reg.hasReset())
          if (auto c = reg.getResetValue().getDefiningOp<hw::ConstantOp>())
            return c.getValue().isZero() ? 0 : ~0ull;
        return 0;
      };
      for (int round = -1; round < 16 && histLane < 0; ++round) {
        src.clear();
        double dens = densities[(round < 0 ? 0 : round) % 8];
        auto laneValue = [&](Value hv) {
          if (round < 0)
            return initOf(hv);
          if (dens == 0.0)
            return (uint64_t)0;
          if (dens == 1.0)
            return ~(uint64_t)0;
          uint64_t v = 0;
          std::bernoulli_distribution bd(dens);
          for (int l = 0; l < 64; ++l)
            if (bd(rng))
              v |= 1ull << l;
          return v;
        };
        for (auto &e : g.edges)
          if (e.from == 0 && !src.count(e.stem))
            src[e.stem] = laneValue(e.stem);
        SmallVector<uint64_t> val(g.numVertices(), 0);
        auto edgeValue = [&](const RtEdge &e) -> uint64_t {
          if (e.w > 0)
            return s0[e.chain.back()] ? ~0ull : 0;
          return e.from ? val[e.from] : src[e.stem];
        };
        for (int v : topo) {
          SmallVector<uint64_t, 4> ins;
          Operation *op = g.nodes[v - 1];
          ins.resize(op->getNumOperands());
          for (int ei : g.in[v]) {
            auto &e = g.edges[ei];
            ins[e.use->getOperandNumber()] = edgeValue(e);
          }
          val[v] = evalNode(op, ins);
        }
        // Fixed point: every register's D equals its s0.
        uint64_t ok = ~0ull;
        for (auto reg : g.regs) {
          auto [stem, depth] = g.regPos[reg];
          uint64_t d;
          if (depth == 1) {
            Operation *def = stem.getDefiningOp();
            auto it = def ? g.vertexOf.find(def) : g.vertexOf.end();
            d = it != g.vertexOf.end() ? val[it->second] : src[stem];
          } else {
            auto prev = reg.getNext().getDefiningOp<seq::FirRegOp>();
            d = s0[prev] ? ~0ull : 0;
          }
          uint64_t want = s0[reg] ? ~0ull : 0;
          ok &= ~(d ^ want);
        }
        if (ok) {
          histLane = llvm::countr_zero(ok);
          histNode.assign(g.numVertices(), 0);
          for (int v = 1; v < g.numVertices(); ++v)
            histNode[v] = (val[v] >> histLane) & 1;
          for (auto &kv : src)
            histSource[kv.first] = (kv.second >> histLane) & 1;
        }
      }
    }
    bool justified = histLane >= 0;
    // Without a justified history the new registers of a backward move have
    // no value that matches the original's initial state. That matters only
    // for a class with a reset: forward moves only. A class without a reset
    // has no initial state to keep (its registers power up unknown), so it
    // retimes both ways and its new registers get no initial value (the
    // header's step 6; emit-init then leaves them without a preset).
    if (!justified && rst)
      s.allowBackward = false;
    cls["justified"] = justified;

    // Target period in levels.
    int target = 0;
    if (mode.getValue() == "target" && targetPs > 0) {
      double budget = targetPs - flopOverheadPs;
      target = std::max(1, (int)std::floor(budget / tickPs));
    }
    int best = -1;
    auto fits = [&](int c) {
      if (!s.feasible(c))
        return false;
      if (maxRegGrowth > 0 &&
          s.registerCount() > maxRegGrowth * std::max(regs0, 1))
        return false;
      return true;
    };
    if (target > 0 && target >= p0) {
      best = p0; // already meets the target: no move
    } else if (target > 0 && fits(target)) {
      best = target;
    } else {
      int lo = 1, hi = p0;
      for (int v = 1; v < g.numVertices(); ++v)
        lo = std::max(lo, g.delay[v]);
      // delay-model=typed: stop the search at a quarter of an AND delay.
      int tol = typed ? std::max(1, (int)std::lround(andPs / tickPs / 4)) : 1;
      while (hi - lo >= tol) {
        int mid = lo + (hi - lo) / 2;
        if (fits(mid))
          hi = mid;
        else
          lo = mid + 1;
      }
      best = hi;
    }
    if (best >= p0 || !fits(best)) {
      std::fill(s.r.begin(), s.r.end(), 0);
      // Only a class with a reset is held to forward moves when unjustified.
      cls["status"] = (justified || !rst) ? "unchanged: no shorter period"
                                          : "unchanged: initial values not "
                                            "justified, forward moves only";
      setPeriod("period_after", p0);
      cls["registers_after"] = (int64_t)g.regs.size();
      exposeRegs();
      classesOut.push_back(std::move(cls));
      continue;
    }
    if (minArea) {
      int before = s.registerCount();
      auto t0 = std::chrono::steady_clock::now();
      MinAreaResult ma = minimizeArea(s, best, std::max(1, (int)minAreaWindow),
                                      std::max(1, (int)minAreaRounds));
      llvm::json::Object mo;
      mo["status"] = ma.status;
      mo["registers_min_period"] = before;
      mo["registers"] = ma.registersAfter;
      mo["rounds"] = ma.rounds;
      mo["period_constraints"] = ma.constraints;
      mo["constraints_skipped"] = ma.skipped;
      mo["seconds"] = std::chrono::duration<double>(
                          std::chrono::steady_clock::now() - t0)
                          .count();
      cls["min_area"] = std::move(mo);
    }
    int p1 = s.period();

    // --- Values of the retimed registers ---
    // x_u(t) for t >= 0 by ternary recursion; t < 0 from the history.
    DenseMap<std::pair<int, int>, int> memo;
    std::function<int(const RtEdge &, int)> edgeAt;
    std::function<int(int, int)> nodeAt = [&](int v, int t) -> int {
      auto key = std::make_pair(v, t);
      auto it = memo.find(key);
      if (it != memo.end())
        return it->second;
      memo[key] = 2;
      Operation *op = g.nodes[v - 1];
      SmallVector<int, 4> ins(op->getNumOperands(), 2);
      for (int ei : g.in[v])
        ins[g.edges[ei].use->getOperandNumber()] = edgeAt(g.edges[ei], t);
      int r = evalTernary(op, ins);
      memo[key] = r;
      return r;
    };
    edgeAt = [&](const RtEdge &e, int t) -> int {
      int tt = t - e.w;
      if (tt < 0) {
        // Held by the original register at depth -tt on this chain.
        int depth = -tt; // 1..w
        return s0[e.chain[depth - 1]];
      }
      if (e.from == 0)
        return 2; // a port value at t >= 0: unknown
      return nodeAt(e.from, tt);
    };
    auto valueAt = [&](Value stem, int from, int t) -> int {
      if (t >= 0)
        return from ? nodeAt(from, t) : 2;
      if (!justified)
        return 2;
      return from ? (int)histNode[from] : (int)histSource.lookup(stem);
    };

    // Register chains to build: one per stem, taps at each consumer's
    // retimed weight (fanout sharing). With merge-enables a host stem has
    // one chain per (component, phase) of its consumers: it may feed logic
    // at different register depths, whose new registers differ in class.
    SmallVector<int> chainOf(g.edges.size());
    SmallVector<Value> chainStem;
    SmallVector<int> chainFrom, chainDepth, chainNode;
    DenseMap<std::tuple<Value, int, int>, int> chainIds;
    DenseMap<Operation *, int> regChain; // original register -> its chain
    for (unsigned i = 0; i < g.edges.size(); ++i) {
      const RtEdge &e = g.edges[i];
      std::tuple<Value, int, int> key{e.stem, -1, 0};
      int node = e.from;
      if (merged && (e.from == 0 || isConstVertex(e.from))) {
        auto [root, ph] = P.find(P.src[i]);
        key = {e.stem, root, ph};
        node = P.src[i];
      }
      auto [it, fresh] = chainIds.try_emplace(key, (int)chainStem.size());
      if (fresh) {
        chainStem.push_back(e.stem);
        chainFrom.push_back(e.from);
        chainDepth.push_back(0);
        chainNode.push_back(node);
      }
      int id = it->second;
      chainOf[i] = id;
      chainDepth[id] = std::max(chainDepth[id], s.wr(e));
      for (auto reg : e.chain)
        regChain.try_emplace(reg, id);
    }
    int numChains = chainStem.size();

    // merge-enables: the class of every register to build. The tap at
    // depth k of a chain sits at position phase(stem) + r(stem) + k, and
    // takes the class the original registers at that position have (one,
    // by the merge's check; a `bad` component has one class in all). A
    // stem of constant logic the original did not register gets no
    // register at all: the value is the same constant on every cycle. One
    // the original registered keeps registers of the class at their
    // position (the anchor's where the position has none).
    DenseMap<std::pair<int, int>, int> tapClass; // (chain, k) -> member
    SmallVector<char> constChain(numChains, 0);
    if (merged) {
      SmallVector<char> constCone(g.numVertices(), 0);
      for (int v : topo) {
        if (isConstVertex(v)) {
          constCone[v] = 1;
          continue;
        }
        bool c = !g.in[v].empty();
        for (int ei : g.in[v]) {
          const RtEdge &e = g.edges[ei];
          c &= e.from != 0 && e.w == 0 && constCone[e.from];
        }
        constCone[v] = c;
      }
      SmallVector<char> registered(numChains, 0);
      for (unsigned i = 0; i < g.edges.size(); ++i)
        if (g.edges[i].w > 0)
          registered[chainOf[i]] = 1;
      bool typed = true;
      for (int c = 0; c < numChains && typed; ++c) {
        int from = chainFrom[c];
        if (!chainDepth[c])
          continue;
        if (from && constCone[from] && !registered[c]) {
          constChain[c] = 1;
          continue;
        }
        auto [root, ph] = P.find(chainNode[c]);
        for (int k = 1; k <= chainDepth[c] && typed; ++k) {
          int m = -1;
          if (P.bad[root]) {
            auto it = compClasses.find(root);
            if (it != compClasses.end() && it->second.size() == 1)
              m = it->second.front();
          } else {
            auto it =
                posClasses.find({root, ph + (from ? s.r[from] : 0) + k});
            if (it != posClasses.end() && it->second.size() == 1)
              m = it->second.front();
          }
          if (m < 0 && from && constCone[from])
            m = 0; // a registered constant: any class holds it
          if (m < 0)
            typed = false;
          else
            tapClass[{c, k}] = m;
        }
      }
      if (!typed) {
        std::fill(s.r.begin(), s.r.end(), 0);
        cls["status"] = "unchanged: merged classes, a register without a "
                        "class at its position";
        cls["period_after_levels"] = p0;
        cls["registers_after"] = (int64_t)g.regs.size();
        exposeRegs();
        classesOut.push_back(std::move(cls));
        continue;
      }
    }

    // --- Rebuild ---
    OpBuilder b(mod.getBodyBlock()->getTerminator());
    Location loc = mod.getLoc();
    // Original names by (stem, depth), each used once.
    DenseMap<std::pair<Value, int>, StringAttr> origName;
    for (auto reg : g.regs) {
      auto pos = g.regPos[reg];
      origName.try_emplace(pos, reg.getNameAttr());
    }
    std::string baseName = sample.getName().str();
    unsigned counter = 0;
    SmallVector<SmallVector<Value>> chains(numChains); // taps, depth 1..
    bool unknownReset = false;
    int newCount = 0;
    for (int c = 0; c < numChains; ++c) {
      Value stem = chainStem[c];
      int depthMax = chainDepth[c];
      int from = chainFrom[c];
      auto &taps = chains[c];
      Value prev = stem;
      if (constChain[c])
        continue; // constant logic: no register
      for (int k = 1; k <= depthMax; ++k) {
        int t = -k - (from ? s.r[from] : 0);
        int v = valueAt(stem, from, t);
        // The register's class: the class's own, or by its position.
        Value tclk = clk;
        Attribute tEn = enAttr;
        StringRef tBase = baseName;
        if (merged) {
          seq::FirRegOp ms = memberSample[tapClass.lookup({c, k})];
          tclk = ms.getClk();
          tEn = ms->getAttr(kEnableMarker);
          tBase = ms.getName();
        }
        StringAttr name;
        if (!from || s.r[from] == 0) {
          auto it = origName.find({stem, k});
          if (it != origName.end() && it->second) {
            name = it->second;
            it->second = StringAttr();
          }
        }
        if (!name)
          name = b.getStringAttr(tBase + "_rt" + Twine(counter++));
        seq::FirRegOp nr;
        Attribute preset;
        if (emitInit && !rst && v != 2)
          preset = b.getIntegerAttr(b.getI1Type(), v);
        if (rst) {
          if (v == 2) {
            unknownReset = true;
            v = 0;
          }
          Value rv = hw::ConstantOp::create(b, loc, b.getI1Type(), v);
          nr = seq::FirRegOp::create(b, loc, prev, tclk, name, rst, rv,
                                     hw::InnerSymAttr(), async, preset);
        } else {
          nr = seq::FirRegOp::create(b, loc, prev, tclk, name,
                                     hw::InnerSymAttr(), preset);
        }
        if (tEn)
          nr->setAttr(kEnableMarker, tEn);
        if (rounds > 1)
          nr->setAttr(kRetimedMarker, b.getUnitAttr());
        taps.push_back(nr);
        prev = nr;
        ++newCount;
      }
    }
    for (unsigned i = 0; i < g.edges.size(); ++i) {
      RtEdge &e = g.edges[i];
      int k = s.wr(e);
      auto &taps = chains[chainOf[i]];
      e.use->set(k == 0 || taps.empty() ? e.stem : taps[k - 1]);
    }

    // Witnesses. Gate vertex v computes the original v delayed by r(v)
    // (in ticks of the class's clock and enable); the tap at depth k of a
    // stem holds the stem's gate value k ticks ago. shadow(chain, d) builds
    // the original stem's value d ticks ago from the retimed state: the
    // gate node itself when d == r, a tap when d > r and the chain is deep
    // enough, else the node recomputed from its fanins' shadows (each
    // further back by its edge's original register count). An original
    // register at depth j on a stem holds the stem's value j ticks ago.
    // Merged classes: a "tick" of a register is its own class's (a
    // register position), and the same holds position by position.
    SmallVector<std::pair<StringAttr, Value>> witnessOuts;
    if (witness && firstRound) {
      DenseMap<std::pair<int, int>, Value> memoS;
      DenseSet<std::pair<int, int>> busy;
      const int maxD = 4 * (maxW + 2) + 8;
      std::function<Value(int, int)> shadow = [&](int c, int d) -> Value {
        if (d < 0 || d > maxD)
          return Value();
        auto key = std::make_pair(c, d);
        if (auto it = memoS.find(key); it != memoS.end())
          return it->second;
        Value stem = chainStem[c];
        int from = chainFrom[c];
        int lag = from ? s.r[from] : 0;
        Value res;
        if (d == lag) {
          res = stem;
        } else if (from && g.nodes[from - 1]->getNumOperands() == 0) {
          res = stem; // a constant
        } else {
          if (d > lag) {
            int k = d - lag;
            if ((int)chains[c].size() >= k)
              res = chains[c][k - 1];
          }
          if (!res && from && !busy.count(key)) {
            busy.insert(key);
            Operation *op = g.nodes[from - 1];
            SmallVector<Value, 4> ops(op->getNumOperands());
            bool ok = true;
            for (int ei : g.in[from]) {
              const RtEdge &e = g.edges[ei];
              Value x = shadow(chainOf[ei], d + e.w);
              if (!x) {
                ok = false;
                break;
              }
              ops[e.use->getOperandNumber()] = x;
            }
            busy.erase(key);
            if (ok) {
              Operation *cl = b.clone(*op);
              for (unsigned i = 0; i < ops.size(); ++i)
                cl->setOperand(i, ops[i]);
              res = cl->getResult(0);
            }
          }
        }
        if (res)
          memoS[key] = res;
        return res;
      };
      int missing = 0;
      for (auto reg : g.regs) {
        auto depth = g.regPos[reg].second;
        auto it = regChain.find(reg);
        Value w = it == regChain.end() ? Value() : shadow(it->second, depth);
        if (w)
          witnessOuts.push_back({witnessName(reg), w});
        else
          ++missing;
      }
      cls["witness_missing"] = missing;
    }

    for (auto reg : g.regs)
      reg.getResult().dropAllUses();
    for (auto reg : g.regs)
      reg.erase();
    if (!witnessOuts.empty())
      mod.appendOutputs(witnessOuts);

    cls["status"] = "retimed";
    anyRetimed = true;
    setPeriod("period_after", p1);
    cls["registers_after"] = newCount;
    if (unknownReset)
      cls["warning"] = "reset value not determined for some register";
    int moved = 0;
    for (int v = 1; v < g.numVertices(); ++v)
      moved += s.r[v] != 0;
    cls["nodes_moved"] = moved;
    classesOut.push_back(std::move(cls));
  }
  return anyRetimed;
}

//===----------------------------------------------------------------------===//
// Driver
//===----------------------------------------------------------------------===//

/// Witness mode only (an equivalence-check copy): every aggregate port
/// becomes the integer of the same width, so the exported Verilog has
/// plain vectors (Yosys does not read packed structs). GOLD and GATE are
/// both made with witness=true, so both change the same way.
static void integerizePorts(hw::HWModuleOp mod) {
  auto mt = mod.getHWModuleType();
  SmallVector<hw::ModulePort> ports(mt.getPorts().begin(), mt.getPorts().end());
  OpBuilder b(mod.getContext());
  Block *body = mod.getBodyBlock();
  auto term = cast<hw::OutputOp>(body->getTerminator());
  unsigned in = 0, out = 0;
  bool changed = false;
  for (auto &p : ports) {
    bool isIn = p.dir != hw::ModulePort::Output;
    unsigned idx = isIn ? in++ : out++;
    if (isa<IntegerType>(p.type) || !isa<hw::ArrayType, hw::StructType>(p.type))
      continue;
    int64_t w = hw::getBitWidth(p.type);
    if (w <= 0)
      continue;
    Type ity = b.getIntegerType(w);
    if (isIn) {
      BlockArgument arg = body->getArgument(idx);
      b.setInsertionPointToStart(body);
      auto cast = hw::BitcastOp::create(b, mod.getLoc(), p.type, arg);
      arg.replaceAllUsesExcept(cast, cast);
      arg.setType(ity);
    } else {
      b.setInsertionPoint(term);
      term.setOperand(idx, hw::BitcastOp::create(b, mod.getLoc(), ity,
                                                 term.getOperand(idx)));
    }
    p.type = ity;
    changed = true;
  }
  if (changed)
    mod.setHWModuleType(hw::ModuleType::get(mod.getContext(), ports));
}

LogicalResult RetimeRegistersPass::processModule(hw::HWModuleOp m,
                                                 SymbolTable &symtab,
                                                 bool instantiated,
                                                 llvm::json::Array &classes) {
  if (inlineChildren)
    inlineInstances(m, symtab);
  if (witness)
    integerizePorts(m);
  {
    // Simplify the inlined constants first (rst_n/en tied off).
    OpPassManager pre(hw::HWModuleOp::getOperationName());
    pre.addPass(createCanonicalizerPass());
    pre.addPass(createCSEPass());
    if (failed(runPipeline(pre, m)))
      return failure();
  }
  integerizeRegisters(m);
  {
    OpPassManager pm(hw::HWModuleOp::getOperationName());
    pm.addPass(createCanonicalizerPass());
    if (failed(runPipeline(pm, m)))
      return failure();
  }
  enCount = 0;
  if (recognizeEnables && !instantiated)
    extractEnables(m);
  splitRegisters(m);
  cellPairs.clear();
  if (failed(bitBlast(m)))
    return m.emitError("retime-registers: bit-blasting failed");
  expandAdderCells(m);
  witnessNames.clear();
  // rounds > 1: each round retimes every class against where the others
  // are now (coordinate descent over the classes); a round that moves
  // nothing ends it.
  for (unsigned round = 0; round < std::max(1u, rounds.getValue()); ++round)
    if (!retimeModule(m, classes, round))
      break;
  restoreAdderCells(m, cellReport);
  restoreEnables(m);
  m.walk([](seq::FirRegOp r) { r->removeAttr(kRetimedMarker); });
  OpPassManager post(hw::HWModuleOp::getOperationName());
  post.addPass(circt::createConvertSynthToComb());
  post.addPass(createCanonicalizerPass());
  post.addPass(createCSEPass());
  return runPipeline(post, m);
}

void RetimeRegistersPass::runOnOperation() {
  ModuleOp top = getOperation();
  SymbolTable symtab(top);
  report = llvm::json::Array();

  adderCellKinds.clear();
  if (adderCells) {
    if (libertyPath.getValue().empty()) {
      top.emitError("retime-registers: adder-cells needs liberty=");
      return signalPassFailure();
    }
    if (!cellLib)
      cellLib = LibertyLibrary::loadFromFile(libertyPath.getValue());
    if (!cellLib) {
      top.emitError("retime-registers: cannot read liberty ")
          << libertyPath.getValue();
      return signalPassFailure();
    }
    // The cells map-compressor-cells instantiated (declared by name).
    auto kindOf = [&](StringRef name, ArrayRef<std::string> inPins,
                      StringRef sumPin, StringRef carryPin, bool full) {
      auto decl = symtab.lookup<hw::HWModuleExternOp>(name);
      if (!decl)
        return;
      llvm::StringMap<unsigned> inPos, outPos;
      unsigned nIn = 0, nOut = 0;
      for (const hw::PortInfo &port : decl.getPortList()) {
        if (port.dir == hw::ModulePort::Direction::Output)
          outPos[port.getName()] = nOut++;
        else
          inPos[port.getName()] = nIn++;
      }
      AdderCell ac;
      ac.decl = decl;
      ac.full = full;
      for (StringRef pin : inPins) {
        auto it = inPos.find(pin);
        if (it == inPos.end())
          return;
        ac.inIdx.push_back(it->second);
      }
      auto s = outPos.find(sumPin), c = outPos.find(carryPin);
      if (s == outPos.end() || c == outPos.end() || nIn != inPins.size() ||
          nOut != 2)
        return;
      ac.sumIdx = s->second;
      ac.carryIdx = c->second;
      adderCellKinds.push_back(ac);
    };
    if (auto *fa = cellLib->lookupFullAdder())
      kindOf(fa->name, ArrayRef<std::string>(fa->inputPins.begin(),
                                             fa->inputPins.end()),
             fa->sumPin, fa->carryPin, true);
    if (auto *ha = cellLib->lookupHalfAdder())
      kindOf(ha->name, ArrayRef<std::string>(ha->inputPins.begin(),
                                             ha->inputPins.end()),
             ha->sumPin, ha->carryPin, false);
  }

  // Scope.
  SmallVector<hw::HWModuleOp> scope;
  if (!modules.empty()) {
    for (auto &name : modules) {
      auto m = symtab.lookup<hw::HWModuleOp>(name);
      if (!m) {
        top.emitError("retime-registers: no module ") << name;
        return signalPassFailure();
      }
      scope.push_back(m);
    }
  } else {
    DenseSet<StringAttr> instantiated;
    top.walk([&](hw::InstanceOp inst) {
      instantiated.insert(inst.getModuleNameAttr().getAttr());
    });
    for (auto m : top.getOps<hw::HWModuleOp>())
      if (!instantiated.count(m.getModuleNameAttr()))
        scope.push_back(m);
  }

  DenseSet<Operation *> hadInstances;
  top.walk([&](hw::InstanceOp inst) {
    if (auto *callee = symtab.lookup(inst.getModuleNameAttr().getAttr()))
      hadInstances.insert(callee);
  });
  for (auto m : scope)
    if (witness && hadInstances.count(m)) {
      m.emitError("retime-registers: witness needs an uninstantiated module");
      return signalPassFailure();
    }

  // One module at a time, all or nothing: a module the pass cannot handle
  // (an aggregate the bit-blaster refuses, ...) is put back as it was and
  // reported as skipped, and the flow goes on.
  for (auto m : llvm::make_early_inc_range(scope)) {
    llvm::json::Object entry;
    entry["module"] = m.getModuleName().str();
    auto *snapshot = m->clone();
    std::string why;
    llvm::json::Array classes;
    LogicalResult ok = success();
    {
      ScopedDiagnosticHandler diag(&getContext(), [&](Diagnostic &d) {
        if (d.getSeverity() == DiagnosticSeverity::Error && why.empty())
          why = d.str();
        return success();
      });
      ok = processModule(m, symtab, hadInstances.count(m), classes);
    }
    if (failed(ok)) {
      if (why.empty())
        why = "failed";
      Block::iterator pos(m.getOperation());
      ++pos;
      m.getBodyBlock()->dropAllDefinedValueUses();
      symtab.erase(m);
      symtab.insert(snapshot, pos);
      if (why.size() > 200)
        why = why.substr(0, 200) + "...";
      entry["status"] = "skipped: " + why;
      entry["classes"] = llvm::json::Array();
    } else {
      snapshot->destroy();
      entry["classes"] = std::move(classes);
      if (auto *ac = cellReport.get("adder_cells"))
        entry["adder_cells"] = std::move(*ac);
    }
    cellReport = llvm::json::Object();
    entry["node_delay_ps"] = nodeDelayPs.getValue();
    report.push_back(std::move(entry));
  }

  // Erase private modules nothing instantiates any more.
  if (inlineChildren) {
    bool erased = true;
    while (erased) {
      erased = false;
      DenseSet<StringAttr> used;
      top.walk([&](hw::InstanceOp inst) {
        used.insert(inst.getModuleNameAttr().getAttr());
      });
      for (auto m : llvm::make_early_inc_range(top.getOps<hw::HWModuleOp>()))
        if (m.isPrivate() && hadInstances.count(m) &&
            !used.count(m.getModuleNameAttr())) {
          m.getBodyBlock()->dropAllDefinedValueUses();
          symtab.erase(m);
          erased = true;
        }
    }
  }

  // Summary on stderr, like the other passes.
  for (auto &e : report) {
    auto *o = e.getAsObject();
    llvm::errs() << "[retime-registers] " << *o->getString("module");
    if (auto st = o->getString("status"))
      llvm::errs() << " | " << *st;
    for (auto &c : *o->getArray("classes")) {
      auto *co = c.getAsObject();
      llvm::errs() << " | " << *co->getString("status") << " regs "
                   << *co->getInteger("registers_before");
      if (auto a = co->getInteger("registers_after"))
        llvm::errs() << "->" << *a;
      if (auto p = co->getInteger("period_before_levels"))
        llvm::errs() << " levels " << *p;
      if (auto p = co->getInteger("period_after_levels"))
        llvm::errs() << "->" << *p;
      if (auto *ma = co->getObject("min_area"))
        llvm::errs() << " (min-area " << *ma->getInteger("registers_min_period")
                     << "->" << *ma->getInteger("registers") << ": "
                     << *ma->getString("status") << ")";
    }
    if (auto *ac = o->getObject("adder_cells"))
      llvm::errs() << " | adder cells " << *ac->getInteger("full") << " full + "
                   << *ac->getInteger("half") << " half ("
                   << *ac->getInteger("split") << " split)";
    llvm::errs() << "\n";
  }
  if (!reportPath.getValue().empty()) {
    std::error_code ec;
    llvm::raw_fd_ostream os(reportPath.getValue(), ec);
    if (ec) {
      top.emitError("retime-registers: cannot write ") << reportPath.getValue();
      return signalPassFailure();
    }
    os << llvm::formatv("{0:2}", llvm::json::Value(std::move(report))) << "\n";
  }
}

} // namespace

std::unique_ptr<mlir::OperationPass<mlir::ModuleOp>>
createRetimeRegistersPass() {
  return std::make_unique<RetimeRegistersPass>();
}

} // namespace circt_abc
