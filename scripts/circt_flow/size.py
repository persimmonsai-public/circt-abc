"""Synthesis-stage gate sizing (`syn.size.*`): OpenROAD's repair_design and
repair_timing on the UNPLACED mapped netlist.

ABC maps for depth with its own load model and every cell at its smallest
drive; the register mapper and the fanout stage do not size either. Until
P&R, a net with a hundred loads is driven by a D1 cell and the netlist's
timing is that of an unsized netlist, not of the logic. This step sizes it
in synthesis, before placement: every wire gets a negligible RC (the
resizer needs one; there is no placement, so every wire has zero length),
repair_design fixes slew, capacitance and fanout violations (with
`syn.size.max_fanout`, a fanout limit) by buffering and upsizing, and
repair_timing works the setup violations (upsizing, Vt swaps, buffering,
gate cloning) on the failing endpoints until `syn.size.repair_tns` percent
of them were tried.

Constants. OpenROAD's Verilog reader drops `assign n = 1'b0;` (and 1'b1):
the net is left undriven, the logic it feeds is timed as if it were live,
and write_verilog does not write the assign back, which would leave the
sized netlist with floating nets. So every constant assign of the input is
first replaced by an instance of the pack's tie cell (`tie: hi/lo`) named
`circt_size_tie_<n>` (OpenSTA propagates a tie cell's constant), those
nets are dont_touch for the repairs, and after write_verilog each such
instance becomes an `assign` again. The sized netlist therefore has the
same constants and cell kinds as the input plus buffers and resized cells;
its hierarchy is flattened (write_verilog writes the linked, flat design;
the instance names keep the hierarchical path).

The unsized netlist is kept as <top>_presize_openroad.v; the record goes
to <out>/size.json. OpenROAD runs in a docker image (`syn.size.image`,
binary `syn.size.openroad`), or, with an empty image, the binary itself.
It needs the cell LEFs (`syn.size.lef`, tech LEF first): the resizer only
works on cells it has a LEF master for.
"""
from __future__ import annotations

import glob
import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

ORFS_IMAGE = "openroad/orfs:26Q3-277-gf9ec54a6d"
OPENROAD_BIN = "/OpenROAD-flow-scripts/tools/install/OpenROAD/bin/openroad"
TIE_PREFIX = "circt_size_tie_"


class SizeError(RuntimeError):
    pass


# ------------------------------------------------------------ constants

_ASSIGN_CONST = re.compile(
    r"^([ \t]*)assign[ \t]+(\\\S+[ \t]|[A-Za-z_][\w$]*(?:[ \t]*\[\d+\])?)[ \t]*=[ \t]*"
    r"1'[bhd]([01])[ \t]*;[ \t]*$", re.M)
_PIN_CONST = re.compile(r"(\.\s*[A-Za-z_]\w*\s*\(\s*)1'[bhd]([01])(\s*\))")
_MODULE = re.compile(r"^[ \t]*module[ \t]+(\\\S+|[A-Za-z_][\w$]*)", re.M)
_ENDMODULE = re.compile(r"^[ \t]*endmodule\b", re.M)
# a sized constant literal (4'h0, 1121'h0, 2'b01) anywhere in an expression
_LIT = re.compile(r"\b(\d+)'([bhd])([0-9a-fA-F_]+)\b")
# the forms tie_constants ties directly: a whole 1-bit assign, a whole 1-bit pin
_ASSIGN_ONE = re.compile(r"^\s*assign\s+[^=]+=\s*1'[bhd][01]\s*;\s*$")
SPLIT_PREFIX = "circt_size_k"


def split_constants(text: str) -> Tuple[str, int]:
    """`text` with every constant literal OpenROAD would drop turned into a
    new wire SPLIT_PREFIX<n> driven bit by bit with 1-bit constant assigns
    (which tie_constants then ties); returns (text, bits). That covers a
    multi-bit literal (`assign o = 71'h0;`), a literal inside a concatenation
    (`assign o = {a, 2'h0, b};`, `.D({1'b0, x})`) and a multi-bit pin constant
    (`.A(4'h3)`); a whole 1-bit assign or pin constant is left as it is.
    OpenROAD's Verilog reader keeps none of the others: their nets would be
    undriven in the sized netlist."""
    n, bits = [0], [0]

    def wire(m, decls):
        w, base, v = int(m.group(1)), m.group(2), m.group(3).replace("_", "")
        val = int(v, {"b": 2, "h": 16, "d": 10}[base])
        name = f"{SPLIT_PREFIX}{n[0]}"
        n[0] += 1
        bits[0] += w
        decls.append(f"\twire [{w - 1}:0] {name};\n" + "".join(
            f"\tassign {name}[{i}] = 1'b{(val >> i) & 1};\n" for i in range(w)))
        return name

    out = []
    for line in text.splitlines(keepends=True):
        s = line.lstrip()
        if "'" not in line or not _LIT.search(line):
            out.append(line)
            continue
        decls = []
        if s.startswith("assign"):
            if _ASSIGN_ONE.match(line):
                out.append(line)
                continue
            lhs, rhs = line.split("=", 1)
            line = lhs + "=" + _LIT.sub(lambda m: wire(m, decls), rhs)
        elif not re.match(r"\s*(input|output|inout|wire|reg|module|parameter|localparam)\b", line):
            # pin connections, wherever they sit on the line; a whole 1-bit
            # constant (`.A(1'b0)`) is left to tie_constants
            def pin(m):
                if re.fullmatch(r"\s*1'[bhd][01]\s*", m.group(2)):
                    return m.group(0)
                return m.group(1) + _LIT.sub(lambda k: wire(k, decls), m.group(2)) + m.group(3)
            line = re.sub(r"(\.\s*[A-Za-z_]\w*\s*\()([^()]*)(\))", pin, line)
        out.append("".join(decls) + line)
    return "".join(out), bits[0]


def _cell_pin(spec: str, what: str) -> Tuple[str, str]:
    if not spec or ":" not in spec:
        raise SizeError(f"syn.size: the pack's tie.{what} must be CELL:PIN, got {spec!r}")
    c, p = spec.split(":", 1)
    return c.strip(), p.strip()


def tie_constants(text: str, tie: dict) -> Tuple[str, int]:
    """`text` with every constant (single-bit assigns `assign n = 1'b0;` and
    pin connections `.A(1'b0)` directly, every other literal after
    split_constants has made it single-bit assigns) driven by a tie cell
    instance named TIE_PREFIX<n> instead; returns (text, ties). A pin
    constant gets a new net `circt_size_tie_<n>_y` in its module."""
    hi = _cell_pin(tie.get("hi", ""), "hi")
    lo = _cell_pin(tie.get("lo", ""), "lo")
    text, _ = split_constants(text)
    n = [0]

    def inst(indent, val, net):
        c, p = hi if val == "1" else lo
        name = f"{TIE_PREFIX}{n[0]}"
        n[0] += 1
        return f"{indent}{c} {name} (.{p}({net}));"

    out, pos = [], 0
    for m in _MODULE.finditer(text):
        e = _ENDMODULE.search(text, m.end())
        if e is None:
            break
        if m.start() < pos:
            continue
        out.append(text[pos:m.start()])
        body = text[m.start():e.start()]
        # an escaped identifier (\a[b]) ends at whitespace: keep one space
        # after it, or `.Y(\a[b]));` would swallow the parenthesis
        body = _ASSIGN_CONST.sub(
            lambda a: inst(a.group(1), a.group(3),
                           a.group(2).rstrip() + (" " if a.group(2).startswith("\\") else "")),
            body)
        new_nets = []

        def pin(a):
            net = f"{TIE_PREFIX}{n[0]}_y"
            new_nets.append((net, inst("\t", a.group(2), net)))
            return a.group(1) + net + a.group(3)
        body = _PIN_CONST.sub(pin, body)
        if new_nets:
            body += "".join(f"\twire {w};\n{i}\n" for w, i in new_nets)
        out.append(body)
        pos = e.start()
    out.append(text[pos:])
    return "".join(out), n[0]


def untie(text: str, tie: dict) -> Tuple[str, int]:
    """Each TIE_PREFIX instance of the pack's tie cells in `text` (as
    OpenROAD's write_verilog writes it) back to `assign net = 1'b<v>;`."""
    hi = _cell_pin(tie.get("hi", ""), "hi")
    lo = _cell_pin(tie.get("lo", ""), "lo")
    cells = {hi[0]: (hi[1], "1"), lo[0]: (lo[1], "0")}
    pat = re.compile(
        r"^([ \t]*)(" + "|".join(re.escape(c) for c in cells) + r")[ \t]+"
        r"(\\\S*" + TIE_PREFIX + r"\d+\S*|" + TIE_PREFIX + r"\d+)[ \t]*"
        r"\(\s*\.(\w+)\s*\(\s*(\\\S+\s(?:\[\d+\])?|[^()\s]+)\s*\)\s*\)\s*;", re.M)
    count = [0]

    def sub(m):
        pin, val = cells[m.group(2)]
        if m.group(4) != pin:
            return m.group(0)
        count[0] += 1
        return f"{m.group(1)}assign {m.group(5).rstrip()} = 1'b{val};"
    return pat.sub(sub, text), count[0]


# ------------------------------------------------------------ the tcl

@dataclass
class SizeSpec:
    lefs: List[Path]
    libs: List[Path]
    sdc_text: str
    dont_use: List[str] = field(default_factory=list)
    repair_design: bool = True
    max_fanout: Optional[int] = None
    repair_tns: int = 100
    max_passes: int = 1000
    rounds: int = 1
    effort: Optional[str] = None
    image: str = ORFS_IMAGE
    openroad: str = OPENROAD_BIN


def lef_files(spec: str) -> List[Path]:
    """`syn.size.lef`: comma-separated files or globs, in order (tech LEF
    first); every entry must match at least one file."""
    out: List[Path] = []
    for w in (x.strip() for x in str(spec or "").split(",")):
        if not w:
            continue
        hits = sorted(glob.glob(os.path.expandvars(os.path.expanduser(w))))
        if not hits:
            raise SizeError(f"syn.size.lef: {w!r} matches no file")
        out += [Path(h).resolve() for h in hits if Path(h).resolve() not in out]
    if not out:
        raise SizeError("syn.size needs syn.size.lef (the tech LEF, then the cell LEFs)")
    return out


def tcl(spec: SizeSpec, netlist: Path, top: str, sdc: Path, out: Path,
        record: Path) -> str:
    def q(p):
        return "{" + str(p) + "}"
    t = "".join(f"read_lef {q(l)}\n" for l in spec.lefs)
    t += "".join(f"read_liberty {q(l)}\n" for l in spec.libs)
    t += f"read_verilog {q(netlist)}\nlink_design {top}\nread_sdc {q(sdc)}\n"
    for p in spec.dont_use:
        t += f"set_dont_use [get_lib_cells {{{p}}}]\n"
    t += ("set_wire_rc -signal -resistance 1e-6 -capacitance 1e-6\n"
          "set_wire_rc -clock -resistance 1e-6 -capacitance 1e-6\n"
          "set ties {}\n"
          "foreach c [get_cells -hierarchical *] {\n"
          f"  if {{[string match *{TIE_PREFIX}* [get_full_name $c]]}} {{ lappend ties $c }}\n"
          "}\n"
          "if {[llength $ties]} {\n"
          "  set_dont_touch $ties\n"
          "  foreach c $ties { foreach p [get_pins -of_objects $c] {"
          " set_dont_touch [get_nets -of_objects $p] } }\n"
          "}\n"
          f"set rf [open {q(record)} w]\n"
          "proc rec {rf what} {\n"
          "  puts $rf \"$what [sta::time_sta_ui [sta::worst_slack_cmd max]]"
          " [sta::time_sta_ui [sta::total_negative_slack_cmd max]]"
          " [llength [get_cells -hierarchical *]]\"\n"
          "  flush $rf\n"
          "}\n"
          "rec $rf start\n")
    if spec.repair_design:
        if spec.max_fanout:
            t += f"set_max_fanout {spec.max_fanout} [current_design]\n"
        # No -pre_placement, on purpose. Without it repair_design only resizes
        # an unplaced netlist; with it, it also runs its gain-based buffering
        # over the whole netlist (-buffer_gain 0 does not turn that off). With
        # no wires before placement every such buffer is only an extra stage:
        # on a processor core block, -pre_placement buffered most of the
        # design's nets for a handful of fanout violations and left the worst
        # slack several times worse than resizing alone. Fanout violations are
        # fixed by the fanout stage (fanout.py) before this step.
        t += "repair_design -max_utilization 100\nrec $rf design\n"
    if spec.repair_tns is not None and spec.repair_tns >= 0:
        # repair_timing stops when it cannot improve the worst endpoint any
        # more and leaves the rest of the failing endpoints as they are; each
        # further round starts again from the endpoints still failing
        # (syn.size.rounds).
        t += ("repair_timing -setup -skip_pin_swap -max_utilization 100 "
              f"-repair_tns {spec.repair_tns} -max_passes {spec.max_passes}"
              + (f" -effort {spec.effort}" if spec.effort else "")
              + "\nrec $rf timing\n") * max(1, spec.rounds)
    t += f"close $rf\nwrite_verilog {q(out)}\nexit\n"
    return t


def parse_record(text: str) -> dict:
    res = {}
    for l in text.splitlines():
        w = l.split()
        if len(w) >= 4:
            res[w[0]] = {"wns": float(w[1]), "tns": float(w[2]), "cells": int(w[3])}
    return res


def size(netlist: Path, top: str, out: Path, spec: SizeSpec, tie: dict) -> dict:
    """Size `netlist` (see the module docstring) into `out`; returns the
    record."""
    netlist, out = Path(netlist).resolve(), Path(out).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    text, ties = tie_constants(netlist.read_text(), tie)
    with tempfile.TemporaryDirectory(dir=out.parent) as td:
        td = Path(td)
        tied, sdc, raw, record = (td / "tied.v", td / "size.sdc",
                                  td / "sized_raw.v", td / "size.rec")
        tied.write_text(text)
        sdc.write_text(spec.sdc_text)
        script = td / "size.tcl"
        script.write_text(tcl(spec, tied, top, sdc, raw, record))
        files = [*spec.lefs, *spec.libs]
        if spec.image:
            # the binary is mounted too when it is a host file (a build of
            # OpenROAD outside the image)
            mounts = sorted({str(Path(f).parent) for f in files} | {str(td)}
                            | ({str(Path(spec.openroad).resolve().parent)}
                               if Path(spec.openroad).is_file() else set()))
            cmd = ["docker", "run", "--rm", "-u", f"{os.getuid()}:{os.getgid()}",
                   "-e", "HOME=/tmp", *[x for m in mounts for x in ("-v", f"{m}:{m}")],
                   spec.image, spec.openroad, "-no_init", "-no_splash", "-exit",
                   str(script)]
        else:
            cmd = [spec.openroad, "-no_init", "-no_splash", "-exit", str(script)]
        from . import stages as _st
        _st.record_step("size", *cmd)
        p = subprocess.run(cmd, capture_output=True, text=True)
        log = out.with_suffix(".size.log")
        log.write_text(p.stdout + p.stderr)
        if p.returncode != 0 or not raw.exists():
            raise SizeError(f"syn.size: OpenROAD failed ({p.returncode}), log {log}:\n"
                            f"{p.stdout[-3000:]}\n{p.stderr[-3000:]}")
        bad = [l for l in p.stdout.splitlines()
               if re.match(r"\[ERROR", l) or "black box" in l]
        if bad:
            raise SizeError("syn.size: OpenROAD reported:\n" + "\n".join(bad[:10]))
        res = parse_record(record.read_text())
        sized, back = untie(raw.read_text(), tie)
    # repair_design clones a tie cell that drives many loads (the clones keep
    # the instance name as a prefix, so they come back as assigns too): more
    # is fine, fewer means a constant was lost.
    if back < ties:
        raise SizeError(f"syn.size: {ties} constants tied, {back} found again in "
                        "OpenROAD's netlist")
    out.write_text(sized)
    res.update({"constants": ties, "log": str(log)})
    for k in ("Inserted", "Resized", "Cloned"):
        res[k.lower()] = [l.strip() for l in (p.stdout).splitlines() if k in l]
    return res


# ------------------------------------------------------------ the flow step

def spec_from(cfg) -> SizeSpec:
    from . import intent, options, profile as profile_mod
    S = options.of(cfg)
    d = cfg.design
    # the profile's setup-corner liberties for the run's rail, else the
    # flow's own (a flow without a profile)
    if d.profile is not None:
        libs = profile_mod.load(d.profile).libs_at(rail=d.rail)
    else:
        libs = list(d.synth_lib_tt)
    if S["syn.size.sdc"]:
        sdc_text = Path(S["syn.size.sdc"]).read_text()
    else:
        modes = list(d.effective_modes())
        tight = min(modes, key=lambda m: min(
            (c.period_ps for c in m.clocks.values() if c.ports),
            default=float("inf")))
        paths = intent.write_mode_sdcs(cfg.out_dir / "size_sdc", [tight],
                                       d.top_module, d.time_unit, d.clock_port)
        sdc_text = Path(paths[tight.name]).read_text()
    extra = [x for x in re.split(r"[,\s]+", S["syn.size.dont_use"] or "") if x]
    return SizeSpec(lefs=lef_files(S["syn.size.lef"]), libs=[Path(l).resolve() for l in libs],
                    sdc_text=sdc_text, dont_use=list(d.dont_use or []) + extra,
                    repair_design=S["syn.size.repair_design"],
                    max_fanout=S["syn.size.max_fanout"],
                    repair_tns=S["syn.size.repair_tns"],
                    max_passes=S["syn.size.max_passes"],
                    rounds=S["syn.size.rounds"],
                    effort=S["syn.size.effort"],
                    image=S["syn.size.image"] if S["syn.size.image"] is not None else ORFS_IMAGE,
                    openroad=S["syn.size.openroad"] or OPENROAD_BIN)


def run(cfg) -> Optional[dict]:
    """The flow step (the fanout stage, after any fanout buffering, when
    syn.size.enable): size the run's OpenSTA netlist in place."""
    from . import options
    if not options.of(cfg)["syn.size.enable"]:
        return None
    d = cfg.design
    if d.power is not None:
        raise SizeError("syn.size: not supported in a power flow")
    tie = dict(getattr(d, "tie", None) or {})
    if not tie.get("hi") or not tie.get("lo"):
        raise SizeError("syn.size needs the pack's tie cells (tie: hi/lo) to hold the "
                        "netlist's constants while OpenROAD runs")
    spec = spec_from(cfg)
    nl = Path(cfg.openroad_netlist)
    keep = cfg.synth_dir / f"{d.top_module}_presize_openroad.v"
    keep.write_text(nl.read_text())
    out = cfg.synth_dir / f"{d.top_module}_sized_openroad.v"
    res = size(keep, d.top_module, out, spec, tie)
    out.replace(nl)
    res.update({"presize_netlist": str(keep), "netlist": str(nl),
                "lefs": [str(l) for l in spec.lefs], "dont_use": spec.dont_use,
                "max_fanout": spec.max_fanout, "repair_tns": spec.repair_tns})
    (Path(cfg.out_dir) / "size.json").write_text(json.dumps(res, indent=2) + "\n")
    st, en = res.get("start", {}), res.get("timing", res.get("design", {}))
    print(f"[size] WNS {st.get('wns')} -> {en.get('wns')}, TNS {st.get('tns')} -> "
          f"{en.get('tns')}, cells {st.get('cells')} -> {en.get('cells')}, "
          f"{res['constants']} constants tied -> {nl}")
    return res
