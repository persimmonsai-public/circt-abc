"""The flow's option registry and resolved settings.

Every user-visible setting of the synthesis flow is declared here ONCE: its
dotted name, type, default, unit, legal range or choices, a help line, what it
binds to (a pass option of circt-abc-opt, a flow-stage parameter, a flow.yaml
key read by that section's own parser, a tech-pack `flow:` default, a P&R
setting).

Resolution (`resolve`), highest first:

    1. argument          (`--set name=value`, FlowConfig.load(settings=...))
    2. recipe            the flow.yaml: its `options:` mapping (dotted names)
                         and the keys of its sections (vt_swap:, shift_select:,
                         pnr.post_layout:, ...)
    3. techpack          the pack's `flow:` defaults (`flow.options:` dotted
                         names, `flow.<section>`)
    4. default           built in

The legacy CIRCT_FLOW_* / CIRCT_VT_* option variables (releases 11 to 13,
ranked between argument and recipe) were removed in release 14
(LEGACY_ENV_REMOVED_IN): one that is set, or a pack's `flow.env:`, is
refused with the option that replaces it (REMOVED_ENV).

Not options (left as they are, listed by `python3 -m circt_flow options
--non-options`): tool and build locations (CIRCT_ABC_OPT, CIRCT_OPT, ABC_BIN,
...), and the variables the flow itself exports to a pack's P&R command or a
ladder rung (INTERFACE_VARS).
"""
from __future__ import annotations

import difflib
import json
import os
import re
import sys
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, Mapping, Optional, Tuple

# ---------------------------------------------------------------- schedule

# The first public release with the registry is release 11. Legacy variables
# were accepted with a warning in releases 11 to 13 and are refused from
# release 14 on (release 13 kept them one release longer than first planned).
FIRST_RELEASE_WITH_REGISTRY = 11
LEGACY_ENV_REMOVED_IN = 14
# The repository's current (last published) public release. The release
# procedure bumps it with every public release (doc/options.md, "Release
# procedure"); tests/test_options.py fails once it reaches
# LEGACY_ENV_REMOVED_IN while any option still has a legacy variable.
CURRENT_RELEASE = 16

LEGACY_PREFIXES = ("CIRCT_FLOW_", "CIRCT_VT_")

# The legacy environment variables of releases 11 to 13 and the options that
# replaced them, with how a value was read (_legacy_value). From release 14
# on, a set variable is refused naming its option (check_environment); the
# table also serves migration (legacy_to_settings, `options --legacy`).
REMOVED_ENV: Dict[str, Tuple[Tuple[str, ...], str]] = {
    'CIRCT_FLOW_ADDCH2_MAX': (('syn.adders.cells2.max_width',), 'value'),
    'CIRCT_FLOW_ADDCH2_MIN': (('syn.adders.cells2.min_width',), 'value'),
    'CIRCT_FLOW_ADDER_ARCH': (('syn.adders.arch',), 'value'),
    'CIRCT_FLOW_ADDER_CELLS': (('syn.adders.cells.min_width',), 'value'),
    'CIRCT_FLOW_ADDER_CELLS_INCREMENTS': (('syn.adders.cells.increments',), 'on1'),
    'CIRCT_FLOW_ADDER_CELLS_MAX': (('syn.adders.cells.max_width',), 'value'),
    'CIRCT_FLOW_ADD_CARRY_IN': (('syn.adders.carry_in',), 'on1'),
    'CIRCT_FLOW_BARREL_SHIFT': (('syn.shifters.barrel',), 'on1'),
    'CIRCT_FLOW_CG_BITLEVEL': (('syn.clock_gating.bit_level',), 'on1'),
    'CIRCT_FLOW_CG_SELECT_DC': (('syn.clock_gating.select_dont_care',), 'on1'),
    'CIRCT_FLOW_DATA_GATE': (('syn.clock_gating.data_gate',), 'value'),
    'CIRCT_FLOW_DEAD_OUTPUT_BITS': (('syn.cleanup.dead_output_bits',), 'on1'),
    'CIRCT_FLOW_DEDUP_REGISTERS': (('syn.cleanup.dedup_registers',), 'on1'),
    'CIRCT_FLOW_DEEPSYN_J': (('syn.abc.deepsyn_no_improve',), 'value'),
    'CIRCT_FLOW_DEEPSYN_SEC': (('syn.abc.deepsyn_time_sec',), 'value'),
    'CIRCT_FLOW_DP_IDS': (('syn.datapath.outline_ids',), 'value'),
    'CIRCT_FLOW_DP_JSON': (('syn.datapath.annotate_json',), 'value'),
    'CIRCT_FLOW_DP_OVERRIDES': (('syn.datapath.overrides',), 'value'),
    'CIRCT_FLOW_FREE_DEAD_OUTPUTS': (('syn.abc.free_dead_outputs',), 'on1'),
    'CIRCT_FLOW_GROUP_BY_DEPTH': (('syn.abc.partition.group_by_depth',), 'on1'),
    'CIRCT_FLOW_GROUP_MAP': (('syn.abc.partition.group_map',), 'value'),
    'CIRCT_FLOW_GROUP_SCRIPTS': (('syn.abc.partition.group_scripts',), 'value'),
    'CIRCT_FLOW_INTERNALIZE_SELF_FED': (('syn.abc.internalize_self_fed',), 'on1'),
    'CIRCT_FLOW_ISOLATE_EACH': (('syn.abc.partition.isolate_each',), 'on1'),
    'CIRCT_FLOW_ISOLATE_SUBSTR': (('syn.abc.partition.isolate_substr',), 'value'),
    'CIRCT_FLOW_LADDER_CANCEL': (('run.ladder.cancel',), 'value'),
    'CIRCT_FLOW_LADDER_SUBMIT': (('run.ladder.submit',), 'value'),
    'CIRCT_FLOW_LOCALIZE_RMW': (('syn.cleanup.localize_rmw',), 'on1'),
    'CIRCT_FLOW_MAX_FANOUT': (('syn.fanout.max',), 'value'),
    'CIRCT_FLOW_MUL_CELLS': (('syn.multipliers.cells',), 'on1'),
    'CIRCT_FLOW_MUL_CELLS_CELL_STAGES': (('syn.multipliers.cell_stages',), 'value'),
    'CIRCT_FLOW_MUL_CELLS_FLATTEN': (('syn.multipliers.flatten_adds',), 'on1'),
    'CIRCT_FLOW_MUL_CELLS_FLATTEN_GATED': (('syn.multipliers.flatten_gated',), 'on1'),
    'CIRCT_FLOW_MUL_CELLS_GATES': (('syn.multipliers.gate_compressors',), 'on1'),
    'CIRCT_FLOW_MUL_CELLS_MAPFINAL': (('syn.multipliers.map_final_adder',), 'on1'),
    'CIRCT_FLOW_MUL_CELLS_MAPFINAL_MINW': (('syn.multipliers.map_final_min_width',), 'value'),
    'CIRCT_FLOW_MUL_CELLS_MERGE': (('syn.multipliers.merge_adds',), 'on1'),
    'CIRCT_FLOW_MUL_CELLS_MIN_WIDTH': (('syn.multipliers.min_width',), 'value'),
    'CIRCT_FLOW_MUL_CELLS_NANDPP': (('syn.multipliers.nand_pp',), 'on1'),
    'CIRCT_FLOW_MUL_CELLS_PREFIX': (('syn.multipliers.prefix_final_adder',), 'on1'),
    'CIRCT_FLOW_MUL_CELLS_TREE': (('syn.multipliers.tree',), 'value'),
    'CIRCT_FLOW_NARROW_EXT_MUL': (('syn.cleanup.narrow_ext_mul',), 'on1'),
    'CIRCT_FLOW_NARROW_MUX': (('syn.cleanup.narrow_mux',), 'on1'),
    'CIRCT_FLOW_NARROW_SPARSE_SHIFT': (('syn.cleanup.narrow_sparse_shift',), 'on1'),
    'CIRCT_FLOW_NARROW_WHOLE_VALUE_READS': (('syn.cleanup.narrow_whole_value_reads',), 'on1'),
    'CIRCT_FLOW_NCRB_AGGREGATES': (('syn.cleanup.ncrb_aggregates',), 'on1'),
    'CIRCT_FLOW_NCRB_MULTI_INSTANCE': (('syn.cleanup.ncrb_multi_instance',), 'on1'),
    'CIRCT_FLOW_NCRB_UNRESET_HOLDS': (('syn.cleanup.ncrb_unreset_holds',), 'on1'),
    'CIRCT_FLOW_NF_RELAX': (('syn.abc.nf_relax',), 'value'),
    'CIRCT_FLOW_NO_CLOCK_GATING': (('syn.clock_gating.enable',), 'invert'),
    'CIRCT_FLOW_OUTLINE_AFTER_FLATTEN': (('syn.outline_after_flatten',), 'on1'),
    'CIRCT_FLOW_OUTLINE_DATAPATH': (('syn.datapath.outline',), 'on1'),
    'CIRCT_FLOW_POST_MAP_SWEEP': (('syn.post_map_sweep.enable',), 'on1'),
    'CIRCT_FLOW_PREFIX2_ADDERS': (('syn.adders.prefix2.min_width',), 'value'),
    'CIRCT_FLOW_PREFIX2_ARCH': (('syn.adders.prefix2.arch',), 'value'),
    'CIRCT_FLOW_PREFIX2_BOUNDARY': (('syn.adders.prefix2.boundary',), 'value'),
    'CIRCT_FLOW_PREFIX2_ISOLATE': (('syn.adders.prefix2.isolate_inputs',), 'on1'),
    'CIRCT_FLOW_PREFIX2_MAX_WIDTH': (('syn.adders.prefix2.max_width',), 'value'),
    'CIRCT_FLOW_PREFIX_ADDERS': (('syn.adders.prefix.min_width',), 'value'),
    'CIRCT_FLOW_PREFIX_ARCH': (('syn.adders.prefix.arch',), 'value'),
    'CIRCT_FLOW_PREFIX_MAX_WIDTH': (('syn.adders.prefix.max_width',), 'value'),
    'CIRCT_FLOW_PRIORITY_DECODE': (('syn.mux.priority_decode',), 'on1'),
    'CIRCT_FLOW_PRIORITY_MIN_WIDTH': (('syn.mux.priority_min_width',), 'value'),
    'CIRCT_FLOW_PRUNE_ANY_MODULE': (('syn.cleanup.prune_any_module',), 'on1'),
    'CIRCT_FLOW_PRUNE_CONST_OUTPUTS': (('syn.cleanup.prune_const_outputs',), 'on1'),
    'CIRCT_FLOW_PRUNE_OUTPUT_FIELDS': (('syn.cleanup.prune_output_fields',), 'on1'),
    'CIRCT_FLOW_PRUNE_RESIDUAL_OUTPUTS': (('syn.cleanup.prune_residual_outputs',), 'on1'),
    'CIRCT_FLOW_RCP_SEQUENTIAL': (('syn.cleanup.rcp_sequential',), 'on1'),
    'CIRCT_FLOW_SELECT_PREFIX_OR': (('syn.mux.select_prefix_or',), 'on1'),
    'CIRCT_FLOW_SHIFT_SELECT': (('syn.shifters.late',), 'on1_or'),
    'CIRCT_FLOW_SHIFT_SELECT_DIRECT': (('syn.shifters.direct_decode',), 'on1_or'),
    'CIRCT_FLOW_SHIFT_SELECT_DONTCARE': (('syn.shifters.default_dont_care',), 'on1_or'),
    'CIRCT_FLOW_SHIFT_SELECT_DUPFO': (('syn.shifters.select_dup_fanout',), 'value'),
    'CIRCT_FLOW_SHIFT_SELECT_EARLY': (('syn.shifters.early',), 'on1_or'),
    'CIRCT_FLOW_SHIFT_SELECT_L2ALIGNED': (('syn.shifters.l2_range_aligned',), 'on1_or'),
    'CIRCT_FLOW_SHIFT_SELECT_L2COMPOSE': (('syn.shifters.l2_range_compose',), 'on1_or'),
    'CIRCT_FLOW_SHIFT_SELECT_L2GATE': (('syn.shifters.l2_range_gate',), 'value'),
    'CIRCT_FLOW_SHIFT_SELECT_MAXFO': (('syn.shifters.select_max_fanout',), 'value'),
    'CIRCT_FLOW_SHIFT_SELECT_MIN_ARMS': (('syn.shifters.min_arms',), 'value'),
    'CIRCT_FLOW_SHIFT_SELECT_RADIX': (('syn.shifters.radix',), 'value'),
    'CIRCT_FLOW_SHIFT_SELECT_RECIPES': (('syn.shifters.recipes',), 'value'),
    'CIRCT_FLOW_SHIFT_SELECT_WIDE': (('syn.shifters.wide',), 'value'),
    'CIRCT_FLOW_SLOW_CELL_RATIO': (('syn.library.slow_cell_ratio',), 'value'),
    'CIRCT_FLOW_SPECIALIZE_INPUTS': (('syn.cleanup.specialize_inputs',), 'on1'),
    'CIRCT_FLOW_SPECIALIZE_MUX_ARMS': (('syn.cleanup.specialize_mux_arms',), 'on1'),
    'CIRCT_FLOW_SWEEP_STUBS': (('syn.post_map_sweep.stubs',), 'value'),
    'CIRCT_VT_FLOP_CAP': (('syn.vt_swap.flop_cap', 'post.flop_cap'), 'value'),
}


class OptionError(ValueError):
    """An unknown, mistyped or out-of-range setting."""


# ---------------------------------------------------------------- bindings

@dataclass(frozen=True)
class PassOption:
    """A pass option of circt-abc-opt (`--<pass>=<option>=...`)."""
    pass_name: str
    option: str

    def __str__(self):
        return f"pass {self.pass_name} {self.option}"


@dataclass(frozen=True)
class PassSwitch:
    """Whether a pass (or a pass instance) runs at all."""
    pass_name: str

    def __str__(self):
        return f"runs pass {self.pass_name}"


@dataclass(frozen=True)
class StageParam:
    """A parameter of a flow stage (stages.py, config.py, ...)."""
    stage: str
    what: str

    def __str__(self):
        return f"stage {self.stage}: {self.what}"


@dataclass(frozen=True)
class YamlKey:
    """A key of a flow.yaml section, read and validated by that section's own
    parser (the dotted name is set by overlaying the key)."""
    section: Tuple[str, ...]
    key: str

    def __str__(self):
        return "flow.yaml " + ".".join((*self.section, self.key))


@dataclass(frozen=True)
class PackKey:
    """A tech pack's `flow:` default (profile.FLOW_DEFAULTS)."""
    key: str

    def __str__(self):
        return f"pack flow.{self.key}"


@dataclass(frozen=True)
class PnrSetting:
    """A setting of the P&R recipe."""
    name: str

    def __str__(self):
        return f"P&R {self.name}"


# ---------------------------------------------------------------- options

@dataclass(frozen=True)
class Option:
    name: str
    type: str                       # bool int float str path choice object
    default: Any = None             # None: unset (the binding is not emitted)
    help: str = ""
    unit: str = ""
    range: Optional[Tuple[Optional[float], Optional[float]]] = None
    choices: Tuple[str, ...] = ()
    binds: Tuple[Any, ...] = ()
    # a pack option's own legacy variables (pack_options.py; the pack's
    # command reads them). circt-abc's own were removed in release 14:
    # REMOVED_ENV.
    legacy_env: Tuple[str, ...] = ()
    experimental: bool = False
    note: str = ""
    # False: recorded from the tech pack only (pack provenance); --set and a
    # flow.yaml options: entry are refused
    settable: bool = True
    # a yaml-bound option written into its flow.yaml section (default: the
    # untyped section keys); typed flow options are read from the settings
    overlay: Optional[bool] = None
    # options that must be set for this one to have an effect (documented,
    # and used by the test that every setting is applied)
    requires: Tuple[Tuple[str, Any], ...] = ()
    # a legacy variable set to "" is a value (passed on as given), not unset
    empty_is_value: bool = False
    # a regular expression the whole text of a str/path value must match
    # (pack options; flow options use _PATTERNS below)
    pattern: Optional[str] = None

    @property
    def overlaid(self) -> bool:
        return self.type == "object" if self.overlay is None else self.overlay

    def parse(self, raw, where: str):
        """`raw` (a recipe value, an argument string, or a legacy text) as this
        option's type; OptionError when it does not fit."""
        t = self.type
        if raw is None:
            return None
        if t == "object":
            return raw
        if t == "bool":
            if isinstance(raw, bool):
                return raw
            if isinstance(raw, str) and raw.strip().lower() in (
                    "1", "true", "yes", "on"):
                return True
            if isinstance(raw, str) and raw.strip().lower() in (
                    "0", "false", "no", "off"):
                return False
            raise OptionError(f"{where}: {self.name} must be true or false, "
                              f"got {raw!r}")
        if t in ("int", "float"):
            if isinstance(raw, bool):
                raise OptionError(f"{where}: {self.name} must be "
                                  f"{'an integer' if t == 'int' else 'a number'}"
                                  f", got {raw!r}")
            try:
                if t == "int":
                    v = int(str(raw).strip())
                elif isinstance(raw, int) or (isinstance(raw, str) and
                                              re.fullmatch(r"\s*-?\d+\s*", raw)):
                    # an integral number keeps its written form (40, not
                    # 40.0): a P&R key is passed on as text
                    v = int(str(raw).strip())
                else:
                    v = float(raw)
            except (TypeError, ValueError):
                raise OptionError(f"{where}: {self.name} must be "
                                  f"{'an integer' if t == 'int' else 'a number'}"
                                  f", got {raw!r}") from None
            if t == "float" and v != v:
                raise OptionError(f"{where}: {self.name} is not a number")
            if self.range:
                lo, hi = self.range
                if (lo is not None and v < lo) or (hi is not None and v > hi):
                    raise OptionError(
                        f"{where}: {self.name}={v} is outside "
                        f"[{'' if lo is None else lo}, {'' if hi is None else hi}]"
                        + (f" {self.unit}" if self.unit else ""))
            return v
        if t == "choice":
            v = str(raw).strip() if not isinstance(raw, bool) else None
            if v not in self.choices:
                near = difflib.get_close_matches(str(raw), self.choices, 3, 0.5)
                raise OptionError(
                    f"{where}: {self.name}={raw!r} is not one of "
                    f"{', '.join(self.choices)}"
                    + (f" (did you mean {', '.join(near)}?)" if near else ""))
            return v
        if t in ("str", "path"):
            if isinstance(raw, (dict, list, bool)):
                raise OptionError(f"{where}: {self.name} must be a string, "
                                  f"got {raw!r}")
            v = str(raw)
            if self.choices and v not in self.choices:
                raise OptionError(f"{where}: {self.name}={v!r} is not one of "
                                  f"{', '.join(self.choices)}")
            if self.name in _PATTERNS and v and not _PATTERNS[self.name].match(v):
                raise OptionError(f"{where}: {self.name}={v!r} does not match "
                                  f"{_PATTERNS[self.name].pattern}")
            if self.pattern and not (v == "" and self.empty_is_value) \
                    and not re.fullmatch(self.pattern, v):
                raise OptionError(f"{where}: {self.name}={v!r} does not match "
                                  f"{self.pattern}")
            return v
        raise AssertionError(t)


def _legacy_value(o: "Option", mode: str, text: str, var: str):
    """The value a removed variable's text stood for (legacy_to_settings);
    None when it left the lower sources alone (empty, or "0" of an on1_or
    flag). Modes: "value" (parsed by type), "on1" (bool: "1" on, "0" off),
    "invert" (bool: "1" means False), "on1_or" (bool: "1" on, "0" unset)."""
    where = f"legacy variable {var}"
    if text == "":
        return "" if o.empty_is_value else None
    if o.type in ("int", "float", "bool", "choice") and text != text.strip():
        raise OptionError(f"{where}={text!r}: leading or trailing blank "
                          f"(attribute {o.name})")
    if o.type == "int" and re.match(r"^-?0\d", text):
        raise OptionError(f"{where}={text!r}: leading zero (attribute "
                          f"{o.name})")
    if mode in ("on1", "invert", "on1_or"):
        if text not in ("0", "1"):
            raise OptionError(f"{where}={text!r}: must be 1 or 0 "
                              f"(attribute {o.name})")
        on = text == "1"
        if mode == "invert":
            return not on
        if mode == "on1_or" and not on:
            return None
        return on
    return o.parse(text, where)


_PATTERNS = {
    # [module/]reg@lo-hi[@zero|xor], comma separated (data-gate-enables)
    "syn.clock_gating.data_gate": re.compile(
        r"^\s*(?:[^,@/\s]+/)?[^,@/\s]+@\d+-\d+(?:@(?:zero|xor))?"
        r"(?:\s*,\s*(?:[^,@/\s]+/)?[^,@/\s]+@\d+-\d+(?:@(?:zero|xor))?)*\s*$"),
}

ARCHS = ("SKLANSKEY", "SKLANSKY", "KOGGE-STONE", "HAN-CARLSON", "BRENT-KUNG", "attr")

# The variables the flow exports to a pack's P&R command or a closure-ladder
# rung (and the pack's command reads); they are not options. A user may preset
# CIRCT_FLOW_WIRE_RC for a pack without wire_rc: (pack_command forwards the
# environment). Prefixes end with "_".
INTERFACE_VARS = {
    "CIRCT_FLOW_WIRE_RC": "setup corner's wire RC Tcl, exported to a pack's P&R command (wire_rc.pnr_env)",
    "CIRCT_FLOW_WIRE_RC_": "per-corner wire RC Tcl (CIRCT_FLOW_WIRE_RC_<CORNER>), exported",
    "CIRCT_FLOW_RUNG_DIR": "closure ladder: the rung's directory, exported to the rung's command",
    "CIRCT_FLOW_RUNG_INDEX": "closure ladder: the rung's index, exported",
    "CIRCT_FLOW_LADDER_PARAM": "closure ladder: the parameter, exported",
    "CIRCT_FLOW_LADDER_VALUE": "closure ladder: the rung's value (JSON), exported",
    "CIRCT_FLOW_LADDER_RUNG": "closure ladder: the rung's index (pack command), exported",
    "CIRCT_FLOW_OUT": "closure ladder: the flow's output directory, exported",
    "CIRCT_FLOW_PNR_METRICS": "closure ladder: the rung's pnr_metrics.json, exported",
    "CIRCT_FLOW_PACK_SETTINGS": "closure ladder: the rung's pack_settings.json (when pack options are handed over), exported to accept.command",
    "CIRCT_FLOW_START_AT": "closure ladder: stage a rung starts at (pack command), exported",
    "CIRCT_FLOW_START_FROM": "closure ladder: placement directory a rung restarts from, exported",
    "CIRCT_FLOW_STOP_AFTER": "closure ladder: stage the shared placement stops after, exported",
}

# Tool, build and run-location variables: not options, left as environment
# variables. Listed for the record.
NON_OPTION_ENV = {
    "CIRCT_ABC_OPT": "circt-abc-opt binary", "CIRCT_OPT": "circt-opt binary",
    "CIRCT_VERILOG": "circt-verilog binary", "ABC_BIN": "ABC binary",
    "SV2V": "sv2v binary", "SV2V_DOCKER_IMAGE": "sv2v image",
    "OPENSTA": "local OpenSTA binary", "ORFS_HOME": "local ORFS checkout",
    "ORFS_IMAGE": "ORFS image", "YOSYS": "yosys (tests)",
    "CIRCT_ABC_CACHE": "cache directory", "XDG_CACHE_HOME": "cache base",
    "CIRCT_ABC_TECH_PATH": "tech pack search path",
    "CIRCT_ABC_PROVENANCE": "liberty provenance check mode",
    "CIRCT_ABC_ALLOW_REPO_OUT": "allow a private pack's run inside the repo",
    "ENABLE_CLASSICAL_RESUB": "abc-bridge resub (config.py; has a CLI flag and a pack default)",
    "ABC_PARTITIONS": "--partitions default (config.py; has a CLI flag and a pack default)",
    "ABC_POOL_SIZE": "--abc-pool-size default (config.py)",
    "LIBPINS_LIBS": "design/libpins.py instrument",
    "PYTHONPATH": "", "HOME": "",
}


def _o(name, type, default=None, help="", **kw) -> Option:
    if "legacy_env" in kw and isinstance(kw["legacy_env"], str):
        kw["legacy_env"] = (kw["legacy_env"],)
    if "binds" in kw and not isinstance(kw["binds"], tuple):
        kw["binds"] = (kw["binds"],)
    return Option(name, type, default, help, **kw)


def _flag(name, pass_name, option, help, default=False, **kw):
    """A boolean pass option."""
    return _o(name, "bool", default, help,
              binds=PassOption(pass_name, option) if option else PassSwitch(pass_name),
              **kw)


_E = "CIRCT_FLOW_"

OPTIONS: Tuple[Option, ...] = (
    # ---------------- syn.cleanup: design-level liveness and constants
    _flag("syn.cleanup.prune_any_module",
          "prune-unused-residual-outputs", "any-module",
          "erase output ports no instance reads, iterated 3x (stage 3)"),
    _flag("syn.cleanup.prune_const_outputs",
          "prune-unused-residual-outputs", "propagate-constant-outputs",
          "also substitute instance results whose callee output is a literal (turns the prune loop on)"),
    _flag("syn.cleanup.prune_output_fields",
          "prune-unused-residual-outputs", "prune-unused-output-fields",
          "split struct outputs into the fields some instance extracts (turns the prune loop on)"),
    _flag("syn.cleanup.prune_residual_outputs",
          "prune-unused-residual-outputs", None,
          "erase residual outputs the flattened design never reads (stage 4)", default=True),
    _flag("syn.cleanup.specialize_inputs",
          "specialize-constant-module-inputs", "enable-specialize-constant-inputs",
          "module inputs every instance ties to the same literal become that literal (design-level)"),
    _flag("syn.cleanup.rcp_sequential",
          "propagate-register-constants", "mutual-fixpoint",
          "early propagate-register-constants plus fold-unknown-ops / mutual-fixpoint / absorbing-operands"),
    _flag("syn.cleanup.ncrb_multi_instance",
          "narrow-constant-register-bits", "cross-multi-instance",
          "narrow-constant-register-bits: module inputs resolve to the meet over all instances"),
    _flag("syn.cleanup.ncrb_aggregates",
          "narrow-constant-register-bits", "cross-aggregates",
          "narrow-constant-register-bits: evaluate struct/array values as packed known bits"),
    _flag("syn.cleanup.ncrb_unreset_holds",
          "narrow-constant-register-bits", "fold-unreset-holds",
          "X-OPTIMISTIC: hypothesise reset-less registers as zero"),
    _flag("syn.cleanup.dead_output_bits",
          "narrow-dead-output-bits", None,
          "zero output-port bits no instance reads (design-level); with it precise-bitcast", default=True),
    _flag("syn.cleanup.dedup_registers",
          "dedup-registers", "enable-register-dedup",
          "merge register replicas (costs timing)"),
    # ---------------- syn.retime: register retiming (retime.py)
    _o("syn.retime.enable", "bool", False,
       "move registers through bit-blasted logic to balance logic depth (Leiserson-Saxe), "
       "before register-mapper; changes the netlist's registers",
       binds=PassSwitch("retime-registers")),
    _o("syn.retime.modules", "str", None,
       "modules to retime, comma separated (default: the modules nothing instantiates); "
       "each is flattened and bit-blasted first",
       binds=PassOption("retime-registers", "modules")),
    _o("syn.retime.mode", "str", "target",
       "target: the clock period (falling back to the shortest when it cannot be met); "
       "min_period: the shortest period whatever the clock",
       choices=("target", "min_period"), binds=PassOption("retime-registers", "mode")),
    _o("syn.retime.target_ps", "float", None,
       "period to retime for (default design.clock_period_ps)", unit="ps",
       range=(0, None), binds=PassOption("retime-registers", "target-ps")),
    _o("syn.retime.node_delay_ps", "float", None,
       "delay of one and-inverter level (default: the library's NAND2 at fanout 3 x retime.LEVEL_FACTOR)",
       unit="ps", range=(0, None), binds=PassOption("retime-registers", "node-delay-ps")),
    _o("syn.retime.level_factor", "float", None,
       "mapped delay of one and-inverter level over the library NAND2 at fanout 3, for the default "
       "syn.retime.node_delay_ps (default retime.LEVEL_FACTOR; a tech pack calibrates it)",
       range=(0, None)),
    _o("syn.retime.typed_factor", "float", None,
       "delay_model typed: mapped delay over the model's library-cell delays, for the default per-type "
       "and fanout delays (default retime.TYPED_FACTOR; a tech pack calibrates it)",
       range=(0, None)),
    _o("syn.retime.delay_model", "str", "levels",
       "levels: unit and-inverter levels of syn.retime.node_delay_ps (XOR/MUX = 2); typed: "
       "per-node delays in ps by node type (AND, XOR, MUX) plus a fanout term per extra load, "
       "from the library's fastest AND/XOR/MUX cells x retime.TYPED_FACTOR unless set below",
       choices=("levels", "typed"), binds=PassOption("retime-registers", "delay-model")),
    _o("syn.retime.and_delay_ps", "float", None,
       "delay_model typed: a two-input AND node at one load (default: the library's)",
       unit="ps", range=(0, None), binds=PassOption("retime-registers", "and-delay-ps")),
    _o("syn.retime.xor_delay_ps", "float", None,
       "delay_model typed: a two-input XOR node at one load (default: the library's)",
       unit="ps", range=(0, None), binds=PassOption("retime-registers", "xor-delay-ps")),
    _o("syn.retime.mux_delay_ps", "float", None,
       "delay_model typed: a 2:1 MUX node at one load (default: the library's)",
       unit="ps", range=(0, None), binds=PassOption("retime-registers", "mux-delay-ps")),
    _o("syn.retime.fanout_delay_ps", "float", None,
       "delay_model typed: extra delay per load beyond the first on the net a node or register "
       "drives (default: the library AND cell's slope)",
       unit="ps", range=(0, None), binds=PassOption("retime-registers", "fanout-delay-ps")),
    _o("syn.retime.fanout_limit", "int", 0,
       "delay_model typed: loads per driver before a buffer tree is assumed (the fanout term "
       "then grows with the tree depth); 0: linear in the load count (an unbuffered netlist)",
       range=(0, None), binds=PassOption("retime-registers", "fanout-limit")),
    _o("syn.retime.rounds", "int", 1,
       "passes over the register classes: each class is retimed with the others fixed, so a "
       "later round re-balances a class against where the others moved (several pipeline ranks "
       "in different classes, e.g. a clock-gated input register and free-running stages)",
       range=(1, None), binds=PassOption("retime-registers", "rounds")),
    _o("syn.retime.input_arrival_ps", "float", 0.0,
       "arrival of every input port of a retimed module, ps after the clock edge (the logic outside "
       "that drives it): paths from a port start there, so the first registers sit nearer the inputs",
       unit="ps", range=(0, None), binds=PassOption("retime-registers", "input-arrival-ps")),
    _o("syn.retime.input_arrivals", "str", None,
       "per-port arrivals, comma separated regex=ps (searched in the port name, first match wins; "
       "ports matching none get syn.retime.input_arrival_ps); a regex holds no spaces, commas or braces",
       unit="ps", pattern=r"\s*[^\s,{}]+=[0-9]+(\.[0-9]*)?\s*(,\s*[^\s,{}]+=[0-9]+(\.[0-9]*)?\s*)*",
       binds=PassOption("retime-registers", "input-arrivals")),
    _o("syn.retime.resets", "str", "async",
       "none: leave registers with an async reset in place; async: retime them too "
       "(reset values of backward moves are justified, else forward moves only)",
       choices=("none", "async"), binds=PassOption("retime-registers", "resets")),
    _o("syn.retime.enables", "bool", True,
       "recognise hold-mux enables (and folded sync resets) as register classes; off, "
       "an enabled register's self-loop keeps it in place",
       binds=PassOption("retime-registers", "enables")),
    _o("syn.retime.merge_enables", "bool", False,
       "retime a clock's free-running registers together with its enabled and clock-gated "
       "registers (no reset): an enabled register moved into the logic keeps its enable or "
       "gated clock (the class of its register position), so an enable-gated input stage and "
       "the free-running pipeline after it share the logic as one set of ranks; classes whose "
       "positions are ambiguous (FIFO words, registers on a loop) stay separate",
       binds=PassOption("retime-registers", "merge-enables")),
    _o("syn.retime.datapath", "bool", True,
       "lower arithmetic as compressor trees before bit-blasting",
       binds=PassOption("retime-registers", "use-datapath")),
    _o("syn.retime.max_reg_growth", "float", 0.0,
       "largest register count of a class after retiming as a multiple of before "
       "(0: no limit); a longer period is used to stay under it",
       range=(0, None), binds=PassOption("retime-registers", "max-reg-growth")),
    _o("syn.retime.min_area", "bool", False,
       "after reaching the period, move the registers to where the fewest are needed at that "
       "period (minimum-area retiming with fanout sharing): cuts land at narrow points instead "
       "of inside wide logic such as multiplier compressor trees",
       binds=PassOption("retime-registers", "min-area")),
    _o("syn.retime.min_area_window", "int", 2,
       "syn.retime.min_area: how many cycles a node's lag may move from the minimum-period "
       "retiming (larger: more freedom, a larger cut problem)",
       range=(1, 8), binds=PassOption("retime-registers", "min-area-window")),
    _o("syn.retime.min_area_rounds", "int", 100,
       "syn.retime.min_area: rounds of lazily added period constraints before giving up (the "
       "minimum-period retiming is kept then); with delay_model typed a large class can need "
       "more than the default",
       range=(1, 100000), binds=PassOption("retime-registers", "min-area-rounds")),
    _o("syn.retime.dont_touch", "str", None,
       "regex: registers whose (inlined) name matches never move",
       binds=PassOption("retime-registers", "dont-touch")),
    _o("syn.retime.verify", "bool", False,
       "prove the retimed IR sequentially equivalent to the same IR inlined and "
       "bit-blasted but not retimed (scripts/verify/seq_equiv.py with witness "
       "ports; ABC bmc + k-induction, dprove, pdr) and fail the stage otherwise",
       binds=StageParam("structural_mapping", "retime.verify")),
    _o("syn.retime.verify_clock", "str", None,
       "clock port for syn.retime.verify (default the design's clock_port, else clk)",
       binds=StageParam("structural_mapping", "retime.verify")),
    _o("syn.retime.verify_resets", "str", None,
       "reset ports asserted in the first cycle of syn.retime.verify, NAME=ACTIVE, comma separated",
       binds=StageParam("structural_mapping", "retime.verify")),
    _o("syn.retime.verify_skip", "int", None,
       "cycles syn.retime.verify does not compare (default 1 with a reset, else 0)",
       range=(0, None), binds=StageParam("structural_mapping", "retime.verify")),
    _o("syn.retime.verify_lowering", "bool", False,
       "syn.retime.verify also proves the IR before retiming equivalent to its "
       "inlined, bit-blasted form (the lowering, not the moves; arithmetic makes "
       "this SAT-hard, e.g. multipliers against compressor trees)",
       binds=StageParam("structural_mapping", "retime.verify")),
    _o("syn.retime.adder_cells", "bool", False,
       "after retiming, full adders in the bit-level logic (a sum and a carry over the same three "
       "bits) become the library's full adder cells, which ABC cannot emit (extract-adder-cells)",
       binds=PassSwitch("extract-adder-cells"), requires=(("syn.retime.enable", True),)),
    _o("syn.retime.compressor_cells", "bool", False,
       "multipliers become Booth partial products and a Dadda tree of the library's full/half adder cells "
       "before retiming (map-compressor-cells with the syn.multipliers.* settings), and the retimer "
       "moves registers across each cell as a whole, so the tree stays cells",
       binds=PassOption("retime-registers", "adder-cells"), requires=(("syn.retime.enable", True),)),
    _o("syn.retime.adder_arch", "choice", None,
       "prefix architecture of the carry-propagate adds the retimer's bit-blaster builds (unset: "
       "comb-to-synth's width heuristic, Kogge-Stone above 32 bits); syn.adders.arch does not reach "
       "them because retiming bit-blasts first",
       choices=("RIPPLE-CARRY", "SKLANSKEY", "BRENT-KUNG", "KOGGE-STONE"),
       binds=PassOption("retime-registers", "adder-arch"), requires=(("syn.retime.enable", True),)),
    _o("syn.retime.half_adder_cells", "bool", False,
       "with syn.retime.adder_cells: also xor2/and2 pairs as half adder cells",
       binds=PassOption("extract-adder-cells", "half-adders"),
       requires=(("syn.retime.enable", True), ("syn.retime.adder_cells", True))),
    # ---------------- syn.size: gate sizing on the unplaced netlist (size.py)
    _o("syn.size.enable", "bool", False,
       "OpenROAD repair_design + repair_timing on the unplaced mapped netlist (negligible wire RC; "
       "constants held by tie cells while it runs); the unsized netlist is kept as "
       "<top>_presize_openroad.v",
       binds=StageParam("fanout", "size.py")),
    _o("syn.size.lef", "str", None,
       "LEF files or globs, comma separated, tech LEF first (the resizer only uses cells it has "
       "a LEF master for)",
       binds=StageParam("fanout", "size.py read_lef"), requires=(("syn.size.enable", True),)),
    _o("syn.size.dont_use", "str", None,
       "cell-name patterns the sizer must not choose, besides the profile's dont_use",
       binds=StageParam("fanout", "size.py set_dont_use"), requires=(("syn.size.enable", True),)),
    _o("syn.size.sdc", "path", None,
       "SDC the sizer works against (default: the tightest mode's, as vt_swap)",
       binds=StageParam("fanout", "size.py read_sdc"), requires=(("syn.size.enable", True),)),
    _o("syn.size.repair_design", "bool", True,
       "run repair_design (slew, capacitance, fanout) before repair_timing",
       binds=StageParam("fanout", "size.py repair_design"), requires=(("syn.size.enable", True),)),
    _o("syn.size.max_fanout", "int", None,
       "set_max_fanout for repair_design (unset: the liberty limits only)",
       range=(1, None), binds=StageParam("fanout", "size.py set_max_fanout"),
       requires=(("syn.size.enable", True),)),
    _o("syn.size.repair_tns", "int", 100,
       "repair_timing -repair_tns: percent of the failing endpoints worked on (-1: no repair_timing)",
       unit="%", range=(-1, 100), binds=StageParam("fanout", "size.py repair_timing"),
       requires=(("syn.size.enable", True),)),
    _o("syn.size.max_passes", "int", 1000, "repair_timing -max_passes",
       range=(1, None), binds=StageParam("fanout", "size.py repair_timing"),
       requires=(("syn.size.enable", True),)),
    _o("syn.size.rounds", "int", 1,
       "repair_timing rounds: each further round works the endpoints still failing (one round stops at the "
       "worst endpoint it cannot improve)",
       range=(1, None), binds=StageParam("fanout", "size.py repair_timing"),
       requires=(("syn.size.enable", True),)),
    _o("syn.size.effort", "choice", None,
       "repair_timing -effort (newer OpenROAD only; unset: its default)",
       choices=("low", "medium", "high"), binds=StageParam("fanout", "size.py repair_timing"),
       requires=(("syn.size.enable", True),)),
    _o("syn.size.image", "str", None,
       "docker image OpenROAD runs in (unset: the ORFS image; empty: syn.size.openroad runs directly)",
       binds=StageParam("fanout", "size.py"), requires=(("syn.size.enable", True),),
       empty_is_value=True),
    _o("syn.size.openroad", "str", None,
       "OpenROAD binary (inside the image; unset: the ORFS install's)",
       binds=StageParam("fanout", "size.py"), requires=(("syn.size.enable", True),)),
    _flag("syn.cleanup.narrow_ext_mul",
          "narrow-extended-multiplies", "enable-narrow-extended-multiplies",
          "sign-extended multiply -> zero-extended multiply plus correction"),
    _flag("syn.cleanup.narrow_sparse_shift",
          "narrow-sparse-shifts", "enable-narrow-sparse-shifts",
          "shifts whose amount has constant bits"),
    _flag("syn.cleanup.narrow_whole_value_reads",
          "narrow-whole-value-reads", None,
          "break word-level false cycles before outlining", default=True),
    _flag("syn.cleanup.flatten_hierarchy",
          "hw-flatten-modules", None,
          "inline every private module before stage 1, so constants and dead logic across module "
          "boundaries reach the register passes (one module: no per-module reuse)"),
    _o("syn.cleanup.sweep_dead_cells", "bool", False,
       "after mapping, remove library cells whose outputs reach no live endpoint (registers ABC left "
       "unread, their clock gates and next-state logic)",
       binds=StageParam("syn_map", "sweep.py")),
    _flag("syn.cleanup.localize_rmw",
          "localize-dynamic-rmw", None,
          "per-entry lowering of dynamic-index read-modify-writes (stage 1)", default=True),
    _flag("syn.cleanup.specialize_mux_arms",
          "specialize-mux-arms", "enable",
          "rewrite mux arms under the value their select must have (before merging)"),
    _flag("syn.cleanup.narrow_mux",
          "narrow-mux-to-differing-bits", "enable-narrow-mux",
          "cut a wide mux to the bits where its arms differ (before the bridge)"),
    # ---------------- syn.mux
    _flag("syn.mux.priority_decode",
          "decode-mux-chains", "priority-decode",
          "decode non-exclusive mux chains with priority-encoded selects"),
    _o("syn.mux.priority_min_width", "int", 2,
       "with priority_decode: only data chains at least this wide", unit="bits",
       range=(1, None), binds=PassOption("decode-mux-chains", "priority-min-width")),
    _flag("syn.mux.select_prefix_or",
          "select-chain-prefix-or", "enable",
          "collapse pass-through select chains into prefix ORs (turns internalize-self-fed-ports on)"),
    # ---------------- syn.clock_gating
    _o("syn.clock_gating.enable", "bool", True,
       "clock-gate-inference gates registers (false: every register on the plain clock)",
       binds=PassOption("clock-gate-inference", "enable-clock-gating")),
    _flag("syn.clock_gating.bit_level",
          "clock-gate-inference", "bit-level-enables",
          "resolve enables per bit and split registers into same-enable parts", default=True),
    _flag("syn.clock_gating.select_dont_care",
          "clock-gate-inference", "select-dont-care",
          "rewrite each gated part's load-mux selects under its own enable"),
    _o("syn.clock_gating.data_gate", "str", None,
       "data-following clock gating of named register slices: [module/]reg@lo-hi[@zero|xor],...",
       binds=PassOption("data-gate-enables", "slices"),
       experimental=True,
       note="no sequential equivalence proof (combinationally exact; the ICG makes it a clock-gating equivalence)"),
    # ---------------- syn.multipliers (map-compressor-cells)
    _flag("syn.multipliers.cells",
          "map-compressor-cells", "enable-compressor-cells",
          "lower multiply compressor trees to two-output adder cells"),
    _o("syn.multipliers.min_width", "int", None, "multiplier width gate (pass default 16)",
       unit="bits", range=(1, None), binds=PassOption("map-compressor-cells", "min-width")),
    _flag("syn.multipliers.merge_adds",
          "map-compressor-cells", "merge-adds", "fold add(x, product) into one compress tree"),
    _flag("syn.multipliers.flatten_adds",
          "map-compressor-cells", "flatten-adds", "flatten nested adds into one compress plus one add"),
    _flag("syn.multipliers.flatten_gated",
          "map-compressor-cells", "flatten-gated",
          "with flatten_adds: also flatten mux(c, sum, 0) gating", default=True),
    _o("syn.multipliers.booth", "choice", None,
       "partial products: radix4 = the pass's own radix-4 Booth (operand with fewer significant bits "
       "encoded, sign-extension elimination, canonical signed digits for a constant); unset = CIRCT's",
       choices=("radix4",), binds=PassOption("map-compressor-cells", "booth")),
    _o("syn.multipliers.booth_min_width", "int", None,
       "with booth radix4: encoded operands narrower than this keep an AND array (pass default 8)",
       unit="bits", range=(1, None), binds=PassOption("map-compressor-cells", "booth-min-width")),
    _flag("syn.multipliers.prefix_final_adder",
          "map-compressor-cells", "prefix-final-adder", "final two-row add as a Brent-Kung prefix network of cells"),
    _flag("syn.multipliers.gate_compressors",
          "map-compressor-cells", "gate-compressors", "every full/half adder as plain logic for ABC"),
    _o("syn.multipliers.cell_stages", "int", None, "hard adder cells only in the first N reduction stages",
       range=(0, None), binds=PassOption("map-compressor-cells", "cell-stages")),
    _o("syn.multipliers.tree", "choice", None, "reduction tree shape (pass default dadda)",
       choices=("dadda", "wallace", "array"), binds=PassOption("map-compressor-cells", "tree")),
    _flag("syn.multipliers.nand_pp",
          "map-compressor-cells", "nand-pp",
          "NAND partial products, complement carried through the self-dual cells"),
    _flag("syn.multipliers.map_final_adder",
          "map-compressor-cells", "map-final-adder",
          "leave each tree's final add to ABC (map-adder-chains skips it)"),
    _o("syn.multipliers.map_final_min_width", "int", None,
       "with map_final_adder: final adds narrower than N stay adder-cell chains",
       unit="bits", range=(0, None), binds=PassOption("map-compressor-cells", "map-final-min-width")),
    # ---------------- syn.adders
    _o("syn.adders.arch", "choice", "BRENT-KUNG",
       "architecture CombToSynth uses for comb.add/icmp (none: its width heuristic)",
       choices=("RIPPLE-CARRY", "SKLANSKEY", "BRENT-KUNG", "KOGGE-STONE", "none", ""),
       binds=PassOption("set-adder-arch", "arch"),
       empty_is_value=True,
       note='"" runs set-adder-arch with an empty arch (it stamps nothing), as a set but empty '
            'CIRCT_FLOW_ADDER_ARCH did'),
    _flag("syn.adders.carry_in", "lower-carry-in-adds", "enable",
          "a + b + zext(c) as one {a,1} + {b,c} add"),
    _o("syn.adders.cells.min_width", "int", None,
       "map-adder-chains: adds at or above this width become a ripple of adder cells (unset: off)",
       unit="bits", range=(1, None), binds=PassOption("map-adder-chains", "min-width")),
    _o("syn.adders.cells.max_width", "int", None, "map-adder-chains: only adds at or below this width",
       unit="bits", range=(0, None), binds=PassOption("map-adder-chains", "max-width")),
    _flag("syn.adders.cells.increments",
          "map-adder-chains", "increments", "x + 1 as an inverter + half-adder ripple", default=True),
    _o("syn.adders.cells2.min_width", "int", None,
       "second map-adder-chains instance: minimum width (unset: off)", unit="bits",
       range=(1, None), binds=PassOption("map-adder-chains", "min-width")),
    _o("syn.adders.cells2.max_width", "int", 0,
       "second map-adder-chains instance: maximum width (0: none)", unit="bits",
       range=(0, None), binds=PassOption("map-adder-chains", "max-width")),
    _o("syn.adders.prefix.min_width", "int", None,
       "map-prefix-adders: adds at or above this width become a prefix network of cells (unset: off)",
       unit="bits", range=(1, None), binds=PassOption("map-prefix-adders", "min-width")),
    _o("syn.adders.prefix.max_width", "int", 0, "map-prefix-adders: maximum width (0: none)",
       unit="bits", range=(0, None), binds=PassOption("map-prefix-adders", "max-width")),
    _o("syn.adders.prefix.arch", "choice", "SKLANSKEY", "map-prefix-adders architecture",
       choices=ARCHS, binds=PassOption("map-prefix-adders", "arch")),
    _o("syn.adders.prefix2.min_width", "int", None,
       "second map-prefix-adders instance: minimum width (unset: off)", unit="bits",
       range=(1, None), binds=PassOption("map-prefix-adders", "min-width")),
    _o("syn.adders.prefix2.max_width", "int", 0,
       "second map-prefix-adders instance: maximum width (0: none)", unit="bits",
       range=(0, None), binds=PassOption("map-prefix-adders", "max-width")),
    _o("syn.adders.prefix2.arch", "choice", "SKLANSKEY",
       "second map-prefix-adders instance: architecture", choices=ARCHS,
       binds=PassOption("map-prefix-adders", "arch")),
    _flag("syn.adders.prefix2.isolate_inputs",
          "map-prefix-adders", "isolate-inputs",
          "second instance: first level one NAND2 + one NOR2 per operand bit"),
    _o("syn.adders.prefix2.boundary", "int", None,
       "second instance: 1 = NAND2/NOR2 g/t boundary on both operands, ABC maps the rest; 0 off",
       range=(0, 1), binds=PassOption("map-prefix-adders", "boundary")),
    # ---------------- syn.shifters
    _flag("syn.shifters.barrel", "lower-barrel-shifts", "enable",
          "variable shifts as log2(width) stages of 2:1 muxes"),
    _o("syn.shifters.early", "bool", False,
       "map-shift-select in the early position (before clock gating); flow.yaml shift_select: (early: true)",
       binds=(PassSwitch("map-shift-select"), YamlKey(("shift_select",), "early"))),
    _o("syn.shifters.late", "bool", False,
       "map-shift-select in the legacy position (after decode-mux-chains); flow.yaml shift_select: {early: false}",
       binds=(PassSwitch("map-shift-select"), YamlKey(("shift_select",), "early"))),
    _o("syn.shifters.min_arms", "int", 12, "fewest arms of a shifter the pass takes", range=(1, None),
       binds=(PassOption("map-shift-select", "min-arms"), YamlKey(("shift_select",), "min_arms"))),
    _o("syn.shifters.radix", "int", 4, "select radix", range=(1, None),
       binds=(PassOption("map-shift-select", "radix"), YamlKey(("shift_select",), "radix"))),
    _o("syn.shifters.wide", "choice", "0", "wide cells: 0 none, 1 wide-cells, 2 wide4-cells",
       choices=("0", "1", "2"), binds=(PassOption("map-shift-select", "wide4-cells"), YamlKey(("shift_select",), "wide"))),
    _o("syn.shifters.recipes", "str", "", "digit recipes (';'-separated list)",
       binds=(PassOption("map-shift-select", "recipes"), YamlKey(("shift_select",), "recipes"))),
    _o("syn.shifters.direct_decode", "bool", False, "digit selects from the raw amount bits",
       binds=(PassOption("map-shift-select", "direct-decode"),
              YamlKey(("shift_select",), "direct_decode"))),
    _o("syn.shifters.default_dont_care", "bool", False,
       "NOT EXACT, per-design assumption: unmatched amounts are don't cares",
       binds=(PassOption("map-shift-select", "default-dont-care"),
              YamlKey(("shift_select",), "default_dont_care"))),
    _o("syn.shifters.select_max_fanout", "int", None, "digit-select nets of up to N loads stay unbuffered",
       range=(1, None), binds=(PassOption("map-shift-select", "select-max-fanout"),
              YamlKey(("shift_select",), "select_max_fanout"))),
    _o("syn.shifters.l2_range_gate", "int", None,
       "level-2 nodes selected by digit AND coarse range of the last digit (N values per range)",
       range=(1, None), binds=(PassOption("map-shift-select", "l2-range-gate"),
              YamlKey(("shift_select",), "l2_range_gate"))),
    _o("syn.shifters.l2_range_aligned", "bool", False, "ranges are aligned blocks (shared range selects)",
       binds=(PassOption("map-shift-select", "l2-range-aligned"),
              YamlKey(("shift_select",), "l2_range_aligned"))),
    _o("syn.shifters.l2_range_compose", "bool", False, "gated select = digit select AND range select, shared",
       binds=(PassOption("map-shift-select", "l2-range-compose"),
              YamlKey(("shift_select",), "l2_range_compose"))),
    _o("syn.shifters.select_dup_fanout", "int", None, "at most N loads per select gate; copies instead of buffers",
       range=(1, None), binds=(PassOption("map-shift-select", "select-dup-fanout"),
              YamlKey(("shift_select",), "select_dup_fanout"))),
    _o("syn.shifters.form", "choice", "recipe",
       "network form: recipe (the mixed-radix network) or window (level before the last copied "
       "per window of shift amounts, gated by digit AND window; levels alternate polarity)",
       choices=("recipe", "window"),
       binds=(PassOption("map-shift-select", "window-form"), YamlKey(("shift_select",), "form"))),
    _o("syn.shifters.window_count", "int", None, "window form: number of windows (unset: chosen by cost)",
       range=(1, 12),
       binds=(PassOption("map-shift-select", "window-count"),
              YamlKey(("shift_select",), "window_count"))),
    _o("syn.shifters.window_copy_cost", "int", None,
       "window form: cost of a node copy in percent of one always-active load (pass default 150)",
       range=(0, 10000),
       binds=(PassOption("map-shift-select", "window-copy-cost"),
              YamlKey(("shift_select",), "window_copy_cost"))),
    _o("syn.shifters.window_clip", "bool", False,
       "window form: a copy's select covers only the amounts of its window that use the node",
       binds=(PassOption("map-shift-select", "window-clip"),
              YamlKey(("shift_select",), "window_clip"))),
    _o("syn.shifters.window_per_node", "bool", False,
       "window form: a node takes one copy over the whole amount range when its own cost prefers it",
       binds=(PassOption("map-shift-select", "window-per-node"),
              YamlKey(("shift_select",), "window_per_node"))),
    _o("syn.shifters.window_cuts", "str", None,
       "window form: explicit cuts of the amount range (comma-separated, as the window report prints them)",
       binds=(PassOption("map-shift-select", "window-cuts"),
              YamlKey(("shift_select",), "window_cuts"))),
    _o("syn.shifters.window_general", "bool", False,
       "window form: overlapping windows with their own digit phase, greedy cover of (output, block) needs",
       binds=(PassOption("map-shift-select", "window-general"),
              YamlKey(("shift_select",), "window_general"))),
    _o("syn.shifters.window_types", "str", None,
       "window form, general: explicit window types 'phase:first-last;...' in blocks",
       binds=(PassOption("map-shift-select", "window-types"),
              YamlKey(("shift_select",), "window_types"))),
    _o("syn.shifters.window_types_max", "int", None, "window form, general: most window types the search combines",
       range=(1, 3), binds=(PassOption("map-shift-select", "window-types-max"),
                            YamlKey(("shift_select",), "window_types_max"))),
    _o("syn.shifters.window_direct", "int", None,
       "window form, general: cost (percent) of taking a lower node directly under a block select; unset = off",
       range=(1, 10000), binds=(PassOption("map-shift-select", "window-direct"),
                                YamlKey(("shift_select",), "window_direct"))),
    # ---------------- syn.datapath (PHYS-DP)
    _o("syn.datapath.overrides", "path", None, "per-op architecture overrides (dp-annotate ids)",
       binds=PassOption("dp-apply-arch", "json")),
    _o("syn.datapath.annotate_json", "path", None, "sidecar JSON of wide arithmetic ops and their anchors",
       binds=PassOption("dp-annotate", "json")),
    _flag("syn.datapath.outline", "outline-datapath-ops", None,
          "every wide arithmetic op becomes its own residual"),
    _o("syn.datapath.outline_ids", "path", None, "with outline: only these dp-annotate ids",
       binds=PassOption("outline-datapath-ops", "ids")),
    # ---------------- syn.outline / abc / partition / fanout / sweep / library
    _o("syn.outline_after_flatten", "bool", False,
       "outline residual logic after flattening (one residual, ABC sees no module boundaries)",
       binds=StageParam("structural_mapping/flatten_shell/export_netlist", "outline-residual-logic position")),
    _o("syn.abc.nf_relax", "int", None, "&nf -t -R <n> per-output required time (+n%)",
       unit="%", range=(-1, None), binds=PassOption("abc-bridge", "nf-relax-per-output")),
    _o("syn.abc.deepsyn_no_improve", "int", None, "&deepsyn -J (pass default 3)", range=(1, None),
       binds=PassOption("abc-bridge", "deepsyn-no-improve")),
    _o("syn.abc.deepsyn_time_sec", "int", None, "&deepsyn -T wall-clock limit per chain (machine-load dependent)",
       unit="s", range=(0, None), binds=PassOption("abc-bridge", "deepsyn-time-sec")),
    _flag("syn.abc.internalize_self_fed", "merge-residual-modules",
          "internalize-self-fed-ports", "internalise merged-instance inputs driven by the same instance"),
    _flag("syn.abc.free_dead_outputs", "merge-residual-modules",
          "free-dead-output-ports", "constant-drive merged-instance outputs with no consumer"),
    _o("syn.abc.partition.group_map", "path", None, "JSON {module: group}: pin the grouping",
       binds=PassOption("merge-residual-modules", "group-map")),
    _o("syn.abc.partition.group_by_depth", "bool", False, "group residual modules by AIG depth (depth_groups.py)",
       binds=StageParam("merge_and_map (partitioned)", "depth_groups.py group map")),
    _o("syn.abc.partition.isolate_substr", "str", None, "modules containing this go to the last group alone",
       binds=PassOption("merge-residual-modules", "isolate-substr")),
    _flag("syn.abc.partition.isolate_each", "merge-residual-modules", "isolate-each",
          "with isolate_substr: one group per isolated module"),
    _o("syn.abc.partition.group_scripts", "path", None, "JSON {group: abc script}: per-group ABC body",
       binds=PassOption("abc-bridge", "abc-script-file")),
    _o("syn.abc.partition.map_once", "bool", False,
       "map every residual module instantiated more than once ONCE, by itself, instead of once per instance "
       "(map_once.py; changes the netlist: such a module is optimised alone)",
       binds=StageParam("merge_and_map (partitioned)", "map_once.py")),
    _o("syn.abc.partition.map_once_min_instances", "int", 2, "with map_once: the instance count from which a module is mapped once",
       range=(2, None), binds=StageParam("merge_and_map (partitioned)", "map_once.py")),
    _o("syn.abc.partition.map_cache", "path", None,
       "with map_once: a directory of mapped modules, reused when everything the mapper reads is unchanged "
       "(map_cache.py: the module, every option, the files and binaries by content, the tools' environment)",
       binds=StageParam("merge_and_map (partitioned)", "map_cache.py")),
    _o("syn.abc.partition.map_cache_verify", "bool", False, "with map_cache: map on every hit as well and stop if the bytes differ (refused without map_cache)",
       binds=StageParam("merge_and_map (partitioned)", "map_cache.py")),
    _o("syn.fanout.max", "int", None, "limit-fanout: balanced buffer trees above N loads (unset: off)",
       range=(1, None), binds=PassOption("limit-fanout", "max-fanout")),
    _o("syn.post_map_sweep.enable", "bool", False, "bit-level dead-logic sweep of the mapped netlist",
       binds=StageParam("export_netlist", "post_map_sweep.py")),
    _o("syn.post_map_sweep.stubs", "str", "", "comma list of blackbox stub files for the sweep's read",
       binds=StageParam("post_map_sweep", "--stubs")),
    _o("syn.library.dont_use_structural", "bool", False,
       "the profile's dont_use patterns also keep the structural mapping passes off those cells "
       "(circt-abc-opt --liberty-dont-use); without it only ABC's library leaves them out. A multibit "
       "register spec that would use an excluded cell is refused. A list written for ABC can leave a pass "
       "without any cell of a kind (no clock-gating cell: nothing is gated)",
       binds=StageParam("the pass commands of the stages and of run_pass", "--liberty-dont-use")),
    _o("syn.library.slow_cell_ratio", "float", None,
       "slow-cell filter: cells slower than ratio x median leave ABC's library (overrides the pack's ratio)",
       range=(0, None), binds=(StageParam("config", "abc read_lib -X"), PackKey("slow_cell_filter"))),
    # ---------------- syn.vt_swap / post: flop cap (recipe key + legacy variable)
    _o("syn.vt_swap.flop_cap", "str", "", "ladder token above which the synthesis swap never moves a flop",
       binds=YamlKey(("vt_swap",), "flop_cap"),
       note="a flop is a cell whose name contains DFF (doc/passes.md)"),
    _o("post.flop_cap", "str", "", "ladder token above which the post-layout swap never moves a flop",
       binds=YamlKey(("pnr", "post_layout"), "flop_cap")),
    # ---------------- syn.scoped: commands on selected objects (scoping.py)
    _o("syn.scoped", "object", None,
       "scoped settings: a list of {command, targets, values} (gate_register on register bit ranges "
       "[module/]reg@lo-hi, EXPERIMENTAL; map_adders on adder width windows width:lo-hi, form prefix "
       "or cells); built by s.gate_register / s.map_adders (query.py), checked against the design "
       "(a target that matches nothing is refused)",
       binds=StageParam("structural_mapping", "data-gate-enables / map-adder-chains / "
                                              "map-prefix-adders instances (scoping.py)"),
       overlay=False),
    # ---------------- run.* (mechanics)
    _o("run.ladder.submit", "str", None, "closure ladder: job submit template ({cmd} or {cmdq})",
       binds=YamlKey(("pnr", "ladder"), "submit"),
       overlay=True),
    _o("run.ladder.cancel", "str", None, "closure ladder: job cancel template ({name})",
       binds=YamlKey(("pnr", "ladder"), "cancel"),
       overlay=True),
)


# ---------------------------------------------------------------- yaml keys
# The flow.yaml sections and pack flow: keys, declared from the sections' own
# key lists. Their values are validated by the section parsers (type
# "object" here); the registry names them, records them in settings.json and
# lets `--set` / `options:` reach them by overlaying the key.

_VT_HELP = {
    "enabled": "run the synthesis Vt swap", "false_from": "ports whose paths the swap ignores",
    "paths": "paths per iteration", "max_iter": "fix iterations", "recover": "recover leakage",
    "margin_ps": "setup slack to keep (ps)", "keep_clock_cells": "leave clock gates at their flavour",
    "false_to": "endpoints the swap ignores", "fix": "sens | bulk",
    "sens_frac": "sensitivity fix fraction", "recover_order": "inst | leak",
    "ladder_cap": "ladder token the fix stops at",
    "allow_footprint_change": "allow ladder moves that change area",
    "ladder_escalate": "closing pass lifts the cap to this token",
    "close_margin_ps": "closing pass target (ps)",
    "recover_slack_ps": "recovery tries only cells with at least this setup slack (ps)",
    "recover_batch": "cells in a recovery pass's first batch",
    "recover_batch_max": "recovery batches double, while all their cells stay, up to this"}

_POST_HELP = {
    "recover_block": "off unless set; '<regex>@<ps>': after the pair recovery, cells whose instance name matches go down to "
                     "their own slack floor (ps); other cells untouched (CLI --recover-block; the "
                     "post.recover.opts token blk= is the same setting)"}
# The `pnr:` keys of the P&R recipe (pnr_recipe.py, stages.py) besides the
# ORFS stage's own (ladder._ORFS_PNR_KEYS).
_PNR_RECIPE_KEYS = (
    "clock_port", "platform", "utilization", "tie_hi", "tie_lo", "sdc_file",
    "input_delay_min", "place_density", "cts_args", "cts_skip_fanout_le",
    "cts_size_gates", "cts_gate_port_tol", "cts_flatten_root", "cts_cluster_size",
    "cts_cluster_diameter", "repair_dont_use", "hold_corner", "hold_margin",
    "setup_margin", "spef_restore_pincap", "placement_check", "post_layout")


# Section keys whose section parser is lax: typed here, so a bad value is an
# error before the section sees it (the other section keys are checked by
# their section's parser; the remaining pnr: keys by the P&R recipe).
_YAML_TYPES = {
    "syn.fanout_buffer.enabled": ("bool",), "syn.fanout_buffer.bundle_pins": ("bool",),
    "syn.fanout_buffer.port_driven": ("bool",),
    "syn.fanout_buffer.cell": ("str",), "syn.fanout_buffer.input": ("str",),
    "syn.fanout_buffer.output": ("str",), "syn.fanout_buffer.max_fanout": ("int", (1, None)),
    "syn.sta.image": ("str",), "syn.vt_swap.ladder_cap": ("str",),
    "syn.vt_swap.ladder_escalate": ("str",),
    "pnr.utilization": ("float", (0, 100)), "pnr.place_density": ("float", (0, 1)),
    "pnr.clock_period": ("float", (0, None)), "pnr.clock_latency": ("float", (None, None)),
    "pnr.clock_port": ("str",), "pnr.platform": ("str",), "pnr.tie_hi": ("str",),
    "pnr.tie_lo": ("str",), "pnr.sdc_file": ("path",),
    "post.recover.block": ("str",),
}


def _yaml_options() -> Tuple[Option, ...]:
    from . import (clockgating, fanout, modes, multibit, postlayout, sta,
                   vtswap, wire_model, slowcells, ladder, pnr_recipe)
    out = []
    taken = {o.name for o in OPTIONS}

    def add(name, sec, key, help="", **kw):
        if name in taken:
            return
        taken.add(name)
        t = _YAML_TYPES.get(name)
        if t:
            kw = {"overlay": True, **kw}
        out.append(_o(name, t[0] if t else "object", None,
                      help or f"flow.yaml {'.'.join(sec)}.{key}",
                      binds=YamlKey(tuple(sec), key),
                      **({"range": t[1]} if t and len(t) > 1 else {}), **kw))
    for k in sorted(vtswap.VT_SWAP_KEYS):
        add(f"syn.vt_swap.{k}", ("vt_swap",), k, _VT_HELP.get(k, ""))
    for k in sorted(postlayout.POST_KEYS):
        name = {"recover_opts": "post.recover.opts", "recover_swap": "post.recover.swap",
                "recover_order": "post.recover.order",
                "recover_block": "post.recover.block"}.get(k, f"post.{k}")
        add(name, ("pnr", "post_layout"), k, _POST_HELP.get(k, ""))
    for k in sorted(multibit.CFG_KEYS):
        add(f"syn.multibit.{k}", ("multibit",), k)
    for k in sorted(clockgating.KEYS):
        add(f"syn.clock_gating.{k}", ("clock_gating",), k,
            "clock-gate economy (clockgating.py)")
    for k in sorted(fanout.SPEC_KEYS):
        add(f"syn.fanout_buffer.{k}", ("fanout_buffer",), k, "pre-placement fanout buffering")
    for k in wire_model.KEYS:
        add(f"syn.wire_model.{k}", ("wire_model",), k, "pre-placement wire model")
    for k in sorted(modes.TARGET_KEYS):
        add(f"syn.mapping_target.{k}", ("mapping_target",), k, "ABC delay target calibration")
    for k in sorted(sta.STA_KEYS):
        add(f"syn.sta.{k}", ("sta",), k, "STA stage")
    for k in sorted(ladder._KEYS):
        add(f"run.ladder.{k}", ("pnr", "ladder"), k, "closure ladder")
    pnr_keys = (set(_PNR_RECIPE_KEYS) | ladder._ORFS_PNR_KEYS
                | {"clock_period", "clock_latency", "results", "command",
                   "placement_logs", "spef_restore_pincap"}) - {"post_layout"}
    for k in sorted(pnr_keys):
        ns = ("cts." + k[4:] if k.startswith("cts_") else
              "hold." + k[5:] if k.startswith("hold_") else "pnr." + k)
        add(ns, ("pnr",), k, f"pnr.{k} (P&R recipe key)",
            note="a pack's P&R command receives it")
    # whole-section switches and the pack's flow: defaults
    add("syn.shift_select", (), "shift_select",
        "shift_select: true / mapping (recorded; set syn.shifters.* instead)", settable=False)
    add("syn.multibit", (), "multibit", "multibit: (register-mapper multibit=)")
    add("syn.clock_gating", (), "clock_gating", "clock_gating: true / mapping")
    for k in ("sv2v_docker_image", "abc_script_file", "abc_read_lib_args",
              "enable_classical_resub", "partitions", "mapping_target",
              "fanout_buffer", "slow_cell_filter", "multibit", "wire_model",
              "clock_gating"):
        nm = f"flow.pack.{k}"
        if nm not in taken:
            taken.add(nm)
            out.append(_o(nm, "object", None, f"tech pack flow.{k} default (recorded; "
                          "set it in the pack, or with the flow's own key or argument)",
                          binds=PackKey(k), settable=False))
    for k in sorted(slowcells.KEYS):
        nm = f"syn.library.slow_cell_filter.{k}"
        taken.add(nm)
        out.append(_o(nm, "object", None, "pack flow.slow_cell_filter key (recorded; the "
                      "flow's own control is syn.library.slow_cell_ratio)",
                      binds=PackKey(f"slow_cell_filter.{k}"), settable=False))
    return tuple(out)


# What an option needs to have an effect (documentation, and the test that
# every option set is applied). "_partitions": the --partitions argument.
_REQUIRES: Dict[str, Tuple[Tuple[str, Any], ...]] = {}


def _req(names, *pairs):
    for n in names.split():
        _REQUIRES[n] = tuple(pairs)


_req("syn.mux.priority_min_width", ("syn.mux.priority_decode", True))
_req("syn.multipliers.booth", ("syn.multipliers.cells", True))
_req("syn.multipliers.booth_min_width", ("syn.multipliers.cells", True), ("syn.multipliers.booth", "radix4"))
_req("syn.multipliers.min_width syn.multipliers.merge_adds syn.multipliers.flatten_adds "
     "syn.multipliers.prefix_final_adder syn.multipliers.gate_compressors "
     "syn.multipliers.cell_stages syn.multipliers.tree syn.multipliers.nand_pp "
     "syn.multipliers.map_final_adder", ("syn.multipliers.cells", True))
_req("syn.multipliers.flatten_gated", ("syn.multipliers.cells", True),
     ("syn.multipliers.flatten_adds", True))
_req("syn.multipliers.map_final_min_width", ("syn.multipliers.cells", True),
     ("syn.multipliers.map_final_adder", True))
_req("syn.adders.cells.max_width syn.adders.cells.increments",
     ("syn.adders.cells.min_width", 5))
_req("syn.adders.cells2.max_width", ("syn.adders.cells2.min_width", 5))
_req("syn.adders.prefix.max_width syn.adders.prefix.arch", ("syn.adders.prefix.min_width", 5))
_req("syn.adders.prefix2.max_width syn.adders.prefix2.arch syn.adders.prefix2.isolate_inputs "
     "syn.adders.prefix2.boundary", ("syn.adders.prefix2.min_width", 5))
_req("syn.shifters.min_arms syn.shifters.radix syn.shifters.wide syn.shifters.recipes "
     "syn.shifters.direct_decode", ("syn.shifters.early", True))
_req("syn.shifters.default_dont_care syn.shifters.select_max_fanout syn.shifters.l2_range_gate "
     "syn.shifters.l2_range_aligned syn.shifters.l2_range_compose syn.shifters.select_dup_fanout "
     "syn.shifters.form",
     ("syn.shifters.early", True), ("syn.shifters.direct_decode", True))
_req("syn.shifters.window_types syn.shifters.window_types_max syn.shifters.window_direct",
     ("syn.shifters.early", True), ("syn.shifters.direct_decode", True),
     ("syn.shifters.form", "window"), ("syn.shifters.window_general", True))
_req("syn.shifters.window_count syn.shifters.window_copy_cost syn.shifters.window_clip "
     "syn.shifters.window_per_node syn.shifters.window_cuts syn.shifters.window_general",
     ("syn.shifters.early", True), ("syn.shifters.direct_decode", True),
     ("syn.shifters.form", "window"))
_req("syn.datapath.outline_ids", ("syn.datapath.outline", True))
_req("syn.fanout_buffer.enabled syn.fanout_buffer.bundle_pins syn.fanout_buffer.port_driven "
     "syn.fanout_buffer.input "
     "syn.fanout_buffer.output syn.fanout_buffer.max_fanout", ("syn.fanout_buffer.cell", "BUFX"))
_req("syn.post_map_sweep.stubs", ("syn.post_map_sweep.enable", True))
_req("syn.abc.partition.group_map syn.abc.partition.group_by_depth "
     "syn.abc.partition.isolate_substr syn.abc.partition.group_scripts", ("_partitions", 2))
_req("syn.abc.partition.map_once", ("_partitions", 2))
_req("syn.abc.partition.map_once_min_instances syn.abc.partition.map_cache", ("syn.abc.partition.map_once", True))
_req("syn.abc.partition.map_cache_verify", ("syn.abc.partition.map_once", True))
_req("syn.abc.partition.isolate_each", ("_partitions", 2),
     ("syn.abc.partition.isolate_substr", "_dp"))

_req("syn.retime.modules syn.retime.mode syn.retime.target_ps syn.retime.node_delay_ps "
     "syn.retime.resets syn.retime.enables syn.retime.datapath syn.retime.max_reg_growth "
     "syn.retime.input_arrival_ps syn.retime.input_arrivals "
     "syn.retime.level_factor syn.retime.delay_model syn.retime.rounds syn.retime.merge_enables syn.retime.min_area "
     "syn.retime.dont_touch syn.retime.verify syn.retime.verify_clock syn.retime.verify_resets "
     "syn.retime.verify_skip syn.retime.verify_lowering", ("syn.retime.enable", True))
_req("syn.retime.min_area_window syn.retime.min_area_rounds", ("syn.retime.enable", True),
     ("syn.retime.min_area", True))

_req("syn.retime.typed_factor syn.retime.and_delay_ps syn.retime.xor_delay_ps "
     "syn.retime.mux_delay_ps syn.retime.fanout_delay_ps syn.retime.fanout_limit",
     ("syn.retime.enable", True), ("syn.retime.delay_model", "typed"))

_REGISTRY: Optional[Dict[str, Option]] = None


def registry() -> Dict[str, Option]:
    """{dotted name: Option}, every option (flow-level and yaml-key)."""
    global _REGISTRY
    if _REGISTRY is None:
        reg = {}
        import dataclasses
        for o in OPTIONS + _yaml_options():
            if o.name in _REQUIRES:
                o = dataclasses.replace(o, requires=_REQUIRES[o.name])
            assert o.name not in reg, o.name
            reg[o.name] = o
        _REGISTRY = reg
    return _REGISTRY


def legacy_map() -> Dict[str, Tuple[str, ...]]:
    """{removed legacy variable: (attribute, ...)}."""
    return {v: names for v, (names, _mode) in REMOVED_ENV.items()}


def removed_vars(name: str) -> Tuple[str, ...]:
    """The removed legacy variables option `name` replaced."""
    return tuple(v for v, (names, _m) in sorted(REMOVED_ENV.items()) if name in names)


def suggest(name: str, n: int = 3) -> str:
    near = difflib.get_close_matches(name, list(registry()), n, 0.6)
    return f" (did you mean {', '.join(near)}?)" if near else ""


def suggest_legacy(var: str, n: int = 3) -> str:
    near = difflib.get_close_matches(var, list(legacy_map()), n, 0.7)
    return f" (did you mean {', '.join(near)}?)" if near else ""


def lookup(name: str, where: str = "") -> Option:
    try:
        return registry()[name]
    except KeyError:
        raise OptionError(f"{where + ': ' if where else ''}unknown option "
                          f"{name!r}{suggest(name)}") from None


def is_interface_var(var: str) -> bool:
    return var in INTERFACE_VARS or any(
        k.endswith("_") and var.startswith(k) for k in INTERFACE_VARS)


# ---------------------------------------------------------------- settings

SOURCES = ("argument", "recipe", "techpack", "default")


@dataclass
class Settings:
    """The resolved value and source of every option."""
    values: Dict[str, Any] = field(default_factory=dict)
    sources: Dict[str, str] = field(default_factory=dict)
    strict: bool = False
    # the names a flow.yaml `options:` mapping set ({name: value as given});
    # a power flow passes them on to its domain sub-runs
    from_options: Dict[str, Any] = field(default_factory=dict)

    def get(self, name: str):
        if name not in self.values:
            lookup(name)
            return registry()[name].default
        return self.values[name]

    __getitem__ = get

    def source(self, name: str) -> str:
        return self.sources.get(name, "default")

    def is_set(self, name: str) -> bool:
        return self.source(name) != "default"

    def overridden(self) -> Dict[str, Any]:
        """{name: value} of every option not at its built-in default source."""
        return {k: v for k, v in self.values.items() if self.is_set(k)}

    def as_record(self) -> Dict[str, dict]:
        out = {}
        for name, o in sorted(registry().items()):
            v = self.values.get(name, o.default)
            out[name] = {"value": _jsonable(v), "source": self.source(name)}
        return out


def _jsonable(v):
    try:
        json.dumps(v)
        return v
    except TypeError:
        return str(v)


_WARNED: set = set()


def _scoped_advice(names) -> Optional[str]:
    from . import scoping
    return scoping.advice(tuple(names))


def _use_instead(names) -> str:
    """What a legacy variable's message recommends: the scoped form when the
    option behind it is itself a legacy form (syn.clock_gating.data_gate,
    syn.adders.prefix2.* / cells2.*), else the option name(s)."""
    adv = _scoped_advice(names)
    return adv if adv else f"{' / '.join(names)} (--set NAME=VALUE)"


def check_environment(env: Mapping[str, str], strict: bool) -> None:
    """A removed legacy variable that is set is an error naming its option
    (release 14 on). An unknown CIRCT_FLOW_* / CIRCT_VT_* name is an error
    under --strict, a warning otherwise."""
    lm = legacy_map()
    for var in sorted(env):
        if not var.startswith(LEGACY_PREFIXES) or is_interface_var(var):
            continue
        if var in lm:
            raise OptionError(
                f"environment variable {var} was removed in release "
                f"{LEGACY_ENV_REMOVED_IN}: use {_use_instead(lm[var])}")
        near = difflib.get_close_matches(var, list(INTERFACE_VARS), 3, 0.7)
        msg = (f"unknown environment variable {var}: not an option of this flow"
               + (f" (did you mean {', '.join(near)}?)" if near else ""))
        if strict:
            raise OptionError("--strict: " + msg)
        if var not in _WARNED:
            _WARNED.add(var)
            print(f"[circt_flow] WARNING: {msg}; it is ignored", file=sys.stderr)


def resolve(argument: Optional[Mapping[str, Any]] = None,
            recipe: Optional[Mapping[str, Any]] = None,
            techpack: Optional[Mapping[str, Any]] = None,
            env: Optional[Mapping[str, str]] = None,
            strict: bool = False, names: Optional[Iterable[str]] = None,
            warn: bool = True, where: Optional[Mapping[str, str]] = None
            ) -> Settings:
    """Resolve every option (or only `names`). `argument`, `recipe`,
    `techpack`: {dotted name: value}; `env`: the process environment (a
    removed legacy variable set in it is refused); `where`: {source: label}
    for messages (the recipe's file
    name). Unknown names, bad values and a pack-only option set by an
    argument or a recipe raise OptionError."""
    reg = registry()
    env = {} if env is None else env
    where = dict(where or {})
    check_environment(env, strict)
    layers = []
    for src, d in (("argument", argument), ("recipe", recipe),
                   ("techpack", techpack)):
        label = where.get(src, src)
        parsed = {}
        for k, v in (d or {}).items():
            o = lookup(k, label)
            if not o.settable and src == "argument":
                raise not_settable(o, label)
            parsed[k] = o.parse(v, label)
        layers.append((src, parsed))
    s = Settings(strict=strict)
    want = list(reg) if names is None else list(names)
    arg, rec, pack = (d for _, d in layers)
    for name in want:
        o = reg[name]
        val, src = o.default, "default"
        for lsrc, d in (("techpack", pack), ("recipe", rec)):
            if d.get(name) is not None:
                val, src = d[name], lsrc
        if arg.get(name) is not None:
            val, src = arg[name], "argument"
        s.values[name] = val
        s.sources[name] = src
    _check_shifter_window(s)
    from . import scoping
    scoping.check(s)
    return s


_WINDOW_GENERAL = ("syn.shifters.window_types", "syn.shifters.window_types_max",
                   "syn.shifters.window_direct")
_WINDOW = ("syn.shifters.window_count", "syn.shifters.window_copy_cost",
           "syn.shifters.window_clip", "syn.shifters.window_per_node",
           "syn.shifters.window_cuts", "syn.shifters.window_general") + _WINDOW_GENERAL


def _check_shifter_window(s: "Settings") -> None:
    """The window form's options are refused, not ignored, when what they act
    on is off: syn.shifters.form = window needs the pass (early or late) and
    direct_decode; a window_* option needs form = window; window_types /
    _max / direct need window_general. window_cuts is a comma list of
    integers."""
    names = ("syn.shifters.form", "syn.shifters.early", "syn.shifters.late",
             "syn.shifters.direct_decode") + _WINDOW
    if not all(n in s.values for n in names):
        return
    reg = registry()
    on = [n for n in _WINDOW if s.values[n] not in (None, reg[n].default)]
    if s.values["syn.shifters.form"] == "window":
        if not ((s.values["syn.shifters.early"] or s.values["syn.shifters.late"])
                and s.values["syn.shifters.direct_decode"]):
            raise OptionError("syn.shifters.form = window needs the pass (syn.shifters.early "
                              "or syn.shifters.late) and syn.shifters.direct_decode = true")
    elif on:
        raise OptionError(f"{', '.join(on)}: window-form option(s) need syn.shifters.form = window")
    if not s.values["syn.shifters.window_general"]:
        g = [n for n in on if n in _WINDOW_GENERAL]
        if g:
            raise OptionError(f"{', '.join(g)}: need syn.shifters.window_general = true")
    wc = s.values["syn.shifters.window_cuts"]
    if wc is not None:
        _check_window_cuts(wc)
    wt = s.values["syn.shifters.window_types"]
    if wt is not None:
        _check_window_types(wt)


_MAX_WINDOW_CUTS = 12     # the same limit as MapShiftSelectPass kMaxWindowCuts
_ASCII_INT = re.compile(r"[0-9]{1,9}", re.ASCII)


def _check_window_cuts(wc) -> None:
    """window_cuts: 1..12 distinct ASCII non-negative integers (str.isdigit
    also accepts non-ASCII digits, so it is not used). Whether each cut lies
    inside the shifter's amount range is known to the pass, which refuses."""
    parts = [x.strip() for x in str(wc).split(",") if x.strip()]
    name = "syn.shifters.window_cuts"
    if not parts:
        raise OptionError(f"{name} = {wc!r}: a comma list of integers")
    if len(parts) > _MAX_WINDOW_CUTS:
        raise OptionError(f"{name}: at most {_MAX_WINDOW_CUTS} cuts, got {len(parts)}")
    for x in parts:
        if not _ASCII_INT.fullmatch(x):
            raise OptionError(f"{name} = {wc!r}: {x!r} is not an ASCII integer (at most 9 digits)")
    if len({int(x) for x in parts}) != len(parts):
        raise OptionError(f"{name} = {wc!r}: duplicate cut")


def _check_window_types(wt) -> None:
    """window_types: 'phase:first-last;...', ASCII integers, first <= last."""
    name = "syn.shifters.window_types"
    items = [x.strip() for x in str(wt).split(";") if x.strip()]
    if not items:
        raise OptionError(f"{name} = {wt!r}: 'phase:first-last;...' expected")
    for it in items:
        m = re.fullmatch(r"([0-9]{1,9}):([0-9]{1,9})-([0-9]{1,9})", it, re.ASCII)
        if not m:
            raise OptionError(f"{name}: {it!r} is not phase:first-last (ASCII integers)")
        if int(m.group(2)) > int(m.group(3)):
            raise OptionError(f"{name}: {it!r}: first > last")


def _need_text(k: str, v) -> str:
    """One `Needs:` entry of the generated option table: the pass runs at the early or the late position, so
    syn.shifters.early=True is met by syn.shifters.late=True as well."""
    if (k, v) == ("syn.shifters.early", True):
        return "syn.shifters.early=True (or syn.shifters.late=True)"
    if k == "_partitions":
        return "--partitions 2 or more"
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return f"{k} set"
    if k == "syn.abc.partition.isolate_substr" or k == "syn.fanout_buffer.cell":
        return f"{k} set"
    return f"{k}={v}"


def not_settable(o: Option, label: str) -> OptionError:
    return OptionError(
        f"{label}: {o.name} is only recorded (the tech pack only, or the whole "
        f"section as the flow.yaml has it): it cannot be set here. {o.help}")


def legacy_to_settings(env: Mapping[str, str]) -> Dict[str, Any]:
    """{dotted name: value} for the removed legacy variables in `env` (the
    attribute form of an old environment; migration and tests)."""
    out = {}
    for var, text in env.items():
        names, mode = REMOVED_ENV.get(var, ((), "value"))
        for name in names:
            v = _legacy_value(registry()[name], mode, text, var)
            if v is not None:
                out[name] = v
    return out


def parse_assignments(items: Iterable[str]) -> Dict[str, Any]:
    """`NAME=VALUE` command-line assignments; values are parsed by the
    option's type (strings as given)."""
    out = {}
    for it in items or ():
        if "=" not in it:
            raise OptionError(f"--set {it!r}: expected NAME=VALUE")
        k, v = it.split("=", 1)
        k = k.strip()
        o = lookup(k, "--set")
        out[k] = o.parse(v, "--set") if o.type != "object" else _yaml_value(v)
    return out


def split_assignments(items: Iterable[str]):
    """parse_assignments for the session entries (`run`, `shell`): the
    assignments to circt-abc's own options, parsed, and the `(NAME, VALUE)`
    pairs whose name is not one of them. Those are the tech pack's own P&R
    options when the pack has a registry; only a session knows the pack, so
    script.py hands them to Session.set_pack_option, which checks the name
    and the value against the pack's registry."""
    own, other = [], []
    for it in items or ():
        if "=" not in it:
            raise OptionError(f"--set {it!r}: expected NAME=VALUE")
        k, v = it.split("=", 1)
        (own if k.strip() in registry() else other).append((it, k.strip(), v))
    return parse_assignments(i for i, _, _ in own), [(k, v) for _, k, v in other]


def _yaml_value(text: str):
    import yaml
    return yaml.safe_load(text)


def from_mapping(d: Optional[Mapping[str, Any]], where: str) -> Dict[str, Any]:
    """A recipe's `options:` mapping (dotted names; nested mappings are
    flattened), checked against the registry."""
    if d is None:
        return {}
    if not isinstance(d, dict):
        raise OptionError(f"{where}: options: must be a mapping of option names")
    out = {}

    def walk(prefix, m):
        for k, v in m.items():
            name = f"{prefix}.{k}" if prefix else str(k)
            if name in registry():
                out[name] = v
            elif isinstance(v, dict) and any(n.startswith(name + ".") for n in registry()):
                walk(name, v)
            else:
                lookup(name, where)
    walk("", d)
    return out


def from_yaml_sections(raw: Mapping[str, Any], where: str = "flow.yaml") -> Dict[str, Any]:
    """{dotted name: value} of the yaml-bound options a flow.yaml (or a pack's
    flow:) sets in its sections. shift_select: also yields syn.shifters.*."""
    out: Dict[str, Any] = {}
    for name, o in registry().items():
        for b in o.binds:
            if not isinstance(b, YamlKey):
                continue
            sec = raw
            for p in b.section:
                sec = sec.get(p) if isinstance(sec, dict) else None
            if b.section == () and b.key in raw:
                out[name] = raw[b.key]
            elif isinstance(sec, dict) and b.key in sec and o.overlaid:
                out[name] = sec[b.key]
    out.update(_shifters_from_yaml(raw.get("shift_select"), where))
    vt = raw.get("vt_swap")
    if isinstance(vt, dict) and "flop_cap" in vt:
        out["syn.vt_swap.flop_cap"] = vt["flop_cap"]
    pl = (raw.get("pnr") or {}).get("post_layout") if isinstance(raw.get("pnr"), dict) else None
    if isinstance(pl, dict) and "flop_cap" in pl:
        out["post.flop_cap"] = pl["flop_cap"]
    lad = (raw.get("pnr") or {}).get("ladder") if isinstance(raw.get("pnr"), dict) else None
    if isinstance(lad, dict):
        for k in ("submit", "cancel"):
            if k in lad:
                out[f"run.ladder.{k}"] = lad[k]
    return out


_SHIFT_KEYS = ("min_arms", "radix", "wide", "recipes", "direct_decode",
               "default_dont_care", "select_max_fanout", "l2_range_gate",
               "l2_range_aligned", "l2_range_compose", "select_dup_fanout",
               "form", "window_count", "window_copy_cost", "window_clip",
               "window_per_node", "window_cuts", "window_general", "window_types",
               "window_types_max", "window_direct")


def _shifters_from_yaml(d, where: str = "flow.yaml") -> Dict[str, Any]:
    """syn.shifters.* from a flow.yaml shift_select: value (checked by
    shiftselect.parse first)."""
    from . import shiftselect
    spec = shiftselect.parse(d, where)
    if not spec:
        return {}
    out = {}
    if spec.get("enable", True):
        out["syn.shifters.early" if spec.get("early", True)
            else "syn.shifters.late"] = True
    for k in _SHIFT_KEYS:
        v = spec.get(k)
        if v is None or v == "" or v is False:
            continue
        out[f"syn.shifters.{k}"] = str(v) if k == "wide" else v
    return out


def overlay_yaml(raw: dict, s: Settings) -> dict:
    """A copy of the flow.yaml dict with every overlaid yaml-bound option
    (Option.overlaid) written into its section, so the section's own parser
    sees (and validates) it. An argument or a recipe `options:` entry creates
    the section; a tech-pack default or a legacy variable only fills a key of
    a section the flow.yaml has (it never switches a section on); a
    tech-pack default never replaces a key the flow.yaml sets."""
    import copy
    raw = copy.deepcopy(raw)
    for name, o in registry().items():
        src = s.source(name)
        if src == "default" or not o.overlaid:
            continue
        if src == "recipe" and name not in s.from_options:
            continue        # the section's own key: left exactly as written
        fill_only = src in ("techpack", "env")
        for b in o.binds:
            if not isinstance(b, YamlKey):
                continue
            if b.section == ():
                if not fill_only:
                    raw[b.key] = s.get(name)
                continue
            sec, present = raw, True
            for p in b.section:
                nxt = sec.get(p) if isinstance(sec, dict) else None
                if not isinstance(nxt, dict):
                    present = False
                    if fill_only:
                        break
                    if nxt is False:
                        raise OptionError(
                            f"{name}: the flow.yaml turns {'.'.join(b.section)} "
                            "off (false); set it on there")
                    nxt = {}
                    sec[p] = nxt
                sec = nxt
            if fill_only and (not present or (src == "techpack" and b.key in sec)):
                continue
            sec[b.key] = s.get(name)
    return raw


# ---------------------------------------------------------------- reporting

def render_markdown() -> str:
    """doc/options.md (generated; tests/test_options.py checks it is current)."""
    reg = registry()
    lines = ["# Option reference (generated)", "",
             "GENERATED by `python3 -m circt_flow options --markdown > doc/options.md` from "
             "`scripts/circt_flow/options.py`; do not edit by hand (a test fails when it is stale).",
             "",
             "Precedence, highest first: argument (`--set NAME=VALUE`), recipe (the flow.yaml: "
             "`options:` and its sections), tech-pack `flow:` default, built-in default. Every run "
             "writes `settings.json` (value and source of every option, the tool commit, the pass "
             "pipeline as executed).",
             "",
             "## Removed: legacy environment variables", "",
             f"The legacy `CIRCT_FLOW_*` / `CIRCT_VT_*` option variables were accepted, with a warning, "
             f"in release {FIRST_RELEASE_WITH_REGISTRY} through release {LEGACY_ENV_REMOVED_IN - 1}. "
             f"From release {LEGACY_ENV_REMOVED_IN} on, one that is set is an error naming the option "
             "that replaces it, and so is a tech pack's `flow.env:` section. `python3 -m circt_flow "
             "options --legacy` prints the variable -> option table; the \"replaces\" column below "
             "has it per option. `--strict` also refuses any unknown `CIRCT_FLOW_*` / `CIRCT_VT_*` "
             "name in the environment.", "",
             "## Release procedure", "",
             "Every public release bumps `CURRENT_RELEASE` in `scripts/circt_flow/options.py` "
             f"(now {CURRENT_RELEASE}) in the same commit as the release.", "",
             "Options marked pack-only are recorded from the tech pack's `flow:` section for the "
             "record; `--set` and `options:` refuse them.", "",
             "An option value that contains commas (a list) must not travel through "
             "`sbatch --export=...` or another wrapper that passes variables as a comma-separated "
             "list: the value is cut at its first comma (the run silently gets only part of the list). "
             "Pass them with `--set` or in the settings file; the flow's own submit and container paths "
             "(closure ladder, ORFS P&R, OpenSTA) carry no option that way.", "",
             "## Options", "",
             "| option | type | default | binds | replaces | help |",
             "|---|---|---|---|---|---|"]
    for name in sorted(reg):
        o = reg[name]
        t = o.type + (f" {'/'.join(o.choices)}" if o.choices else "") + \
            (f" [{'' if o.range[0] is None else o.range[0]}, "
             f"{'' if o.range[1] is None else o.range[1]}]" if o.range else "") + \
            (f" ({o.unit})" if o.unit else "")
        d = "unset" if o.default is None else repr(o.default)
        h = o.help + (" EXPERIMENTAL." if o.experimental else "") + \
            (" Pack-only." if not o.settable else "") + \
            (f" Needs: {', '.join(_need_text(k, v) for k, v in o.requires)}." if o.requires else "") + \
            (f" Note: {o.note}." if o.note else "")
        lines.append(f"| `{name}` | {t} | {d} | {'; '.join(map(str, o.binds))} | "
                     f"{', '.join(f'`{v}`' for v in removed_vars(name))}"
                     f" | {h.replace('|', '/')} |")
    lines += ["", "## Environment variables that are not options", "",
              "Exported by the flow to a pack's P&R command or a ladder rung (allowed under `--strict`):", ""]
    for k, v in sorted(INTERFACE_VARS.items()):
        lines.append(f"* `{k}{'<...>' if k.endswith('_') else ''}`: {v}")
    lines += ["", "Tool, build and location variables (not options; unchanged):", ""]
    for k, v in sorted(NON_OPTION_ENV.items()):
        lines.append(f"* `{k}`" + (f": {v}" if v else ""))
    return "\n".join(lines) + "\n"


def mapping_table() -> str:
    """removed legacy variable -> attribute (markdown)."""
    lines = ["| removed variable | attribute(s) | mode |", "|---|---|---|"]
    for var, (names, mode) in sorted(REMOVED_ENV.items()):
        lines.append(f"| `{var}` | {', '.join(f'`{n}`' for n in names)} | "
                     f"{mode} |")
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="circt_flow options",
                                 description="List the flow's options.")
    ap.add_argument("pattern", nargs="?", default="",
                    help="substring of the option names to list")
    ap.add_argument("--markdown", action="store_true",
                    help="print doc/options.md")
    ap.add_argument("--legacy", action="store_true",
                    help="print the removed legacy variable -> attribute table")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--pack", metavar="PACK",
                    help="also list the P&R options of this tech pack (its directory or "
                    "techpack .yaml; the registry its pnr.settings_registry names)")
    ap.add_argument("--group", metavar="GROUP",
                    help="with --pack: only the pack options of this group (the registry's `group` field; "
                    "with --markdown, only that group's table)")
    ap.add_argument("--stub", action="store_true",
                    help="print doc/db_types.pyi (typed stub of the session's s.db namespaces)")
    ap.add_argument("--diff", nargs=2, metavar=("A_JSON", "B_JSON"),
                    help="what differs between two runs' settings.json")
    a = ap.parse_args(argv)
    if a.group and not a.pack:
        ap.error("--group selects pack options: it needs --pack PACK")
    if a.diff:
        from . import provenance_settings as ps
        rows = ps.diff(ps.read(a.diff[0]), ps.read(a.diff[1]))
        for name, x, y in rows:
            print(f"{name}: {x} -> {y}")
        return 1 if rows else 0
    if a.pack:
        from . import pack_options
        return pack_options.main(a)
    if a.stub:
        from . import db
        sys.stdout.write(db.stub_text())
        return 0
    if a.markdown:
        sys.stdout.write(render_markdown())
        return 0
    if a.legacy:
        sys.stdout.write(mapping_table())
        return 0
    rows = [o for n, o in sorted(registry().items())
            if a.pattern in n]
    if a.json:
        print(json.dumps([{"name": o.name, "type": o.type, "default": _jsonable(o.default),
                           "unit": o.unit, "range": o.range, "choices": list(o.choices),
                           "binds": [str(b) for b in o.binds],
                           "replaces": list(removed_vars(o.name)), "help": o.help,
                           "experimental": o.experimental} for o in rows], indent=1))
        return 0
    for o in rows:
        print(f"{o.name:45s} {o.type:7s} {('unset' if o.default is None else repr(o.default)):14s} "
              f"{o.help}"
              + (f"  [replaces {', '.join(removed_vars(o.name))}]" if removed_vars(o.name) else ""))
    return 0


def of(cfg) -> Settings:
    """The resolved settings of a FlowConfig; for an object without them (a
    test's stand-in), the built-in defaults (a removed legacy variable in the
    environment is refused)."""
    s = getattr(cfg, "settings", None)
    if isinstance(s, Settings):
        return s
    return resolve(env=os.environ)


def cli_default(name: str, env: Optional[Mapping[str, str]] = None):
    """The value of one option for a stand-alone command line tool
    (postlayout, depth_groups) when its own argument is not given: the
    built-in default (a removed legacy variable in `env` is refused)."""
    s = resolve(env=os.environ if env is None else env, names=[name])
    return s.get(name)
