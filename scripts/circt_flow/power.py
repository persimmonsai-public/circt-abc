"""Power domains on their own supply rails, with modes and corners.

A flow config's `power:` section puts parts of the design on rails of a
schema-2 tech pack (profile.py):

    power:
      domains:
        - {name: lv, rail: VDD_LV, instances: [u_lv]}   # instance paths
        - {name: hv, rail: VDD_HV, module: core_hv}     # or every instance
                                                        # of a module

Everything else is on the pack's default_rail. With it, the flow

  1. elaborates the whole design once (<out>/hier/), and resolves each
     domain's instance paths to the elaborated module they instantiate;
  2. synthesizes each domain's module as its own top, through the ordinary
     single-domain flow, on its rail's liberties and flow defaults only
     (<out>/domains/<name>/, from a generated flow.yaml that names
     `pdk.rail` and `design.core_mlir`, so it can be re-run on its own);
  3. synthesizes the rest (<out>/remainder/) on the default rail, with each
     domain module an external (black-box) module, so the domain instances
     survive as instances;
  4. stitches <out>/1_synth/<top>.v: the remainder's netlist plus one
     definition of each domain module, a hierarchical netlist whose domain
     boundaries are module boundaries, and the OpenSTA-compatible one;
  5. writes <out>/power_domains.json: for each domain its rail, voltage,
     instance paths, module, the liberties and ABC settings it was mapped
     with, and its netlists.

With `modes:` (or `mapping_target:`) in the flow config, each domain's
mapping target is derived on its own (modes.py): its clocks are the SDC
clocks of the top-level ports that reach its instances (or its `clocks:`),
the tightest period over the modes, minus its rail's flop overhead at the
setup corner, times the scale. The domain's generated flow.yaml carries
that tightest period as clock_period_ps and the target as
design.abc_delay_target_ps; power_domains.json records the derivation, the
domain module's clock ports, and the modes and corners. Without either,
every domain gets the top's clock_period_ps, as before.

After stitching (intent.py): the nets that cross domains
(<out>/power_intent.json), the power intent <out>/<top>.upf, per-mode SDC
files for place and route (<out>/sdc/<mode>.sdc) and, with
`power: {insert_level_shifters: true}`, level shifters on the crossings of
the OpenSTA netlist. With --sta or `sta:`, multi-corner multi-mode timing
per domain (sta.py). `power: {ground: VSS}` names the UPF's ground supply.

With `power: {units: [<module>, ...]}`, the design is partitioned for
synthesis beyond the domains: each listed (elaborated) module is
synthesized once as its own top (<out>/units/<module>/), on the rail of the
domain its instances sit in (the default rail outside every domain), before
anything that instantiates it, and is a black box in every other cut (the
domains, the remainder and other units); the stitch adds one definition of
it. A large domain (an array of identical rows of identical elements) is
then one synthesis per distinct unit rather than one flat run. An entry may
be {module: <name>, abc_script_file: <path>, partitions: <n>}: that unit's
own ABC recipe and partition count (written into its generated flow.yaml);
`power: {remainder: {abc_script_file: <path>, partitions: <n>}}` does the
same for the rest of the design. Refused: a
unit that is the top, a domain module or holds one, and a unit with
instances in different domains. No optimization crosses a unit boundary.
power_domains.json lists the units (rail, domain, instances, netlist).

Not yet: a domain module that is also instantiated outside its domain,
nested domains, `--pnr`, and --dont-touch/--dont-gate directives.
"""
from __future__ import annotations

import dataclasses
import hashlib
import importlib.util
import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import yaml

DOMAIN_KEYS = {"name", "rail", "instances", "instance", "module", "clocks"}
POWER_KEYS = {"domains", "insert_level_shifters", "ground", "units",
              "prepare_only", "remainder"}
_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PATH = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*(\.[A-Za-z_][A-Za-z0-9_$]*)*$")


class PowerError(ValueError):
    """A power: section that cannot be honoured, with the reason."""


@dataclass(frozen=True)
class Domain:
    name: str
    rail: str
    instances: Tuple[str, ...] = ()
    module: Optional[str] = None
    # SDC clock names that clock this domain (default: traced from the
    # top-level ports that reach its instances).
    clocks: Tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# The power: section
# ---------------------------------------------------------------------------


def parse_power(d, prof, where) -> Tuple[Domain, ...]:
    """Validate a flow config's `power:` against the profile's rails.
    Instance paths are checked against the design later (resolve)."""
    if prof is None or getattr(prof, "schema", 1) < 2:
        raise PowerError(f"{where}: power: needs a schema-2 tech pack with "
                         "`rails:` as pdk.profile")
    if not isinstance(d, dict) or set(d) - POWER_KEYS:
        bad = sorted(set(d) - POWER_KEYS) if isinstance(d, dict) else []
        raise PowerError(f"{where}: power: takes one key, `domains:` (a "
                         "list), besides the options insert_level_shifters "
                         "and ground"
                         + (f"; unknown key {bad[0]!r}" if bad else ""))
    doms = d.get("domains")
    if not isinstance(doms, list) or not doms:
        raise PowerError(f"{where}: power.domains must be a non-empty list")
    out: List[Domain] = []
    seen_names, seen_paths, seen_modules = {}, {}, {}
    for i, e in enumerate(doms):
        at = f"{where}: power.domains[{i}]"
        if not isinstance(e, dict):
            raise PowerError(f"{at} must be a mapping")
        unknown = set(e) - DOMAIN_KEYS
        if unknown:
            raise PowerError(f"{at}: unknown key {sorted(unknown)[0]!r}; "
                             f"allowed: {', '.join(sorted(DOMAIN_KEYS))}")
        name = e.get("name")
        if not isinstance(name, str) or not _NAME.match(name):
            raise PowerError(f"{at}: name must be an identifier, got {name!r}")
        if name in seen_names:
            raise PowerError(f"{at}: domain name {name!r} is used twice")
        if name == "top":
            raise PowerError(f"{at}: domain name 'top' is reserved for the "
                             "top's own (default-rail) domain")
        seen_names[name] = i
        rail = e.get("rail")
        if rail not in prof.rails:
            raise PowerError(f"{at} ({name}): unknown rail {rail!r}; "
                             f"{prof.name} has rails "
                             + ", ".join(prof.rails))
        given = [k for k in ("instances", "instance", "module") if k in e]
        if len(given) != 1:
            raise PowerError(f"{at} ({name}): give exactly one of instances, "
                             "instance or module")
        inst: List[str] = []
        module = None
        if given[0] == "module":
            module = e["module"]
            if not isinstance(module, str) or not _NAME.match(module):
                raise PowerError(f"{at} ({name}): module must be a module "
                                 f"name, got {module!r}")
            if module in seen_modules:
                raise PowerError(
                    f"{at} ({name}): overlapping domains: module {module} is "
                    f"also domain {seen_modules[module]}")
            seen_modules[module] = name
        else:
            raw = e[given[0]]
            inst = [raw] if given[0] == "instance" else raw
            if (not isinstance(inst, list) or not inst
                    or not all(isinstance(p, str) and _PATH.match(p)
                               for p in inst)):
                raise PowerError(
                    f"{at} ({name}): {given[0]} must be "
                    + ("an instance path" if given[0] == "instance"
                       else "a non-empty list of instance paths")
                    + " like u_core or u_sub.u_core")
            for p in inst:
                if p in seen_paths:
                    raise PowerError(
                        f"{at} ({name}): overlapping domains: instance {p} is "
                        f"also in domain {seen_paths[p]}")
                seen_paths[p] = name
        clocks = e.get("clocks", [])
        if (isinstance(clocks, str) or not isinstance(clocks, list)
                or not all(isinstance(c, str) and c for c in clocks)):
            raise PowerError(f"{at} ({name}): clocks must be a list of SDC "
                             "clock names")
        out.append(Domain(name=name, rail=rail, instances=tuple(inst),
                          module=module, clocks=tuple(clocks)))
    _check_nesting([(p, dm.name) for dm in out for p in dm.instances])
    return tuple(out)


def _check_abc_settings(sets: dict, where: str) -> None:
    if "partitions" in sets and (not isinstance(sets["partitions"], int)
                                 or isinstance(sets["partitions"], bool)
                                 or sets["partitions"] < 1):
        raise PowerError(f"{where}: partitions must be a positive integer")
    if "abc_script_file" in sets and not isinstance(sets["abc_script_file"],
                                                    str):
        raise PowerError(f"{where}: abc_script_file must be a path")


def parse_options(d, where, prof=None) -> dict:
    """The power: section's options: insert_level_shifters (default false)
    and ground (the ground supply's name in the UPF, default VSS; not one
    of `prof`'s rails)."""
    ins = d.get("insert_level_shifters", False)
    if not isinstance(ins, bool):
        raise PowerError(f"{where}: power.insert_level_shifters must be true "
                         "or false")
    ground = d.get("ground", "VSS")
    if not isinstance(ground, str) or not _NAME.match(ground):
        raise PowerError(f"{where}: power.ground must be a supply name, got "
                         f"{ground!r}")
    if prof is not None and ground in getattr(prof, "rails", {}):
        raise PowerError(f"{where}: power.ground {ground} is also a rail of "
                         f"{prof.name}; name the ground supply differently")
    raw_units = d.get("units", [])
    if not isinstance(raw_units, list):
        raise PowerError(f"{where}: power.units must be a list of module "
                         "names")
    # an entry is a module name, or {module: <name>, abc_script_file: <path>,
    # partitions: <n>}: that unit's own ABC recipe and partition count
    units, unit_settings = [], {}
    for u in raw_units:
        if isinstance(u, dict):
            bad = set(u) - {"module", "abc_script_file", "partitions"}
            if bad or not isinstance(u.get("module"), str):
                raise PowerError(f"{where}: power.units entry {u!r}: give "
                                 "module and optionally abc_script_file, "
                                 "partitions")
            sets = {k: v for k, v in u.items() if k != "module"}
            _check_abc_settings(sets, f"{where}: power.units {u['module']}")
            u = u["module"]
            if sets:
                unit_settings[u] = sets
        if not isinstance(u, str) or not _NAME.match(u):
            raise PowerError(f"{where}: power.units must be a list of module "
                             "names")
        units.append(u)
    if len(set(units)) != len(units):
        raise PowerError(f"{where}: power.units names a module twice")
    # power.remainder: {abc_script_file, partitions}, the rest of the design's
    # own ABC recipe and partition count, as a unit entry's
    rem = d.get("remainder")
    if rem is not None:
        if not isinstance(rem, dict) or set(rem) - {"abc_script_file",
                                                    "partitions"}:
            raise PowerError(f"{where}: power.remainder takes "
                             "abc_script_file and partitions")
        _check_abc_settings(rem, f"{where}: power.remainder")
    prep = d.get("prepare_only", False)
    if not isinstance(prep, bool):
        raise PowerError(f"{where}: power.prepare_only must be true or false")
    return {"insert_level_shifters": ins, "ground": ground,
            **({"units": list(units)} if units else {}),
            **({"unit_settings": unit_settings} if unit_settings else {}),
            **({"remainder_settings": dict(rem)} if rem else {}),
            **({"prepare_only": True} if prep else {})}


def _check_nesting(paths: List[Tuple[str, str]]) -> None:
    """Overlap: one domain's instance inside another domain's instance."""
    for p, a in paths:
        for q, b in paths:
            if p != q and q.startswith(p + "."):
                where = ("domain " + a if a == b
                         else f"domains {a} and {b} overlap")
                raise PowerError(f"power: {where}: {q} is inside {p} "
                                 "(nested domains are not supported)")


# ---------------------------------------------------------------------------
# The elaborated hierarchy (core MLIR text)
# ---------------------------------------------------------------------------

_MOD_HDR = re.compile(
    r"^  hw\.module(?P<ext>\.extern)?(?P<priv> private)? @(?P<name>[^\s(]+)\(",
    re.M)
_INST = re.compile(r'hw\.instance "(?P<inst>[^"]+)"(?: sym @\S+)? '
                   r'@(?P<mod>[^\s(]+)\(')


@dataclass
class Module:
    name: str
    extern: bool
    public: bool
    instances: List[Tuple[str, str]]  # (instance name, module)


_EXT_PORT = re.compile(r'(?:^|,\s*)(in|out|inout)\s+%?("(?:[^"\\]|\\.)*"|[\w$.]+)')


def extern_ports(text: str) -> Dict[str, Dict[str, str]]:
    """{external module: {port: input|output|inout}} of a core MLIR file's
    hw.module.extern declarations (memory macros, IP stubs): the pin
    directions of black boxes no liberty defines."""
    out: Dict[str, Dict[str, str]] = {}
    for m in _MOD_HDR.finditer(text):
        if not m.group("ext"):
            continue
        # the port list: up to the parenthesis closing the one the header opened
        i, depth = m.end(), 1
        while i < len(text) and depth:
            depth += {"(": 1, ")": -1}.get(text[i], 0)
            i += 1
        ports = {}
        for k, n in _EXT_PORT.findall(text[m.end():i - 1]):
            ports[n.strip('"')] = {"in": "input", "out": "output"}.get(k, k)
        out[m.group("name")] = ports
    return out


def parse_hierarchy(text: str) -> Dict[str, Module]:
    """Every hw.module / hw.module.extern of a core MLIR file and the
    hw.instance ops in each module's body."""
    mods: Dict[str, Module] = {}
    heads = list(_MOD_HDR.finditer(text))
    for i, m in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
        body = text[m.end():end] if not m.group("ext") else ""
        mods[m.group("name")] = Module(
            name=m.group("name"), extern=bool(m.group("ext")),
            public=not m.group("priv"),
            instances=[(x.group("inst"), x.group("mod"))
                       for x in _INST.finditer(body)])
    return mods


def instance_paths(mods: Dict[str, Module], top: str) -> Dict[str, str]:
    """{hierarchical instance path: module} of every non-extern module
    instance under `top`."""
    out: Dict[str, str] = {}

    def walk(mod: str, prefix: str) -> None:
        for inst, target in mods[mod].instances:
            if target in mods and not mods[target].extern:
                path = f"{prefix}{inst}"
                out[path] = target
                walk(target, path + ".")
    if top not in mods:
        raise PowerError(f"power: top module {top} is not in the elaborated "
                         "design")
    walk(top, "")
    return out


@dataclass
class Resolved:
    domain: Domain
    module: str
    instances: List[str]


def resolve(domains, mods: Dict[str, Module], top: str) -> List[Resolved]:
    """Each domain's module and instance paths in the elaborated design.
    A domain is one elaborated module (a parameterization is its own
    module); every instance of that module must be in the domain."""
    paths = instance_paths(mods, top)
    by_module: Dict[str, List[str]] = {}
    for p, m in paths.items():
        by_module.setdefault(m, []).append(p)
    out: List[Resolved] = []
    for d in domains:
        if d.module is not None:
            if d.module == top:
                raise PowerError(f"power: domain {d.name}: module {top} is "
                                 "the top; the top is on default_rail")
            if d.module not in by_module:
                cand = sorted(m for m in by_module
                              if re.fullmatch(re.escape(d.module) + r"_\d+",
                                              m))
                raise PowerError(
                    f"power: domain {d.name}: module {d.module} is not "
                    f"instantiated under {top}"
                    + (f" (elaborated parameterizations: {', '.join(cand)};"
                       " name one, or give instance paths)" if cand else ""))
            out.append(Resolved(d, d.module, sorted(by_module[d.module])))
            continue
        modules = set()
        for p in d.instances:
            if p not in paths:
                parent = p.rsplit(".", 1)[0] if "." in p else ""
                here = sorted(q.rsplit(".", 1)[-1] for q in paths
                              if (q.rsplit(".", 1)[0] if "." in q else "")
                              == parent)
                raise PowerError(
                    f"power: domain {d.name}: unknown instance {p}; "
                    f"instances of {parent or top}: "
                    + (", ".join(here) or "none"))
            modules.add(paths[p])
        if len(modules) != 1:
            raise PowerError(
                f"power: domain {d.name}: its instances are of different "
                f"modules ({', '.join(sorted(modules))}); give one domain "
                "per module")
        mod = modules.pop()
        out.append(Resolved(d, mod, sorted(d.instances)))
    # Each domain module: all of its instances in that domain, and in no
    # other.
    owner: Dict[str, str] = {}
    for r in out:
        if r.module in owner:
            raise PowerError(
                f"power: domains {owner[r.module]} and {r.domain.name} both "
                f"hold module {r.module}; one module maps on one rail (not "
                "supported yet: a copy per domain)")
        owner[r.module] = r.domain.name
    for r in out:
        rest = sorted(set(by_module[r.module]) - set(r.instances))
        if rest:
            raise PowerError(
                f"power: domain {r.domain.name}: module {r.module} is also "
                f"instantiated at {', '.join(rest)}, outside the domain; "
                "put every instance of it in the domain (not supported yet: "
                "a copy per rail)")
    _check_nesting([(p, r.domain.name) for r in out for p in r.instances])
    return out


def reachable(mods: Dict[str, Module], root: str) -> List[str]:
    """`root` and every non-extern module it instantiates, transitively."""
    seen, todo = [], [root]
    while todo:
        m = todo.pop()
        if m in seen or m not in mods or mods[m].extern:
            continue
        seen.append(m)
        todo += [t for _, t in mods[m].instances]
    return seen


@dataclass
class Unit:
    module: str
    rail: str
    domain: Optional[str]          # the domain it sits in, None: the top's
    instances: List[str]           # hierarchical instance paths
    inner: List[str]               # the units it instantiates, transitively


def plan_units(units: List[str], mods: Dict[str, Module], top: str,
               resolved: List[Resolved], default_rail: str) -> List[Unit]:
    """The synthesis units (power.units), in the order they are built:
    every unit after the units inside it. A unit is one elaborated module,
    synthesized once on the rail of the domain all of its instances sit in
    (the default rail outside every domain), and a black box wherever it is
    instantiated. Refused: a unit that is the top, a domain module or holds
    one; that is not instantiated; whose instances are in different
    domains."""
    paths = instance_paths(mods, top)
    by_module: Dict[str, List[str]] = {}
    for p, m in paths.items():
        by_module.setdefault(m, []).append(p)
    dom_mods = {r.module: r for r in resolved}
    dom_paths = [(p, r) for r in resolved for p in r.instances]
    plan: Dict[str, Unit] = {}
    for u in units:
        if u == top:
            raise PowerError(f"power: unit {u} is the top")
        if u in dom_mods:
            raise PowerError(f"power: unit {u} is domain "
                             f"{dom_mods[u].domain.name}'s module; a domain "
                             "is synthesized on its own already")
        if u not in by_module:
            cand = sorted(m for m in by_module
                          if re.fullmatch(re.escape(u) + r"_\d+", m))
            raise PowerError(
                f"power: unit {u} is not instantiated under {top}"
                + (f" (elaborated parameterizations: {', '.join(cand)})"
                   if cand else ""))
        held = [m for m in reachable(mods, u) if m in dom_mods]
        if held:
            raise PowerError(f"power: unit {u} holds domain "
                             f"{dom_mods[held[0]].domain.name}'s module "
                             f"{held[0]}; a unit is on one rail")
        where = set()
        for p in by_module[u]:
            home = next((r for q, r in dom_paths
                         if p.startswith(q + ".")), None)
            where.add(home.domain.name if home else None)
        if len(where) != 1:
            raise PowerError(
                f"power: unit {u} has instances in different domains ("
                + ", ".join(sorted(w or "the top's" for w in where))
                + "); a unit is synthesized once, on one rail")
        dom = where.pop()
        rail = next(r.domain.rail for r in resolved
                    if r.domain.name == dom) if dom else default_rail
        plan[u] = Unit(u, rail, dom, sorted(by_module[u]), [])
    for u in plan.values():
        u.inner = [m for m in reachable(mods, u.module)[1:] if m in plan]
    order: List[Unit] = []
    while len(order) < len(plan):
        ready = [u for u in plan.values() if u not in order
                 and all(plan[i] in order for i in u.inner)]
        order += sorted(ready, key=lambda u: u.module)
    return order


# ---------------------------------------------------------------------------
# Splitting the elaborated design
# ---------------------------------------------------------------------------


def make_top(text: str, mods: Dict[str, Module], new_top: str) -> str:
    """`text` with `new_top` the only public module (externs untouched);
    symbol-dce then drops what it does not reach."""
    def repl(m: re.Match) -> str:
        if m.group("ext"):
            return m.group(0)
        name = m.group("name")
        vis = "" if name == new_top else " private"
        return f"  hw.module{vis} @{name}("
    return _MOD_HDR.sub(repl, text)


def _externalize_mod():
    spec = importlib.util.spec_from_file_location(
        "externalize_stub_cells",
        Path(__file__).resolve().parent.parent / "externalize_stub_cells.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def blackbox(text: str, modules: List[str]) -> str:
    """Each of `modules` turned into an hw.module.extern (its ports kept)."""
    ext = _externalize_mod()
    for m in modules:
        text, n = ext.externalize(text, m)
        if n != 1:
            raise PowerError(f"power: could not black-box module {m} "
                             f"({n} definitions matched)")
    return text


def _symbol_dce(circt_opt: Path, src: Path, dst: Path) -> None:
    subprocess.run([str(circt_opt), "--symbol-dce", str(src), "-o", str(dst)],
                   check=True)


# ---------------------------------------------------------------------------
# Stitching the netlists
# ---------------------------------------------------------------------------

_V_MOD = re.compile(r"^module\s+(\w+)\s*(?:#\s*\(.*?\)\s*)?\((.*?)\);",
                    re.M | re.S)
_V_END = re.compile(r"^endmodule\b", re.M)


def verilog_modules(text: str) -> Dict[str, Tuple[List[str], str]]:
    """{module: (port names, body)} of a netlist (ANSI port lists, as
    ExportVerilog and sv2v write them)."""
    out: Dict[str, Tuple[List[str], str]] = {}
    for m in _V_MOD.finditer(text):
        hdr = re.sub(r"//[^\n]*|/\*.*?\*/", "", m.group(2), flags=re.S)
        ports = []
        for seg in hdr.split(","):
            words = re.findall(r"\\\S+|[A-Za-z_][A-Za-z0-9_$]*", seg)
            if words:
                ports.append(words[-1])
        end = _V_END.search(text, m.end())
        if end is None:
            raise PowerError(f"stitch: module {m.group(1)} has no endmodule")
        if m.group(1) in out:
            raise PowerError(f"stitch: module {m.group(1)} is defined twice")
        out[m.group(1)] = (ports, text[m.end():end.start()])
    return out


def _instances_of(body: str, module: str, at: Optional[List[int]] = None
                  ) -> List[Tuple[str, List[str]]]:
    """(instance name, connected port names) of each `module` instance.
    `at`: the positions where a line names `module` (_named_in), in order;
    the matches are then tried there alone, which finds what a scan of the
    whole body finds: every match starts at such a position (the earliest
    line start of its leading whitespace), a failed try fails at every line
    start of that whitespace too, and one inside an earlier match is
    skipped as the scan skips it."""
    res = []
    rx = re.compile(r"^\s*" + re.escape(module)
                    + r"\s+(?:#\s*\(.*?\)\s*)?(\\\S+|\w+)\s*\((.*?)\);",
                    re.M | re.S)

    def tried():
        end = 0
        for p in at:
            if p < end:
                continue
            m = rx.match(body, p)
            if m:
                end = m.end()
                yield m
    for m in (rx.finditer(body) if at is None else tried()):
        conn = re.sub(r"//[^\n]*", "", m.group(2))
        res.append((m.group(1), re.findall(r"\.(\\\S+|\w+)\s*\(", conn)))
    return res


def _named_in(bodies, names) -> Dict[object, Dict[str, List[int]]]:
    """{key: {name: positions}} for {key: body}: where a line of the body
    starts with one of `names` (a word of its own: whitespace after it),
    each position the earliest line start of the whitespace before it.
    Every match of _instances_of starts at one of these: a module named in
    no line of a body is not instantiated there, and the others are tried
    at these positions alone. One pass per body, not one per name."""
    out: Dict[object, Dict[str, List[int]]] = {k: {} for k in bodies}
    if not names:
        return out
    rx = re.compile(r"^\s*(" + "|".join(re.escape(n) for n in
                                         sorted(names, key=len, reverse=True))
                    + r")(?=\s)", re.M)
    for k, b in bodies.items():
        for m in rx.finditer(b):
            out[k].setdefault(m.group(1), []).append(m.start())
    return out


def stitch(remainder: str, top: str, domains: Dict[str, str],
           units: Optional[Dict[str, str]] = None) -> Tuple[str, dict]:
    """One hierarchical netlist: the remainder (top `top`, instantiating
    each domain module as a black box), each domain module's own netlist,
    keyed by module name, and each synthesis unit's (power.units; a black
    box in the remainder, a domain or another unit). Checks that every part
    defines its module and is instantiated somewhere with ports it has,
    that a domain module is instantiated by the remainder, and that no
    module is defined twice. Returns the netlist and {domain module:
    [instance names in the top module]}."""
    units = dict(units or {})
    rem = verilog_modules(remainder)
    if top not in rem:
        raise PowerError(f"stitch: the remainder netlist does not define "
                         f"{top}")
    defined = {m: "remainder" for m in rem}
    bodies = {("remainder", m): b for m, (_, b) in rem.items()}
    part_mods: Dict[str, dict] = {}
    for kind, parts in (("domain module", domains), ("unit", units)):
        for mod, text in parts.items():
            dm = verilog_modules(text)
            if mod not in dm:
                raise PowerError(f"stitch: the netlist for {kind} {mod} "
                                 "does not define it")
            for m in dm:
                if m in defined:
                    raise PowerError(f"stitch: module {m} is defined by both "
                                     f"{defined[m]} and {kind} {mod}")
                defined[m] = f"{kind} {mod}"
                bodies[(mod, m)] = dm[m][1]
            part_mods[mod] = dm
    insts: Dict[str, List[str]] = {}
    # which part modules each body can instantiate: the per-module scans
    # below then read only the bodies that name the module
    named = _named_in(bodies, list(domains) + list(units))
    for kind, parts in (("domain module", domains), ("unit", units)):
        for mod in parts:
            ports = set(part_mods[mod][mod][0])
            found, anywhere = [], False
            for (owner, name), body in bodies.items():
                at = named[(owner, name)].get(mod)
                if owner == mod or at is None:
                    continue
                for inst, conn in _instances_of(body, mod, at):
                    anywhere = True
                    bad = sorted(set(conn) - ports)
                    if bad:
                        raise PowerError(
                            f"stitch: {name}.{inst} connects port(s) "
                            f"{', '.join(bad)} that {mod}'s netlist does not "
                            "have")
                    if owner == "remainder" and name == top:
                        found.append(inst)
            if kind == "domain module":
                if not any(_instances_of(b, mod, named[("remainder", m)][mod])
                           for m, (_, b) in rem.items()
                           if mod in named[("remainder", m)]):
                    raise PowerError(f"stitch: the remainder does not "
                                     f"instantiate domain module {mod}")
                insts[mod] = found
            elif not anywhere:
                raise PowerError(f"stitch: no netlist instantiates unit "
                                 f"{mod}")
    parts = [f"// Hierarchical netlist of {top}, stitched by "
             "circt_flow.power: the remainder, then one module per power "
             "domain" + (" and per synthesis unit" if units else "")
             + ".\n", remainder.rstrip() + "\n"]
    for mod, text in domains.items():
        parts.append(f"\n// ---- power domain module {mod} ----\n")
        parts.append(text.rstrip() + "\n")
    for mod, text in units.items():
        parts.append(f"\n// ---- synthesis unit {mod} ----\n")
        parts.append(text.rstrip() + "\n")
    return "".join(parts), insts


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_flow(path: Path, top: str, period: int, core: Path,
                profile: Path, rail: str, note: str,
                target: Optional[int] = None,
                extra: Optional[dict] = None) -> None:
    design = {"top_module": top, "clock_period_ps": period,
              "core_mlir": core.name}
    if target is not None:
        design["abc_delay_target_ps"] = target
    path.write_text(f"# Generated by circt_flow.power: {note}\n" + yaml.safe_dump(
        {"design": design,
         "pdk": {"profile": str(profile), "rail": rail},
         # The stitched netlist is buffered per module after the intent
         # step (fanout.run_power), not each domain's own.
         "fanout_buffer": False,
         # a unit's own ABC recipe / partition count (power.units entry)
         **(extra or {})},
        sort_keys=False))


def domain_timing(cfg, text: str, top: str, name: str, rail: str,
                  paths: List[str], clock_names=()) -> dict:
    """A domain's mapping-target derivation (modes.derive_target, with
    the flop overhead of `rail`'s setup-corner flops) and the ports of its
    module that a clock reaches. `paths` empty: the top itself (every top
    port reaches it)."""
    from . import modes as modes_mod
    from .pipeline import mapping_target
    mlist = cfg.design.effective_modes()
    clock_ports = {p for m in mlist for c in m.clocks.values()
                   for p in c.ports}
    if paths:
        feeding, mod_clk = set(), set()
        for p in paths:
            env, _ = modes_mod.feeding_ports(text, top, p)
            for port, srcs in env.items():
                feeding |= srcs
                if srcs & clock_ports:
                    mod_clk.add(port)
    else:
        feeding = None
        mod_clk = clock_ports & set(
            modes_mod._ARG.findall(modes_mod._module_text(text, top)[0]))
    rec = mapping_target(cfg.design, name, feeding, list(clock_names) or None,
                         rail)
    rec["clock_ports"] = sorted(mod_clk)
    print(modes_mod.log_target(rec, "[power] mapping target"))
    return rec


def _sub_options(parent, flow_yaml: Path) -> None:
    """The parent's `options:` mapping into a generated flow.yaml."""
    # The parent flow.yaml's `options:` mapping reaches the sub-run through
    # its generated flow.yaml (the same source, "recipe"); the parent's
    # sections (shift_select:, ...) do not, as before.
    po = getattr(parent.settings, "from_options", None) or {}
    if po:
        import yaml
        doc = yaml.safe_load(Path(flow_yaml).read_text()) or {}
        doc["options"] = dict(po)
        head = Path(flow_yaml).read_text().splitlines()[0]
        Path(flow_yaml).write_text(
            (head + "\n" if head.startswith("#") else "")
            + yaml.safe_dump(doc, sort_keys=False))


def _sub_config(parent, flow_yaml: Path, out: Path):
    from .config import FlowConfig
    ov = {k: v for k, v in parent.load_overrides.items()
          if k not in ("partition_workdir", "directives", "run_sta",
                       "run_vt_swap")}
    saved = dict(os.environ)       # loading may apply the pack's env defaults
    try:
        return FlowConfig.load(flow_yaml, out, root=parent.root, **ov)
    finally:
        os.environ.clear()
        os.environ.update(saved)


def _sub_run(parent, flow_yaml: Path, out: Path):
    """The ordinary single-domain flow on a generated flow.yaml (the
    parent's options written into it by _sub_options), with the parent's command-line
    overrides; the pack's flow.env defaults it applies do not leak into the
    next sub-run."""
    from . import pipeline
    _sub_options(parent, flow_yaml)      # idempotent: the same text again
    sub = _sub_config(parent, flow_yaml, out)
    saved = dict(os.environ)
    try:
        pipeline.run(sub)
    finally:
        os.environ.clear()
        os.environ.update(saved)
    return sub


_RAIL_CELLS: Dict[tuple, frozenset] = {}


def _rail_cells(libs) -> frozenset:
    """techpack.liberty_cells(libs), read once per set of liberties (as
    they are on disk) in a process: every part on a rail checks against
    the same ones, which can be hundreds of MB of liberty text."""
    from .techpack import liberty_cells
    key = tuple((str(p), os.stat(p).st_mtime_ns, os.stat(p).st_size)
                for p in libs)
    if key not in _RAIL_CELLS:
        _RAIL_CELLS[key] = frozenset(liberty_cells(libs))
    return _RAIL_CELLS[key]


def _cells_outside(netlist: Path, libs, skip=(), black_boxes=()
                   ) -> Tuple[int, List[str], Dict[str, int]]:
    """(cell instances, cell types not in `libs`, {black box: instances})
    of a mapped netlist's leaf instances (types defined as modules in it,
    and `skip`, the black-boxed domain modules and units, are not cells;
    `black_boxes`, the design's own external modules that no liberty of
    the rail defines, such as memory macros, are counted apart)."""
    cells = _rail_cells(libs)
    text = netlist.read_text()
    mods = set(verilog_modules(text)) | set(skip)
    n, unknown, boxes = 0, set(), {}
    for t in re.findall(r"^\s*(\w+)\s+(?:\\\S+|\w+)\s*\(", text, re.M):
        if t in ("module", "assign", "input", "output", "wire", "reg") \
                or t in mods:
            continue
        if t in cells:
            n += 1
        elif t in black_boxes:
            boxes[t] = boxes.get(t, 0) + 1
        else:
            unknown.add(t)
    return n, sorted(unknown), dict(sorted(boxes.items()))


def _record(sub, rail_obj, extra: dict, skip=(), black_boxes=()) -> dict:
    libs = [Path(p) for p in sub.design.synth_lib_tt]
    n, outside, boxes = _cells_outside(sub.netlist, rail_obj.liberties, skip,
                                       black_boxes)
    return {
        **extra,
        "rail": sub.design.rail,
        "voltage": sub.design.voltage,
        "module": sub.design.top_module,
        "liberties": [str(p) for p in libs],
        "primary_liberty": str(libs[0]),
        "primary_liberty_sha256": _sha256(libs[0]),
        "abc_read_lib_args": sub.abc_read_lib_args,
        "abc_script_file": (str(sub.abc_script_file)
                            if sub.abc_script_file else None),
        "clock_period_ps": sub.design.clock_period_ps,
        "abc_delay_target_ps": sub.design.abc_target_ps,
        "flow_config": str(sub.config_path),
        "out_dir": str(sub.out_dir),
        "netlist": str(sub.netlist),
        "openroad_netlist": (str(sub.openroad_netlist)
                             if sub.openroad_netlist.exists() else None),
        "cell_instances": n,
        "cells_not_in_rail_liberties": outside,
        **({"black_boxes": boxes} if boxes else {}),
    }


def _unit_extra(sets, config_path) -> Optional[dict]:
    """A unit's settings for its generated flow.yaml: the ABC recipe as an
    absolute path (relative to the flow.yaml that names it)."""
    if not sets:
        return None
    out = dict(sets)
    if "abc_script_file" in out:
        p = Path(out["abc_script_file"])
        if not p.is_absolute():
            p = Path(config_path).resolve().parent / p
        if not p.is_file():
            raise PowerError(f"power.units: abc_script_file {p} not found")
        out["abc_script_file"] = str(p)
    return out


@dataclass
class Part:
    kind: str                      # unit, domain, remainder
    name: str
    module: str
    rail: str
    dir: Path
    flow_yaml: Path
    core: Path


_PART_KEY = ".power_part_key"
_KEY_SCHEME = "v2:"
_SYMREF = re.compile(r"@([A-Za-z_][A-Za-z0-9_$.]*)")
_EXT_DECL = re.compile(r"^\s*hw\.module\.extern(?: private)? @([^\s(]+)\(")


def canonical_core(text: str) -> str:
    """A part's core MLIR with its private (non-extern) modules renamed in
    order of definition (@__m0, @__m1, ...). The elaboration numbers a
    parameterization globally (cip_fp_rnd_632), so an unrelated change
    elsewhere in the design renames modules a part merely contains; this
    form does not change with it, nor with external modules declared but
    not instantiated (dropped). Its top (public) and its external modules
    (black boxes, other units, cells) keep their names: its netlist
    instantiates them by name."""
    # external modules it does not instantiate (a public declaration survives
    # symbol-dce): a black box added elsewhere in the design is not its input
    refs: Dict[str, int] = {}
    for m in _SYMREF.finditer(text):
        refs[m.group(1)] = refs.get(m.group(1), 0) + 1
    lines = [l for l in text.split("\n")
             if not ((x := _EXT_DECL.match(l)) and refs.get(x.group(1), 0) <= 1)]
    text = "\n".join(lines)
    names = {}
    for m in _MOD_HDR.finditer(text):
        if not m.group("ext") and m.group("priv"):
            names.setdefault(m.group("name"), f"__m{len(names)}")
    if not names:
        return text
    return _SYMREF.sub(lambda m: "@" + names.get(m.group(1), m.group(1)), text)


def _part_keys(core: Path, fy: Path) -> Tuple[str, str]:
    """(the key, the earlier key scheme's): sha256 of the canonical core MLIR
    and the flow.yaml; the earlier scheme hashed the core as written."""
    raw, flow = core.read_bytes(), fy.read_bytes()
    h = hashlib.sha256()
    h.update(canonical_core(raw.decode()).encode())
    h.update(flow)
    old = hashlib.sha256()
    old.update(raw)
    old.update(flow)
    return _KEY_SCHEME + h.hexdigest(), old.hexdigest()


def _prepare_part(cfg, kind, name, module, rail, pdir: Path, cut_text: str,
                  period, t, profile_path, note, extra=None) -> Part:
    """A part's directory: its cut, extracted core MLIR and standalone
    flow.yaml (re-runnable on its own: python -m circt_flow flow.yaml
    <dir>), and its input key (canonical_core: renumbering elsewhere in the
    design does not change it; a key of the earlier scheme for the same
    inputs is accepted and rewritten). When the key changes, the part's
    earlier netlists are moved aside (*.superseded), never reused for other
    inputs."""
    import shutil
    pdir.mkdir(parents=True, exist_ok=True)
    cut = pdir / f"{module}_cut.mlir"
    cut.write_text(cut_text)
    core = pdir / f"{module}_extracted.mlir"
    _symbol_dce(cfg.circt_opt, cut, core)
    fy = pdir / "flow.yaml"
    _write_flow(fy, module, int(round(t["period_ps"])) if t else period, core,
                profile_path, rail, note, t["target_ps"] if t else None, extra)
    _sub_options(cfg, fy)
    key, old_key = _part_keys(core, fy)
    kf = pdir / _PART_KEY
    stored = kf.read_text().strip() if kf.exists() else None
    if stored not in (key, old_key):
        # other inputs: the earlier netlists are not this part's any more;
        # kept aside (.superseded), never reused
        sub = _sub_config(cfg, fy, pdir)
        moved = 0
        for p in (sub.netlist, sub.openroad_netlist):
            if p.exists():
                p.replace(p.with_name(p.name + ".superseded"))
                moved += 1
        if moved:
            print(f"[power] {kind} {name}: inputs changed; earlier netlists "
                  f"kept as *.superseded")
    if stored != key:
        kf.write_text(key + "\n")
    return Part(kind, name, module, rail, pdir, fy, core)


def _run_part(cfg, part: Part):
    """The part's sub-run, or its earlier result when its key still matches
    and its netlists are there (from an earlier power run, or from running
    its flow.yaml on its own, e.g. one cluster job per part)."""
    sub = _sub_config(cfg, part.flow_yaml, part.dir)
    done = sub.netlist.exists() and (sub.openroad_netlist.exists()
                                     or not os.environ.get("SV2V"))
    if done:
        print(f"[power] {part.kind} {part.name}: reusing {sub.netlist}")
        return sub
    print(f"[power] {part.kind} {part.name}: synthesizing {part.module} on "
          f"{part.rail} -> {part.dir}")
    return _sub_run(cfg, part.flow_yaml, part.dir)


def run(cfg, pnr: bool = False) -> Path:
    """The power-domain flow for `cfg` (whose design.power is set). Returns
    <out>/power_domains.json."""
    from . import profile as profile_mod
    from . import stages

    if pnr:
        raise PowerError("power: --pnr is not supported with power domains "
                         "yet (P&R needs per-instance libraries)")
    if (cfg.directives.dont_touch_names or cfg.directives.dont_gate_names):
        raise PowerError("power: --dont-touch/--dont-gate are not supported "
                         "with power domains yet")
    d = cfg.design
    top, out = d.top_module, cfg.out_dir
    prof = profile_mod.load(d.profile)
    # what the intent step at the end needs from the config, checked before
    # elaboration and the hours of synthesis (it runs when sv2v is available)
    if not (d.power_options or {}).get("prepare_only") and (
            os.environ.get("SV2V")
            or stages._docker_image_present(cfg.sv2v_docker_image)):
        from . import intent
        try:
            intent.check_clock_ports(d.effective_modes(), d.clock_port)
        except intent.IntentError as e:
            raise PowerError(f"power: {e}; the per-mode SDCs written at the "
                             "end need it") from e
    domains = d.power

    # 1. The whole design, elaborated once.
    hier = out / "hier"
    hier.mkdir(parents=True, exist_ok=True)
    print(f"[power] elaborating {top} -> {hier}")
    if d.core_mlir is None and d.manifest is None:
        raise PowerError("power: needs design.manifest or design.core_mlir "
                         "(the lower_ibex.sh front end is not supported)")
    core = stages.run_lower_ibex(dataclasses.replace(cfg, out_dir=hier))
    text = core.read_text()
    mods = parse_hierarchy(text)
    resolved = resolve(domains, mods, top)
    # the design's own external modules (memory macros, IP stubs, cells the
    # RTL instantiates): a cell of a rail's liberties is checked as a cell,
    # anything else is a black box, counted per part rather than refused
    externs = sorted(m for m, v in mods.items() if v.extern)
    for r in resolved:
        print(f"[power] domain {r.domain.name}: {', '.join(r.instances)} "
              f"({r.module}) on {r.domain.rail}")

    profile_path = Path(d.profile).resolve()
    period = d.clock_period_ps
    # Per-domain mapping targets (modes: / mapping_target:), else every
    # domain maps at the top's clock_period_ps as before.
    timing: Dict[str, dict] = {}
    if d.calibrate:
        for r in resolved:
            timing[r.domain.name] = domain_timing(
                cfg, text, top, r.domain.name, r.domain.rail, r.instances,
                r.domain.clocks)
        timing["remainder"] = domain_timing(cfg, text, top, "remainder",
                                            prof.default_rail, [])

    # 1b. Synthesis units (power.units): each module synthesized once, on
    #     the rail of the domain it sits in, before what instantiates it; a
    #     black box in every other cut.
    opts = d.power_options or {}
    units = plan_units(opts.get("units", []), mods, top, resolved,
                       prof.default_rail)
    unit_names = [u.module for u in units]

    def cut_text(new_top: str, also: List[str] = ()) -> str:
        inner = [m for m in reachable(mods, new_top)[1:] if m in unit_names]
        return blackbox(make_top(text, mods, new_top),
                        sorted(set(inner) | set(also)))

    # 2. Every part prepared: the units, each domain on its own rail, and
    #    the rest of the design on the default rail (domains and the units
    #    outside them black-boxed; units inside a domain are gone with it).
    parts: List[Part] = []
    for u in units:
        parts.append(_prepare_part(
            cfg, "unit", u.module, u.module, u.rail,
            (out / "units" / u.module).resolve(), cut_text(u.module), period,
            timing.get(u.domain or "remainder"), profile_path,
            f"synthesis unit {u.module} of {top}"
            + (f" (domain {u.domain})" if u.domain else ""),
            _unit_extra(opts.get("unit_settings", {}).get(u.module),
                        cfg.config_path)))
    for r in resolved:
        parts.append(_prepare_part(
            cfg, "domain", r.domain.name, r.module, r.domain.rail,
            (out / "domains" / r.domain.name).resolve(), cut_text(r.module),
            period, timing.get(r.domain.name), profile_path,
            f"power domain {r.domain.name} of {top}"))
    in_domains = {m for r in resolved for m in reachable(mods, r.module)}
    parts.append(_prepare_part(
        cfg, "remainder", "remainder", top, prof.default_rail,
        (out / "remainder").resolve(),
        blackbox(make_top(text, mods, top),
                 sorted({r.module for r in resolved}
                        | {m for m in reachable(mods, top)[1:]
                           if m in unit_names and m not in in_domains})),
        period, timing.get("remainder"), profile_path,
        f"the rest of {top} (power domains black-boxed)",
        _unit_extra(opts.get("remainder_settings"), cfg.config_path)))
    if opts.get("prepare_only"):
        pj = out / "power_parts.json"
        pj.write_text(json.dumps([{
            "kind": p.kind, "name": p.name, "module": p.module,
            "rail": p.rail, "dir": str(p.dir),
            "flow_yaml": str(p.flow_yaml)} for p in parts], indent=1) + "\n")
        print(f"[power] prepare_only: {len(parts)} part(s), each runnable on "
              f"its own (python -m circt_flow <dir>/flow.yaml <dir>); a later "
              f"run reuses their results -> {pj}")
        return pj

    # 3. Each part synthesized (or reused).
    subs = {(p.kind, p.name): _run_part(cfg, p) for p in parts}
    unit_records, unit_netlists, unit_or = [], {}, {}
    for u in units:
        usub = subs[("unit", u.module)]
        unit_records.append(_record(usub, prof.rails[u.rail], {
            "domain": u.domain, "instances": u.instances,
            "units_inside": u.inner}, skip=u.inner, black_boxes=externs))
        unit_netlists[u.module] = usub.netlist.read_text()
        unit_or[u.module] = usub.openroad_netlist
    records = []
    dom_netlists: Dict[str, str] = {}
    dom_or = {}
    for r in resolved:
        sub = subs[("domain", r.domain.name)]
        if sub.design.rail != r.domain.rail:  # never: the flow.yaml names it
            raise PowerError(f"power: domain {r.domain.name} ran on "
                             f"{sub.design.rail}")
        t = timing.get(r.domain.name)
        rec = _record(sub, prof.rails[r.domain.rail], {
            "name": r.domain.name, "instances": r.instances},
            skip=[m for m in reachable(mods, r.module)[1:]
                  if m in unit_names], black_boxes=externs)
        if t:
            rec["mapping_target"] = t
        records.append(rec)
        dom_netlists[r.module] = sub.netlist.read_text()
        dom_or[r.module] = sub.openroad_netlist
    rsub = subs[("remainder", "remainder")]
    t = timing.get("remainder")

    # 4. Stitch.
    cfg.synth_dir.mkdir(parents=True, exist_ok=True)
    netlist, insts = stitch(rsub.netlist.read_text(), top, dom_netlists,
                            unit_netlists)
    cfg.netlist.write_text(netlist)
    print(f"[power] stitched hierarchical netlist -> {cfg.netlist}")
    # The OpenSTA-compatible netlist: stitched from each part's own (sv2v
    # once per part, bounded by the largest part), else from the whole.
    or_parts = [rsub.openroad_netlist, *dom_or.values(), *unit_or.values()]
    if all(p.exists() for p in or_parts):
        or_text, _ = stitch(rsub.openroad_netlist.read_text(), top,
                            {m: p.read_text() for m, p in dom_or.items()},
                            {m: p.read_text() for m, p in unit_or.items()})
        cfg.openroad_netlist.write_text(or_text)
        print(f"[power] OpenSTA-compatible netlist stitched from the parts' "
              f"-> {cfg.openroad_netlist}")
    else:
        stages.opensta_compat_netlist(cfg)

    rec_rem = _record(rsub, prof.rails[prof.default_rail],
                      {"name": "remainder", "instances": []},
                      skip=[r.module for r in resolved] + unit_names,
                      black_boxes=externs)
    if t:
        rec_rem["mapping_target"] = t
    for rec in records:
        rec["netlist_instances"] = insts.get(rec["module"], [])
    summary = {
        "top": top,
        "profile": str(profile_path),
        "default_rail": prof.default_rail,
        "rails": {n: {"voltage": rr.voltage,
                      "liberties": [str(p) for p in rr.liberties],
                      **({"corners": {c: [str(p) for p in ls]
                                      for c, ls in rr.corners.items()}}
                         if rr.corners else {})}
                  for n, rr in prof.rails.items()},
        "level_shifters": [str(p) for p in prof.level_shifters],
        **({"corners": {"names": prof.corner_names,
                        **prof.corner_roles}} if prof.corner_names else {}),
        **({"modes": {m.name: {
            "sdc": str(m.sdc) if m.sdc else None,
            "clocks": {c.name: {"period_ps": c.period_ps,
                                "ports": list(c.ports)}
                       for c in m.clocks.values()}}
            for m in d.effective_modes()}} if timing else {}),
        "netlist": str(cfg.netlist),
        "openroad_netlist": (str(cfg.openroad_netlist)
                             if cfg.openroad_netlist.exists() else None),
        "domains": records,
        "remainder": rec_rem,
        **({"units": unit_records} if unit_records else {}),
    }
    js = out / "power_domains.json"
    js.write_text(json.dumps(summary, indent=2) + "\n")
    bad = [r["name"] for r in records + [rec_rem]
           if r["cells_not_in_rail_liberties"]] + [
        "unit " + r["module"] for r in unit_records
        if r["cells_not_in_rail_liberties"]]
    if bad:
        raise PowerError(f"power: {', '.join(bad)} use cells that are not in "
                         f"their rail's liberties; see {js}")
    print(f"[power] domains -> {js}")

    # 5. Power intent: crossings, UPF, per-mode SDCs, and (opt-in) level
    #    shifters in the OpenSTA netlist. Needs that netlist (sv2v).
    from . import intent
    # the netlist parse, shared by the stages below: each reads the stitched
    # netlist again, most of its modules as the stage before left them
    memo: dict = {}
    if cfg.openroad_netlist.exists():
        summary["intent"] = intent.run(
            cfg, prof, records,
            black_boxes={m: p for m, p in extern_ports(text).items()
                         if m in externs},
            insert=opts.get("insert_level_shifters", False),
            ground=opts.get("ground", "VSS"), memo=memo)
        js.write_text(json.dumps(summary, indent=2) + "\n")
    elif opts.get("insert_level_shifters"):
        raise PowerError("power.insert_level_shifters needs the "
                         "OpenSTA-compatible netlist (sv2v)")
    else:
        print("[power] WARNING: no OpenSTA-compatible netlist (sv2v); no "
              "crossings, UPF or per-mode SDCs written")

    # 6. Fanout buffering, per module on its rail, with the rail's buffer
    #    (flow.fanout_buffer of the pack or the rail; the domain sub-runs do
    #    not buffer).
    if d.fanout_override is not False and cfg.openroad_netlist.exists():
        from . import fanout, profile as profile_mod
        specs = fanout.rail_specs(profile_mod.load(d.profile),
                                  d.fanout_override, "power flow")
        if any(sp is not None for sp in specs.values()):
            summary["fanout"] = str(cfg.out_dir / "fanout.json")
            fanout.run_power(cfg, specs, summary, memo=memo)
            js.write_text(json.dumps(summary, indent=2) + "\n")

    # 7. Threshold-voltage swap per domain (opt-in).
    from . import vtswap
    vspec = vtswap.wanted(cfg)
    if vspec is not None:
        if not cfg.openroad_netlist.exists():
            raise PowerError("vt_swap needs the OpenSTA-compatible netlist "
                             "(sv2v)")
        summary["vt_swap"] = str(cfg.out_dir / "vt_swap.json")
        vtswap.run_power(cfg, vspec, summary, memo=memo)
        js.write_text(json.dumps(summary, indent=2) + "\n")

    # 8. Multi-corner multi-mode STA (opt-in).
    from . import sta
    spec = sta.wanted(cfg)
    if spec is not None:
        sta.run(cfg, spec, summary)
    return js
