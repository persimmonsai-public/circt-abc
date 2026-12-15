# circt-abc

A synthesis flow from SystemVerilog to a mapped standard-cell netlist built on
[CIRCT](https://github.com/llvm/circt) and [ABC](https://github.com/YosysHQ/abc),
with place and route on stock
[OpenROAD-flow-scripts](https://github.com/The-OpenROAD-Project/OpenROAD-flow-scripts)
(ORFS). The public example targets the open ASAP7 library.

The flow keeps the design in CIRCT's hw/comb/seq dialects from elaboration to
the mapped netlist. Registers and clock gates are mapped by passes in
`mapper/` that read their cells from the liberty (optional passes do the same
for adder and multiplexer structures); the remaining combinational logic goes
to ABC as an AIG and comes back mapped.

## Quick start

Build the image (OpenROAD, ORFS and the asap7 platform come from the pinned
ORFS base image; CIRCT, the mapper, ABC, emap-bridge and sv2v are built from
this tree):

```bash
docker build -t circt-abc .
```

Run ibex on ASAP7, synthesis and place and route:

```bash
mkdir -p out
docker run --rm -u $(id -u):$(id -g) -e HOME=/tmp -v $PWD/out:/out circt-abc \
  python3 -m circt_flow ../designs/ibex/asap7_flow.yaml /out/ibex --pnr
```

The RTL is fetched at the commit pinned in `designs/ibex/manifest.yaml`. The
mapped netlist is `out/ibex/1_synth/ibex_top_openroad.v`; ORFS's results are
under `out/ibex/pnr/`, summarised in `out/ibex/pnr/pnr_metrics.json`.

## Layout

| path | what |
| :--- | :--- |
| `mapper/` | the MLIR passes (`circt-abc-opt`), their lit tests, and `emap-bridge` |
| `scripts/circt_flow/` | the flow driver: front end, stages, ORFS P&R stage |
| `designs/` | design manifests (source, files, defines) and flow configs |
| `profiles/` | library profiles (ASAP7): liberties, ICG and tie cells, dont_use; other libraries come as tech packs |
| `examples/techpack-template/` | a runnable tech pack on an invented library, to copy |
| `doc/passes.md` | the pass reference: what each pass does, its options and flow switches |
| `examples/shift-select/` | a `case` over a shift amount, with `map-shift-select` off and on, on ASAP7 |
| `doc/techpacks.md` | tech packs: format, lookup, P&R from a pack, the leak audit |
| `doc/ladder.md` | the closure ladder: one placement, several variants of the later P&R stages in parallel, the lowest one that passes is the result |
| `doc/postlayout.md` | post-layout flavour recovery on a placed netlist and its parasitics |
| `doc/options.md` | every option of the flow: name, type, default, what it binds to, the legacy variable it replaces (generated) |
| `doc/pack-options.md` | a tech pack's own P&R options: the registry file, `options --pack`, the session's `set_pack_option` |
| `doc/scripting.md` | the Python session API: recipes as scripts, stages one at a time, object queries, scoped commands, the editable pass pipeline |
| `examples/scripting/` | Python recipes on the `examples/mvt-mini` design `core_lv` |
| `patches/` | patches to CIRCT, ABC and mockturtle (see `patches/README`) |
| `scripts/verify/` | equivalence checks: register-mapper miter, top-level miter |
| `Dockerfile` | the circt-abc image |

## Other technologies: tech packs

A library the repository does not ship (a foundry PDK under NDA, say) plugs
in as a **tech pack**: a directory outside this repository with a
`techpack.yaml` (liberties, which may point into a PDK installed elsewhere,
the clock-gate and tie cells, dont_use patterns, optional flow defaults) and
the flow configs that use it. A flow config names the library,
`pdk: {profile: <name>}`, and the flow finds it in the pack enclosing the
config, on `CIRCT_ABC_TECH_PATH`, or as a `<name>-techpack` or
`circt-abc-techpack-<name>` checkout beside this repository.
`python3 -m circt_flow.techpack check <name>` validates one. A pack can also
set defaults for the flow's knobs and bring its own place and route: an ORFS
platform directory, or a command of its own.

`examples/techpack-template/` is a complete pack on an invented library to
copy as the start of yours, and the `circt-abc-techpack-asap7` repository,
published beside this one, is the ASAP7 pack (the same profile as
`profiles/asap7.yaml`). `circt-abc-techpack-gt3`, also beside it, is the
pack for GT3, an open 3-nm predictive PDK with no clock-gate or tie cell,
and builds its own ORFS platform. With the hook installed
(`git config core.hooksPath scripts/git-hooks`), `techpack audit` refuses
any commit that names a private pack's cells. The format, the lookup order,
P&R from a pack and the audit are in [`doc/techpacks.md`](doc/techpacks.md).

## Building without Docker

```bash
scripts/build-circt-from-source.sh   # CIRCT at third_party/CIRCT_REV + patches/circt
scripts/build-mapper.sh              # circt-abc-opt
```

`third_party.lock` lists every pinned dependency.

## Verification

`scripts/verify/register_mapper_miter.sh` proves the register mapping of a
design equivalent to its RTL registers with a bounded sequential miter; every
SUCCESS must be paired with a deliberately broken gate that FAILs.
`scripts/design_level_cec.sh` compares two mapped netlists.
`scripts/verify/seq_equiv.py` proves two designs sequentially equivalent
without register correspondence (for retiming; `syn.retime.verify` runs it
on every retimed module, with a control that must FAIL).

## Status

Early. ibex runs end to end on ASAP7; CVA6 manifests and an ASAP7 baseline
against ORFS's own synthesis are next.

## Changes in this release

Release 16: vt_swap correctness and runtime, a faster power-flow final
stitch, and fanout and sizing fixes. Four changes alter results where
they apply (first four items); the new options are off by default except
the recovery batches, whose defaults are the new behaviour.

* Fix, vt_swap and modules instantiated more than once: a swap now changes
  the cell in every occurrence of its module. Before, it changed one
  occurrence, but `write_verilog` writes each module once, so swaps in
  other occurrences were lost from the written netlist (and a swap in the
  written one reached all of them): the swap's reported timing was not its
  netlist's. A netlist without such modules is swapped as before; the
  record gains a `shared` line.
* vt_swap leakage recovery, batches: a batch starts at `recover_batch`
  cells (256) and doubles after one whose cells all stay, up to
  `recover_batch_max` (8192); after a full pass, the next passes take only
  the cells just moved, and a full pass (over the cells still above the
  slowest flavour) looks again when one moves nothing. Same end timing,
  cells tried in other groupings; on a large two-rail design recovery ran
  about 8x faster. `recover_batch_max: 256` restores fixed batches. The
  record lists each pass (`recovery_passes`).
* Fix, fanout buffering (`fanout_buffer:`), port-driven nets
  (`port_driven`, on by default): in a hierarchical netlist a net driven
  by a module input port or a submodule's output port is buffered like a
  cell-driven one (see [doc/techpacks.md](doc/techpacks.md)); before, such
  a net (a reset computed in an outlined residual module and fanned out by
  its parent) was never buffered. `port_driven: false` restores the
  cell-only view.
* Fix, sizing (`syn.size.*`): multi-bit and concatenated constants are held
  by tie cells while OpenROAD runs (its reader drops them), and escaped bit
  selects are untied afterwards. `repair_design` still runs without
  `-pre_placement`, on purpose (the source says why).
* vt_swap: `recover_slack_ps` (off by default): recovery tries only cells
  whose worst setup slack, in every occurrence, is at least this. On a
  design that does not close timing, recovery otherwise tries every cell
  on a failing path and does not finish.
* vt_swap: OpenSTA runs with a thread per CPU the process may use (the
  same swaps for any thread count).
* Power flow: the final stitch is about 2x faster with byte-identical
  outputs (one pass per module body to find part instances, a liberty
  brace scan, a netlist parse reused across intent, fanout and vt_swap).

## Changes in release 15

Release 15: retiming, mapping and sizing options for retimed datapaths and
control logic. Every new option is off by default: a design that mapped
under release 14 with the same options gets the same stage commands. Three
fixes change results where they apply (first three items).

* Fix, retiming: a register class without a reset now also retimes
  backward when its initial state cannot be justified. It has no initial
  state to keep, and its new registers get no initial value. Before, such
  a class was held to forward moves and often did not move at all: the
  usual "logic, then N output registers" block whose pipeline registers
  have no reset. A class with a reset is still held to forward moves when
  unjustified. Only `syn.retime.enable` runs are affected.
* Fix, fanout buffering (`fanout_buffer:`): loads that read a net through
  an `assign` alias (a bus built by concatenation, as sv2v writes it)
  count on the net they copy, so such a driver is buffered like any
  other; before, it looked unloaded. A hierarchical netlist (a block's top
  with its outlined residual module) is buffered module by module instead
  of refused.
* Fix, vt_swap: a module OpenSTA does not find whose name carries no VT
  flavour is a hard macro and is timed as a black box; before, the swap
  stopped with an error. A missing standard cell is still an error.
* Retiming (`syn.retime.*`, see [doc/retiming.md](doc/retiming.md)):
  * `input_arrival_ps` / `input_arrivals`: input ports arrive after the
    clock edge (per port by regex), so the first registers sit nearer the
    inputs.
  * `delay_model: typed`: picoseconds per node type (AND, XOR, MUX, from
    the library's fastest cells) plus a fanout term (`fanout_limit`
    assumes a buffer tree), instead of unit and-inverter levels;
    `typed_factor`, `level_factor` and the per-type delays override the
    library figures.
  * `rounds: N`: the register classes are retimed up to N times over,
    each against where the others moved (a round that moves nothing ends
    it).
  * `merge_enables`: a clock's free-running class is retimed together with
    its enabled and clock-gated classes without a reset; a moved register
    takes the class of its position.
  * `min_area`: minimum-area retiming (with fanout sharing, as a minimum
    cut) at the reached period, so cuts land at narrow points of the logic.
  * `compressor_cells`: `map-compressor-cells` runs before the retimer and
    the retimer moves registers across each full/half adder cell as a
    whole. `adder_cells` (`extract-adder-cells`, new pass): full (and with
    `half_adder_cells`, half) adders found by function in the retimed
    bit-level logic become the library's adder cells. `adder_arch`: the
    prefix architecture of the adds the retimer's bit-blaster builds.
* Mapping: `syn.multipliers.booth: radix4`, the compressor pass's own
  radix-4 Booth partial products (fewer significant bits encoded,
  sign-extension elimination, canonical signed digits for a constant).
  Two opt-in ABC recipes: `recipes/control_sopb.abc` (single-cycle control
  logic) and `recipes/retimed_dc2l.abc` (retimed datapath blocks).
* Flow:
  * `syn.size.*`: OpenROAD `repair_design` + `repair_timing` on the
    unplaced mapped netlist in the fanout stage, with the netlist's
    constants held by the pack's tie cells while it runs.
  * `syn.cleanup.flatten_hierarchy`: private modules inlined before
    stage 1, so constants and dead logic across module boundaries reach
    the register passes.
  * `syn.cleanup.sweep_dead_cells`: after mapping, library cells whose
    outputs reach no live endpoint are removed.

## Changes in release 14

Release 14: register retiming, and the removal of the legacy environment
variables announced in releases 11 to 13. A design that mapped under
release 13 with its options set through `--set`, a flow config's
`options:` or sections, or a pack's `flow.options:` gets the same commands
and netlist; retiming is off by default (ibex on ASAP7: the same netlist).

* Removed, as announced: the legacy `CIRCT_FLOW_*` / `CIRCT_VT_*` option
  variables (`options.LEGACY_ENV_REMOVED_IN` = 14). One that is set is an
  error naming the option that replaces it; `python3 -m circt_flow options
  --legacy` prints the table, and the "replaces" column of doc/options.md
  has it per option. Also refused now:
  * a tech pack's `flow.env:` section (use `flow.options:`);
  * the legacy dotted forms of the scoped commands,
    `syn.clock_gating.data_gate`, `syn.adders.prefix2.*` and
    `syn.adders.cells2.*` (use `syn.scoped` `gate_register` / `map_adders`,
    doc/scripting.md);
  * `CIRCT_FLOW_LADDER_SUBMIT` / `_CANCEL` (use `--set run.ladder.submit=...`
    / `run.ladder.cancel`).

  The variables the flow exports to a pack's P&R command or a ladder rung
  (`CIRCT_FLOW_WIRE_RC`, `CIRCT_FLOW_LADDER_VALUE`, ...) are unchanged.
  settings.json no longer has `legacy_env_used`, and session.json's input
  record no longer has `legacy_env` (an old record's is ignored on resume).
* Register retiming (off by default). `syn.retime.enable: true` moves
  registers through the bit-blasted logic right before `register-mapper`
  (`retime-registers`, Leiserson-Saxe), so a block written as "logic, then
  N output registers" gets its registers spread into the logic. Port
  latency is unchanged.
  * Registers move in classes by clock, async reset and enable (hold muxes
    and folded sync resets move as a group).
  * Reset and initial values of moved registers are justified; a class
    that cannot be justified only moves forward.
  * `syn.retime.mode`: `target` (the clock period, through a per-level
    delay from the library) or `min_period`.

  See [doc/retiming.md](doc/retiming.md).
* `syn.retime.verify: true` proves each retimed module
  (`scripts/verify/seq_equiv.py`: witness outputs make the property
  k-inductive) and fails the stage otherwise.
* Results on circt-abc-ip-lib's pipelined blocks, ASAP7 and GT3, every
  retimed run proved (90 of 90): where registers moved (36 blocks per
  library), min period (OpenSTA) improves 1.69x on ASAP7 (geomean,
  0.99-2.98x) and 1.56x on GT3 (0.98-3.10x), with about 3x the flops.
  Through ORFS on ASAP7, DW02_mult_3_stage 16x16 at 500 ps goes from
  -214 ps to -6 ps setup slack. Details in circt-abc-ip-lib's
  doc/retiming.md.

## Changes in release 13

Release 13. A design that mapped under release 12 gets the same commands
and netlist, except where one of the two fixes below applies.

* Division and remainder by a variable (`lower-comb-divmod`): RTL `/` and
  `%` by a value that is not a constant now map, as a restoring divider
  (doc/passes.md). Before, the mapping stopped on them.
* A procedural `if` that assigns a whole value in both branches
  (`lower-scf-if-to-mux`): the `scf.if` the front end leaves becomes muxes.
  Before, a struct result stopped the mapping. Both passes run first in the
  structural stage whenever the mapper binary has them.
* Fix, `map-compressor-cells` with `flatten-adds`: the upper bounds that
  decide whether a zero-extended inner add may be merged into the outer
  tree were held in a 256-bit word. A leaf wider than 256 bits stopped the
  pass with an assertion, and a sum of bounds past 2^256 wrapped, which
  let an inner add that can overflow be merged and changed the function.
  The bounds are now exact.
* Multi-voltage flow (`power:`, `scripts/circt_flow/power.py`):
  * Synthesis units (`power.units`): a module listed there is synthesized
    once as its own top, on the rail of the domain its instances sit in,
    and is a black box everywhere else. A large domain built from
    identical rows of identical elements is then one synthesis per
    distinct unit instead of one flat run. An entry may be
    `{module, abc_script_file, partitions}` to give that unit its own ABC
    recipe and partition count; `power.remainder` does the same for the
    rest of the design.
  * Parts prepared, then run or reused: every unit, domain and the
    remainder is first prepared (its cut, core and a standalone
    `flow.yaml`, keyed by their content). A part whose key and netlists are
    unchanged is reused. `power.prepare_only` stops after preparing, so the
    parts can run as separate jobs and a later run stitches them. A key
    does not change when the elaboration renumbers modules elsewhere in
    the design; when it does change, the part's earlier netlists are kept
    aside (`*.superseded`), not deleted.
  * The OpenSTA netlist is stitched from the parts' own instead of
    converting the whole stitched netlist at once.
  * Black boxes: modules no rail liberty defines (memory macros, IP
    stubs) are counted per part, and the power-intent step accepts their
    instances in the top, with pin directions from their declarations.
  * The clock ports the per-mode SDCs need are checked at the start of
    the run, not after synthesis.
  * Fix, level-shifter insertion: a pin left unconnected was written as
    `.P({})`, which is not Verilog; it is written `.P()`.
* Fix, the P&R clock-tree recipe (`pnr_tcl/cts_recipe.tcl`, merged after
  release 12): physical-only cells (end caps, well taps, fillers) have no
  liberty cell, and the recipe's walks over the instances stopped on them
  (STA-2201); they are skipped.
* `flow.yaml` may set `abc_script_file` and `partitions` at the top
  level, as the pack's `flow:` keys and the command-line arguments do (the
  argument still wins, then the `flow.yaml`).
* Docker image: sv2v comes from the fork `persimmonsai-public/sv2v`
  (`v0.0.13-persimmons.1`), faster and with far less memory on large
  mapped netlists, with identical output.
* Deprecation: release 12 announced that this release would refuse the
  `CIRCT_FLOW_*` / `CIRCT_VT_*` environment variables. They are accepted,
  with a warning, for one more release; release 14 refuses them
  (`options.LEGACY_ENV_REMOVED_IN`).

## Changes in release 12

Release 12. The new mapping options are off by default; without them the
stages build the commands of release 11 and give its netlist.

* Partitioned mapping, repeated modules (`syn.abc.partition.map_once`):
  a residual module that is instantiated more than once is mapped once, by
  itself, and used at every instance. Before, each instance's copy went
  through ABC, so a design built from N identical blocks mapped the
  block's logic N times. The netlist is not the one the stage gives without
  the option: such a module is optimised alone, with its own critical delay
  as ABC's budget. `syn.abc.partition.map_once_min_instances` (default 2)
  sets the instance count from which a module is treated this way. Only
  modules without an instance inside are taken. Such a module goes to ABC
  as it stands, so what acts on a group before mapping, or names its files
  per group, is refused whenever a module is mapped by itself
  (`syn.cleanup.specialize_mux_arms`, `syn.cleanup.narrow_mux`,
  `syn.abc.partition.group_scripts`, `syn.abc.partition.isolate_substr`,
  the mapper's `use-mapped-dir`, `save-mapped-dir`, `save-aig-dir`), as are
  pipeline edits and pass hooks of the mapping stage. A module the grouping
  then leaves unmerged (it does nothing with a group that has a single
  instantiation site) is mapped by itself as well, and the stage stops if
  that fails, so no such module reaches the netlist unmapped.
  The option needs the partitioned mapping (`partitions` of 2 or more) and
  is refused without it.
* Cache of mapped modules (`syn.abc.partition.map_cache`, a directory; with
  `map_once`): a mapped module is kept and reused when everything the
  mapper reads is unchanged: the module as handed to the mapper, every
  mapper option, the content of the liberty, the cell stubs and the ABC
  script (and of files the script names), the mapper and ABC binaries with
  their shared libraries, the files ABC opens by name (`.abc.rc`, `abc.rc`,
  `<library>.skip`), the tools' environment variables and the platform.
  No file is keyed on its name or a time stamp; a call that cannot be
  covered this way is mapped every time and reported (an option naming a
  directory, a liberty with an `include_file`, an ABC script that sources
  a file that is not found). Every word of the ABC script, and of
  an ABC rc file, that names an existing file counts as a file it reaches,
  and those files are followed in turn (a file over 4 MB is taken by
  content only; a small file that is not text, or nesting deeper than 8
  files, makes the call uncacheable). A record holds the host name and the paths
  used, so a shared cache directory shares them. A hit is checked against
  its record and checksum before use;
  `syn.abc.partition.map_cache_verify` maps on every hit as well and stops
  the run if the bytes differ. `<out>/partitions/once/cache_report.json`
  lists the hits and misses of the stage's last run.
* Excluded cells in the structural passes
  (`syn.library.dont_use_structural`): the profile's `dont_use` patterns,
  which so far only kept cells out of ABC's library, also keep the
  structural mapping passes from choosing those cells: single-bit
  registers, clock gates, adders, shell logic, fanout buffers and the
  resubstitution database. A multibit register spec that would use an
  excluded cell is refused. When the list excludes every inverter, a match
  that needs one is not offered: a function with a direct cell still gets
  it, one without is left as a pass leaves a function the library has no
  cell for (the shell-logic pass stops with its "no liberty cell matches"
  diagnostic; the other passes skip it). A list written
  for ABC can leave a pass
  without any cell of a kind: with every clock-gating cell excluded, for
  instance, no clock is gated. The mapper tool has the option behind it,
  `circt-abc-opt --liberty-dont-use=<glob>[,<glob>...]`; a combinational
  cell that is already instantiated is still recognised.
* Tech pack options on the command line: `run` and `shell` take
  `--set NAME=VALUE` for a pack's own P&R options too (a name that is not
  one of circt-abc's options is checked against the pack's registry).
* `Session.unset_pack_option(name)` takes a pack option back. A session
  keeps its pack options across runs of one run directory, and there was
  no way to clear one.
* Post-layout swap: writing the result parsed the original netlist once
  per changed instance; it is parsed once.
* Deprecation, as announced: this is the last release that accepts the
  `CIRCT_FLOW_*` / `CIRCT_VT_*` environment variables (with a warning);
  release 13 refuses them. (Deferred: release 14 refuses them; see release 13.)

## Changes in release 11

* Option registry (`scripts/circt_flow/options.py`, reference
  `doc/options.md`): every switch of the flow is a named, typed option
  (`syn.*`, `pnr.*`, `cts.*`, `hold.*`, `post.*`, `run.*`) with its default,
  range or choices and what it binds to. It is set with `--set NAME=VALUE`,
  a flow config's `options:` mapping, a tech pack's `flow.options:`, or
  replayed from an earlier run with `--settings <settings.json>`. Every run
  writes `settings.json`: the value and source of every option, the tool
  commits, the hashes of the recipe files and the commands as executed.
  `python3 -m circt_flow options [PATTERN]` lists the options,
  `--legacy` the variable-to-option table, `--diff A B` what differs
  between two runs' records.
* Deprecation: the `CIRCT_FLOW_*` / `CIRCT_VT_*` environment variables are
  accepted, with one warning each naming the option that replaces it, in
  releases 11 and 12; from release 13 on they are refused. `--strict`
  refuses them now, and refuses any unknown name with those prefixes.
* Behaviour changes of the legacy variables: a flag variable must be `1` or
  `0` (any other value is an error; earlier releases read it as off, or as on for a
  default-on flag); a number has no blank and no leading zero. A tech pack's
  `flow.env` default now ranks below the flow config and the environment
  (it was copied into the process environment, above the flow config's
  `shift_select:` keys, and inherited by child processes).
* Python session API (`doc/scripting.md`, `examples/scripting/`):
  `python3 -m circt_flow run RECIPE.py FLOW.yaml OUT` runs a recipe written
  as a Python script and `python3 -m circt_flow shell FLOW.yaml OUT` opens
  a Python shell with the session loaded. Options are typed attributes
  (`s.db.syn.fanout.max = 12`, validated at assignment); the flow is seven
  stages that run one at a time or together, each returning a result with
  its outputs, metrics, settings and commands; single passes run with
  `s.run_pass`; a run directory resumes with `Session.resume`, which refuses
  inputs that changed since (recipe files, legacy variables, the circt-abc
  commit) unless told to continue. `s.run()` is
  the command line's code path and writes the same netlists.
* Object queries and scoped commands: registers, register bit ranges,
  adders, multipliers, shifters, clock gates and mapped cells are queried
  from the flow's own stage files (`s.flops`, `s.adders`, `s.icgs`, ...),
  and `s.gate_register` / `s.map_adders` apply a command to a selection
  (option `syn.scoped`). Each target is checked against the design before
  the structural stage and against the passes' reports after it; a target
  that does not apply is refused, and `settings.json` records each one.
* A tech pack's own P&R options (`doc/pack-options.md`): a pack with its
  own P&R command may declare the command's options in a JSON registry
  (`pnr.settings_registry` of its techpack.yaml). `python3 -m circt_flow
  options --pack <pack>` lists them, a session sets them
  (`s.set_pack_option`, validated against the registry) and the flow hands
  them to the command as `--settings FILE`, also through the closure
  ladder; a pack profile can preset them (`pnr.settings_defaults`), and
  `s.pack_options` / `s.write_pack_settings()` show what is handed over,
  presets included, with `s.pack_option_sources` saying where each value
  comes from. Drift rules check the registry against the flow's
  own options. `examples/techpack-template` has a registry and a command
  that reads it.
* Editable pass pipeline and hooks: `s.pipeline` lists the passes each
  stage will run (obtained without running a tool), edits insert, remove,
  replace or move a pass, and hooks call Python before or after a stage or
  a pass (the stage's command is split at that pass). Edits are recorded
  and replayed; a run with hooks is marked as not reproducible from its
  record alone. Without edits and hooks the commands are unchanged.
* New mapper options, all off by default (`doc/passes.md`):
  `data-gate-enables` (experimental: named register slices hold when
  loading would not change them, so bit-level clock gating gives them a
  gate whose enable follows the data); `map-prefix-adders` `boundary` and
  `isolate-inputs`, and a second instance of `map-prefix-adders` and of
  `map-adder-chains` for another width range; `map-compressor-cells`
  `tree=wallace|array`, `gate-compressors`, `cell-stages`, `nand-pp`,
  `map-final-adder`, `map-final-min-width`; `map-shift-select`
  `l2-range-gate`, `l2-range-aligned`, `l2-range-compose`,
  `select-dup-fanout` and the window form (`window-form` and its
  `window-*` options). The new shifter options are exact.
* Leakage swap: `flop_cap` (in `vt_swap:` and `pnr.post_layout:`) keeps
  flops at or below a token of the pack's flavour ladder;
  `pnr.post_layout.recover_opts` (`seq_first`, `seq_pair`, `comp=N`,
  `pass=N`) refines the leakage recovery, and `recover_block:
  "<regex>@<ps>"` adds a recovery pass for the cells of one block with a
  slack floor of its own (at most `margin_ps`).

## License

Apache-2.0 WITH LLVM-exception (see `LICENSE`). Patches to other projects are
under those projects' licenses (see `patches/README`).
