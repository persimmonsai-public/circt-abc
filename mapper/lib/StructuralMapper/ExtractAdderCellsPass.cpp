//===- ExtractAdderCellsPass.cpp ----------------------------*- C++ -*-===//
//
// `--extract-adder-cells`: find full adders (and, optionally, half adders)
// in single-bit combinational logic by function and replace each with one
// instance of the library's two-output adder cell (full or half adder).
//
// WHY. `map-compressor-cells` builds a multiplier's compressor tree from
// full/half adder cells, which ABC cannot emit (it skips two-output cells);
// a Dadda tree of such cells is much faster than the tree ABC maps from
// the AIG.
// It works on `comb.mul`, so it cannot apply to a retimed module:
// `retime-registers` lowers the module to single-bit logic first (the
// multiplier's compressor trees become xor/and/or bits, with registers
// placed between them) and converts that logic back to comb. This pass
// recovers the adders from those bits, after retiming, so the retimed
// module gets the same cells.
//
// HOW. Every i1 comb.and/or/xor/mux and hw.constant gets its 3-input cuts
// (bottom-up, cuts of at most three leaves, at most `max-cuts` per node)
// with the truth table of the node over each cut. A node whose function
// over leaves {a,b,c} is a^b^c or its complement (a SUM) and a node whose
// function over the same leaves is majority(a^pa, b^pb, c^pc) for some
// polarity p (a CARRY: majority is self-dual, so its complement is the
// majority of the complemented inputs) form a full adder: one full adder cell reads
// the leaves (inverted where p says so), its CO replaces the carry node and
// its S (inverted when the polarities and the sum's own complement make it
// odd) replaces the sum node. With `half-adders`, a node whose function
// over {a,b} is a^b (or its complement) and a node whose function is
// (a^pa)&(b^pb) form a half adder cell the same way. Each node is used at most once.
// The replaced nodes and whatever only fed them are then dead.
//
// Only cuts are matched, never structure, so the adders are found whatever
// form the lowering, the retimer or the canonicalizer gave them, and the
// rewrite is exact (each replaced node computes the same function of the
// same leaves). Registers, ports, instances and multi-bit values are
// leaves. A sum and a carry whose leaves the retimer separated by a
// register no longer share a cut and are left to ABC.
//
// The cells come from the liberty by function (LibertyLibrary's cheapest
// full and half adder); a liberty without them makes the pass a no-op.
// OFF by default (enable=true turns it on).
//
//===----------------------------------------------------------------------===//

#include "circt-abc/Passes.h"

#include "LibertyLibrary.h"

#include "circt/Dialect/Comb/CombDialect.h"
#include "circt/Dialect/Comb/CombOps.h"
#include "circt/Dialect/HW/HWOps.h"
#include "mlir/IR/Builders.h"
#include "mlir/IR/BuiltinOps.h"
#include "llvm/ADT/DenseMap.h"
#include "llvm/ADT/DenseSet.h"
#include "llvm/ADT/SmallVector.h"
#include "llvm/ADT/bit.h"
#include "llvm/Support/raw_ostream.h"

#include <algorithm>
#include <array>
#include <map>

using namespace mlir;
using namespace circt;

namespace circt_abc {
namespace {

// Truth tables over three variables: bit m is the value under the
// assignment in which leaf k has the value (m >> k) & 1.
static constexpr uint8_t kVar[3] = {0xAA, 0xCC, 0xF0};

struct Cut {
  SmallVector<Value, 3> leaves; // sorted by pointer, unique
  uint8_t tt = 0;
};

static bool lessV(Value a, Value b) {
  return a.getAsOpaquePointer() < b.getAsOpaquePointer();
}

/// `tt` (over `from`) expressed over the leaves `to` (a superset).
static uint8_t expand(uint8_t tt, ArrayRef<Value> from, ArrayRef<Value> to) {
  unsigned pos[3] = {0, 0, 0};
  for (unsigned i = 0; i < from.size(); ++i)
    pos[i] = std::find(to.begin(), to.end(), from[i]) - to.begin();
  uint8_t out = 0;
  for (unsigned m = 0; m < 8; ++m) {
    unsigned mm = 0;
    for (unsigned i = 0; i < from.size(); ++i)
      mm |= ((m >> pos[i]) & 1u) << i;
    if ((tt >> mm) & 1)
      out |= 1u << m;
  }
  // replicate over the variables beyond `to` (they are don't cares)
  if (to.size() < 3) {
    unsigned span = 1u << to.size();
    for (unsigned m = span; m < 8; ++m)
      out = (out & ~(1u << m)) | (((out >> (m % span)) & 1u) << m);
  }
  return out;
}

/// Drop the leaves `tt` does not depend on.
static void reduce(Cut &c) {
  for (int k = (int)c.leaves.size() - 1; k >= 0; --k) {
    bool dep = false;
    for (unsigned m = 0; m < 8; ++m)
      if (!((m >> k) & 1) &&
          (((c.tt >> m) & 1) != ((c.tt >> (m | (1u << k))) & 1)))
        dep = true;
    if (dep)
      continue;
    SmallVector<Value, 3> nl(c.leaves);
    nl.erase(nl.begin() + k);
    // re-express over the remaining leaves: fix leaf k to 0
    uint8_t ntt = 0;
    for (unsigned m = 0; m < 8; ++m) {
      unsigned lo = m & ((1u << k) - 1), hi = (m >> k) << (k + 1);
      if ((c.tt >> (lo | hi)) & 1)
        ntt |= 1u << m;
    }
    c.leaves = nl;
    c.tt = ntt;
    c.tt = expand(c.tt, c.leaves, c.leaves);
  }
}

static uint8_t maj(uint8_t a, uint8_t b, uint8_t c) {
  return (a & b) | (a & c) | (b & c);
}

struct ExtractAdderCellsPass
    : public PassWrapper<ExtractAdderCellsPass, OperationPass<mlir::ModuleOp>> {
  MLIR_DEFINE_EXPLICIT_INTERNAL_INLINE_TYPE_ID(ExtractAdderCellsPass)

  ExtractAdderCellsPass() = default;
  ExtractAdderCellsPass(const ExtractAdderCellsPass &other)
      : PassWrapper(other) {
    libertyPath = other.libertyPath.getValue();
    enable = other.enable.getValue();
    halfAdders = other.halfAdders.getValue();
    maxCuts = other.maxCuts.getValue();
  }

  StringRef getArgument() const final { return "extract-adder-cells"; }
  StringRef getDescription() const final {
    return "Replace full adders (sum and carry over the same three bits) in "
           "single-bit logic with the library's two-output adder cells";
  }
  void getDependentDialects(DialectRegistry &registry) const override {
    registry.insert<hw::HWDialect, comb::CombDialect>();
  }

  Option<std::string> libertyPath{
      *this, "liberty",
      llvm::cl::desc("Liberty file the adder cells come from")};
  Option<bool> enable{*this, "enable", llvm::cl::desc("Run the pass"),
                      llvm::cl::init(false)};
  Option<bool> halfAdders{
      *this, "half-adders",
      llvm::cl::desc("Also replace xor2/and2 pairs with the half-adder cell"),
      llvm::cl::init(false)};
  Option<unsigned> maxCuts{*this, "max-cuts",
                           llvm::cl::desc("Cuts kept per node"),
                           llvm::cl::init(12)};

  struct Decl {
    hw::HWModuleExternOp op;
    SmallVector<unsigned, 3> inIdx;
    unsigned sumIdx = 0, carryIdx = 0;
    bool valid = false;
  };

  Decl getOrCreateDecl(ModuleOp top, StringRef name,
                       ArrayRef<std::string> inputPins, StringRef sumPin,
                       StringRef carryPin) {
    MLIRContext *ctx = top.getContext();
    Type i1 = IntegerType::get(ctx, 1);
    Decl decl;
    for (auto ext : top.getOps<hw::HWModuleExternOp>())
      if (ext.getModuleName() == name) {
        decl.op = ext;
        break;
      }
    if (!decl.op) {
      SmallVector<hw::PortInfo, 5> ports;
      for (auto [idx, pin] : llvm::enumerate(inputPins)) {
        hw::PortInfo p;
        p.name = StringAttr::get(ctx, pin);
        p.type = i1;
        p.dir = hw::ModulePort::Direction::Input;
        p.argNum = idx;
        ports.push_back(p);
      }
      const StringRef outPins[2] = {carryPin, sumPin};
      for (auto [idx, pin] : llvm::enumerate(outPins)) {
        hw::PortInfo p;
        p.name = StringAttr::get(ctx, pin);
        p.type = i1;
        p.dir = hw::ModulePort::Direction::Output;
        p.argNum = idx;
        ports.push_back(p);
      }
      OpBuilder b = OpBuilder::atBlockBegin(top.getBody());
      decl.op = hw::HWModuleExternOp::create(b, top.getLoc(),
                                             StringAttr::get(ctx, name), ports);
    }
    llvm::StringMap<unsigned> inPos, outPos;
    unsigned nIn = 0, nOut = 0;
    for (const hw::PortInfo &port : decl.op.getPortList()) {
      if (port.dir == hw::ModulePort::Direction::Output)
        outPos[port.getName()] = nOut++;
      else
        inPos[port.getName()] = nIn++;
    }
    for (StringRef pin : inputPins) {
      auto it = inPos.find(pin);
      if (it == inPos.end())
        return decl;
      decl.inIdx.push_back(it->second);
    }
    auto s = outPos.find(sumPin), c = outPos.find(carryPin);
    if (s == outPos.end() || c == outPos.end() || nIn != inputPins.size() ||
        nOut != 2)
      return decl;
    decl.sumIdx = s->second;
    decl.carryIdx = c->second;
    decl.valid = true;
    return decl;
  }

  static bool isNode(Operation *op) {
    if (!op || op->getNumResults() != 1 ||
        !op->getResult(0).getType().isInteger(1))
      return false;
    if (isa<hw::ConstantOp>(op))
      return true;
    if (!isa<comb::AndOp, comb::OrOp, comb::XorOp, comb::MuxOp>(op))
      return false;
    for (Value v : op->getOperands())
      if (!v.getType().isInteger(1))
        return false;
    return true;
  }

  /// An inverter: xor with constant true. It gets no cut of its own (never a
  /// leaf): its cuts are its operand's, complemented.
  static bool isNot(Operation *op) {
    if (!isa_and_nonnull<comb::XorOp>(op) || op->getNumOperands() != 2)
      return false;
    for (Value v : op->getOperands())
      if (auto c = v.getDefiningOp<hw::ConstantOp>())
        if (c.getValue().isAllOnes())
          return true;
    return false;
  }

  /// The cuts of every node of `body`, bottom-up. Of a node's cuts the
  /// smallest are kept, and among equally large ones those whose leaves are
  /// deepest (lowest logic level), where an adder's operands are.
  void enumerate(Block *body, DenseMap<Value, SmallVector<Cut, 4>> &cuts) {
    // topological order over the nodes (graph regions need not be ordered)
    SmallVector<Operation *> order;
    DenseSet<Operation *> done, onStack;
    for (Operation &root : *body) {
      if (!isNode(&root) || done.count(&root))
        continue;
      SmallVector<std::pair<Operation *, unsigned>> stack{{&root, 0}};
      onStack.insert(&root);
      while (!stack.empty()) {
        auto &[op, i] = stack.back();
        if (i < op->getNumOperands()) {
          Operation *d = op->getOperand(i++).getDefiningOp();
          if (d && isNode(d) && !done.count(d) && !onStack.count(d)) {
            onStack.insert(d);
            stack.push_back({d, 0});
          }
          continue;
        }
        done.insert(op);
        onStack.erase(op);
        order.push_back(op);
        stack.pop_back();
      }
    }
    auto cutsOf = [&](Value v) -> SmallVector<Cut, 4> {
      auto it = cuts.find(v);
      if (it != cuts.end())
        return it->second;
      Cut c;
      c.leaves.push_back(v);
      c.tt = kVar[0];
      return {c};
    };
    DenseMap<Value, unsigned> level;
    auto levelOf = [&](Value v) -> unsigned {
      auto it = level.find(v);
      return it == level.end() ? 0 : it->second;
    };
    auto weight = [&](const Cut &c) {
      unsigned w = 0;
      for (Value l : c.leaves)
        w += levelOf(l);
      return w;
    };
    for (Operation *op : order) {
      Value res = op->getResult(0);
      SmallVector<Cut, 4> out;
      unsigned lv = 0;
      for (Value v : op->getOperands())
        lv = std::max(lv, levelOf(v));
      level[res] = lv + (isNot(op) ? 0 : 1);
      if (auto c = dyn_cast<hw::ConstantOp>(op)) {
        Cut k;
        k.tt = c.getValue().isZero() ? 0x00 : 0xFF;
        out.push_back(k);
        cuts[res] = out;
        continue;
      }
      unsigned n = op->getNumOperands();
      if (n >= 1 && n <= 3) {
        SmallVector<SmallVector<Cut, 4>, 3> in;
        for (Value v : op->getOperands())
          in.push_back(cutsOf(v));
        SmallVector<unsigned, 3> idx(n, 0);
        while (true) {
          SmallVector<Value, 3> leaves;
          for (unsigned j = 0; j < n; ++j)
            for (Value l : in[j][idx[j]].leaves)
              if (!llvm::is_contained(leaves, l))
                leaves.push_back(l);
          if (leaves.size() <= 3) {
            llvm::sort(leaves, lessV);
            SmallVector<uint8_t, 3> t;
            for (unsigned j = 0; j < n; ++j)
              t.push_back(
                  expand(in[j][idx[j]].tt, in[j][idx[j]].leaves, leaves));
            uint8_t tt;
            if (isa<comb::AndOp>(op)) {
              tt = 0xFF;
              for (uint8_t x : t)
                tt &= x;
            } else if (isa<comb::OrOp>(op)) {
              tt = 0;
              for (uint8_t x : t)
                tt |= x;
            } else if (isa<comb::XorOp>(op)) {
              tt = 0;
              for (uint8_t x : t)
                tt ^= x;
            } else { // mux
              tt = (t[0] & t[1]) | (~t[0] & t[2]);
            }
            Cut c;
            c.leaves = leaves;
            c.tt = tt;
            reduce(c);
            bool dup = false;
            for (Cut &o : out)
              if (o.leaves == c.leaves)
                dup = true;
            if (!dup)
              out.push_back(c);
          }
          unsigned j = 0;
          while (j < n && ++idx[j] == in[j].size())
            idx[j++] = 0;
          if (j == n)
            break;
        }
      }
      llvm::stable_sort(out, [&](const Cut &a, const Cut &b) {
        if (a.leaves.size() != b.leaves.size())
          return a.leaves.size() < b.leaves.size();
        return weight(a) < weight(b);
      });
      if (out.size() > maxCuts)
        out.resize(maxCuts);
      if (isNot(op)) {
        cuts[res] = out;
        continue;
      }
      Cut self;
      self.leaves.push_back(res);
      self.tt = kVar[0];
      out.push_back(self);
      cuts[res] = out;
    }
  }

  void runOnOperation() override {
    if (!enable)
      return;
    ModuleOp top = getOperation();
    if (libertyPath.getValue().empty()) {
      top.emitError("extract-adder-cells: liberty= is required");
      return signalPassFailure();
    }
    auto lib = LibertyLibrary::loadFromFile(libertyPath.getValue());
    if (!lib) {
      top.emitError("extract-adder-cells: failed to load liberty file ")
          << libertyPath.getValue();
      return signalPassFailure();
    }
    const FullAdderCellPattern *fa = lib->lookupFullAdder();
    const HalfAdderCellPattern *ha =
        halfAdders ? lib->lookupHalfAdder() : nullptr;
    if (!fa && !ha)
      return;
    std::optional<Decl> faDecl, haDecl;
    unsigned nFa = 0, nHa = 0, nInv = 0, nSums = 0, nCarries = 0;
    MLIRContext *ctx = top.getContext();

    for (auto hwmod :
         llvm::make_early_inc_range(top.getOps<hw::HWModuleOp>())) {
      Block *body = hwmod.getBodyBlock();
      // full adders first; half adders (phase 1) only among what is left,
      // so no half adder is made of a full adder's inner xor/and
      for (int phase = 0; phase < 2; ++phase) {
        if (phase == 1 && !ha)
          break;
        DenseMap<Value, SmallVector<Cut, 4>> cuts;
        enumerate(body, cuts);
        // leaf set -> candidate sums / carries
        struct Sum {
          Value v;
          bool inv;
        };
        struct Carry {
          Value v;
          unsigned pol;
        };
        std::map<std::array<void *, 3>,
                 std::pair<SmallVector<Sum, 2>, SmallVector<Carry, 2>>>
            cand;
        auto key = [](ArrayRef<Value> l) {
          std::array<void *, 3> k{nullptr, nullptr, nullptr};
          for (unsigned i = 0; i < l.size(); ++i)
            k[i] = l[i].getAsOpaquePointer();
          return k;
        };
        SmallVector<Value> nodes;
        for (Operation &op : *body)
          if (isNode(&op) && !isa<hw::ConstantOp>(op) && !isNot(&op))
            nodes.push_back(op.getResult(0));
        for (Value v : nodes) {
          for (const Cut &c : cuts[v]) {
            if (c.leaves.size() == 3 && fa && phase == 0) {
              if (c.tt == 0x96 || c.tt == 0x69) {
                cand[key(c.leaves)].first.push_back({v, c.tt == 0x69});
                ++nSums;
              }
              for (unsigned p = 0; p < 8; ++p)
                if (c.tt == maj(p & 1 ? ~kVar[0] : kVar[0],
                                p & 2 ? ~kVar[1] : kVar[1],
                                p & 4 ? ~kVar[2] : kVar[2])) {
                  cand[key(c.leaves)].second.push_back({v, p});
                  ++nCarries;
                }
            } else if (c.leaves.size() == 2 && ha && phase == 1) {
              uint8_t x = (kVar[0] ^ kVar[1]);
              if (c.tt == x || c.tt == (uint8_t)~x)
                cand[key(c.leaves)].first.push_back({v, c.tt != x});
              for (unsigned p = 0; p < 4; ++p)
                if (c.tt == (uint8_t)((p & 1 ? ~kVar[0] : kVar[0]) &
                                      (p & 2 ? ~kVar[1] : kVar[1])))
                  cand[key(c.leaves)].second.push_back({v, p});
            }
          }
        }
        DenseSet<Value> used;
        DenseMap<Value, Value> inverted;
        // a replaced node -> the value that replaced it (a later adder's leaf
        // may be an earlier adder's sum or carry)
        DenseMap<Value, Value> repl;
        auto now = [&](Value v) {
          auto it = repl.find(v);
          return it == repl.end() ? v : it->second;
        };
        Value one;
        auto getOne = [&](OpBuilder &b, Location loc) {
          if (!one) {
            OpBuilder::InsertionGuard g(b);
            b.setInsertionPointToStart(body);
            one = hw::ConstantOp::create(b, loc, b.getI1Type(), 1);
          }
          return one;
        };
        auto inv = [&](OpBuilder &b, Location loc, Value v) -> Value {
          auto it = inverted.find(v);
          if (it != inverted.end())
            return it->second;
          ++nInv;
          Value r = comb::XorOp::create(b, loc, v, getOne(b, loc), true);
          inverted[v] = r;
          return r;
        };
        unsigned serial = 0;
        for (auto &[k, sc] : cand) {
          auto &[sums, carries] = sc;
          if (sums.empty() || carries.empty())
            continue;
          for (Sum &s : sums) {
            if (used.count(s.v))
              continue;
            Carry *cy = nullptr;
            for (Carry &c : carries)
              if (!used.count(c.v) && c.v != s.v) {
                cy = &c;
                break;
              }
            if (!cy)
              break;
            // the leaves, from the cut of the sum
            SmallVector<Value, 3> leaves;
            for (const Cut &c : cuts[s.v])
              if (key(c.leaves) == k) {
                leaves.assign(c.leaves.begin(), c.leaves.end());
                break;
              }
            unsigned n = leaves.size();
            bool full = n == 3;
            if (full && !faDecl) {
              faDecl =
                  getOrCreateDecl(top, fa->name,
                                  ArrayRef<std::string>(fa->inputPins.begin(),
                                                        fa->inputPins.end()),
                                  fa->sumPin, fa->carryPin);
              if (!faDecl->valid) {
                top.emitWarning("extract-adder-cells: existing declaration of ")
                    << fa->name
                    << " does not match the liberty; no full adders";
                fa = nullptr;
              }
            }
            if (!full && !haDecl) {
              haDecl =
                  getOrCreateDecl(top, ha->name,
                                  ArrayRef<std::string>(ha->inputPins.begin(),
                                                        ha->inputPins.end()),
                                  ha->sumPin, ha->carryPin);
              if (!haDecl->valid) {
                top.emitWarning("extract-adder-cells: existing declaration of ")
                    << ha->name
                    << " does not match the liberty; no half adders";
                ha = nullptr;
              }
            }
            Decl *d =
                full ? (fa ? &*faDecl : nullptr) : (ha ? &*haDecl : nullptr);
            if (!d || !d->valid)
              continue;
            // Input polarity. A leaf that is an inverter's output is read
            // before the inverter instead (x_i = l_i ^ t_i), so chained adders
            // pass inverted sums and carries without an inverter between
            // cells. Then carry = maj(x_i ^ q_i) with q = p ^ t, and
            // sum = xor3(x) ^ parity(t) ^ s.inv. The cell reads x_i ^ r_i,
            // r = q, or (full adders: majority is self-dual) r = ~q with the
            // carry output inverted; the cheaper in inverters wins.
            unsigned mask = (1u << n) - 1, t = 0;
            SmallVector<Value, 3> x(n);
            for (unsigned i = 0; i < n; ++i) {
              x[i] = now(leaves[i]);
              if (Operation *def = x[i].getDefiningOp(); def && isNot(def)) {
                Value o = def->getOperand(0);
                if (auto c = o.getDefiningOp<hw::ConstantOp>();
                    c && c.getValue().isAllOnes())
                  o = def->getOperand(1);
                x[i] = o;
                t |= 1u << i;
              }
            }
            unsigned q = cy->pol ^ t;
            auto cost = [&](unsigned r) {
              unsigned sInv =
                  (llvm::popcount(r) & 1) ^ (llvm::popcount(t) & 1) ^ s.inv;
              return llvm::popcount(r) + (r != q ? 1 : 0) + sInv;
            };
            unsigned pol = q;
            bool coInv = false;
            if (full && cost(q ^ mask) < cost(q)) {
              pol = q ^ mask;
              coInv = true;
            }
            Operation *sOp = s.v.getDefiningOp(), *cOp = cy->v.getDefiningOp();
            Operation *later = sOp->isBeforeInBlock(cOp) ? cOp : sOp;
            OpBuilder b(ctx);
            b.setInsertionPointAfter(later);
            Location loc = later->getLoc();
            SmallVector<Value, 3> ins(n);
            for (unsigned i = 0; i < n; ++i)
              ins[d->inIdx[i]] = (pol >> i) & 1 ? inv(b, loc, x[i]) : x[i];
            auto inst = hw::InstanceOp::create(
                b, loc, d->op,
                StringAttr::get(
                    ctx,
                    (Twine(full ? "xfa_" : "xha_") + Twine(serial++)).str()),
                ins);
            Value co = inst.getResult(d->carryIdx),
                  so = inst.getResult(d->sumIdx);
            if (coInv) {
              ++nInv;
              co = comb::XorOp::create(b, loc, co, getOne(b, loc), true);
            }
            bool sInv =
                (llvm::popcount(pol) & 1) ^ (llvm::popcount(t) & 1) ^ s.inv;
            if (sInv) {
              ++nInv;
              so = comb::XorOp::create(b, loc, so, getOne(b, loc), true);
            }
            used.insert(s.v);
            used.insert(cy->v);
            s.v.replaceAllUsesWith(so);
            cy->v.replaceAllUsesWith(co);
            repl[s.v] = so;
            repl[cy->v] = co;
            (full ? nFa : nHa)++;
          }
        }
        // the replaced nodes and the logic only they read
        Operation *oneOp = one ? one.getDefiningOp() : nullptr;
        bool changed = true;
        while (changed) {
          changed = false;
          for (Operation &op : llvm::make_early_inc_range(llvm::reverse(*body)))
            if (isNode(&op) && op.use_empty() && &op != oneOp) {
              op.erase();
              changed = true;
            }
        }
      } // phase
    }
    llvm::errs() << "[extract-adder-cells] " << nFa << " full adder(s)"
                 << (fa ? (" -> " + fa->name) : std::string()) << ", " << nHa
                 << " half adder(s), " << nInv << " inverter(s) (" << nSums
                 << " sum and " << nCarries << " carry cuts)\n";
  }
};

} // namespace

std::unique_ptr<mlir::OperationPass<mlir::ModuleOp>>
createExtractAdderCellsPass() {
  return std::make_unique<ExtractAdderCellsPass>();
}

} // namespace circt_abc
