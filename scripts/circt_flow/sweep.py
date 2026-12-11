"""Dead-cell sweep on the mapped netlist (`syn.cleanup.sweep_dead_cells`).

Registers are mapped to liberty cells before ABC runs (register-mapper),
and ABC only sees the combinational logic between them. When ABC proves
that a register's value is never needed (a mux arm whose select is
constant, a field a decoder never routes anywhere), it drops the logic
that read the register, but the register itself, its clock gate and the
logic that computes its next value stay: nothing after ABC removes a cell
whose outputs reach no endpoint.

This step removes them from the OpenSTA netlist. A library cell is dead
when none of its outputs reaches a live load. Live loads are:
- an output port of the top module;
- a pin of a cell that is itself live;
- a pin of an instance that is neither a library cell nor a module of the
  netlist (a black box, a macro): it counts as live;
- an input port of a child module whose net reaches a live load inside
  that child.
A cell reading its own output (a scan flop whose scan input is tied to
its own Q) does not keep itself alive. The analysis iterates to a fixed
point over all modules. Only library cells are removed, never module or
black-box instances, never a cell without outputs, and never a cell whose
name contains a dont_touch directive target.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Dict, Iterable, Optional, Set, Tuple

from . import vnetlist as vn


def _pin_dir_fn(mods: Dict[str, "vn.Module"], cells: Dict[str, object]):
    def pin_dir(cell: str, pin: str) -> Optional[str]:
        if cell in mods:
            return mods[cell].port_dir(pin) or "input"
        c = cells.get(cell)
        if c is None:
            return "input"            # unknown: every pin a (live) load
        d = c.pins.get(pin)
        return d if d in ("input", "output") else "input"
    return pin_dir


def dead_cells(text: str, cells: Dict[str, object], top: str,
               keep: Iterable[str] = ()) -> Dict[str, Set[str]]:
    """{module: {instance names of dead library cells}} of `text`."""
    mods = vn.parse(text)
    pin_dir = _pin_dir_fn(mods, cells)
    keep = [k for k in keep if k]
    info = {}
    for m, mod in mods.items():
        nets, where = vn.connectivity(mod, pin_dir)
        uniq = list({id(n): n for n in nets.values()}.values())
        insts = {i.name: i for i in mod.instances}
        ins_of: Dict[str, list] = {}       # instance -> nets it loads
        for n in uniq:
            for ep in n.loads:
                if ep[0] == "pin":
                    ins_of.setdefault(ep[1], []).append(n)
        info[m] = (mod, uniq, insts, ins_of)
    observed: Dict[str, Set[str]] = {m: set() for m in mods}
    observed[top] = {p for p in mods[top].ports if mods[top].decls[p].kind == "output"}
    live_in: Dict[str, Set[str]] = {m: set() for m in mods}
    dead: Dict[str, Set[str]] = {}

    def is_lib(m, name):
        c = info[m][2][name].cell
        return c in cells and c not in mods

    changed = True
    while changed:
        changed = False
        for m, (mod, nets, insts, ins_of) in info.items():
            live_nets = set()
            stack = []

            def mark(n):
                if id(n) not in live_nets:
                    live_nets.add(id(n))
                    stack.append(n)
            for n in nets:
                for ep in n.loads:
                    if ep[0] == "port":
                        live = ep[1] in observed[m]
                    else:
                        inst = insts[ep[1]]
                        if inst.cell in mods:
                            live = ep[2] in live_in[inst.cell]
                        elif inst.cell not in cells:
                            live = True
                        else:
                            live = any(k in inst.name for k in keep) or not any(
                                cells[inst.cell].pins.get(p) == "output" for p, _ in inst.conns)
                    if live:
                        mark(n)
                        break
            live_cells: Set[str] = set()
            while stack:
                n = stack.pop()
                d = n.driver
                if d is None or d[0] != "pin" or not is_lib(m, d[1]) or d[1] in live_cells:
                    continue
                live_cells.add(d[1])
                for x in ins_of.get(d[1], []):
                    mark(x)
            # child outputs that are read by a live net; input ports that matter
            for n in nets:
                d = n.driver
                if id(n) in live_nets and d is not None and d[0] == "pin" and \
                        insts[d[1]].cell in mods and d[2] not in observed[insts[d[1]].cell]:
                    observed[insts[d[1]].cell].add(d[2])
                    changed = True
            li = {n.driver[1] for n in nets if id(n) in live_nets and n.driver is not None
                  and n.driver[0] == "port"}
            if li != live_in[m]:
                live_in[m] = li
                changed = True
            dead[m] = {i.name for i in mod.instances if i.cell in cells and i.cell not in mods
                       and i.name not in live_cells and not any(k in i.name for k in keep)
                       and any(cells[i.cell].pins.get(p) == "output" for p, _ in i.conns)}
    return dead


def _remove(text: str, dead: Dict[str, Set[str]]) -> str:
    spans = vn.module_spans(text)
    for m, (a, b) in sorted(spans.items(), key=lambda kv: -kv[1][0]):
        names = dead.get(m)
        if not names:
            continue
        body = text[a:b]
        out = []
        for stmt in re.split(r"(?<=;)", body):
            mm = re.match(r"\s*(\\\S+|[A-Za-z_][\w$]*)\s+(\\\S+|[A-Za-z_][\w$]*)\s*\(", stmt)
            if mm and mm.group(2) in names:
                continue
            out.append(stmt)
        text = text[:a] + "".join(out) + text[b:]
    return text


def sweep(text: str, cells: Dict[str, object], top: str,
          keep: Iterable[str] = ()) -> Tuple[str, dict]:
    """`text` without its dead library cells; returns (text, stats)."""
    dead = dead_cells(text, cells, top, keep)
    stats = {"removed": sum(len(v) for v in dead.values()),
             "by_module": {m: len(v) for m, v in dead.items() if v}}
    area = 0.0
    insts = {}
    for m, mod in vn.parse(text).items():
        for i in mod.instances:
            insts[(m, i.name)] = i.cell
    for m, names in dead.items():
        for n in names:
            area += getattr(cells.get(insts[(m, n)]), "area", 0.0) or 0.0
    stats["area"] = round(area, 4)
    return (_remove(text, dead) if stats["removed"] else text), stats


def run(cfg) -> Optional[dict]:
    """The flow step (end of syn_map, on the OpenSTA netlist)."""
    from . import intent, options, profile as profile_mod
    if not options.of(cfg)["syn.cleanup.sweep_dead_cells"]:
        return None
    d = cfg.design
    nl = Path(cfg.openroad_netlist)
    text = nl.read_text()
    libs = (profile_mod.load(d.profile).libs_at(rail=d.rail) if d.profile is not None
            else list(d.synth_lib_tt))
    cells = intent.liberty_cells(libs)
    keep = list(getattr(cfg.directives, "dont_touch_names", None) or [])
    out, st = sweep(text, cells, d.top_module, keep)
    if st["removed"]:
        (cfg.synth_dir / f"{d.top_module}_presweep_openroad.v").write_text(text)
        nl.write_text(out)
    (Path(cfg.out_dir) / "sweep.json").write_text(json.dumps(st, indent=2) + "\n")
    print(f"[sweep] {st['removed']} dead cells removed ({st['area']} area units) -> {nl}")
    return st
