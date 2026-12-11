# Register retiming

`syn.retime.enable: true` makes the structural stage move registers through
the logic so the longest register-to-register path gets shorter. A typical
case is an IP block written as "all the logic, then N pipeline registers at
the output", like the DesignWare-style `*_stage` / `*_pipe` blocks in
circt-abc-ip-lib. Retiming spreads those registers into the logic. Latency at
the ports does not change. The register count usually goes up.

```yaml
options:
  syn.retime.enable: true
  syn.retime.mode: target        # or min_period
  syn.retime.verify: true        # prove it (slow; see "Verification")
  syn.retime.verify_resets: rst_n=0
```

## Where it runs

`retime-registers` (mapper/lib/RegisterMapper/RetimeRegistersPass.cpp) is
part of the `structural_mapping` stage. It runs after register-legalize,
clock-gate inference and the register clean-ups, and right before
`register-mapper`. At that point registers are still plain `seq.firreg`s, and
flops have not been chosen yet. For each module in scope (`syn.retime.modules`,
default: the modules nothing instantiates), it does the following:

1. **Inline** the module's child instances, then canonicalize and CSE.
2. **Enables.** A register whose next state is `H ? q : D` (a hold mux, or
   register-legalize's folded sync reset `mux(rst, 0, mux(en, d, q))`) gets
   its hold condition taken off: the condition `!H` goes out on a temporary
   output port `__rt_en<i>`, and the register keeps `D` as its input and
   the attribute `circt_abc.retime_enable = i`. Registers with the same
   clock, async reset and enable form one class, so they move together and
   keep holding together. Afterwards the hold muxes come back and the
   temporary ports go away. (An enable may depend on the registers it
   enables; a clock gate would make that a loop through the clock pin.)
3. **Split** registers into single-bit `<name>_bit<i>` registers.
4. **Bit-blast** the logic with the same lowering abc-bridge uses:
   comb-to-datapath / datapath-to-comb compressor trees (`use-datapath`),
   comb-to-synth, then word-to-bits.
5. **Retime** each class in turn, largest first, with the other classes and
   the ports fixed (see below).
6. Put the hold muxes back, convert synth to comb, canonicalize and CSE.

Before step 3 the pass also makes the IR bit-blastable: struct- and
array-typed registers become integers, aggregate constants are flattened,
`ceq`/`weq` compares become `eq`, and every multi-bit bitwise op is split
per bit (otherwise word-to-bits can see a false word-level loop). A module
the pass cannot handle is restored to its state before the pass and
reported as `skipped: <reason>`; the flow goes on. ibex on ASAP7 goes
through: about 40 classes, mostly unchanged ("no shorter period").

## Algorithm

This is Leiserson-Saxe retiming on the bit-level graph.

- **Graph.** Vertices are the single-bit logic ops (and-inverter,
  xor-inverter, mux, comb and/or/xor/mux, constants), plus one host vertex.
  The host is everything outside the class: ports, registers of other
  classes, registers that cannot move, and instances.
- **Edges and weights.** An edge's weight is the number of the class's
  registers on it. A chain of registers on one signal is a fanout-shared
  stem, so a deeper tap reuses the shallower registers.
- **Delays.** An AND costs 1 level, an XOR or MUX 2, a constant 0.
- **Host lag pinned at 0.** Every path from a port to a port keeps its
  register count. A register can therefore not move backward past a node
  that has a zero-weight path to the host, nor forward past one with a
  zero-weight path from it.
- **Relevant paths.** The clock period only counts paths that start or end
  at a register of the class. A port-to-port combinational path, or logic
  between registers of other classes, is not this class's to fix.
- **Search.** FEAS-style steps find the minimum period in levels by binary
  search. A backward step lags every vertex whose relevant arrival exceeds
  the period, a forward step every vertex whose departure does. Each step's
  set is closed over zero-weight edges, so no edge weight goes negative.
- **Modes.** `mode=target` converts `target-ps` into levels (see "Delay
  model"). It takes that period when it is feasible, else the minimum.
  `max-reg-growth` caps the register count after retiming, as a multiple of
  the count before; a longer period is taken to stay under it.

**Initial and reset values.** A register moved backward needs a value that
the logic in front of it turns into the original value. The pass looks for a
*stationary history*: input values and a state, held constant, under which
every original register's next state equals its reset value. The search
tries 64 random lanes at several densities. The new registers' values are
then computed by ternary simulation from that history. If a class with a
reset has no such history (for example, one signal feeding registers that
reset to 1 and to 0), the class only moves forward. The search holds
registers outside the class at their own initial values first, then at
random values. A class that cannot be justified only moves forward, with
or without a reset. The report says `initial values not justified` then.

**Merged enable classes** (`merge-enables`, flow option
`syn.retime.merge_enables`, off by default). One class at a time, an enabled
(or clock-gated) input stage and the free-running pipeline behind it share
the logic badly: the larger free-running class is balanced first with the
input stage still at the ports, then the input stage only splits the front
part. On a unit with one input and one output stage, the last segment keeps
half of the logic instead of a third. With the option, a clock's
free-running class (no enable, no reset) is retimed in one graph together
with that clock's enabled and clock-gated classes without a reset (the
clock of a gated class is traced through the `clock_gate_<n>` cell
clock-gate-inference made). Each new register takes the class of its
*position*: every edge says `phase(to) = phase(from) + w`, host signals and
constants get a phase per use, and a register at depth k on a stem sits at
phase(stem) + lag(stem) + k. Where every position of a connected component
holds registers of one class, the solution is legal: all registers that
cross one node sit at the same position, so they share their clock and
enable, and holding (an enable or a gated clock) commutes with the logic it
moves through. A class that shares a position with another class (the
words of a FIFO, each on its own gate) or has registers on a loop stays out
of the merge and is retimed on its own afterwards; the report lists these
under `merge_dropped`, and the merged class's members under `merged`.
Registers of the free-running class itself that lie on a loop (a register
that holds through logic) stay where they are during the merge
(`merge_pinned_on_loops`).

Registers with a sync reset are handled through the enable mechanism
(`rst | en`). Registers with an async reset are retimed with
`resets=async`, the default. Registers that are never moved:

- registers with an inner symbol;
- registers with a preset;
- registers with a non-constant reset value;
- registers whose name matches `dont-touch`.

The report (`<out>/retime_report.json`) gives, per class: registers before
and after, period in levels before and after, justified, status and the
number of moved nodes. A summary line goes to stderr:

```
[retime-registers] DW_mult_pipe | retimed regs 32->92 levels 34->12
```

## Delay model

The pass counts and-inverter levels. `syn.retime.node_delay_ps` turns levels
into ps for `mode=target`. Its default comes from the library:

- the fastest two-input NAND (else AND), output rise and fall averaged, at
  the smallest input transition and a load of three of its own inputs;
- times `LEVEL_FACTOR` (scripts/circt_flow/retime.py).

The flop overhead subtracted from the period is the library's worst
clock-to-Q plus setup. This is the same figure the ABC mapping target uses.

`syn.retime.delay_model: typed` (pass option `delay-model=typed`) balances
picoseconds instead of levels:

- an AND node costs `and-delay-ps`; the top AND of an XOR or MUX pattern
  (two inverted inner ANDs over one signal pair of opposite polarities, or
  sharing one select of opposite polarity) costs `xor-delay-ps` /
  `mux-delay-ps` minus the inner AND, so the pattern costs one XOR / MUX
  cell rather than two AND levels (comb-to-synth leaves no XOR or MUX node:
  the report's `nodes_xor` / `nodes_mux` count the patterns);
- every node adds `fanout-delay-ps` per load beyond the first on the net it
  drives (loads seen through registers: a moved register drives what its
  stem drove). `fanout-limit=L` assumes a buffer tree beyond L loads: the
  term grows with the tree depth, `(L-1) x ceil(log_L loads)` loads' worth;
- an edge from the host whose stem is a register (a fixed one, or one of
  another class) starts at its fanout term, added to the port arrival.

The flow's defaults (retime.py `typed_delays`) are the library's fastest
AND-type (AND/NAND/OR/NOR), XOR/XNOR and 2:1 MUX cells at one load of their
own input, and the load slope of the weakest AND-type cell (smallest input
capacitance), each times `syn.retime.typed_factor` (default
`retime.TYPED_FACTOR`); `syn.retime.{and,xor,mux,fanout}_delay_ps` override
them. The report gives `period_*_ps` (and `period_*_levels` as the period
over the AND delay).

`syn.retime.rounds: N` retimes the classes N times over (coordinate
descent: each class with the others fixed, a round that moves nothing ends
it). One round leaves a path through two classes unbalanced: the class
retimed first halves its span, the second halves only its own part. A
clock-gated input rank followed by a free-running output rank (an operator
between an enabled operand register and one pipeline stage) ends one round
at 1/2 + 1/4 + 1/4 of the logic; the later rounds move it towards 1/3 each.
With `emit-init` (verification) the presets a round gives its registers do
not fix them in the next round; witness ports come from the first round.

### Multipliers and adds

The bit-blaster lowers what it gets. Two options decide what that is:

- `syn.retime.compressor_cells`: `map-compressor-cells` (with the
  `syn.multipliers.*` settings, e.g. `syn.multipliers.booth: radix4`) runs
  before the retimer, so a multiplier arrives as partial products and a
  Dadda tree of the library's full/half adder cell instances. The retimer
  (`adder-cells`) turns each instance into a sum node and a carry node over
  the same inputs, with the cell's delay (`fa-sum-levels` 4, `fa-carry-levels`
  3, `ha-sum-levels` 2, `ha-carry-levels` 1), and holds the two at one lag:
  the FEAS steps close their move sets over the pair, the blocked sets too,
  and the min-area cut gets two equality constraints. A register crosses the
  cell as a whole, so both nodes still read the same signals afterwards and
  become the cell instance again. With `delay-model=typed` a cell node
  costs its levels times `and-delay-ps`. Without it, the tree is xor/majority gates
  that ABC maps as gates (`extract-adder-cells` can pair some of them back).
- `syn.retime.adder_arch`: the prefix architecture of every carry-propagate
  add the bit-blaster builds. `syn.adders.arch` acts after the retimer, so a
  retimed module otherwise gets comb-to-synth's width heuristic: Kogge-Stone
  above 32 bits, which is the largest of the four.

### Delay calibration

`LEVEL_FACTOR` comes from circt-abc-ip-lib's pipelined blocks (`retime_sweep.py`,
36 retimed blocks per library). For each block it is the OpenSTA logic delay
(min period minus flop overhead, I/O delays at the library flop's clock-to-Q
and setup) divided by the AIG levels times the NAND2 delay.

| library | NAND2 (fo3) | flop overhead | factor, retimed (median, quartiles) | factor, unretimed |
|---|---|---|---|---|
| ASAP7 | NAND2x1 16.1 ps | 90.7 ps | 1.27 (1.13 – 1.44) | 0.95 |
| GT3 | nand2_x2 12.3 ps | 96.7 ps | 1.53 (1.24 – 1.82) | 1.05 |

A retimed block costs more per level: the new flops add fanout, and ABC
optimizes each cone between registers on its own. `mode=target` predicts a
retimed block, so `LEVEL_FACTOR = 1.4`, between the two medians. The spread
is large. To meet a period, time the result and retime again for a tighter
target. circt-abc-ip-lib's `flow/retime_target.py` does that with OpenSTA
(target -= miss). On ASAP7, the 16x16 DW02_mult_3_stage at 500 ps met the
period on the third run.

`TYPED_FACTOR` (delay_model typed, fanout_limit 8) is calibrated the same
way: retimed pipeline stages (min period, several rounds), the worst stage's
OpenSTA data arrival after OpenROAD `repair_design` + `repair_timing` on the
unplaced netlist (`syn.size.enable`), minus clock-to-Q, over the stage's
model period. The default, 1.0, is a starting point. In such a calibration
the typed model tracks the sized stage more tightly than the level model,
since it sees fanout and XOR/MUX cells. Unsized and unbuffered, both models
under-predict by a wide margin (nets with a hundred or more loads dominate
there), so size before judging. A tech pack sets `syn.retime.typed_factor`
/ `syn.retime.level_factor` for its own library.

## Verification

`syn.retime.verify: true` proves each run and fails the stage otherwise. It
works on Verilog exported before `register-mapper`. A mapped netlist with
empty cell stubs would pass vacuously.

1. **GOLD** is the IR before the pass, run through it with `mode=none
   witness=true`: inlined, split and bit-blasted, with nothing moved.
   `witness=true` adds an output `rtw_<register>` per movable register bit.
2. **GATE** is the same IR retimed, with `emit-init=true witness=true`. Its
   `rtw_*` outputs are logic over the retimed state that must equal the
   original register. Gate node v computes the original v delayed by its lag
   r(v), in ticks of the class's clock and enable. A tap at depth k holds a
   stem's value from k ticks ago. An original register at depth j holds its
   stem's value from j ticks ago, so it is rebuilt from nodes, taps and
   recomputed fanins.
3. `scripts/verify/seq_equiv.py GOLD GATE` builds a miter with an
   initial-cycle counter. Resets are forced in cycle 0, and async resets go
   through Yosys `async2sync`. Outputs, the witnesses included, are compared
   from cycle `--skip` on. The checks run in order:
   - ABC `bmc3`, which finds mismatches and is the base case;
   - `ind -F k` k-induction;
   - `dprove`, then `pdr`.

   With the witnesses, the property is inductive. A stalled pipeline needs
   this: no single signal in the retimed design equals an inner original
   register, and dprove/pdr ran out of time there.
4. A **control** must FAIL: the same check with one output bit delayed by a
   cycle. (`--control output|init` are the other two controls.)
5. `syn.retime.verify_lowering: true` also proves the IR before the pass
   equivalent to GOLD. That covers the lowering rather than the moves. For
   arithmetic it is SAT-hard (Yosys's `*` against a compressor tree), so it
   is off by default.

`verify_clock`, `verify_resets` (NAME=ACTIVE, comma separated) and
`verify_skip` set up the miter. It has a single clock domain, so verify runs
with clock gating off (`syn.clock_gating.enable: false`).

## Limits

- Retiming is per module, after inlining. Registers in a module that is
  instantiated twice are retimed only if the scope is its parent.
- It minimizes the period, not the register count. There is no min-area
  retiming, only `max-reg-growth`.
- Justification is a randomized search, not SAT. A justifiable reset can
  still end up "not justified": the class then only moves forward, which is
  safe.
- Classes are retimed one at a time, with the others fixed
  (`syn.retime.rounds` repeats that until nothing moves; with
  `merge-enables`, a clock's free-running class and its enabled / gated
  classes without a reset are one graph).
- The level model ignores fanout and cell choice; the typed model adds the
  fanout and XOR/MUX cells but not the mapper's cell covering or sizing. STA
  after mapping is the measure (see the results below).

## Results

circt-abc-ip-lib `doc/retiming.md` (data in `results-retime/`): the
pipelined blocks on ASAP7 and GT3, each synthesized with retiming off and
with `mode=min_period`, timed with OpenSTA (I/O delays at the flop's
clock-to-Q and setup), every retimed run proved with its control failing.

| | runs | proved | retimed | min-period speed-up (geomean, range) | flops |
|---|---|---|---|---|---|
| ASAP7 | 45 | 45 | 36 | 1.69x (0.99 - 2.98) | ~3x |
| GT3 | 45 | 45 | 36 | 1.56x (0.98 - 3.10) | ~3x |

Yosys + ABC's own retiming (`abc -dff`, which runs `dretime; retime -o`)
moves no flop on the same blocks. Through ORFS place and route on ASAP7,
DW02_mult_3_stage 16x16 at 500 ps: setup WNS -214 ps (default flow) and
-6 ps (retimed for 500 ps with STA feedback), cell area 319 and 249, both
DRC-clean.
