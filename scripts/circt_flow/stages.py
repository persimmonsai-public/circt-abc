"""Pipeline stages for the CIRCT-native synthesis flow.

Each function here runs one step of the flow, in the order the pipeline lists
them (register-legalize, clock-gate-inference, narrow-dead-register-bits,
register-mapper, structural-mapper, outline-residual-logic,
hw-flatten-modules, merge-residual-modules, abc-bridge, and the final
OpenSTA-compatibility post-processing), with the tool, flags and file
names that each function names.

Every stage shells out via `subprocess.run(..., check=True)`: a failing
tool invocation raises `subprocess.CalledProcessError` (command + return
code in the exception; the subprocess's own stderr/stdout stream straight
through to the caller's terminal exactly as it did under the bash `set -e`
script) instead of silently continuing.
"""
from __future__ import annotations

import math
import re
import shutil
import os
import sys
import subprocess
from pathlib import Path
from typing import Optional, Sequence

from . import shiftselect
from . import retime as _retime
from .config import FlowConfig
from .ladder import RungRejected


# Every command the stages ran in this process, as executed (settings.json's
# "pipeline", provenance_settings.py), and the later steps (fanout, vt-swap,
# STA) as record_step entries.
EXECUTED: list = []


def record_step(step: str, *items) -> None:
    """One pipeline entry of a step that does not go through _run: its name,
    then its command or parameters (strings)."""
    EXECUTED.append([f"({step})", *[str(x) for x in items]])


# The one seam of the editable pass pipeline (pipeline_edit.py): while
# a stage with pipeline edits or pass hooks runs, or while a stage's passes are
# planned without running a tool, RUNNER(cmd, stdout=, env=) takes every
# command instead of _run (and calls _run_plain for what it runs). None, the
# default and always the case without edits and hooks: _run is unchanged.
RUNNER = None


def _run(cmd: Sequence[str | Path], *, stdout: Path | None = None, env=None) -> None:
    """Run `cmd`, optionally redirecting stdout to the file at `stdout`
    (mirroring bash's `> file`). Raises subprocess.CalledProcessError on a
    non-zero exit, with the full argv attached."""
    if RUNNER is not None:
        return RUNNER([str(c) for c in cmd], stdout=stdout, env=env)
    _run_plain(cmd, stdout=stdout, env=env)


def _run_plain(cmd: Sequence[str | Path], *, stdout: Path | None = None, env=None) -> None:
    """_run without the RUNNER seam."""
    str_cmd = [str(c) for c in cmd]
    EXECUTED.append(str_cmd + ([">", str(stdout)] if stdout is not None else []))
    if stdout is not None:
        with open(stdout, "w") as f:
            subprocess.run(str_cmd, stdout=f, env=env, check=True)
    else:
        subprocess.run(str_cmd, env=env, check=True)


_DONT_USE_CHECKED: set = set()


_MAPPER_PASSES: dict = {}


def _mapper_has_pass(tool, name: str) -> bool:
    """Whether the circt-abc-opt binary `tool` registers pass `name` (asked
    once per binary): a flow may run with a mapper built before the pass."""
    key = str(tool)
    if key not in _MAPPER_PASSES:
        try:
            out = subprocess.run([key, "--help"], capture_output=True,
                                 text=True, timeout=120).stdout
        except (OSError, subprocess.SubprocessError):
            out = ""
        _MAPPER_PASSES[key] = out
    return f"--{name}" in _MAPPER_PASSES[key]


def _mapper_tool(cfg) -> list:
    """The head of a circt-abc-opt command: the tool and its tool-wide options.
    syn.library.dont_use_structural: the profile's dont_use patterns (cell-name
    globs, what ABC already gets as `read_lib -X`) also keep the structural
    passes off those cells (--liberty-dont-use: every pass takes its cells from
    one library class, so one tool-wide option covers them all)."""
    tool = cfg.circt_abc_opt
    pats = list(getattr(cfg.design, "dont_use", None) or [])
    if not pats or not cfg.settings["syn.library.dont_use_structural"]:
        return [tool]
    bad = [p for p in pats if "," in p or " " in p]
    if bad:
        raise ValueError(f"syn.library.dont_use_structural: dont_use pattern(s) {bad} hold a comma or a blank, "
                         "which the tool option's list cannot carry")
    if str(tool) not in _DONT_USE_CHECKED and RUNNER is None:
        try:
            has = "liberty-dont-use" in subprocess.run([str(tool), "--help"], capture_output=True, text=True,
                                                       timeout=60).stdout
        except (OSError, subprocess.SubprocessError):
            has = True                     # the tool's own error is the clearer one
        if not has:
            raise ValueError(f"syn.library.dont_use_structural needs a circt-abc-opt with --liberty-dont-use; "
                             f"{tool} does not have it (rebuild the mapper)")
        _DONT_USE_CHECKED.add(str(tool))
    return [tool, "--liberty-dont-use=" + ",".join(pats)]


def _binary_has_pass(binary: str | Path, pass_name: str) -> bool:
    """True if `binary --help` lists `--<pass_name>` (an opt tool prints
    every registered pass there). Lets a flow stage degrade to the previous
    behaviour instead of failing on a circt-abc-opt that predates a pass."""
    try:
        out = subprocess.run([str(binary), "--help"], capture_output=True,
                             text=True).stdout
    except OSError:
        return False
    return f"--{pass_name}" in out


# ---------------------------------------------------------------------------
# Stage 0: frontend + LLHD lowering (delegates to lower_ibex.sh, out of scope
# for this migration -- see task notes).
# ---------------------------------------------------------------------------


def run_lower_ibex(cfg: FlowConfig, env: dict | None = None) -> Path:
    """`CORE_MLIR_ONLY=1 TOP=$TOP OUT=$OUT_DIR lower_ibex.sh`, or, when the
    flow.yaml names a design manifest, circt_flow/frontend.py on it.

    Returns the resulting `${TOP}_core.mlir` path (cfg.core_mlir_raw).
    """
    import os

    if cfg.design.core_mlir is not None:
        # design.core_mlir: an already-lowered design (the power flow's
        # per-domain sub-runs); the front end does not run.
        src = Path(cfg.design.core_mlir)
        print(f"[circt_flow] core MLIR given: {src}")
        if not src.is_file():
            raise FileNotFoundError(f"design.core_mlir {src} does not exist")
        if src.resolve() != cfg.core_mlir_raw.resolve():
            shutil.copyfile(src, cfg.core_mlir_raw)
        return cfg.core_mlir_raw
    if cfg.design.manifest is not None:
        from . import frontend, profile as profile_mod
        print("[circt_flow] frontend (manifest) + LLHD lowering")
        frontend.run(cfg.design.manifest,
                     profile_mod.load(cfg.design.profile), cfg.out_dir,
                     cfg.circt_opt.parent / "circt-verilog", cfg.circt_opt)
        return cfg.core_mlir_raw
    print("[circt_flow] frontend + LLHD lowering (stop at core MLIR)")
    merged_env = dict(os.environ if env is None else env)
    merged_env["CORE_MLIR_ONLY"] = "1"
    merged_env["TOP"] = cfg.design.top_module
    merged_env["OUT"] = str(cfg.out_dir)
    _run([cfg.lower_ibex_sh], env=merged_env)
    return cfg.core_mlir_raw


# ---------------------------------------------------------------------------
# Stage 1: hw-aggregate-to-comb (de-aggregate struct-typed ports/values).
# ---------------------------------------------------------------------------


def hw_aggregate_to_comb(cfg: FlowConfig) -> Path:
    src = cfg.core_mlir_raw
    # localize-dynamic-rmw (scoreboard_residual diagnosis, 2026-09-04):
    # `array_inject a[i], g(array_get a[i])` -- the RTL's
    # `mem[idx].field = f(mem[idx].field)` -- is rewritten on the
    # still-aggregate core IR into array_create of per-entry
    # mux(i == k, g(a[k]), a[k]) so the de-aggregated form reads each
    # entry at a constant index instead of through a mux tree whose
    # redundancy ABC cannot see. CIRCT_FLOW_LOCALIZE_RMW=0 restores the
    # previous (byte-identical) flow. Modules without the idiom are
    # untouched.
    if cfg.settings["syn.cleanup.localize_rmw"]:
        if _binary_has_pass(cfg.circt_abc_opt, "localize-dynamic-rmw"):
            src = cfg.core_mlir_rmw
            print(f"[circt_flow] localize-dynamic-rmw -> {src}")
            _run([*_mapper_tool(cfg), "--localize-dynamic-rmw",
                  cfg.core_mlir_raw, "-o", src])
        else:
            # A circt-abc-opt built before the pass existed: keep the
            # previous flow rather than failing on an unknown pass.
            print(f"[circt_flow] WARNING: {cfg.circt_abc_opt} lacks "
                  "--localize-dynamic-rmw; skipping (rebuild the mapper, or "
                  "set syn.cleanup.localize_rmw=false to silence)")
    # syn.cleanup.flatten_hierarchy: every private module inlined first, so
    # a register whose input the parent ties off, or whose output the parent
    # never reads, is visible as such to the register passes of stage 2
    # (they work one module at a time).
    flatten = ["--hw-flatten-modules"] if cfg.settings["syn.cleanup.flatten_hierarchy"] else []
    print(f"[circt_flow] {'hw-flatten-modules + ' if flatten else ''}hw-aggregate-to-comb -> {cfg.core_mlir}")
    _run(
        [
            cfg.circt_opt,
            *flatten,
            "--hw-aggregate-to-comb",
            "--canonicalize",
            "--cse",
            src,
            "-o",
            cfg.core_mlir,
        ]
    )
    return cfg.core_mlir


# ---------------------------------------------------------------------------
# Stage 2: generate liberty blackbox cell stubs (idempotent -- skipped if the
# stubs file already exists, matching the bash script's `[[ ! -f "$STUBS" ]]`
# guard).
# ---------------------------------------------------------------------------


def gen_stubs(cfg: FlowConfig) -> Path:
    if not cfg.stubs.exists():
        print(f"[circt_flow] generating blackbox cell stubs -> {cfg.stubs}")
        _run(
            [
                "python3",
                cfg.gen_stubs_py,
                cfg.design.lib,
                "-o",
                cfg.stubs,
            ]
        )
    return cfg.stubs


# ---------------------------------------------------------------------------
# Stage 3: register-legalize + clock-gate-inference + narrow-dead-register-
# bits + register-mapper + structural-mapper + cse + outline-residual-logic.
# ---------------------------------------------------------------------------


def _compressor_cells_arg(cfg) -> str:
    """The --map-compressor-cells argument (syn.multipliers.*), also used
    before retime-registers with syn.retime.compressor_cells."""
    S = cfg.settings
    return (f"--map-compressor-cells=enable-compressor-cells=true "
            f"liberty={cfg.design.lib}"
            + (f" min-width={S['syn.multipliers.min_width']}"
               if S["syn.multipliers.min_width"] is not None else "")
            + (f" booth={S['syn.multipliers.booth']}"
               if S["syn.multipliers.booth"] else "")
            + (f" booth-min-width={S['syn.multipliers.booth_min_width']}"
               if S["syn.multipliers.booth_min_width"] is not None else "")
            + (" merge-adds=true"
               if S["syn.multipliers.merge_adds"] else "")
            + (" flatten-adds=true"
               + (" flatten-gated=false"
                  if not S["syn.multipliers.flatten_gated"] else "")
               if S["syn.multipliers.flatten_adds"] else "")
            + (" prefix-final-adder=true"
               if S["syn.multipliers.prefix_final_adder"] else "")
            # gate_compressors (adders as plain logic for ABC), cell_stages
            # (hard cells in the first N stages only), tree (dadda, wallace
            # or array), nand_pp (NAND partial products, complement carried
            # through the self-dual cells), map_final_adder (final add of
            # each tree left to ABC).
            + (" gate-compressors=true"
               if S["syn.multipliers.gate_compressors"] else "")
            + (f" cell-stages={S['syn.multipliers.cell_stages']}"
               if S["syn.multipliers.cell_stages"] is not None else "")
            + (f" tree={S['syn.multipliers.tree']}"
               if S["syn.multipliers.tree"] else "")
            + (" nand-pp=true"
               if S["syn.multipliers.nand_pp"] else "")
            + (" map-final-adder=true"
               if S["syn.multipliers.map_final_adder"] else "")
            # map_final_min_width: narrower final adds stay cells.
            + (f" map-final-min-width={S['syn.multipliers.map_final_min_width']}"
               if S["syn.multipliers.map_final_min_width"] is not None else ""))


def _multibit_option(cfg: FlowConfig) -> str:
    """register-mapper's multibit= option: the pack's spec, resolved by the
    flow config, written beside the other stage outputs; empty when off."""
    mb = cfg.design.multibit
    if mb is None:
        return ""
    from . import multibit
    path = multibit.write(mb, Path(cfg.out_dir).resolve() / "multibit.json")
    return f" multibit={path}"


def structural_mapping(cfg: FlowConfig) -> Path:
    S = cfg.settings
    # Scoped settings (scoping.py) and their legacy forms: checked against
    # the core IR here, emitted below, checked against the passes' report.
    from . import scoping
    _sc = scoping.plan(cfg)
    print(
        "[circt_flow] narrow-array-registers + register-legalize + "
        "clock-gate-inference + propagate-register-constants + "
        "narrow-dead-register-bits + register-mapper + structural-mapper "
        f"+ cse + outline-residual-logic -> {cfg.struct_mlir}"
    )
    with scoping.applying(_sc, cfg):
      _cmd = [
            *_mapper_tool(cfg),
            # Small seq.firmem memories (llhd-mem2reg promotes depth-2/4 FIFO
            # data words into them) become per-word registers first: AIGER
            # has no memory primitive, so a residual carrying one blackboxes.
            # CIRCT_FLOW_PRUNE_ANY_MODULE=1: erase output ports that NO
            # instance reads, iterated so the deletion cascades down the
            # hierarchy (each level's pruning exposes the next). Pure
            # liveness, no assumption. On cv32a60x it removes 129 ports /
            # 3,603 bits over three rounds -- including the prefetcher's four
            # CSR readback outputs, which nothing in cv32a60x reads.
            # CIRCT_FLOW_PRUNE_CONST_OUTPUTS=1 additionally substitutes
            # instance results whose callee output is a literal constant --
            # the dual of the aggregate fix in narrow-constant-register-bits,
            # since constants do not cross a port boundary OUTWARD either.
            # 91 of CVA6's 823 output operands are literal constants. With it
            # the cascade reaches 248 ports / 5,004 bits instead of 129/3,603.
            *(([x for _ in range(3)
                  for x in ("--prune-unused-residual-outputs=any-module=true"
                            + (" propagate-constant-outputs=true"
                               if S["syn.cleanup.prune_const_outputs"]
                               else "")
                            # CIRCT_FLOW_PRUNE_OUTPUT_FIELDS=1: split a
                            # struct-typed output into one port per field
                            # some instance actually extracts. CVA6's
                            # instruction FIFO returns 7 fields and only
                            # `ex`, `instr` and `cf` are ever extracted --
                            # `ex_vaddr` is 32 bits x 4 entries x 2 FIFOs
                            # written and never read. Per-bit liveness does
                            # not cross an aggregate port, so nothing else
                            # sees it.
                            + (" prune-unused-output-fields=true"
                               if S["syn.cleanup.prune_output_fields"]
                               else ""),
                            "--canonicalize")])
              if (S["syn.cleanup.prune_any_module"]
                  or S["syn.cleanup.prune_const_outputs"]
                  or S["syn.cleanup.prune_output_fields"]) else []),
            # CIRCT_FLOW_SPECIALIZE_INPUTS=1: inward dual of the prune loop's
            # propagate-constant-outputs. A module input every instance
            # drives with the same literal becomes that literal inside the
            # body, so the register passes below can see it. cv32a60x ties
            # off the hardware prefetcher in cva6.sv but the tie-off sits
            # three port boundaries above the block, so nothing reached it
            # and the netlist kept the whole block, ~800 flops.
            # Design-level only (gate with a top-level miter). OFF by
            # default.
            # Iterated, like the prune loop above and for the same reason:
            # one round only sees ports an instance drives with a literal
            # that is ALREADY an `hw.constant`. Where a caller passes a
            # slice of a wider tie-off the operand is a `comb.extract`
            # until canonicalize folds it, so the cascade stops one level
            # short -- measured on cv32a60x, where round 1 specialised 111
            # ports but left the prefetcher's own `*_set_i` enables alone
            # and round 2 caught 10 more and reached them. Round 3 is the
            # fixed-point check and reports 0.
            *(([x for _ in range(3)
                  for x in ("--specialize-constant-module-inputs="
                            "enable-specialize-constant-inputs=true",
                            "--canonicalize", "--cse")])
              if S["syn.cleanup.specialize_inputs"] else []),
            # CIRCT_FLOW_SHIFT_SELECT_EARLY=1: build the shift-select network
            # from the still-intact priority mux chain of a `case` over a
            # shift amount, BEFORE clock-gate-inference and the first
            # canonicalization turn the word-level chain into per-bit enable
            # chains and bit-level muxes that no later pass can see as one
            # shifter.
            # Uses CIRCT_FLOW_SHIFT_SELECT_{MIN_ARMS,WIDE,RECIPES}.
            # `shift_select:` in the flow config sets the same options
            # (shiftselect.py); the variables win.
            *(["--map-shift-select=" + _ss.format(lib=cfg.design.lib)]
              if (_ss := shiftselect.pass_options_from(S, True))
              else []),
            "--lower-firmem",
            "--narrow-array-registers",
            # Aggregate-typed firregs -> integer firregs with a packed constant
            # reset, so register-legalize keeps their ASYNC reset (see Passes.td).
            "--lower-aggregate-registers",
            "--register-legalize",
            # An EARLY sequential constant pass, before clock gating. This
            # is an ordering fix, not a second lever: clock-gate-inference
            # removes a register's hold mux and moves the enable onto the
            # clock, so a register that provably holds its reset value
            # stops looking like one to a pass that reads only `next`.
            # Measured on cv32a60x: the prefetcher resolves 12 of 12
            # registers when nothing has gated it yet and only 8 of 12
            # after, and the netlist shows the survivors sitting on
            # `hwpf_stride_i/clock_gate_*` outputs. Same options as the
            # late invocation below, same env var.
            *(["--propagate-register-constants=fold-unknown-ops=true "
               "mutual-fixpoint=true absorbing-operands=true",
               "--canonicalize", "--cse"]
              if S["syn.cleanup.rcp_sequential"] else []),
            # CIRCT_FLOW_DATA_GATE=<slices>: data-following clock gating of
            # named register slices (opt-in, off by default). Comma-separated
            # [module/]reg@lo-hi[@zero|xor]; e.g. total_r@0-2@xor,total_r@3-9.
            # data-gate-enables rewrites each slice to hold when loading would
            # not change it, so bit-level clock-gate-inference gives the slice
            # its own gate whose enable follows the data (doc/passes.md).
            # Scoped form: gate_register entries of syn.scoped (scoping.py).
            *_sc.data_gate_args(),
            # CIRCT_FLOW_NO_CLOCK_GATING=1 keeps every register on the plain
            # clock (miter-friendly gate netlists); default unchanged.
            cfg.directives.clock_gate_inference_option(cfg.design.all_libs)
            + (" enable-clock-gating=false"
               if not S["syn.clock_gating.enable"] else "")
            # CIRCT_FLOW_CG_BITLEVEL=1: resolve enables per BIT through the
            # concat/extract/mux chains of an entry-array register and split
            # it into same-enable sub-registers on gated clocks. CVA6's TLB
            # (16 entries x 112 bits under a whole-array flush/update chain)
            # is invisible to the whole-register shape. OFF by default
            # (project convention for a new lever).
            # ON by default since 2026-09-15: an area win on both CVA6
            # configurations (N=2 non-overlapping runs), timing inside
            # noise, `cva6_tlb` miter SUCCESS.
            # CIRCT_FLOW_CG_BITLEVEL=0 disables.
            + ("" if not S["syn.clock_gating.bit_level"]
               else " bit-level-enables=true")
            # clock_gating: (clockgating.py): gate merging by enable
            # function, a savings test, a depth limit. Off unless the flow
            # config opts in.
            + (f" {cfg.design.clock_gating}" if cfg.design.clock_gating else "")
            # CIRCT_FLOW_CG_SELECT_DC=1: rewrite each gated bit-level part's
            # load-mux selects under the part's own enable (ClockGateInference
            # select-dont-care). A counter clear `mux(start, 0, q+1)` whose
            # increment cubes all imply !idle selects on idle alone, so the
            # late request terms in `start` reach only the ICG enable, not D
            # (hpdcache_cmo's cmoh_set_q is the motivating case).
            # OFF by default.
            + (" select-dont-care=true"
               if S["syn.clock_gating.select_dont_care"] else ""),
            # De-aggregate BEFORE narrow-constant-register-bits, not only
            # after register-mapper. That pass evaluates a bit-level
            # known-bits lattice over comb ops and stops dead at any
            # aggregate op -- a struct-typed `comb.mux`, or the `hw.bitcast`
            # lower-aggregate-registers puts on an aggregate register's
            # `next`. Measured on cv32a60x (reproducible, from the pass's own
            # summary line): 7 registers replaced by literals / 15 narrowed /
            # 314 constant bits without this, 8 / 25 / 771 with it --
            # `load_store_unit`'s 131-bit `pmp_exception` among the new ones
            # (NrPMPEntries == 0 makes the whole PMP path constant, but the
            # value reaches that register through a struct mux). Netlist
            # effect: 10,669 -> 10,203 flops.
            # `--propagate-register-constants` is NOT affected by this
            # reorder (its output IR is bit-identical either way); it is
            # whole-register and already sees through the bitcast.
            # Idempotent: the flow runs this exact lowering again below,
            # after register-mapper reintroduces aggregate muxes of its own.
            "--hw-aggregate-to-comb",
            "--canonicalize",
            # CIRCT_FLOW_RCP_SEQUENTIAL=1: two extensions that only pay
            # together, and only on top of CIRCT_FLOW_SPECIALIZE_INPUTS.
            # `fold-unknown-ops` resolves any pure integer op whose
            # operands all evaluate to constants via the op's own folder,
            # which is what lets a `comb.icmp` state comparison resolve;
            # `mutual-fixpoint` swaps the least fixed point for a greatest
            # one, so a group of registers that is only JOINTLY constant is
            # provable. CVA6's tied-off hardware prefetcher needs both plus
            # the absorbing-element rule in `comb.and`: measured on
            # cv32a60x 2026-09-17, `hwpf_stride` goes 12 registers to 0 and
            # the module-definition firreg count 275 -> 256. Design-level
            # sound only (the specialisation changes what a module computes
            # for inputs it is never given), so gate with a TOP-LEVEL
            # miter. OFF by default.
            "--propagate-register-constants"
            + ("=fold-unknown-ops=true mutual-fixpoint=true"
               " absorbing-operands=true"
               if S["syn.cleanup.rcp_sequential"] else ""),
            # Per-bit, cross-single-instance constant propagation (direction 2:
            # the CSR reserved/read-only bits); design-level, see Passes.td.
            # CIRCT_FLOW_NCRB_MULTI_INSTANCE=1 lifts the single-instance
            # restriction: a module input resolves to the MEET of every
            # instance's operand instead of requiring exactly one instance.
            # OFF by default (project convention for a new lever).
            *(["--narrow-constant-register-bits="
               + " ".join(
                   (["cross-multi-instance=true"]
                    if S["syn.cleanup.ncrb_multi_instance"] else [])
                   # CIRCT_FLOW_NCRB_AGGREGATES=1: evaluate struct/array values
                   # as packed known-bits, so a constant crossing an
                   # aggregate-typed PORT or sitting in an array register is
                   # visible. hw-aggregate-to-comb does not cover this (it
                   # leaves port types alone) and CIRCT's hw-flatten-io cannot
                   # legalize CVA6's array-of-struct ports. cv32a60x: constant
                   # bits removed 1,046 -> 2,616.
                   + (["cross-aggregates=true"]
                      if S["syn.cleanup.ncrb_aggregates"] else [])
                   # CLOSED ON POLICY, not on numbers: X-optimistic. Treating an
            # unreset register as holding a known constant is the line this
            # project deliberately does not cross, so this stays off however
            # much area it would show.
            # CIRCT_FLOW_NCRB_UNRESET_HOLDS=1: also hypothesise
                   # reset-less registers as zero, so one that provably only
                   # holds becomes a constant. X-OPTIMISTIC -- it assumes an
                   # unreset register's power-up value is a don't-care, which
                   # is the standard synthesis convention but
                   # is NOT equivalence-preserving against an X-modelling
                   # simulator. OFF by default for that reason.
                   + (["fold-unreset-holds=true"]
                      if S["syn.cleanup.ncrb_unreset_holds"] else []))]
              if (S["syn.cleanup.ncrb_multi_instance"]
                  or S["syn.cleanup.ncrb_aggregates"]
                  or S["syn.cleanup.ncrb_unreset_holds"])
              else ["--narrow-constant-register-bits"]),
            # CIRCT_FLOW_DEAD_OUTPUT_BITS=1: design-level, callers-first
            # per-bit liveness of every instance result; output-port bits no
            # instance reads are forced to zero at the callee's hw.output so
            # the per-module narrow-dead-register-bits below can retire what
            # fed them. CVA6's MMU reads 47 of the TLB's 64 PTE bits, so 17
            # per entry are dead. Sound at the design level only (gated by
            # top-level miters). OFF by default.
            # ON by default since 2026-09-15: an area win and -536 flops on
            # cv64a6, part of the cv32a60x win above; cv32a60x top-level
            # bounded miter SUCCESS (14.9 M vars, seq 4 from reset).
            # CIRCT_FLOW_DEAD_OUTPUT_BITS=0 disables.
            *([] if not S["syn.cleanup.dead_output_bits"]
              else ["--narrow-dead-output-bits"]),
            # With it, narrow-dead-register-bits must see through the
            # integer -> aggregate -> integer bitcast pair a zeroed aggregate
            # output leaves between the slices and the register (hw.bitcast
            # is a bit reinterpretation, never a permutation).
            cfg.directives.narrow_dead_register_bits_option()
            + ("" if not S["syn.cleanup.dead_output_bits"]
               else (("" if "=" in cfg.directives.narrow_dead_register_bits_option()
                      else "=")
                     + ("" if "=" not in cfg.directives.narrow_dead_register_bits_option()
                        else " ")
                     + "precise-bitcast=true")),
            # CIRCT_FLOW_DEDUP_REGISTERS=1 merges ibex's deliberate
            # fanout-reduction register replicas (-48 DFF bits). OFF by
            # default and measured NOT worth taking: pass-on made worst
            # slack clearly worse (2026-08-27). Enable only when trading
            # timing for area deliberately.
            *(["--dedup-registers=enable-register-dedup=true"]
              if S["syn.cleanup.dedup_registers"] else []),
            # syn.retime.enable: move registers through bit-blasted logic
            # (Leiserson-Saxe) on plain firregs, after clock gating and the
            # register clean-ups and before flops are chosen (retime.py,
            # RetimeRegistersPass.cpp). OFF by default.
            # syn.retime.compressor_cells: multipliers become Booth partial
            # products and a Dadda tree of the library's full/half adder cells
            # here, before the retimer bit-blasts them; the retimer moves
            # registers across each cell as a whole (retime-registers
            # adder-cells), so the tree stays cells in a retimed module.
            *([_compressor_cells_arg(cfg)]
              if S["syn.retime.enable"] and S["syn.retime.compressor_cells"]
              else []),
            *_retime.pass_args(cfg),
            # syn.retime.adder_cells: the full adders the retimer's bit-level
            # logic still holds (a multiplier's compressor trees, carry-save
            # rows) become the library's full adder cells, as map-compressor-cells
            # builds them for an unretimed multiplier (ExtractAdderCellsPass.cpp)
            *([f"--extract-adder-cells=enable=true liberty={cfg.design.lib}"
               + (" half-adders=true" if S["syn.retime.half_adder_cells"] else "")]
              if S["syn.retime.enable"] and S["syn.retime.adder_cells"] else []),
            f"--register-mapper=liberty={cfg.design.lib}"
            + _multibit_option(cfg),
            # Must sit between register-mapper and outline-residual-logic.
            # A negedge-clocked register keeps its clock as a `!seq.clock`
            # right up until register-mapper swaps it for a real DFF cell
            # whose CK port is an i1 -- THAT is what inserts the
            # `seq.from_clock` closing the cast chain, and outlining is what
            # would then carry the chain into a residual module where AIGER
            # cannot express it. A no-op on designs with no inverted clock
            # (ibex rewrites 0 and struct.mlir stays byte-identical).
            "--lower-clock-inverters",
            # Re-run de-aggregation AFTER the register passes: on an
            # aggregate-typed register (CVA6's bht is
            # array<16xarray<2xstruct<...>>>), clock-gate-inference and
            # register-mapper insert their enable/flush muxes AT THE
            # REGISTER'S TYPE, reintroducing aggregate comb ops that the
            # stage-1 de-aggregation already eliminated -- CVA6 measured 1
            # aggregate mux before this stage and 54 after. Any such op swept
            # into a residual module makes it unmappable to AIGER and
            # blackboxes real logic (42 of CVA6's residual modules). A no-op
            # on ibex, whose registers are integer-typed by this point.
            "--hw-aggregate-to-comb",
            # Decoded one-hot select for exclusive mux chains (case statements):
            # the $pmux form; canonicalize erases the dead chain links.
            # CLOSED -- measured an area win pre-P&R but a larger loss at
            # FINISH, because the decoded select needs buffering the mux
            # chain did not. A textbook case of pre-P&R being a screen and
            # finish being the result. Do not re-test without new information.
            # CIRCT_FLOW_PRIORITY_DECODE=1: also decode chains whose
            # conditions are NOT provably exclusive, with priority-encoded
            # one-hot selects (an unconditional identity). cv64a6 census:
            # 110 such chains, 7k+ link-bits, CVA6's TLB hit-select (16 x
            # 64) the largest. OFF by default (project convention).
            # CIRCT_FLOW_PRIORITY_MIN_WIDTH=<bits> restricts it to data
            # chains at least that wide (the depth loss measured with the
            # default came from narrow decoder/bound-table chains).
            "--decode-mux-chains"
            + ("=priority-decode=true priority-min-width="
               + str(S["syn.mux.priority_min_width"])
               if S["syn.mux.priority_decode"] else ""),
            # CIRCT_FLOW_NARROW_EXT_MUL=1: rewrite a 2W-bit comb.mul whose
            # operands are W-bit values widened by a replicated sign bit into
            # a zero-extended multiply plus a W-bit correction. CombToSynth
            # does NOT exploit such an extension -- an i64 multiply of two
            # sign-extended i32 values costs 22,962 AIG nodes, byte-identical
            # to a genuine 64x64 multiply -- but it DOES exploit a constant
            # zero high half (12,914). CVA6's one multiply is exactly this
            # shape and the rewrite takes it to 15,200 (-34%). Runs BEFORE
            # set-adder-arch so the correction adder gets an architecture
            # too. Inert on ibex, which has no comb.mul at all. OFF by
            # default (project convention).
            *(["--narrow-extended-multiplies=enable-narrow-extended-multiplies=true"]
              if S["syn.cleanup.narrow_ext_mul"] else []),
            # CIRCT_FLOW_NARROW_SPARSE_SHIFT=1: same blind spot, shift side.
            # CombToSynth builds a full barrel shifter even when the amount
            # has provably-constant bits. CVA6's icache has six 128-bit shru
            # whose amount is concat(0_i121, s0, s1, 0_i5) -- one of
            # {0,32,64,96} -- and each costs 1,788 AIG nodes, identical to a
            # fully variable shift, where the 4:1 mux costs 12. Those six are
            # 23.4% of CVA6's combinational AIG. OFF by default.
            *(["--narrow-sparse-shifts=enable-narrow-sparse-shifts=true"]
              if S["syn.cleanup.narrow_sparse_shift"] else []),
            # Adder architecture CombToSynth will use for comb.add/icmp >= 8
            # bits. Default BRENT-KUNG (2026-09-03: cv64a6 macro-flow P&R N=2
            # smaller std-cell area and power, timing met vs the width
            # heuristic's Sklansky/Kogge-Stone; ibex miter SUCCESS).
            # CIRCT_FLOW_ADDER_ARCH=<RIPPLE-CARRY|SKLANSKEY|BRENT-KUNG|
            # KOGGE-STONE|none> overrides; none = CombToSynth's heuristic.
            # CIRCT_FLOW_MUL_CELLS=1: lower every multiply's carry-save
            # compressor tree to full/half adder cell instances (Dadda)
            # before ABC, which cannot emit two-output cells and re-derives
            # the tree anyway; the Booth partial products and the final add
            # stay comb. OFF by default (project convention).
            # CIRCT_FLOW_MUL_CELLS_PREFIX=1 (with MUL_CELLS=1): also build each
            # tree's final two-row add as a Brent-Kung prefix network of cells.
            # Without it the final add is handed to ABC as an isolated cone,
            # and area-only `&deepsyn` collapses its prefix structure into a
            # near-ripple -- measured on cv64a6, where it was the
            # compressor-cell arm's worst path. That, not the adder cells,
            # was the timing loss this lever was closed on.
            *([_compressor_cells_arg(cfg)] if S["syn.multipliers.cells"] else []),
            # comb.divu/modu/divs/mods (RTL `/` and `%` by a non-constant)
            # become a restoring divider of compares, subtracts and muxes:
            # CombToSynth cannot lower them, so without this the design does
            # not map. On whenever the mapper has the pass (a no-op without
            # division ops); an older mapper still fails on them as before.
            *(["--lower-comb-divmod"]
              if _mapper_has_pass(cfg.circt_abc_opt, "lower-comb-divmod")
              else []),
            # A side-effect-free scf.if the front end left (a procedural if
            # assigning a whole struct in both branches) becomes muxes: the
            # aggregate lowering cannot flatten a struct across its region,
            # and the ABC bridge then fails on it. On whenever the mapper has
            # the pass (a no-op without scf.if).
            *(["--lower-scf-if-to-mux"]
              if _mapper_has_pass(cfg.circt_abc_opt, "lower-scf-if-to-mux")
              else []),
            # CIRCT_FLOW_ADD_CARRY_IN=1: a + b + zext(c), the conditional-
            # invert add/subtract form, becomes one {a,1} + {b,c} add so the
            # architecture below applies to ONE carry-propagate add.
            # CombToSynth otherwise lowers the three-operand add as two
            # serial adds (an incrementer, then the adder) and drops the
            # architecture attribute. OFF by default (project convention).
            *(["--lower-carry-in-adds=enable=true"]
              if S["syn.adders.carry_in"] else []),
            # CIRCT_FLOW_BARREL_SHIFT=1: variable shifts become log2(width)
            # stages of 2:1 muxes (CombToSynth builds a mux tree over every
            # shifted copy: ~width^2 mux bits, same depth).
            *(["--lower-barrel-shifts=enable=true"]
              if S["syn.shifters.barrel"] else []),
            *([f"--set-adder-arch=arch={S['syn.adders.arch']}"]
              if S["syn.adders.arch"] != "none" else []),
            # CIRCT_FLOW_ADDER_CELLS=<min-width>: lower comb.add at or above
            # that width straight into a ripple of the library's two-output
            # half/full adder cells, which ABC's mapper CANNOT emit
            # (Mio_CollectRootsNew2 skips every pTwin cell), so a ripple ABC
            # maps is carried partly through generic gates instead of
            # adder cells. Runs BEFORE set-adder-arch's consumer (CombToSynth)
            # ever sees the op, so the two do not fight: an add lowered here
            # is gone before the arch attribute matters. Unset = off.
            *([f"--map-adder-chains=liberty={cfg.design.lib} "
               f"enable-adder-chains=true "
               f"min-width={S['syn.adders.cells.min_width']}"
               + (f" max-width={S['syn.adders.cells.max_width']}"
                  if S["syn.adders.cells.max_width"] is not None else "")
               # CIRCT_FLOW_ADDER_CELLS_INCREMENTS=0: leave `x + 1` (and the
               # negate it comes from) to the logic mapper instead of an
               # INV + half-adder ripple.
               + (" increments=false"
                  if not S["syn.adders.cells.increments"] else "")]
              if S["syn.adders.cells.min_width"] is not None else []),
            # CIRCT_FLOW_ADDCH2_MIN/_MAX (legacy) and the scoped form
            # map_adders(form=cells): more map-adder-chains instances (ADDF/ADDH
            # ripple) for other width windows; scoping.py.
            *_sc.adder_args("cells"),
            # CIRCT_FLOW_PREFIX_ADDERS=<min-width>: every comb.add (a+b,
            # a+b+zext(c), a+b+1) at or above that width is built here as a
            # parallel-prefix network of library cells, so ABC (whose
            # scorr/dc2/&deepsyn fold a prefix adder back into a near-ripple
            # chain) maps only the logic around it. CIRCT_FLOW_PREFIX_ARCH =
            # SKLANSKEY (default) | KOGGE-STONE | HAN-CARLSON | BRENT-KUNG |
            # attr (each op's synth.test.arch); CIRCT_FLOW_PREFIX_MAX_WIDTH
            # bounds the range. OFF by default (project convention).
            *([f"--map-prefix-adders=enable-prefix-adders=true "
               f"liberty={cfg.design.lib} "
               f"min-width={S['syn.adders.prefix.min_width']} "
               f"max-width={S['syn.adders.prefix.max_width']} "
               f"arch={S['syn.adders.prefix.arch']}"]
              if S["syn.adders.prefix.min_width"] is not None else []),
            # CIRCT_FLOW_PREFIX2_ADDERS=<min-width>: a second instance of the
            # pass for wider adds (CIRCT_FLOW_PREFIX2_MAX_WIDTH, _ARCH), with
            # CIRCT_FLOW_PREFIX2_ISOLATE=1: NAND2+NOR2-only first level.
            # The legacy CIRCT_FLOW_PREFIX2_* and the scoped form
            # map_adders(form=prefix) become such instances (scoping.py).
            *_sc.adder_args("prefix"),
            # CIRCT_FLOW_SHIFT_SELECT=1: a decoded one-hot select over shifted
            # copies of one word (decode-mux-chains' output for a `case` on a
            # shift amount) becomes a radix-r AND-OR network of cells that ABC
            # cannot turn back into a switching-heavy 2:1 mux ladder.
            # CIRCT_FLOW_SHIFT_SELECT_MIN_ARMS / _RADIX tune it. OFF by default.
            *(["--map-shift-select=" + _ss.format(lib=cfg.design.lib)]
              if (_ss := shiftselect.pass_options_from(S, False))
              else []),
            "--canonicalize",
            f"--structural-mapper=liberty={cfg.design.lib}",
            "--cse",
            # CIRCT_FLOW_DP_OVERRIDES=<json>: per-op architecture overrides
            # keyed by dp-annotate ids (the PHYS-DP loop's write-back); runs
            # right after the global default stamp so it wins.
            *([f"--dp-apply-arch=json={S['syn.datapath.overrides']}"]
              if S["syn.datapath.overrides"] else []),
            # CIRCT_FLOW_DP_JSON=<path> (PHYS-DP step 1): sidecar JSON of wide
            # arithmetic ops with their launch/capture flop anchors, taken
            # BEFORE outlining so anchors are mapped-flop instances whose
            # names survive to the netlist. IR untouched.
            *([f"--dp-annotate=json={S['syn.datapath.annotate_json']}"]
              if S["syn.datapath.annotate_json"] else []),
            # CIRCT_FLOW_OUTLINE_DATAPATH=1 (PHYS-DP step 1): every wide
            # arithmetic op becomes its own residual (identity + per-op group).
            # CIRCT_FLOW_DP_IDS=<file>: outline only these dp-annotate ids
            # (the loop's critical set); without it, every wide op.
            *([("--outline-datapath-ops=ids=" + S["syn.datapath.outline_ids"])
               if S["syn.datapath.outline_ids"] else "--outline-datapath-ops"]
              if S["syn.datapath.outline"] else []),
            # CIRCT_FLOW_OUTLINE_AFTER_FLATTEN=1 (experiment, M7 re-measure):
            # defer outlining to stage 4 so one residual spans the flattened
            # design and ABC sees no module boundaries.
            # Direction 0: break the word-level false cycles sig2reg/mem2reg
            # create (every shipped feedback-cut op / shell cell on cv64a6)
            # before the outliner cuts them; CIRCT_FLOW_NARROW_WHOLE_VALUE_READS=0
            # restores the cut. Cycle-directed: modules without SCCs are untouched.
            *([] if not S["syn.cleanup.narrow_whole_value_reads"]
              else ["--narrow-whole-value-reads", "--cse"]),
            *([] if S["syn.outline_after_flatten"]
              else ["--outline-residual-logic", "--canonicalize"]),
            cfg.core_mlir,
            "-o",
            cfg.struct_mlir,
        ]
      if S["syn.retime.enable"] and S["syn.retime.verify"]:
          _retime.verify(cfg, _cmd, _run)
      _run(_cmd)
    return cfg.struct_mlir


# ---------------------------------------------------------------------------
# Stage 4: hw-flatten-modules (shell-only flatten, pre-merge).
# ---------------------------------------------------------------------------


def flatten_shell(cfg: FlowConfig) -> Path:
    print(f"[circt_flow] hw-flatten-modules (shell only, pre-merge) -> {cfg.flat_mlir}")
    _run(
        [
            cfg.circt_opt,
            "--hw-flatten-modules",
            cfg.struct_mlir,
            "-o",
            cfg.flat_mlir,
        ]
    )
    if cfg.settings["syn.outline_after_flatten"]:
        print("[circt_flow] outline-residual-logic AFTER flatten (one residual)")
        _run(
            [
                *_mapper_tool(cfg),
                "--outline-residual-logic",
                "--canonicalize",
                cfg.flat_mlir,
                "-o",
                str(cfg.flat_mlir) + ".outlined",
            ]
        )
        os.replace(str(cfg.flat_mlir) + ".outlined", cfg.flat_mlir)
    # Erase residual output ports the flattened design never reads (they
    # would become AIG primary outputs and ABC would keep their cones), then
    # canonicalize/cse the dead cones away. Default on (function-preserving by
    # construction); CIRCT_FLOW_PRUNE_RESIDUAL_OUTPUTS=0 disables.
    if cfg.settings["syn.cleanup.prune_residual_outputs"]:
        print("[circt_flow] prune-unused-residual-outputs + canonicalize/cse")
        _run(
            [
                *_mapper_tool(cfg),
                "--prune-unused-residual-outputs",
                "--canonicalize",
                "--cse",
                cfg.flat_mlir,
                "-o",
                str(cfg.flat_mlir) + ".pruned",
            ]
        )
        os.replace(str(cfg.flat_mlir) + ".pruned", cfg.flat_mlir)
    return cfg.flat_mlir


# ---------------------------------------------------------------------------
# Stage 5: merge-residual-modules + abc-bridge (the real ABC subprocess).
# ---------------------------------------------------------------------------


def _abc_bridge_opt(cfg: FlowConfig, extra: str = "") -> str:
    enable_classical_resub = "true" if cfg.enable_classical_resub else "false"
    opt = (
        f"--abc-bridge=liberty={cfg.design.lib} abc-path={cfg.abc_bin} "
        f"stubs={cfg.stubs} clock-period-ps={cfg.design.abc_target_ps} "
        f"enable-classical-resub={enable_classical_resub}"
    )
    if cfg.abc_script_file:
        opt += f" abc-script-file={cfg.abc_script_file}"
    if getattr(cfg, "abc_use_datapath", False):
        opt += " use-datapath=true"
    # CLOSED -- measured a loss. `&nf` has no drive-selection stage to spend
    # per-output slack on, and `-D 500` / `-D 350` return byte-identical
    # netlists. Do not re-test without new information.
    # CIRCT_FLOW_NF_RELAX=<n>: map with `&nf -t -R <n>` so each output's
    # required time is its own delay-optimal arrival plus n%, instead of the
    # network's global critical delay (which lets area recovery deepen every
    # non-critical cone to the critical path -- the mechanism behind a
    # long tail of needlessly deep paths). Unset = upstream behaviour.
    S = cfg.settings
    if S["syn.abc.nf_relax"] is not None:
        opt += f" nf-relax-per-output={S['syn.abc.nf_relax']}"
    # &deepsyn is bounded by -J steps without improvement (option
    # deepsyn-no-improve, default 3; CIRCT_FLOW_DEEPSYN_J=<n>): deterministic,
    # the result depends on the input and the seed only. There is NO
    # wall-clock limit by default. CIRCT_FLOW_DEEPSYN_SEC=<n> adds `-T n`, a
    # WALL-CLOCK limit per chain (opt-in; a loaded machine then gives another
    # netlist) -- kept to reproduce old measurements. The work is PER ABC RUN
    # (per partition), so it must be scaled when the partition count
    # changes: comparing partition counts without scaling compares
    # optimisation budgets, not partitioning.
    if S["syn.abc.deepsyn_no_improve"] is not None:
        opt += f" deepsyn-no-improve={S['syn.abc.deepsyn_no_improve']}"
    if S["syn.abc.deepsyn_time_sec"] is not None:
        opt += f" deepsyn-time-sec={S['syn.abc.deepsyn_time_sec']}"
    if getattr(cfg, "abc_read_lib_args", None):
        # pass-option values cannot contain spaces (MLIR splits on them)
        opt += f" read-lib-args={str(cfg.abc_read_lib_args).strip().replace(' ', ',')}"
    if cfg.abc_save_mapped_dir:
        opt += f" save-mapped-dir={cfg.abc_save_mapped_dir}"
    if getattr(cfg, "abc_save_aig_dir", None):
        opt += f" save-aig-dir={cfg.abc_save_aig_dir}"
    if cfg.abc_use_mapped_dir:
        opt += f" use-mapped-dir={cfg.abc_use_mapped_dir}"
        if getattr(cfg, "abc_use_mapped_if_present", False):
            opt += " use-mapped-if-present=true"
    if cfg.skip_unmappable:
        opt += " skip-unmappable=true"
    return opt + (f" {extra}" if extra else "")


def _remove_identity_buffers_opt(cfg: FlowConfig) -> str:
    """remove-identity-buffers pass option string; off when the harness
    asked to keep its own buffers (abc_keep_buffers)."""
    opt = f"--remove-identity-buffers=liberty={cfg.design.lib}"
    if getattr(cfg, "abc_keep_buffers", False):
        opt += " enable-identity-buffer-removal=false"
    return opt


def _specialize_mux_arms_opts(cfg: FlowConfig) -> list[str]:
    """CIRCT_FLOW_SPECIALIZE_MUX_ARMS=1: rewrite each mux arm (and each i1
    AND/OR input) under the value its select (siblings) must have for it to
    be observed. Removes the path-predicate false dependences
    llhd-remove-control-flow leaves in always_comb FSMs: in a CVA6 with an
    hpdcache, load_unit's data_req/translation_req_o on data_gnt closed a
    501-node false combinational loop through the hpdcache arbiter; with the
    pass cva6 has 0 SCCs, div op_a depth 179 -> 127 AIG levels, csr instret
    158 -> 108, and the bit-level graph is 3% smaller. Function-preserving
    by construction. Runs on the residual logic right before merging."""
    if not cfg.settings["syn.cleanup.specialize_mux_arms"]:
        return []
    return ["--specialize-mux-arms=enable=true", "--canonicalize", "--cse"]


def _select_prefix_or_opts(cfg: FlowConfig) -> list[str]:
    """CIRCT_FLOW_SELECT_PREFIX_OR=1: collapse pass-through mux select chains
    into prefix ORs (select-chain-prefix-or). In a systolic array whose PEs
    forward a value combinationally, each PE's select is computed from the
    previous PE's mux, so the chain grows by a few cells per PE along the
    row. The rewrite makes each select p_0 | q_0 | ... | q_{k-1}. The chain
    crosses PE instances, so it needs the merged residual's self-fed ports
    internalised (the knob turns internalize-self-fed-ports on);
    single-partition path only. Function-preserving by construction. Runs
    after the last aggregate lowering, and lowers again because canonicalize
    can re-fold aggregate constants."""
    if not cfg.settings["syn.mux.select_prefix_or"]:
        return []
    return ["--select-chain-prefix-or=enable=true", "--canonicalize", "--cse",
            "--hw-aggregate-to-comb"]


def _map_once_refusals(cfg: FlowConfig, n: int) -> None:
    """Called when map_once is about to map `n` module(s) by themselves. What acts on a GROUP before it is mapped, or
    names its files per group, does not reach such a module: refused, not ignored. So are pipeline edits and pass
    hooks of the stage (its commands depend on the design and are not the planned ones)."""
    S = cfg.settings
    clash = [o for o in ("syn.cleanup.specialize_mux_arms", "syn.cleanup.narrow_mux",
                         "syn.abc.partition.group_scripts", "syn.abc.partition.isolate_substr") if S[o]]
    clash += [f"the mapper's {o}" for o, v in (("use-mapped-dir", cfg.abc_use_mapped_dir),
                                                ("save-mapped-dir", cfg.abc_save_mapped_dir),
                                                ("save-aig-dir", getattr(cfg, "abc_save_aig_dir", None))) if v]
    if clash:
        raise ValueError(f"syn.abc.partition.map_once: {n} module(s) would be mapped by themselves, where "
                         f"{', '.join(clash)} does not act; turn one of them off")
    if RUNNER is not None:
        raise ValueError("syn.abc.partition.map_once cannot be combined with pipeline edits or pass hooks of the "
                         "mapping stage: its commands depend on the design and are not the planned ones")


def _check_map_once_options(cfg: FlowConfig) -> None:
    """An option of the map_once family that could not act is refused, not ignored."""
    S = cfg.settings
    once, cache, verify = (S["syn.abc.partition.map_once"], S["syn.abc.partition.map_cache"],
                           S["syn.abc.partition.map_cache_verify"])
    if once and cfg.partitions < 2:
        raise ValueError("syn.abc.partition.map_once acts in the partitioned mapping only (partitions >= 2)")
    if cache and not once:
        raise ValueError("syn.abc.partition.map_cache needs syn.abc.partition.map_once (the cache holds modules mapped "
                         "by themselves)")
    if verify and not cache:
        raise ValueError("syn.abc.partition.map_cache_verify needs syn.abc.partition.map_cache")


def merge_and_map(cfg: FlowConfig) -> Path:
    _check_map_once_options(cfg)
    if cfg.partitions > 1:
        return _merge_and_map_partitioned(cfg)
    print(
        "[circt_flow] merge-residual-modules + abc-bridge + "
        f"remove-identity-buffers -> {cfg.mapped_mlir}"
    )
    merge_opt = "--merge-residual-modules"
    _mopts = []
    if cfg.skip_unmappable:
        _mopts.append("skip-unmappable=true")
    # CLOSED -- measured within noise. The TLB residual ports turned out not
    # to be severed PO/PI pairs.
    # CIRCT_FLOW_INTERNALIZE_SELF_FED=1 internalises merged-instance inputs
    # that are driven by that same instance's outputs. Without it, 2,934 of
    # ibex's 5,139 residual input bits (57%) arrive as a severed (PO, PI) pair,
    # so the AIG ABC and emap optimise has that combinational path CUT -- no
    # structural hashing, no common-divisor extraction, no cut can span it.
    S = cfg.settings
    if (S["syn.abc.internalize_self_fed"]
            or S["syn.mux.select_prefix_or"]):
        _mopts.append("internalize-self-fed-ports=true")
    # CIRCT_FLOW_FREE_DEAD_OUTPUTS=1 constant-drives merged-instance outputs
    # with no consumer. Recorded as a net loss (an emap win, a finished-
    # netlist loss) -- but that finished-netlist number came from a P&R
    # harness that was not yet deterministic, so it was never separable from
    # noise. Re-testable now; still OFF by default until it is re-measured
    # deterministically.
    if S["syn.abc.free_dead_outputs"]:
        _mopts.append("free-dead-output-ports=true")
    if _mopts:
        merge_opt += "=" + " ".join(_mopts)
    _run(
        [
            *_mapper_tool(cfg),
            *_specialize_mux_arms_opts(cfg),
            merge_opt,
            "--canonicalize",
            # A third aggregate lowering, AFTER the canonicalize: struct-
            # typed RESET VALUES keep hw.aggregate_constant alive through
            # the register stages (a firreg operand is not a comb use), and
            # canonicalize itself re-folds constant struct fields back into
            # aggregate_constant -- so this must be the LAST thing before
            # the bridge, where convert-comb-to-synth refuses aggregates.
            # Idempotent and cheap at this stage (no LLHD regions remain).
            "--hw-aggregate-to-comb",
            *_select_prefix_or_opts(cfg),
            # CIRCT_FLOW_NARROW_MUX=1: see the partitioned path below for
            # what this is and why. Same placement -- immediately before the
            # bridge, which is what bit-blasts the word-level mux.
            *(["--narrow-mux-to-differing-bits=enable-narrow-mux=true",
               "--canonicalize", "--cse"]
              if S["syn.cleanup.narrow_mux"] else []),
            _abc_bridge_opt(cfg),
            f"--map-shell-logic=liberty={cfg.design.lib}",
            _remove_identity_buffers_opt(cfg),
            # CIRCT_FLOW_MAX_FANOUT=<N> caps net fanout with a balanced
            # buffer tree. MUST come after remove-identity-buffers, which
            # would delete the buffers this inserts. Measured 2026-09-07:
            # the worst net carried hundreds of loads, and OpenROAD pays for
            # those trees at placement.
            *([f"--limit-fanout=liberty={cfg.design.lib} "
               f"enable-limit-fanout=true "
               f"max-fanout={S['syn.fanout.max']}"]
              if S["syn.fanout.max"] is not None else []),
            cfg.flat_mlir,
            "-o",
            cfg.mapped_mlir,
        ]
    )
    return cfg.mapped_mlir


def _merge_and_map_partitioned(cfg: FlowConfig) -> Path:
    """Split the residual logic into `cfg.partitions` groups, map each in its
    own ABC process over a pool, then splice the results back.

    Worth being explicit that this changes the netlist: ABC optimises each
    group in isolation, so the result is NOT the same as the monolithic path
    (on ibex the partitioned netlist measured slightly larger). It exists
    because one whole-design ABC call stops being practical on large designs
    -- OpenC910's merged residual logic is a 6.2M-AND-gate AIGER, ~187x
    ibex's.
    """
    from . import abc_partition as ap

    k = cfg.partitions
    workdir = cfg.partition_workdir
    workdir.mkdir(parents=True, exist_ok=True)
    grouped = workdir / "grouped.mlir"

    print(f"[circt_flow] merge-residual-modules x{k} (partitioned) -> {grouped}")
    # CIRCT_FLOW_GROUP_BY_DEPTH=1: group residual modules by intrinsic AIG
    # depth instead of alphabetically (see depth_groups.py). &nf relaxes every
    # cone of a partition to the partition's critical delay, so on a large
    # SoC the alphabetical split put cva6's serdiv beside an interrupt
    # controller's long priority chain and rippled the divider's adder into
    # the design's worst path. Produces the group-map consumed below.
    S = cfg.settings
    # syn.abc.partition.map_once: the residual modules instantiated more than
    # once are mapped once each, by themselves, and kept out of the groups
    # (map_once.py). `flat` is what the grouping below reads.
    flat = cfg.flat_mlir
    shared_parts = {}
    if S["syn.abc.partition.map_once"]:
        from . import map_once
        EXECUTED.append(["(map_once)", f"min-instances={S['syn.abc.partition.map_once_min_instances']}",
                         f"cache={S['syn.abc.partition.map_cache']}",
                         f"cache-verify={S['syn.abc.partition.map_cache_verify']}"])
        # (a command-line recording without tools has no flat IR: nothing is shared then)
        text = Path(cfg.flat_mlir).read_text() if Path(cfg.flat_mlir).is_file() else ""
        # the report of this stage run only (an earlier run's would otherwise stay when nothing is cached now)
        (workdir / "once" / "cache_report.json").unlink(missing_ok=True)
        blocks = ap.module_blocks(text)
        shared = map_once.shared_modules(text, blocks, int(S["syn.abc.partition.map_once_min_instances"]))
        if shared:
            _map_once_refusals(cfg, len(shared))
            once = workdir / "once"
            EXECUTED.append(["(per shared module)", str(cfg.circt_abc_opt), _abc_bridge_opt(cfg),
                             *[f"target={n}" for n in shared]])
            shared_parts = map_once.map_shared(cfg, text, blocks, shared, once, _abc_bridge_opt(cfg))
            flat = once / "flat_without_shared.mlir"
            flat.write_text(map_once.hide(text, blocks, sorted(shared_parts)))
    group_map = S["syn.abc.partition.group_map"]
    if S["syn.abc.partition.group_by_depth"] and not group_map:
        group_map = str(workdir / "depth_group_map.json")
        _run([sys.executable, str(Path(__file__).with_name("depth_groups.py")),
              str(flat), str(k), group_map,
              "--opt", str(cfg.circt_abc_opt),
              "--report", str(workdir / "depth_groups.tsv"),
              # the adder architecture the script used to read from the
              # environment; given only when an option source set it
              *(["--adder-arch", S["syn.adders.arch"]]
                if S.is_set("syn.adders.arch") else [])])
    merge_args = []
    for i in range(k):
        opt = f"--merge-residual-modules=group-count={k} group-index={i}"
        # CIRCT_FLOW_ISOLATE_SUBSTR=<substr>: modules containing it (the
        # outlined datapath ops, "_dp") go to the LAST group alone (PHYS-DP)
        if S["syn.abc.partition.isolate_substr"]:
            opt += f" isolate-substr={S['syn.abc.partition.isolate_substr']}"
            if S["syn.abc.partition.isolate_each"]:
                opt += " isolate-each=true"
        # CIRCT_FLOW_GROUP_MAP=<json {module: group index}>: pin the
        # non-isolated modules to the baseline grouping (netlist reuse stays
        # valid when isolated groups are added beyond the baseline count)
        if group_map:
            opt += f" group-map={group_map}"
        if cfg.skip_unmappable:
            opt += " skip-unmappable=true"
        merge_args.append(opt)
    # CIRCT_FLOW_NARROW_MUX=1: narrow a wide comb.mux to the bits where its
    # arms actually differ, BEFORE abc-bridge bit-blasts it. convert-comb-to-
    # synth keeps synth.aig.and_inv at the word level, so a 1087-bit mux that
    # sets one bit (the scoreboard's read-modify-write write port) costs
    # 4*1087 AIG nodes; the exporter's structural hashing cannot recover it,
    # and ABC then spends the group's whole budget proving it away. cv32a60x
    # group g30 measured 68,254 -> 19,497 AIGER ANDs, ABC `cec`-equivalent.
    # OFF by default (project convention for a new lever).
    _run([*_mapper_tool(cfg), "--mlir-disable-threading",
          *_specialize_mux_arms_opts(cfg), *merge_args,
          "--canonicalize", "--hw-aggregate-to-comb",
          *(["--narrow-mux-to-differing-bits=enable-narrow-mux=true",
             "--canonicalize", "--cse"]
            if S["syn.cleanup.narrow_mux"] else []),
          flat, "-o", grouped])

    # (`text` is empty when the commands are only being planned: no flat IR, and a grouped file found then is an
    # earlier run's)
    if S["syn.abc.partition.map_once"] and text and Path(grouped).is_file():
        from . import map_once
        # What the grouping left unmerged is mapped by itself: the pass does nothing with a group that has a single
        # instantiation site, and with the shared modules out of the groups that is easy to arrive at. Such a module
        # was neither merged nor blackboxed, so a failure here stops the stage (also with skip-unmappable).
        gtext = Path(grouped).read_text()
        gblocks = ap.module_blocks(gtext)
        left = map_once.left_unmerged(gtext, gblocks, ap.GROUP_PREFIX)
        if left:
            _map_once_refusals(cfg, len(left))
            EXECUTED.append(["(per module left unmerged)", str(cfg.circt_abc_opt), _abc_bridge_opt(cfg),
                             *[f"target={n}" for n in left]])
            # the modules mapped above are extern declarations in this text: they are not cells, and are left out of
            # what the mapper is given
            got = map_once.map_shared(cfg, gtext, gblocks, left, workdir / "once", _abc_bridge_opt(cfg), alone=True,
                                      leave_out=sorted(shared_parts), earlier_report=bool(shared_parts))
            bad = [n for n in left if n not in got]
            if bad:
                raise RuntimeError(f"map_once: {', '.join(bad)}: left unmerged by the grouping and the mapper fails on it by "
                                   "itself; it would reach the netlist unmapped (see its log under partitions/once; "
                                   "syn.abc.partition.map_once can be turned off for this design)")
            shared_parts.update(got)
            gtext = map_once.hide(gtext, gblocks, left)
            Path(grouped).write_text(gtext)
        if shared_parts and not ap.group_names(gtext):
            # no group: nothing was left for ABC here; the grouping command's whole-design passes have run
            print("[circt_flow] map_once: no group left to map")
            return _finish_partitioned(cfg, grouped, shared_parts)

    print(f"[circt_flow] abc-bridge on {k} partitions, pool={cfg.abc_pool_size}")
    # CIRCT_FLOW_GROUP_SCRIPTS=<json {group: abc script file}>: per-group ABC
    # body override (PHYS-DP: the depth-preserving body for groups holding a
    # timing-critical datapath op); other groups keep the default body.
    per_group = {}
    if S["syn.abc.partition.group_scripts"]:
        import json as _json
        per_group = {g: f"abc-script-file={f}" for g, f in
                     _json.load(open(S["syn.abc.partition.group_scripts"])).items()}
        print(f"[circt_flow] per-group ABC scripts for {len(per_group)} group(s)")
    EXECUTED.append(["(per group)", str(cfg.circt_abc_opt), _abc_bridge_opt(cfg),
                     *[f"{g}: {x}" for g, x in sorted(per_group.items())]])
    results = ap.map_groups(grouped, workdir / "parts", str(cfg.circt_abc_opt),
                            _abc_bridge_opt(cfg), cfg.abc_pool_size,
                            per_group_extra=per_group)
    ok = [r for r in results if r.returncode == 0]
    total = sum(r.seconds for r in results)
    slowest = max(results, key=lambda r: r.seconds)
    print(f"[circt_flow]   {len(ok)}/{len(results)} groups mapped; "
          f"{total/60:.0f} min of ABC work, slowest {slowest.name} "
          f"({slowest.seconds:.0f}s)")

    spliced = workdir / "spliced.mlir"
    ap.combine(grouped, results, spliced)

    return _finish_partitioned(cfg, spliced, shared_parts)


def _finish_partitioned(cfg: FlowConfig, spliced: Path, shared_parts: dict) -> Path:
    """The whole-design passes after the groups are mapped; with
    syn.abc.partition.map_once also puts the modules mapped once back."""
    # map-shell-logic + remove-identity-buffers still run over the whole
    # design, exactly as in the monolithic path -- neither is
    # partition-sensitive. map-shell-logic maps the outliner's feedback-cut
    # leftovers (real mux/or logic on CVA6) to cells so the exported netlist
    # is 100% cells + wiring (OpenSTA rejects operator expressions).
    print(f"[circt_flow] map-shell-logic + remove-identity-buffers -> "
          f"{cfg.mapped_mlir}")
    _run([*_mapper_tool(cfg), "--canonicalize",
          f"--map-shell-logic=liberty={cfg.design.lib}",
          _remove_identity_buffers_opt(cfg),
          spliced, "-o", cfg.mapped_mlir])
    if shared_parts:
        from . import abc_partition as ap
        from . import map_once
        mapped = Path(cfg.mapped_mlir)
        pre = Path(str(mapped) + ".once_pre.mlir")
        pre.write_text(map_once.put_back(mapped.read_text(), shared_parts, ap.module_blocks, ap._EXTERN_RE))
        print(f"[circt_flow] map_once: {len(shared_parts)} mapped module(s) put back + remove-identity-buffers -> {mapped}")
        _run([*_mapper_tool(cfg), "--canonicalize", _remove_identity_buffers_opt(cfg), pre, "-o", mapped])
    return cfg.mapped_mlir


# ---------------------------------------------------------------------------
# Stage 6: final hw-flatten-modules + export-verilog -> the netlist that
# other tooling (the ORFS stage, the LEC scripts) depends on at
# exactly `1_synth/<top>.v`.
# ---------------------------------------------------------------------------


def export_netlist(cfg: FlowConfig) -> Path:
    cfg.synth_dir.mkdir(parents=True, exist_ok=True)
    print(f"[circt_flow] hw-flatten-modules + export-verilog -> {cfg.netlist}")
    src = cfg.mapped_mlir
    if cfg.settings["syn.outline_after_flatten"]:
        # outline-after-flatten leaves one public `<top>_residual` module,
        # which hw-flatten-modules keeps; make it private so the netlist is
        # flat (the fanout stage, sv2v and OpenSTA's flat view need one
        # module).
        import re
        text = Path(cfg.mapped_mlir).read_text()
        text = re.sub(r"hw\.module @(%s_residual)\(" % re.escape(
            cfg.design.top_module), r"hw.module private @\1(", text)
        src = Path(str(cfg.mapped_mlir) + ".private")
        src.write_text(text)
    _run(
        [
            cfg.circt_opt,
            src,
            "--hw-flatten-modules",
            "--export-verilog",
            "-o",
            "/dev/null",
        ],
        stdout=cfg.netlist,
    )
    print(f"[circt_flow] done: {cfg.netlist}")
    # CIRCT_FLOW_POST_MAP_SWEEP=1: bit-level dead-logic sweep of the mapped
    # netlist (post_map_sweep.py). Every register pass above runs before
    # ABC, so logic whose outputs only go unused after mapping survives;
    # on a large SoC that was a large share of the flops. OFF by default
    # until it has been measured on the cv32a60x/cv64a6 arms.
    # CIRCT_FLOW_SWEEP_STUBS adds blackbox stub files (macros) for the Yosys
    # read.
    if cfg.settings["syn.post_map_sweep.enable"]:
        post_map_sweep(cfg)
    return cfg.netlist


def post_map_sweep(cfg: FlowConfig) -> Path:
    swept = Path(str(cfg.netlist) + ".swept")
    cmd = [sys.executable, str(cfg.root / "scripts" / "circt_flow" / "post_map_sweep.py"),
           str(cfg.netlist), cfg.design.top_module, str(swept)]
    for lib in cfg.design.synth_lib_tt:
        cmd += ["--liberty", str(lib)]
    for stub in filter(None, (cfg.settings["syn.post_map_sweep.stubs"] or "").split(",")):
        cmd += ["--stubs", stub]
    _run(cmd)
    os.replace(swept, cfg.netlist)
    return cfg.netlist


# ---------------------------------------------------------------------------
# Stage 7 (optional): OpenSTA-compatibility post-processing via sv2v
# (struct-flatten) + stripping the `wire` keyword from port declarations.
# Skipped (with a warning, matching the bash script) if the sv2v Docker
# image is not present locally.
# ---------------------------------------------------------------------------

_WIRE_PORT_RE = re.compile(r"^(\s*)(input|output|inout) wire ", re.MULTILINE)
_DECL_INIT_RE = re.compile(r"^(\s*)wire(\s+\[[^\]]+\])?\s+(\S+)\s*=\s*(.+;)\s*$", re.MULTILINE)


def _docker_image_present(image: str) -> bool:
    if shutil.which("docker") is None:
        return False
    result = subprocess.run(
        ["docker", "image", "inspect", image],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return result.returncode == 0


def opensta_compat_netlist(cfg: FlowConfig) -> Path | None:
    # SV2V=<binary> runs sv2v directly (the circt-abc image sets it);
    # otherwise it runs from cfg.sv2v_docker_image.
    sv2v = os.environ.get("SV2V")
    if sv2v:
        print(f"[circt_flow] sv2v struct-flatten -> {cfg.sv2v_out}")
        _run([sv2v, f"--write={cfg.sv2v_out}", cfg.synth_dir / cfg.netlist.name])
    elif not _docker_image_present(cfg.sv2v_docker_image):
        print(
            f"[circt_flow] WARNING: docker image '{cfg.sv2v_docker_image}' not "
            f"found -- skipping OpenSTA-compat netlist ({cfg.openroad_netlist} "
            f"not produced). Build/pull it, or set SV2V_DOCKER_IMAGE / pass "
            f"sv2v_docker_image=, to enable this step."
        )
        return None
    else:
        print(f"[circt_flow] sv2v struct-flatten -> {cfg.sv2v_out}")
        synth_dir_abs = cfg.synth_dir.resolve()
        _run(
            [
                "docker",
                "run",
                "--rm",
                "-v",
                f"{synth_dir_abs}:{synth_dir_abs}",
                "--entrypoint",
                "sv2v",
                cfg.sv2v_docker_image,
                f"--write={cfg.sv2v_out}",
                str(synth_dir_abs / cfg.netlist.name),
            ]
        )

    print(f"[circt_flow] strip 'wire' from port decls -> {cfg.openroad_netlist}")
    text = cfg.sv2v_out.read_text()
    stripped = _WIRE_PORT_RE.sub(r"\1\2 ", text)
    # OpenSTA's reader mis-parses `wire [N:0] x = {...};` (declaration with
    # initializer) as a scalar assign (STA-0203) and drops it, leaving the net
    # undriven; a separate assign is aliased correctly. Split them.
    stripped, n_split = _DECL_INIT_RE.subn(
        lambda m: f"{m.group(1)}wire{m.group(2) or ''} {m.group(3)};\n{m.group(1)}assign {m.group(3)} = {m.group(4)}", stripped)
    print(f"[circt_flow] split {n_split} initialized wire declarations into decl + assign")
    cfg.openroad_netlist.write_text(stripped)
    print(f"[circt_flow] OpenSTA-compatible netlist -> {cfg.openroad_netlist}")
    from . import orfs_pnr as _pnr
    warn = _pnr.untied_constants_warning(stripped, cfg.design.tie)
    if warn:
        print(f"[circt_flow] {warn}")
    return cfg.openroad_netlist


# ---------------------------------------------------------------------------
# Stage 8 (opt-in, `--pnr`): place and route on stock ORFS.
# ---------------------------------------------------------------------------


def orfs_pnr(cfg: FlowConfig) -> Path:
    """Run circt_flow.orfs_pnr on the OpenSTA-compatible netlist, configured
    by the flow.yaml's `pnr:` section, on the tech pack's own ORFS platform
    if it has one (`pnr.orfs_platform_dir`), or hand the netlist to the
    pack's own P&R command (`pnr.command`, pack_pnr below), also through
    the closure ladder (`pnr.ladder`). Returns <out>/pnr/pnr_metrics.json.

    A pack command gets the pack's own P&R options as `--settings FILE`
    (pack_command: the profile's pnr.settings_defaults and a session's
    values, cfg.design.pack_settings). Without a pack command, values in
    cfg.design.pack_settings are refused (never dropped)."""
    from . import orfs_pnr as pnr_mod

    p = cfg.design.pnr
    if not p:
        raise FileNotFoundError(
            "--pnr needs a `pnr:` section in the flow.yaml (platform, "
            "clock_port, ...)")
    if not cfg.openroad_netlist.exists():
        raise FileNotFoundError(
            f"{cfg.openroad_netlist} was not produced (the sv2v step needs "
            "its docker image); ORFS reads that netlist, not the raw one")
    given = getattr(cfg.design, "pack_settings", None) or {}
    if given and "command" not in cfg.design.pack_pnr:
        raise ValueError(
            f"pack P&R option(s) {', '.join(sorted(given))} need the tech pack's own P&R "
            f"command (pnr.command); this run uses ORFS")
    if p.get("ladder"):
        from . import ladder as ladder_mod
        if "command" not in cfg.design.pack_pnr and (
                p.get("placement_check")
                or cfg.design.pack_pnr.get("placement_check")):
            # The ORFS backend of the ladder runs no finishing step, so the
            # check would not run on the rungs: refused, not ignored.
            raise ValueError(
                "pnr.placement_check with pnr.ladder on the ORFS stage: the "
                "closure ladder does not run the check on ORFS rungs; drop "
                "one of the two (a pack's own P&R command runs it per rung)")
        return ladder_mod.run_flow(cfg)
    if "command" in cfg.design.pack_pnr:
        return pack_pnr(cfg)
    argv = orfs_argv(cfg, p, cfg.pnr_dir)
    from . import pnr_recipe
    ropts = pnr_recipe.parse(p, cfg.design.pack_pnr)
    print(f"[circt_flow] ORFS P&R -> {cfg.pnr_dir}")
    rc = pnr_mod.main(argv)
    if rc != 0:
        raise subprocess.CalledProcessError(rc, ["orfs_pnr", *argv])
    if ropts.get("placement_check"):
        _placement_guard(ropts["placement_check"], cfg.pnr_dir.resolve(), [],
                         cfg.pnr_dir / "pnr_metrics.json")
    return cfg.pnr_dir / "pnr_metrics.json"


def ladder_hooks():
    """The steps this flow adds around the closure ladder's P&R runs
    (ladder.LadderHooks): for a pack's own P&R command, which environment
    variables the laddered `pnr:` key controls (each rung has its own: left
    out of the placement's plan) and the content hashes of the files the
    recipe's environment values name (in the placement's manifest)."""
    from .ladder import LadderHooks
    return LadderHooks(param_env_names=_ladder_param_env_names,
                       hash_env_value=_ladder_hash_env_value)


_VALUE_OPTIONS = {
    "--top", "--platform", "--clock-port", "--clock-period", "--clock-latency",
    "--utilization", "--place-density", "--set", "--tie-hi", "--tie-lo",
    "--dont-use", "--cts-buffer", "--cts-cluster-size",
    "--cts-cluster-diameter", "--hold-margin", "--setup-margin", "--sdc",
    "--platform-dir", "--wire-rc", "--input-delay-min"}


def _equals_form(argv: list) -> list:
    """Every option value as `--option=value`: argparse reads a separate value
    that starts with `-` (a negative margin, -1e-05, a flag such as
    -no_insertion_delay) as another option. The two positionals stay first."""
    out, i = list(argv[:2]), 2
    while i < len(argv):
        a = argv[i]
        if a in _VALUE_OPTIONS and i + 1 < len(argv):
            out.append(f"{a}={argv[i + 1]}")
            i += 2
        else:
            out.append(a)
            i += 1
    return out


def orfs_argv(cfg: FlowConfig, p: dict, out: Path) -> list:
    """The orfs_pnr command line for the flow config's `pnr:` section p
    (the closure ladder passes a copy with one key changed), run directory
    out."""
    argv = [str(Path(cfg.openroad_netlist).resolve()), str(Path(out).resolve()),
            "--top", cfg.design.top_module,
            "--platform", str(p.get("platform", "asap7")),
            "--clock-port", str(p["clock_port"]),
            "--clock-period", str(p.get("clock_period",
                                        cfg.design.clock_period_ps)),
            "--clock-latency", str(p.get("clock_latency", 0))]
    if "utilization" in p:
        argv += ["--utilization", str(p["utilization"])]
    if "place_density" in p:
        argv += ["--place-density", str(p["place_density"])]
    for k, v in (p.get("set") or {}).items():
        argv += ["--set", f"{k}={v}"]
    # `pnr.tie_hi` / `pnr.tie_lo` (CELL:PIN) replace the pack's tie cells,
    # for a platform that carries only another flavour's (ASAP7_USE_VT).
    tie = {"hi": p.get("tie_hi", (cfg.design.tie or {}).get("hi")),
           "lo": p.get("tie_lo", (cfg.design.tie or {}).get("lo"))}
    if tie["hi"] and tie["lo"]:
        argv += ["--tie-hi", tie["hi"], "--tie-lo", tie["lo"]]
    # `pnr.vt_swap: false` keeps OpenROAD's repair_timing from swapping Vt
    # flavours; `pnr.dont_use` (cell-name globs) keeps the resizer off cells.
    if not p.get("vt_swap", True):
        argv += ["--no-vt-swap"]
    for pat in p.get("dont_use") or []:
        argv += ["--dont-use", str(pat)]
    # Clock tree and repair controls. The pack's `pnr:` may declare its own
    # clock buffers (`cts_buffers`, the only place cell names live); a
    # flow.yaml value wins over the pack's.
    def pick(key):
        return p[key] if key in p else cfg.design.pack_pnr.get(key)
    for cell in pick("cts_buffers") or []:
        argv += ["--cts-buffer", str(cell)]
    for key, flag in (("cts_cluster_size", "--cts-cluster-size"),
                      ("cts_cluster_diameter", "--cts-cluster-diameter"),
                      ("hold_margin", "--hold-margin"),
                      ("setup_margin", "--setup-margin")):
        if pick(key) is not None:
            argv += [flag, str(pick(key))]
    for arg in pick("cts_args") or []:
        # `=` form: argparse reads a separate value that starts with `-` as
        # an option (the usual value, -no_insertion_delay, does)
        argv += [f"--cts-arg={arg}"]
    # Opt-in SDC edits (pnr_recipe.py): a given SDC file, and a minimum
    # input delay appended to it.
    from . import pnr_recipe
    ropts = pnr_recipe.parse(p, cfg.design.pack_pnr)
    # Options only a pack's own P&R command implements are refused here, so
    # a configured key is never silently ignored.
    pack_only = sorted(k for k in ropts if k in pnr_recipe.PACK_COMMAND_ONLY)
    if "spef_restore_pincap" in p:
        pack_only.append("spef_restore_pincap")
    if p.get("post_layout"):
        pack_only.append("post_layout")
    if pack_only:
        raise ValueError(
            "pnr." + ", pnr.".join(pack_only) + ": needs a tech pack's own P&R "
            "command (pnr.command, doc/techpacks.md); the ORFS stage does not "
            "implement it. For post-layout recovery on an ORFS result run "
            "`python3 -m circt_flow.postlayout` on its netlist and SPEF "
            "(doc/postlayout.md).")
    if "sdc_file" in ropts:
        argv += ["--sdc", str(_recipe_sdc_path(cfg, ropts["sdc_file"]))]
    if "input_delay_min" in ropts:
        argv += ["--input-delay-min", str(ropts["input_delay_min"])]
    if "orfs_platform_dir" in cfg.design.pack_pnr:
        argv += ["--platform-dir",
                 str(Path(cfg.design.pack_pnr["orfs_platform_dir"]).resolve())]
    # The pack's wire RC at the setup corner replaces the platform's
    # setRC.tcl (wire_rc.py); an inline (public pack) entry is written out.
    rc = getattr(cfg.design, "wire_rc", None)
    entry = rc.at(cfg.design.wire_rc_setup) if rc is not None else None
    if entry is not None:
        from . import wire_rc as wire_rc_mod
        src = entry.path if entry.path is not None else \
            wire_rc_mod.write_openroad_tcl(
                entry, Path(out).resolve() / "wire_rc_inline.tcl")
        argv += ["--wire-rc", str(Path(src).resolve())]
    return _equals_form(argv)


class PlacementFailed(RungRejected):
    """pnr.placement_check: fail found an unlegalized placement. A closure
    ladder rejects the rung whose finishing step raises it (a
    RungRejected)."""


def _placement_guard(mode: str, out: Path, extra_logs: list,
                     metrics_path: Path, patterns: Optional[list] = None
                     ) -> None:
    """pnr.placement_check: run placement_health on the stage's logs, add
    placement_failures (final count, only when a legalization was found) and
    placement_attempts to the metrics file, print one line; `fail` raises when
    the final legalization failed. `patterns`: the pack's
    pnr.placement_logs (glob patterns relative to `out`, the logs its
    command leaves); without them placement_health's directory layouts and
    `extra_logs`. Under `fail`, patterns that match no file are an error."""
    import json

    from . import placement_health as ph

    rs = ph.runs([str(out)], patterns, [Path(f) for f in extra_logs])
    if patterns is not None and not rs:
        msg = (f"pnr.placement_logs {patterns} matched no log in {out}")
        print(f"[circt_flow] placement_check: {msg}"
              f"{' (fail)' if mode == 'fail' else ''}")
        if mode == "fail":
            raise PlacementFailed(f"pnr.placement_check: fail: {msg}")
    res = ph.check_runs(rs) if rs else None
    final = res["final_failures"] if res else None
    attempts = (sum(len(s["attempts"]) for s in res["stages"])
                if res else 0)
    m = json.loads(metrics_path.read_text()) if metrics_path.exists() else {}
    m["placement_attempts"] = attempts
    if final is not None:
        m["placement_failures"] = final
    metrics_path.write_text(json.dumps(m, indent=2, sort_keys=True) + "\n")
    if final is None:
        print(f"[circt_flow] placement_check: no legalization attempt found "
              f"in the logs{' (fail)' if mode == 'fail' else ''}")
        if mode == "fail":
            raise PlacementFailed("pnr.placement_check: fail found no "
                                  "legalization attempt in the logs")
        return
    print(f"[circt_flow] placement_check: {final} placement failure(s) in the "
          f"final legalization, {attempts} attempt(s)")
    if mode == "fail" and final > 0:
        raise PlacementFailed(f"pnr.placement_check: detailed placement left "
                              f"{final} instance(s) unlegalized")


def pick_cts_args(cfg: FlowConfig) -> list:
    """`pnr.cts_args` (the flow config's, else the pack's)."""
    p = cfg.design.pnr or {}
    return (p["cts_args"] if "cts_args" in p
            else cfg.design.pack_pnr.get("cts_args")) or []


def _recipe_sdc_path(cfg: FlowConfig, name: str) -> Path:
    """pnr.sdc_file, relative to the flow config's directory."""
    path = Path(name)
    base = getattr(cfg.design, "config_dir", None)
    if not path.is_absolute() and base is not None:
        path = Path(base) / path
    return path


def pack_command(cfg: FlowConfig, out: Path) -> tuple:
    """Write the netlist and SDC a tech pack's P&R command reads into out
    and return (argv, env): the command with its arguments, and the
    environment it runs in (the process environment plus the pack's wire RC
    variables and the recipe's). With pack P&R options to hand over (the
    profile's pnr.settings_defaults, cfg.design.pack_settings over them;
    pack_options.handover), they are written to <out>/pack_settings.json
    and the command gets `--settings <that file>` in front."""
    from . import orfs_pnr as pnr_mod

    p, top = cfg.design.pnr, cfg.design.top_module
    out = Path(out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    netlist, sdc = out / f"{top}.v", out / "constraint.sdc"
    text = cfg.openroad_netlist.read_text()
    if cfg.design.tie:
        hi, lo = (tuple(cfg.design.tie[k].split(":", 1)) for k in ("hi", "lo"))
        text, n = pnr_mod.tie_constants(text, hi, lo)
        print(f"[circt_flow] {n} constant(s) tied with {hi[0]}/{lo[0]}")
        warn = pnr_mod.untied_constants_warning(text, cfg.design.tie)
        if warn:
            print(f"[circt_flow] {warn}")
    netlist.write_text(text)
    from . import pnr_recipe
    ropts = pnr_recipe.parse(p, cfg.design.pack_pnr)
    if "sdc_file" in ropts:
        sdc.write_bytes(_recipe_sdc_path(cfg, ropts["sdc_file"]).read_bytes())
    else:
        pnr_mod.write_sdc(sdc, top, str(p["clock_port"]),
                          float(p.get("clock_period",
                                      cfg.design.clock_period_ps)),
                          float(p.get("clock_latency", 0)))
    if "input_delay_min" in ropts:
        sdc.write_text(pnr_recipe.append_input_delay_min(
            sdc.read_text(), ropts["input_delay_min"]))
    hold_libs, tt_libs = [], []
    if ropts.get("hold_corner"):
        from . import profile as profile_mod
        prof = profile_mod.load(cfg.design.profile)
        hold = (ropts["hold_corner"] if isinstance(ropts["hold_corner"], str)
                else prof.hold_corner)
        hold_libs = prof.libs_at(hold, rail=cfg.design.rail) if hold else []
        tt_libs = prof.libs_at(rail=cfg.design.rail)
    penv = pnr_recipe.env(ropts, hold_libs, tt_libs,
                          [str(a) for a in pick_cts_args(cfg)])
    from . import netlist_names
    try:
        if netlist_names.needs_rename(Path(netlist).read_text(errors="replace")):
            print("[circt_flow] WARNING: the P&R netlist has escaped identifiers "
                  "containing ':' (the SPEF name delimiter): a SPEF reader may "
                  "skip those nets; rename with circt_flow.netlist_names")
    except OSError:
        pass
    from . import pack_options
    settings_file = pack_options.write_handover(
        cfg.design.pack_root, cfg.design.pack_pnr, out,
        getattr(cfg.design, "pack_settings", None) or {}, log=print)
    cmd = [*cfg.design.pack_pnr["command"],
           *(["--settings", str(Path(settings_file).resolve())] if settings_file else []),
           "--netlist", str(netlist),
           "--sdc", str(sdc), "--top", top, "--out", str(out),
           "--pack", str(cfg.design.pack_root)]
    # The pack's wire RC: CIRCT_FLOW_WIRE_RC (setup corner) and
    # CIRCT_FLOW_WIRE_RC_<CORNER> (wire_rc.pnr_env).
    from . import wire_rc as wire_rc_mod
    env = {**os.environ, **wire_rc_mod.pnr_env(
        getattr(cfg.design, "wire_rc", None),
        getattr(cfg.design, "wire_rc_setup", None), out)}
    return cmd, {**env, **penv}


def pack_finish(cfg: FlowConfig, out: Path, rc: int, cmd: list,
                log: Optional[Path] = None) -> Path:
    """After a pack command has run (also each rung of the closure ladder):
    restore the SPEF pin caps, check the SDF exports, read pnr_metrics.json,
    add `status`, apply placement_check and post_layout, raise when the
    command failed. Returns the metrics file."""
    import json

    from . import orfs_pnr as pnr_mod
    from . import pnr_recipe

    out = Path(out).resolve()
    p = cfg.design.pnr
    ropts = pnr_recipe.parse(p, cfg.design.pack_pnr)
    log = Path(log) if log else out / "pnr.log"
    metrics_path = out / "pnr_metrics.json"
    from . import wire_rc as wire_rc_mod
    env = {**os.environ, **wire_rc_mod.pnr_env(
        getattr(cfg.design, "wire_rc", None),
        getattr(cfg.design, "wire_rc_setup", None), out)}
    if rc == 0 and ropts.get("spef_restore_pincap", True):
        # Global-route SPEFs the command exported through spef_export.tcl:
        # put back the pin-node cap OpenROAD's writer drops.
        from . import spef_pincap
        spef_pincap.restore_exports(
            out, Path(env["CIRCT_FLOW_WIRE_RC"])
            if env.get("CIRCT_FLOW_WIRE_RC") else None)
    if rc == 0:
        # An SDF with too few net-delay entries (INTERCONNECT or PORT), or
        # with nearly all of them zero, gives the nets no wire delay: say so.
        from . import sdf_tools
        for sp, r in sdf_tools.check_exports(out):
            for msg in r["failures"] + r.get("warnings", []):
                print(f"[circt_flow] WARNING: {sp.name}: {msg} (an SDF carries "
                      "wire delay only when it is written with the design's "
                      "parasitics loaded)" if not msg.startswith("could not")
                      else f"[circt_flow] WARNING: {sp.name}: {msg}")
    metrics = (json.loads(metrics_path.read_text())
               if metrics_path.exists() else {})
    unknown = sorted(k for k in set(metrics) - set(pnr_mod.METRICS) - {"status", "final"}
                     if not isinstance(metrics[k], dict))
    if unknown:
        print(f"[circt_flow] WARNING: pack P&R wrote unknown metric(s) "
              f"{', '.join(unknown)}")
    metrics["status"] = ("ok" if rc == 0 and metrics_path.exists()
                         else f"pack P&R exited {rc}" if rc
                         else "pack P&R wrote no pnr_metrics.json")
    metrics_path.write_text(json.dumps(metrics, indent=2, sort_keys=True) + "\n")
    if metrics["status"] != "ok":
        raise subprocess.CalledProcessError(rc or 1, cmd)
    if ropts.get("placement_check"):
        _placement_guard(ropts["placement_check"], out, [log], metrics_path,
                         pnr_recipe.placement_logs(cfg.design.pack_pnr))
        metrics = json.loads(metrics_path.read_text())
    # Opt-in post-layout optimisation (postlayout.py): flavour swaps on the
    # netlist the command left, timed with its SPEF and propagated clocks.
    from . import postlayout
    post = postlayout.parse_post_layout(
        (cfg.design.pnr or {}).get("post_layout", False), "pnr")
    if post.enabled and (cfg.design.pnr or {}).get("post_layout"):
        rec = postlayout.run_flow(cfg, post, out)
        if rec:
            metrics["post_layout"] = {
                "setup_ws": rec["after"]["wns"],
                "setup_tns": rec["after"]["tns"],
                "r2r_violators": rec["after"]["r2r_viol"],
                "instances_changed": rec["instances_changed"],
                "footprint_changed": len(rec["footprint_changed"])}
            # The delivered timing, what a closure ladder judges: every number
            # post-layout measures after its swaps, under the top-level
            # metric names. postlayout.MEASURE's wns/tns/hold_wns/hold_tns
            # are OpenSTA's all-endpoint worst/total slack (max, min) in the
            # same user time units and sign as the command's
            # `report_worst_slack` numbers (setup_ws, hold_ws), over the
            # corners post-layout defines: when the profile has a separate
            # hold corner that is the worst over both, so equal to or more
            # pessimistic than a command that times one corner. A number it
            # did not give, or not finite, is null: unverified, never the
            # command's own pre-post-layout number.
            def _num(v):
                return (v if isinstance(v, (int, float))
                        and not isinstance(v, bool) and math.isfinite(v)
                        else None)
            # A `final` the command wrote itself is kept, with these keys
            # over its own.
            a = rec["after"]
            own = metrics.get("final")
            metrics["final"] = {**(own if isinstance(own, dict) else {}),
                                "setup_ws": _num(a.get("wns")),
                                "setup_tns": _num(a.get("tns")),
                                "hold_ws": _num(a.get("hold_wns")),
                                "hold_tns": _num(a.get("hold_tns"))}
            metrics_path.write_text(json.dumps(metrics, indent=2,
                                               sort_keys=True) + "\n")
    return metrics_path


def _without_param(p: dict, param: str) -> dict:
    """A copy of the `pnr:` mapping with the ladder parameter absent (its
    default applies)."""
    import copy
    q = copy.deepcopy(p)
    q.pop("ladder", None)
    if param.startswith("set."):
        q["set"] = {k: v for k, v in (q.get("set") or {}).items()
                    if k != param[4:]}
    else:
        q.pop(param, None)
    return q


def _ladder_param_env_names(cfg: FlowConfig, param: str, values, d: Path) -> set:
    """The environment entries the ladder parameter controls (HOLD_MARGIN for
    hold_margin, CTS_EXTRA_ARGS for cts_args, ...): the variables of the
    command's environment whose value differs between the parameter taken out
    and any of the ladder's values (so a rung at the pack's default loses its
    entry too). The same names for every rung and the placement. The input
    files the flow writes (netlist, SDC) stay in the plan as the rung's value
    makes them: the ladder writes the rung's own last."""
    from .ladder import _with_pnr, apply_param
    envs = [pack_command(_with_pnr(cfg, _without_param(cfg.design.pnr, param)),
                         d)[1]]
    envs += [pack_command(_with_pnr(cfg, apply_param(cfg.design.pnr, param, v)),
                          d)[1] for v in values]
    names = set().union(*envs)
    return {k for k in names if len({e.get(k) for e in envs}) > 1}


def _ladder_hash_env_value(cfg: FlowConfig, name: str, value: str):
    """The recipe's environment values name files (one path, or a
    blank-separated list such as the liberty files; a relative path is the
    pack's): their content hashes (_env_file_shas)."""
    return _env_file_shas(value, Path(cfg.design.pack_root), name)


def _env_file_shas(value: str, root: Path, name: str = "?"):
    """The content hashes of the regular files an environment value names:
    the whole value as one path, else each blank-separated word that is a
    path (relative to `root`). Directories (`.`, `/`, ...) and other
    non-files are not hashed. A string for one file, a mapping for several,
    None when it names no file. A regular file that cannot be read refuses
    the ladder, naming the variable `name` and the path."""
    from .ladder import LadderError, _file_sha
    if not value:
        return None

    def sha(p):
        try:
            return _file_sha(p)
        except LadderError as e:
            raise LadderError(f"closure ladder: {name}={value!r} names {p}, "
                              f"which cannot be read for the placement's "
                              f"manifest ({e})")
    if os.path.isfile(value):
        return sha(Path(value))
    got = {}
    for w in value.split():
        q = Path(w) if os.path.isabs(w) else root / w
        if q.is_file():
            got[w] = sha(q)
    return got or None


def pack_pnr(cfg: FlowConfig) -> Path:
    """A tech pack's own P&R (`pnr.command`, doc/techpacks.md). The command
    runs from the pack directory with

        --netlist <pnr>/<top>.v --sdc <pnr>/constraint.sdc --top <top>
        --out <pnr> --pack <pack dir>

    appended. The netlist is the OpenSTA-compatible one with the profile's
    tie cells on its constants; the SDC is the one the ORFS stage writes.
    The command must write <out>/pnr_metrics.json with orfs_pnr.METRICS'
    keys (any subset); the flow adds `status`."""
    out = cfg.pnr_dir.resolve()
    cmd, env = pack_command(cfg, out)
    (out / "pnr_metrics.json").unlink(missing_ok=True)
    log = out / "pnr.log"
    print(f"[circt_flow] tech pack P&R: {cmd[0]} -> {log}")
    with open(log, "w") as fh:
        rc = subprocess.run(cmd, cwd=cfg.design.pack_root, stdout=fh,
                            stderr=subprocess.STDOUT, env=env).returncode
    return pack_finish(cfg, out, rc, cmd, log)
