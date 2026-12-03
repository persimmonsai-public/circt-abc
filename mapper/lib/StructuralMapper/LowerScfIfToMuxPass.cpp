//===- LowerScfIfToMuxPass.cpp -----------------------------------*- C++ -*-===//
//
// `--lower-scf-if-to-mux`: rewrite a side-effect-free `scf.if` into muxes.
//
// Why: the front end leaves an `scf.if` behind where a procedural `if`
// assigns a whole value (here a packed struct) in both branches. Nothing later
// in the flow lowers it: hw-aggregate-to-comb cannot flatten a struct that
// crosses a region boundary, and the ABC bridge then stops on the struct
// (`unhandled operation: hw.bitcast ... -> !hw.struct<...>`,
// "AIGER export failed").
//
// The rewrite: when every operation in both branches is free of side effects
// and has no regions, they are moved in front of the `scf.if` (computing both
// is safe), and each result becomes comb.mux(cond, then, else). A result that
// is not an integer (a struct or an array) is muxed as an integer of its bit
// width, between hw.bitcasts that canonicalize folds against the ones the
// branches already hold. Nested `scf.if`s are lowered innermost first, so an
// outer one sees only straight-line branches. An `scf.if` with a side effect
// or a nested region is left alone.
//
//===----------------------------------------------------------------------===//

#include "circt-abc/Passes.h"
#include "circt/Dialect/Comb/CombOps.h"
#include "circt/Dialect/HW/HWOps.h"
#include "circt/Dialect/HW/HWTypes.h"
#include "mlir/Dialect/SCF/IR/SCF.h"
#include "mlir/IR/Builders.h"
#include "mlir/Interfaces/SideEffectInterfaces.h"
#include "mlir/Pass/Pass.h"
#include "llvm/Support/raw_ostream.h"

using namespace mlir;
using namespace circt;

namespace circt_abc {
namespace {

static bool straightLinePure(Block &b) {
  for (Operation &op : b.without_terminator())
    if (op.getNumRegions() != 0 || !isMemoryEffectFree(&op))
      return false;
  return true;
}

struct LowerScfIfToMuxPass
    : public PassWrapper<LowerScfIfToMuxPass, OperationPass<hw::HWModuleOp>> {
  MLIR_DEFINE_EXPLICIT_INTERNAL_INLINE_TYPE_ID(LowerScfIfToMuxPass)

  StringRef getArgument() const final { return "lower-scf-if-to-mux"; }
  StringRef getDescription() const final {
    return "Rewrite a side-effect-free scf.if into comb.mux (non-integer "
           "results muxed as integers of their bit width)";
  }
  void getDependentDialects(DialectRegistry &registry) const override {
    registry.insert<comb::CombDialect, hw::HWDialect, scf::SCFDialect>();
  }

  void runOnOperation() override {
    hw::HWModuleOp module = getOperation();
    // post-order: the innermost scf.if first
    SmallVector<scf::IfOp> work;
    module.walk<WalkOrder::PostOrder>([&](scf::IfOp op) { work.push_back(op); });
    unsigned n = 0, kept = 0;
    for (scf::IfOp op : work) {
      if (op.getNumResults() == 0 || op.getElseRegion().empty()) {
        ++kept;
        continue;
      }
      Block &thenB = op.getThenRegion().front();
      Block &elseB = op.getElseRegion().front();
      if (!straightLinePure(thenB) || !straightLinePure(elseB)) {
        ++kept;
        continue;
      }
      bool widthsKnown = true;
      for (Type t : op.getResultTypes())
        if (hw::getBitWidth(t) <= 0)
          widthsKnown = false;
      if (!widthsKnown) {
        ++kept;
        continue;
      }
      auto thenY = cast<scf::YieldOp>(thenB.getTerminator());
      auto elseY = cast<scf::YieldOp>(elseB.getTerminator());
      Block *parent = op->getBlock();
      // hoist both branches' operations in front of the scf.if
      parent->getOperations().splice(op->getIterator(), thenB.getOperations(),
                                     thenB.begin(), thenY->getIterator());
      parent->getOperations().splice(op->getIterator(), elseB.getOperations(),
                                     elseB.begin(), elseY->getIterator());
      OpBuilder bld(op);
      Location loc = op.getLoc();
      Value cond = op.getCondition();
      SmallVector<Value> repl;
      for (unsigned i = 0, e = op.getNumResults(); i < e; ++i) {
        Type t = op.getResult(i).getType();
        Value tv = thenY.getOperand(i), ev = elseY.getOperand(i);
        if (isa<IntegerType>(t)) {
          repl.push_back(comb::MuxOp::create(bld, loc, cond, tv, ev, true));
          continue;
        }
        auto it = bld.getIntegerType(hw::getBitWidth(t));
        Value ti = hw::BitcastOp::create(bld, loc, it, tv);
        Value ei = hw::BitcastOp::create(bld, loc, it, ev);
        Value m = comb::MuxOp::create(bld, loc, cond, ti, ei, true);
        repl.push_back(hw::BitcastOp::create(bld, loc, t, m));
      }
      op->replaceAllUsesWith(repl);
      op->erase();
      ++n;
    }
    if (n || kept)
      llvm::errs() << "[lower-scf-if-to-mux] " << module.getModuleName()
                   << ": " << n << " scf.if lowered to muxes"
                   << (kept ? ", " + std::to_string(kept) + " kept" : "")
                   << "\n";
  }
};

} // namespace

std::unique_ptr<mlir::OperationPass<circt::hw::HWModuleOp>>
createLowerScfIfToMuxPass() {
  return std::make_unique<LowerScfIfToMuxPass>();
}

} // namespace circt_abc
