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
//     node, inside a multiplier array.
//  4. Per register class (clock value, async reset signal), build the
//     retiming graph: a vertex per single-bit logic op (unit delay for an
//     AND, 0 for a constant), the host vertex for everything else (ports,
//     instance pins, registers of other classes or fixed registers, multi-
//     bit ops), edge weights = registers of the class on the connection.
//     Registers with an inner symbol, a preset, or a name matching
//     `dont-touch` are fixed.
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
//     relaxed towards a longer period.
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
#include <deque>
#include <functional>
#include <random>

using namespace mlir;
using namespace circt;

namespace circt_abc {
namespace {

static constexpr StringLiteral kEnableMarker = "circt_abc.retime_enable";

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
};

struct RtGraph {
  SmallVector<Operation *> nodes; // index i+1 -> vertex i+1
  DenseMap<Operation *, int> vertexOf;
  SmallVector<int> delay; // per vertex, [0] = host
  SmallVector<RtEdge> edges;
  SmallVector<SmallVector<int, 4>> in, out; // edge indices
  SmallVector<seq::FirRegOp> regs;          // movable regs of the class
  DenseMap<Operation *, std::pair<Value, int>> regPos; // reg -> (stem, depth)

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
                   synth::MuxInverterOp, comb::AndOp, comb::OrOp, comb::XorOp,
                   comb::MuxOp>(op);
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
  Option<unsigned> seed{*this, "seed",
                        llvm::cl::desc("Seed of the justification search"),
                        llvm::cl::init(1)};

  llvm::json::Array report;
  llvm::StringSet<> witnessNames;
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
  void retimeModule(hw::HWModuleOp mod, llvm::json::Array &classes);
  void restoreEnables(hw::HWModuleOp mod);
  LogicalResult processModule(hw::HWModuleOp m, SymbolTable &symtab,
                              bool instantiated, llvm::json::Array &classes);

  bool isMovable(seq::FirRegOp reg, llvm::Regex *dt) {
    if (!reg.getResult().getType().isInteger(1))
      return false;
    if (reg.getInnerSymAttr() || reg.getPresetAttr())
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
} // namespace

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
          aH[v] = std::max(aH[v], d);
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

void RetimeRegistersPass::retimeModule(hw::HWModuleOp mod,
                                       llvm::json::Array &classesOut) {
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

  for (unsigned ci = 0; ci < classes.size(); ++ci) {
    ClassKey key = classes[ci].first;
    // Re-collect this class's registers: an earlier class's rebuild does
    // not touch them, but keep the list exact.
    RtGraph g;
    DenseSet<Operation *> inClass;
    for (auto reg : mod.getBodyBlock()->getOps<seq::FirRegOp>()) {
      if (!isMovable(reg, dtRe.get()))
        continue;
      ClassKey k{reg.getClk().getAsOpaquePointer(),
                 reg.hasReset() ? reg.getReset().getAsOpaquePointer() : nullptr,
                 enOf(reg), reg.hasReset() && reg.getIsAsync()};
      if (k == key) {
        g.regs.push_back(reg);
        inClass.insert(reg);
      }
    }
    if (g.regs.empty())
      continue;
    seq::FirRegOp sample = g.regs.front();
    Value clk = sample.getClk();
    Value rst = sample.hasReset() ? sample.getReset() : Value();
    bool async = sample.hasReset() && sample.getIsAsync();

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

    // Edge tracing through registers of the class.
    bool bad = false;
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

    // Witness ports of registers that stay where they are.
    auto exposeRegs = [&]() {
      if (!witness)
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
    s.iterCap = std::min<unsigned>(
        std::max<unsigned>(g.numVertices(), 64), 64 + 4u * p0 * (maxW + 1));
    int regs0 = s.registerCount();
    cls["period_before_levels"] = p0;
    if (mode.getValue() == "none") {
      cls["status"] = "unchanged: mode=none";
      cls["period_after_levels"] = p0;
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
    // no value that matches the original's initial state: forward only.
    if (!justified)
      s.allowBackward = false;
    cls["justified"] = justified;

    // Target period in levels.
    int target = 0;
    if (mode.getValue() == "target" && targetPs > 0) {
      double budget = targetPs - flopOverheadPs;
      target = std::max(1, (int)std::floor(budget / nodeDelayPs));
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
      for (auto &n : g.nodes)
        lo = std::max(lo, nodeDelay(n));
      while (lo < hi) {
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
      cls["status"] = justified ? "unchanged: no shorter period"
                                : "unchanged: initial values not "
                                  "justified, forward moves only";
      cls["period_after_levels"] = p0;
      cls["registers_after"] = (int64_t)g.regs.size();
      exposeRegs();
      classesOut.push_back(std::move(cls));
      continue;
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

    // --- Rebuild ---
    OpBuilder b(mod.getBodyBlock()->getTerminator());
    Location loc = mod.getLoc();
    // Original names by (stem, depth).
    DenseMap<std::pair<Value, int>, StringAttr> origName;
    for (auto reg : g.regs) {
      auto pos = g.regPos[reg];
      origName.try_emplace(pos, reg.getNameAttr());
    }
    std::string baseName = sample.getName().str();
    unsigned counter = 0;
    DenseMap<Value, SmallVector<Value>> chains; // stem -> taps (depth 1..)
    DenseMap<Value, int> stemFrom;
    DenseMap<Value, int> stemDepth;
    SmallVector<Value> stemOrder; // first appearance: a deterministic order
    for (auto &e : g.edges) {
      stemFrom[e.stem] = e.from;
      auto [it, fresh] = stemDepth.try_emplace(e.stem, 0);
      if (fresh)
        stemOrder.push_back(e.stem);
      it->second = std::max(it->second, s.wr(e));
    }
    bool unknownReset = false;
    int newCount = 0;
    for (Value stem : stemOrder) {
      int depthMax = stemDepth[stem];
      int from = stemFrom[stem];
      auto &taps = chains[stem];
      Value prev = stem;
      for (int k = 1; k <= depthMax; ++k) {
        int t = -k - (from ? s.r[from] : 0);
        int v = valueAt(stem, from, t);
        StringAttr name;
        if (!from || s.r[from] == 0)
          name = origName.lookup({stem, k});
        if (!name)
          name = b.getStringAttr(baseName + "_rt" + Twine(counter++));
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
          nr = seq::FirRegOp::create(b, loc, prev, clk, name, rst, rv,
                                     hw::InnerSymAttr(), async, preset);
        } else {
          nr = seq::FirRegOp::create(b, loc, prev, clk, name,
                                     hw::InnerSymAttr(), preset);
        }
        if (enAttr)
          nr->setAttr(kEnableMarker, enAttr);
        taps.push_back(nr);
        prev = nr;
        ++newCount;
      }
    }
    for (auto &e : g.edges) {
      int k = s.wr(e);
      e.use->set(k == 0 ? e.stem : chains[e.stem][k - 1]);
    }

    // Witnesses. Gate vertex v computes the original v delayed by r(v)
    // (in ticks of the class's clock and enable); the tap at depth k of a
    // stem holds the stem's gate value k ticks ago. shadow(stem, d) builds
    // the original stem's value d ticks ago from the retimed state: the
    // gate node itself when d == r, a tap when d > r and the chain is deep
    // enough, else the node recomputed from its fanins' shadows (each
    // further back by its edge's original register count). An original
    // register at depth j on a stem holds the stem's value j ticks ago.
    SmallVector<std::pair<StringAttr, Value>> witnessOuts;
    if (witness) {
      DenseMap<std::pair<Value, int>, Value> memoS;
      DenseSet<std::pair<Value, int>> busy;
      const int maxD = 4 * (maxW + 2) + 8;
      std::function<Value(Value, int, int)> shadow =
          [&](Value stem, int from, int d) -> Value {
        if (d < 0 || d > maxD)
          return Value();
        auto key = std::make_pair(stem, d);
        if (auto it = memoS.find(key); it != memoS.end())
          return it->second;
        int lag = from ? s.r[from] : 0;
        Value res;
        if (d == lag) {
          res = stem;
        } else if (from && g.nodes[from - 1]->getNumOperands() == 0) {
          res = stem; // a constant
        } else {
          if (d > lag) {
            auto it = chains.find(stem);
            int k = d - lag;
            if (it != chains.end() && (int)it->second.size() >= k)
              res = it->second[k - 1];
          }
          if (!res && from && !busy.count(key)) {
            busy.insert(key);
            Operation *op = g.nodes[from - 1];
            SmallVector<Value, 4> ops(op->getNumOperands());
            bool ok = true;
            for (int ei : g.in[from]) {
              const RtEdge &e = g.edges[ei];
              Value x = shadow(e.stem, e.from, d + e.w);
              if (!x) {
                ok = false;
                break;
              }
              ops[e.use->getOperandNumber()] = x;
            }
            busy.erase(key);
            if (ok) {
              Operation *c = b.clone(*op);
              for (unsigned i = 0; i < ops.size(); ++i)
                c->setOperand(i, ops[i]);
              res = c->getResult(0);
            }
          }
        }
        if (res)
          memoS[key] = res;
        return res;
      };
      int missing = 0;
      for (auto reg : g.regs) {
        auto [stem, depth] = g.regPos[reg];
        Operation *def = stem.getDefiningOp();
        auto it = def ? g.vertexOf.find(def) : g.vertexOf.end();
        int from = it == g.vertexOf.end() ? 0 : it->second;
        Value w = shadow(stem, from, depth);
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
    cls["period_after_levels"] = p1;
    cls["registers_after"] = newCount;
    if (unknownReset)
      cls["warning"] = "reset value not determined for some register";
    int moved = 0;
    for (int v = 1; v < g.numVertices(); ++v)
      moved += s.r[v] != 0;
    cls["nodes_moved"] = moved;
    classesOut.push_back(std::move(cls));
  }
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
  if (failed(bitBlast(m)))
    return m.emitError("retime-registers: bit-blasting failed");
  witnessNames.clear();
  retimeModule(m, classes);
  restoreEnables(m);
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
    }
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
    }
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
