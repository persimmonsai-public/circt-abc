# Plan: register retiming in circt-abc

Baseline: public circt-abc release 13 (`28c85e9`), tech packs
`circt-abc-techpack-asap7` and `circt-abc-techpack-gt3` (main), and
`circt-abc-ip-lib` release 2 (`f87a5a3`) as the test corpus.

## 1. Where things stand

**The flow does no sequential optimization.**
- `register-mapper` turns every `seq.firreg` into a liberty flop in
  `map_datapath` (`scripts/circt_flow/stages.py:502`).
- `outline-residual-logic` then cuts at the flops, so each `abc-bridge`
  call gets a purely combinational AIG. `ABCBridge.cpp:113-132` rejects
  anything else.
- The `scorr` in the recipe therefore has no latches to work on.
- `RECIPE.md:53` notes that the reference retiming branch was deliberately
  not ported.
- Partitioning and `map_once` split the design further, so no single ABC
  call ever sees a whole register-to-register loop.

**The ip-lib is built around this gap.** Every pipelined block is
"combinational block, then `num_stages-1` registers at the output"
(`rtl/dw/cip_pipe_reg.v`, `doc/families/dp.md`: "A retiming step in the flow
would be needed to get the speed benefit of a real pipeline"). This affects:
- DW02_mult_2..6_stage, DW_mult_pipe, DW_div_pipe, DW_sqrt_pipe and
  DW_prod_sum_pipe;
- the CW_*_pipe wrappers;
- DW_lp_piped_* and DW_pl_reg.

The registers live in a *different module instance* (`u_pipe`) from the logic
(`u_mult`), so retiming has to see across the hierarchy.

**Register features the retimer will meet.** After `register-legalize`, a
register has one of these forms:
- no reset;
- async reset to a constant;
- sync reset, already folded into `mux(rst, rv, d)`;
- enable, as a hold-mux `mux(en, d, q)`, or as a gated clock after
  `clock-gate-inference`, which is on by default.

The ip-lib adds:
- `rst_mode` none, async or sync, all clearing to 0;
- `stall_mode`: a shared enable;
- `DW_pl_reg` / `DW_lp_*`: one enable per stage.

**Library facts:**
- GT3 has exactly one flop, `gt3_6t_dffasync_x1_rvt`, with async SET and
  RESET and no enable. Its clock gate is a composite.
- ASAP7 flops have inverted outputs only. ASAP7 has no enable flops, and its
  scan flops are `dont_use`.
- Both libraries therefore express enables as logic or a clock gate. Both can
  give a retimed register any constant async reset value.

**Timing in the mapper:**
- There is no in-process delay model. `LibertyLibrary` reads function,
  area and pins only.
- Python evaluates NLDM for clk→Q and setup (`modes.py:556-646`). The ABC
  target is `period − flop overhead`.
- OpenSTA runs only in the opt-in `sta` stage, after mapping.

**Verification:**
- `design_level_cec.sh` matches flops by instance name, and
  `run_equivalence_check.sh` relies on induction-based correspondence ("mapper
  should not retime by default"). Neither survives retiming.
- Only the bounded Yosys `miter` + `sat -seq N` scripts work without register
  correspondence. There is no `dsec`, `&sec` or `pdr` anywhere, although
  the pinned yosys-abc has them.
- The ip-lib's `equiv_make`/`equiv_induct` path has the same limit. Its
  gate-level random-vector compare (Verilator, 20k vectors, random flop
  init) is usable as-is.

**The ip-lib has no timing and no asap7/gt3.** It runs only on SKY130 HD and
Nangate45, at a fixed 2000 ps, with clock gating off, and reports area only.

## 2. Architecture decision

Three places a retimer could sit:

| | A. On `seq.firreg`, before register mapping (recommended) | B. ABC sequential (`dretime`/`retime -M`, latches in the AIG) | C. On the mapped netlist (DC-style `optimize_registers`) |
|---|---|---|---|
| reset, enable, clock-gating, multibit, dont_touch | handled by the existing passes downstream | must be re-encoded into AIGER latch inits and mapped back | lost or re-derived from cells; multibit banks broken |
| ABC sees correct stage boundaries | yes: each new stage is mapped against the period | yes | no: it maps one deep block, then the flops move |
| delay accuracy | estimated (AIG + calibration, STA feedback) | ABC's library delays | true NLDM |
| partitions / map_once | unaffected (runs before) | conflicts: a loop must stay in one call | unaffected (runs after) |
| new code | one MLIR pass + estimator | new latch AIGER export/import in the bridge | retime + re-map + flop re-selection |

**Recommendation: A.** Add a new pass, `retime-registers`, in `map_datapath`:
- **after** `register-legalize`, so resets are normalized;
- **after** `clock-gate-inference`, so a gated register is a plain D
  register on its gated clock;
- **before** `register-mapper`.

Everything after it (flop selection with the right clear/preset class,
multibit banking, ABC per stage, P&R) works unchanged. We use B only as a
**yardstick** in phase 0 and in the test reports: Yosys `abc -dff` / ABC
`dretime` on reset- and enable-free versions gives an independent
"achievable period". We keep C as the later STA-driven refinement (§4,
phase 4) if A's estimates are not good enough.

### How the pass works

1. **Scope and flattening.** The option `syn.retime.scope` names modules,
   default the top. The pass inlines the scope's instances, so `u_mult` and
   `u_pipe` become one graph.
   - It never retimes across a module kept as a black box (memories, IP
     stubs, `map_once` units).
   - Ports are the host node with lag 0. I/O latency never changes.
2. **Granularity.** A register can only stop at a node boundary. Inside the
   scope we bit-blast word ops (`convert-comb-to-synth`, `lower-word-to-bits`)
   so registers can land inside a multiplier array. Without it a `comb.mul`
   is one indivisible node and retiming can only move the register to its
   inputs.
   - *Open question, phase 0:* this pre-empts `map-compressor-cells` /
     `map-adders` inside the scope.
   - Alternative 1: run those passes first and retime over their cells. That
     needs per-cell delays, so NLDM must be added to `LibertyLibrary`.
   - Alternative 2: leave arithmetic to ABC inside retimed scopes.
   - Decide by measurement on DW02_mult and DW_mult_pipe.
3. **Register classes.** Registers may share a retiming move only if they
   agree on:
   - clock value (a gated clock is its own class);
   - reset kind: none or async;
   - enable.

   Phase 1 handles plain and gated-clock registers. Hold-mux enables and sync
   resets are recognized as register attributes in phase 3. Until then a
   register with a self-loop through a hold-mux stays where it is, because
   the loop's register count is invariant.
4. **Delay model.**
   - Each AIG node gets `d = k · (unit + fanout term)`. `k` is calibrated
     per library from ABC's mapped delay ÷ AIG depth on the un-retimed
     design, a first quick map that we cache.
   - Each register-to-register path adds the flop overhead from `modes.py`.
   - The target is `syn.retime.target_ps`, by default `clock_period_ps`.
5. **Solver.** Leiserson–Saxe:
   - binary-search the minimum feasible period on the constraint graph
     (FEAS / Bellman-Ford over W/D, or the incremental Shenoy–Rudell
     formulation for large graphs);
   - then **min-area retiming at that period**: min-cost flow minimizing
     the register count, with fanout sharing.

   Min-area matters: pushing an output register back into a multiplier can
   multiply the flop count. `mode = min_period | min_area_at_period`.
6. **Initial and reset states.**
   - No reset: no constraint. The retimed design matches once the pipeline
     has flushed (latency cycles).
   - Async reset, **forward** moves: the new value is the logic evaluated on
     the old reset values (constant folding).
   - Async reset, **backward** moves: needs a *justification*: a value
     vector for the new registers whose image under the crossed logic is the
     old reset value. Solve it with a SAT query, sent as a batched ABC
     subprocess on the crossed cone. If no solution exists, that register
     does not move backward, and the report says so.
   - Each new register carries its computed constant as its async reset
     value. Both libraries can hold 0 or 1.
7. **Constraints it respects:**
   - `--dont-touch` registers and firregs with `inner_sym` are fixed;
   - registers that cross clock domains never merge;
   - multi-clock graphs are split per class.
8. **Output.**
   - New firregs named `<orig>_rt<n>`, so `multibit_timing` overrides keyed
     on old names are dropped with a warning.
   - `retime_report.json`: period estimate before and after, register count
     before and after, the moves, and the registers that were locked and why.

### Flow integration

- New options in `scripts/circt_flow/options.py`, with no legacy env var.
  The pass is off by default, per the doc/passes.md convention:
  - `syn.retime.enable`
  - `syn.retime.scope`
  - `syn.retime.target_ps`
  - `syn.retime.mode`
  - `syn.retime.resets` = none | async | all
  - `syn.retime.verify`: run the sequential check below on the scope
- A pack can set defaults with `flow.options:`.
- Regenerate `doc/options.md`. Add a `doc/passes.md` row and a
  `Passes.td` entry. Golden command lines stay unchanged while the pass is
  off; we add a golden for the pass switched on.
- Session API: `s.retime(scope=..., target_ps=...)` as a scoped command, and
  `s.retimed_registers` as a query.

## 3. Verification

The new equivalence script, `scripts/verify/seq_equiv.sh`, runs on
**pre-register-mapper** IR on both sides (verify/README.md: miters on mapped
netlists with stub cells pass vacuously):
1. Export the scope before and after retiming to Verilog, then use Yosys
   `write_aiger` (with latch inits).
2. Run ABC `dsec`: unbounded sequential equivalence with no register
   correspondence.
3. For reset designs, build a miter with reset held in frame 0 and run
   `pdr`.
4. Fall back to the existing bounded `sat -seq N`, with N ≥ latency + 2.
5. If a no-reset design matches only after the pipeline flushes, prove it
   with the inputs constrained from cycle `latency` on.

**Negative controls are required**, as the repo convention says:
- a moved register with the wrong reset value;
- a dropped register on one path, which changes latency;
- one register moved across a clock-domain boundary.

Each must FAIL. A SUCCESS without its paired FAIL does not count.

**Gate level (ip-lib).** The existing random-vector compare of RTL against
the mapped netlist checks the final netlist with real cell models. It runs
20k vectors, with random flop init, and X counted as don't-care.

**lit tests** go in `mapper/test/retime-registers/`, with hermetic `.lib`
fixtures. They cover:
- a linear chain balanced from the output;
- a loop, where the register count on the cycle is invariant;
- fanout sharing (min-area);
- host and I/O latency that stays fixed;
- a gated-clock class;
- different clocks that are never merged;
- dont_touch;
- an async reset forward move with a constant-folded value;
- a backward move with justification, and one where justification fails and
  the register is locked;
- min-period vs min-area.

## 4. Phases

**Phase 0: spike and harness**
- Add an ip-lib target for **asap7 and gt3** that resolves the two public
  packs and stops refusing them, and turn on the circt-abc `sta` stage so
  every run reports WNS and achieved period, not just area.
- Record the baseline, with retiming off, for the §5 corpus.
- Yardstick: Yosys `abc -dff` / `dretime` on reset-free, enable-free copies.
- Decide the granularity question (§2 step 2) by measurement.

**Phase 1: core pass**
- `retime-registers` covering scope inlining, bit-blasting, plain and
  gated-clock classes, no-reset and async reset (forward moves, and backward
  moves with justification), and min-period plus min-area.
- `seq_equiv.sh` with its controls, the lit tests, the options and docs.
- **Exit:** DW02_mult_k_stage and DW_mult_pipe (`stall_mode` 0, `rst_mode`
  0/1) pass `dsec`/`pdr` and the gate-level compare on both packs, and the
  period numbers meet §5.

**Phase 2: flow robustness**
- Interaction with partitions, `map_once`, `map_cache` (the cache key must
  include the retime settings), multibit, and post-layout write-out.
- ibex with retiming **off** must give a byte-identical netlist.
- ibex with retiming on in a small scope must be equivalent and not
  slower.

**Phase 3: enables and sync reset**
- Recognize hold-mux enables and sync-reset muxes as register attributes, so
  they can move class-wise and are re-emitted after the move.
- Cover `stall_mode=1`, `rst_mode=2`, DW_pl_reg per-stage enables, and
  DW_lp_piped_*.
- Make clock gating on vs off in the ip-lib run a test axis.

**Phase 4: timing closure**
- STA feedback: after `map → sta`, scale the node delays on failing
  endpoints and retime again, a bounded number of times, the same way
  `calibrate` does for the ABC target.
- Optionally use real cell delays in the solver: NLDM in `LibertyLibrary`
  (C in §2).
- ORFS P&R on a few blocks per pack, to confirm the gain holds after CTS
  and routing.

**Phase 5: release**
- Release notes, and in the ip-lib, remove "circt-abc does not retime" from
  the RTL headers and docs for flows that have it.
- Add the ip-lib asap7/gt3 retiming regression to the published results.

## 5. Test corpus and success criteria

**Corpus.** Each block runs on asap7 and gt3, with retiming off and on, and
over a clock-period sweep.

| block | configs | what it exercises |
|---|---|---|
| DW02_mult_2..6_stage | 8×8, 16×16, TC 0/1 | the canonical backward balance, no reset or enable |
| DW_mult_pipe, CW_mult_n_stage | 16×16, 32×32; stall_mode 0/1; rst_mode 0/1/2 | resets, a shared enable |
| DW_div_pipe, DW_sqrt_pipe | 16/32-bit; stages 2..5 | deep, irregular logic, justification |
| DW_prod_sum_pipe | 2–4 terms | wide, adder-tree heavy |
| DW_lp_piped_mult / _fp_add / _fp_mult | 4 stages | per-stage enables, the bubble manager (phase 3) |
| DW_piped_mac, DW_fir, DW_iir_* | default | loops: little movement expected, must stay equivalent |
| ibex (circt-abc's own design) | default | no harm when off; in a scope when on |

**Metrics per run:**
- STA period / WNS at the target;
- flop count;
- total and sequential area;
- runtime;
- equivalence verdict: PROVED, BOUNDED(N) or FAIL;
- gate-sim verdict;
- yardstick period.

**Pass criteria:**
- Equivalence is PROVED (`dsec`/`pdr`) on every phase-1/3 config. BOUNDED
  is accepted only when the report says why.
- Every control FAILs.
- Retiming off changes no command or netlist.
- DW02_mult_k_stage / DW_mult_pipe at k stages: achieved period ≤ 1.15 × (comb
  delay / k + flop overhead), within 10% of the yardstick, and a speedup over
  no retiming of at least 0.6·k at k ≥ 3.
- Flop increase ≤ 3× the original pipeline width at min-area.
- Loop-dominated blocks: period not worse, flop count not higher.

## 6. Risks

- **Pre-mapping delay estimates.** ABC is about 2× optimistic against OpenSTA
  on asap7 (`examples/asap7-mvt`). Mitigated by calibration and the
  phase-4 STA loop.
- **Bit-blasting inside a scope** may cost the structural datapath mappings.
  Phase 0 measures this before we commit.
- **Backward justification failing** on reset pipelines locks registers. It
  is reported, not silent. DW resets clear to 0, which is justifiable for
  multipliers.
- **Flop blow-up** from backward moves into wide arrays. Mitigated by
  min-area at period.
- **The ip-lib's "BOUNDED(8)" equivalence** already shows up on unretimed
  pipelines (flop naming). The new `dsec`/`pdr` path should also fix those.
