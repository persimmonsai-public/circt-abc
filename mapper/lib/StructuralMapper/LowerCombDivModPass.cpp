//===- LowerCombDivModPass.cpp -----------------------------------*- C++ -*-===//
//
// `--lower-comb-divmod`: rewrite comb.divu / comb.modu / comb.divs / comb.mods
// into comb logic the rest of the flow maps: a restoring divider, one stage per
// dividend bit, each stage a compare, a subtract and a mux.
//
// Why: CombToSynth marks the four division ops illegal, so a design with a
// division or remainder by a non-constant value (`x % n` in RTL) cannot be
// mapped at all ("failed to legalize operation 'comb.modu'").
//
// Unsigned, width n: rem = 0; for i = n-1 .. 0: r = {rem, a[i]} (n+1 bits);
// q[i] = r >= {0, b}; rem = q[i] ? r - {0, b} : r (low n bits; the remainder
// is below b, so it fits). The quotient is q, the remainder rem.
// Signed: the magnitudes are divided; the quotient is negated when the signs
// differ, the remainder takes the dividend's sign (SystemVerilog truncates
// toward zero). The most negative value divides correctly: its magnitude fits
// n unsigned bits.
// Division by zero (undefined in comb and X in SystemVerilog): the divider
// gives quotient all ones and remainder the dividend.
//
// Function-preserving for every nonzero divisor; the unit test lowers each
// op and the flow's check simulates it exhaustively at small widths.
//
//===----------------------------------------------------------------------===//

#include "circt-abc/Passes.h"
#include "circt/Dialect/Comb/CombOps.h"
#include "circt/Dialect/HW/HWOps.h"
#include "mlir/IR/Builders.h"
#include "mlir/Pass/Pass.h"
#include "llvm/Support/raw_ostream.h"

using namespace mlir;
using namespace circt;

namespace circt_abc {
namespace {

/// The unsigned restoring divider of `a` by `b` (both `n` bits): (quotient,
/// remainder).
static std::pair<Value, Value> buildUnsigned(OpBuilder &bld, Location loc,
                                             Value a, Value b, unsigned n) {
  Value zero1 = hw::ConstantOp::create(bld, loc, APInt(1, 0));
  Value bw = comb::ConcatOp::create(bld, loc, ValueRange{zero1, b});
  Value rem = hw::ConstantOp::create(bld, loc, APInt(n, 0));
  SmallVector<Value> qbits; // most significant first
  for (int i = (int)n - 1; i >= 0; --i) {
    Value ai = comb::ExtractOp::create(bld, loc, a, i, 1);
    Value r = comb::ConcatOp::create(bld, loc, ValueRange{rem, ai});
    Value ge = comb::ICmpOp::create(bld, loc, comb::ICmpPredicate::uge, r, bw,
                                    true);
    Value diff = comb::SubOp::create(bld, loc, r, bw, true);
    Value next = comb::MuxOp::create(bld, loc, ge, diff, r, true);
    rem = comb::ExtractOp::create(bld, loc, next, 0, n);
    qbits.push_back(ge);
  }
  Value q = n == 1 ? qbits[0] : comb::ConcatOp::create(bld, loc, qbits);
  return {q, rem};
}

static Value negateIf(OpBuilder &bld, Location loc, Value cond, Value v,
                      unsigned n) {
  Value zero = hw::ConstantOp::create(bld, loc, APInt(n, 0));
  Value neg = comb::SubOp::create(bld, loc, zero, v, true);
  return comb::MuxOp::create(bld, loc, cond, neg, v, true);
}

struct LowerCombDivModPass
    : public PassWrapper<LowerCombDivModPass, OperationPass<hw::HWModuleOp>> {
  MLIR_DEFINE_EXPLICIT_INTERNAL_INLINE_TYPE_ID(LowerCombDivModPass)

  StringRef getArgument() const final { return "lower-comb-divmod"; }
  StringRef getDescription() const final {
    return "Rewrite comb.divu/modu/divs/mods into a restoring divider of "
           "compares, subtracts and muxes";
  }
  void getDependentDialects(DialectRegistry &registry) const override {
    registry.insert<comb::CombDialect, hw::HWDialect>();
  }

  void runOnOperation() override {
    hw::HWModuleOp module = getOperation();
    SmallVector<Operation *> work;
    module.walk([&](Operation *op) {
      if (isa<comb::DivUOp, comb::ModUOp, comb::DivSOp, comb::ModSOp>(op))
        work.push_back(op);
    });
    unsigned n = 0;
    for (Operation *op : work) {
      Value a = op->getOperand(0), b = op->getOperand(1);
      auto ty = dyn_cast<IntegerType>(a.getType());
      if (!ty)
        continue;
      unsigned w = ty.getWidth();
      OpBuilder bld(op);
      Location loc = op->getLoc();
      Value res;
      if (isa<comb::DivUOp, comb::ModUOp>(op)) {
        auto [q, r] = buildUnsigned(bld, loc, a, b, w);
        res = isa<comb::DivUOp>(op) ? q : r;
      } else {
        Value sa = comb::ExtractOp::create(bld, loc, a, w - 1, 1);
        Value sb = comb::ExtractOp::create(bld, loc, b, w - 1, 1);
        Value ma = negateIf(bld, loc, sa, a, w);
        Value mb = negateIf(bld, loc, sb, b, w);
        auto [q, r] = buildUnsigned(bld, loc, ma, mb, w);
        if (isa<comb::DivSOp>(op)) {
          Value sq = comb::XorOp::create(bld, loc, sa, sb, true);
          res = negateIf(bld, loc, sq, q, w);
        } else {
          res = negateIf(bld, loc, sa, r, w);
        }
      }
      op->getResult(0).replaceAllUsesWith(res);
      op->erase();
      ++n;
    }
    if (n)
      llvm::errs() << "[lower-comb-divmod] " << module.getModuleName() << ": "
                   << n << " division op(s) lowered\n";
  }
};

} // namespace

std::unique_ptr<mlir::OperationPass<circt::hw::HWModuleOp>>
createLowerCombDivModPass() {
  return std::make_unique<LowerCombDivModPass>();
}

} // namespace circt_abc
