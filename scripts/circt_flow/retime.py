"""Register retiming in the structural stage (`syn.retime.*`).

`retime-registers` (mapper/lib/RegisterMapper/RetimeRegistersPass.cpp) runs
on plain `seq.firreg`s right before `register-mapper`: after clock gating and
the register clean-ups, before flops are chosen. This module builds its
command-line arguments and, with `syn.retime.verify`, proves the retimed IR
sequentially equivalent to the IR before it (scripts/verify/seq_equiv.py).

Delay model. The pass balances logic depth in and-inverter levels. For
`mode=target` it converts the clock period into levels with a per-level
delay, `syn.retime.node_delay_ps`, which by default is derived from the
library: the delay of its fastest two-input NAND (else AND) at a load of
three of its own inputs, times LEVEL_FACTOR. LEVEL_FACTOR is the ratio of the
OpenSTA delay of a mapped multiplier to that delay times its AIG depth,
measured on ASAP7 and GT3 (doc/retiming.md, "Delay calibration"). The flop
overhead subtracted from the period is the library's worst clock-to-Q +
setup (modes.flop_overhead, the same figure the ABC mapping target uses).
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Callable, List, Optional, Sequence

from . import modes

ROOT = Path(__file__).resolve().parents[2]

# OpenSTA logic delay of mapped RETIMED blocks (min period - flop overhead,
# I/O delays = flop clock-to-Q / setup) over (AIG levels after retiming x
# NAND2 delay at fanout 3), the ip-lib's pipelined blocks: median 1.27 on
# ASAP7, 1.53 on GT3 (unretimed blocks: 0.95 / 1.05); see doc/retiming.md,
# "Delay calibration".
LEVEL_FACTOR = 1.4

# delay_model typed: OpenSTA delay of the sized, mapped stage over the
# model's ps (library cells at one load per AIG node, fanout term with
# fanout_limit 8); a tech pack calibrates it for its library with
# syn.retime.typed_factor (doc/retiming.md, "Delay calibration"). Only
# mode=target and the input arrivals depend on it: min_period balances
# relative delays.
TYPED_FACTOR = 1.2

def _norm(fn: str) -> str:
    """A liberty function without blanks, redundant parentheses around a
    literal and outer parentheses: "((!A)|(!B))" -> "!A|!B"."""
    f = re.sub(r"\s+", "", fn)
    f = re.sub(r"\((!?\w+)\)", r"\1", f)
    while f.startswith("(") and f.endswith(")"):
        depth = 0
        for i, ch in enumerate(f):
            depth += ch == "("
            depth -= ch == ")"
            if depth == 0 and i < len(f) - 1:
                break
        else:
            f = f[1:-1]
            continue
        break
    return f


_NAND_FUNCS = (re.compile(r"^!\((\w+)[&*](\w+)\)$"), re.compile(r"^!(\w+)[|+]!(\w+)$"))
_AND_FUNCS = (re.compile(r"^(\w+)[&*](\w+)$"),)
_CELL = re.compile(r'^[ \t]*cell\s*\(\s*"?([A-Za-z0-9_]+)"?\s*\)\s*\{', re.M)


def gate_delay_ps(libs: Sequence[Path], exclude: Sequence[str] = ()) -> dict:
    """Delay of the library's fastest 2-input NAND (else AND), output
    rise/fall averaged, at the smallest input transition and a load of three
    of its own input pins."""
    import fnmatch
    from .profile import _block_end
    best = None
    for lib in libs:
        text = Path(lib).read_text(errors="ignore")
        m = re.search(r'time_unit\s*:\s*"?([^";]+)"?\s*;', text)
        unit = modes.unit_ps(m.group(1).strip() if m else "1ns")
        templates = {}
        for tm in re.finditer(r'^[ \t]*lu_table_template\s*\(', text, re.M):
            g = modes.parse_group(text[tm.start():_block_end(
                text, text.index("{", tm.start()))])
            templates[g.args[0]] = g
        for kind, pats in (("nand2", _NAND_FUNCS), ("and2", _AND_FUNCS)):
            for cm in _CELL.finditer(text):
                name = cm.group(1)
                if any(fnmatch.fnmatchcase(name, x) for x in exclude):
                    continue
                body = text[cm.start():_block_end(text, cm.end() - 1)]
                fm = re.search(r'function\s*:\s*"([^"]+)"', body)
                if not fm or not any(p.match(_norm(fm.group(1))) for p in pats):
                    continue
                if re.search(r"^\s*(ff|latch)\s*\(", body, re.M):
                    continue
                g = modes.parse_group(body)
                pins = [p for p in g.groups if p.kind == "pin"]
                ins = [p for p in pins if p.attrs.get("direction") == "input"]
                outs = [p for p in pins if p.attrs.get("direction") == "output"]
                if len(ins) != 2 or len(outs) != 1:
                    continue
                try:
                    cap = max(float(p.attrs["capacitance"]) for p in ins)
                except (KeyError, ValueError):
                    continue
                d = []
                for t in outs[0].sub("timing"):
                    d += [modes.eval_table(x, templates, 3 * cap)
                          for x in t.groups if x.kind in ("cell_rise", "cell_fall")]
                if not d:
                    continue
                ps = sum(d) / len(d) * unit
                rank = 0 if kind == "nand2" else 1
                if best is None or (rank, ps) < (best["rank"], best["delay_ps"]):
                    best = {"kind": kind, "rank": rank, "cell": name,
                            "library": Path(lib).name, "delay_ps": round(ps, 3)}
            if best is not None and best["kind"] == "nand2":
                break
    if best is None:
        raise modes.ModeError("syn.retime: no two-input NAND or AND cell in "
                              + ", ".join(Path(p).name for p in libs))
    return best


def _truth(fn: str, pins: Sequence[str]) -> Optional[int]:
    """The truth table of a liberty function over `pins` (bit i = the
    output for input assignment i, pin k = bit k of i); None when the
    function does not parse."""
    expr = re.sub(r"\s+", " ", fn.strip())
    expr = re.sub(r"(\w+)\s*'", r"!\1", expr)
    expr = expr.replace("*", "&").replace("+", "|")
    # Implicit AND between juxtaposed operands ("A B", ")(", ") A").
    expr = re.sub(r"([\w)])\s+(?=[\w(!])", r"\1&", expr)
    expr = re.sub(r"\)\s*\(", ")&(", expr)
    py = expr.replace("!", "~")   # bitwise: only bit 0 is read
    tt = 0
    for i in range(1 << len(pins)):
        env = {p: (i >> k) & 1 for k, p in enumerate(pins)}
        try:
            v = eval(py, {"__builtins__": {}}, env)  # liberty text, no names but pins
        except Exception:
            return None
        tt |= (int(v) & 1) << i
    return tt


def _kind(tt: int, n: int) -> Optional[str]:
    """and2 (AND/NAND/OR/NOR with any input inversions: one minterm or one
    maxterm), xor2 (XOR/XNOR), mux2 (a 2:1 mux, any pin order / output
    polarity) or None."""
    full = (1 << (1 << n)) - 1
    if n == 2:
        if bin(tt).count("1") in (1, 3):
            return "and2"
        if tt in (0b0110, 0b1001):
            return "xor2"
        return None
    if n == 3:
        import itertools
        for s, a, b in itertools.permutations(range(3)):
            m = 0
            for i in range(8):
                bit = (i >> a) & 1 if (i >> s) & 1 else (i >> b) & 1
                m |= bit << i
            if tt in (m, full ^ m):
                return "mux2"
    return None


def typed_delays(libs: Sequence[Path], exclude: Sequence[str] = ()) -> dict:
    """The library figures behind delay-model=typed: the fastest two-input
    AND-type (AND/NAND/OR/NOR), XOR/XNOR and 2:1 MUX cell at a load of one
    of its own inputs (rise/fall averaged over its arcs, smallest input
    transition), and ("fanout") the extra delay per further load of the
    weakest AND-type cell (its slope from one to four loads)."""
    import fnmatch
    from .profile import _block_end
    best: dict = {}
    for lib in libs:
        text = Path(lib).read_text(errors="ignore")
        m = re.search(r'time_unit\s*:\s*"?([^";]+)"?\s*;', text)
        unit = modes.unit_ps(m.group(1).strip() if m else "1ns")
        templates = {}
        for tm in re.finditer(r'^[ \t]*lu_table_template\s*\(', text, re.M):
            g = modes.parse_group(text[tm.start():_block_end(
                text, text.index("{", tm.start()))])
            templates[g.args[0]] = g
        for cm in _CELL.finditer(text):
            name = cm.group(1)
            if any(fnmatch.fnmatchcase(name, x) for x in exclude):
                continue
            body = text[cm.start():_block_end(text, cm.end() - 1)]
            if not re.search(r'function\s*:', body):
                continue
            if re.search(r"^\s*(ff|latch|statetable)\s*\(", body, re.M):
                continue
            nin = len(re.findall(r'direction\s*:\s*"?input', body))
            if nin not in (2, 3) or len(re.findall(r'direction\s*:\s*"?output', body)) != 1:
                continue
            g = modes.parse_group(body)
            pins = [p for p in g.groups if p.kind == "pin"]
            ins = [p for p in pins if p.attrs.get("direction") == "input"]
            outs = [p for p in pins if p.attrs.get("direction") == "output"]
            if len(ins) != nin or len(outs) != 1 or "function" not in outs[0].attrs:
                continue
            tt = _truth(outs[0].attrs["function"], [p.args[0] for p in ins])
            kind = _kind(tt, nin) if tt is not None else None
            if kind is None:
                continue
            try:
                cap = max(float(p.attrs["capacitance"]) for p in ins)
            except (KeyError, ValueError):
                continue

            def at(load):
                d = [modes.eval_table(x, templates, load)
                     for t in outs[0].sub("timing")
                     for x in t.groups if x.kind in ("cell_rise", "cell_fall")]
                return sum(d) / len(d) * unit if d else None
            d1 = at(cap)
            if d1 is None:
                continue
            if kind not in best or d1 < best[kind]["delay_ps"]:
                best[kind] = {"cell": name, "library": Path(lib).name,
                              "delay_ps": round(d1, 3)}
            # The load slope of the weakest AND-type cell (the smallest
            # input capacitance: a minimum-size drive, what an unsized
            # netlist mostly has).
            if kind == "and2" and ("_slope_cap" not in best or cap < best["_slope_cap"]):
                best["_slope_cap"] = cap
                best["_slope"] = {"cell": name, "library": Path(lib).name,
                                  "per_load_ps": round(max(0.0, (at(4 * cap) - d1) / 3), 3)}
    if "and2" not in best:
        raise modes.ModeError("syn.retime: no two-input AND-type cell in "
                              + ", ".join(Path(p).name for p in libs))
    best.pop("_slope_cap")
    best["fanout"] = best.pop("_slope")
    return best


def _libs(cfg) -> List[Path]:
    return [Path(p) for p in cfg.design.synth_lib_tt]


def model(cfg) -> dict:
    """The delay figures the pass gets, and where they come from."""
    S = cfg.settings
    exclude = list(getattr(cfg.design, "dont_use", None) or [])
    rec = {}
    if S["syn.retime.node_delay_ps"] is not None:
        rec["node_delay_ps"] = float(S["syn.retime.node_delay_ps"])
        rec["node_delay_source"] = "syn.retime.node_delay_ps"
    else:
        try:
            g = gate_delay_ps(_libs(cfg), exclude)
            lf = S["syn.retime.level_factor"] or LEVEL_FACTOR
            rec["node_delay_ps"] = round(g["delay_ps"] * lf, 3)
            rec["node_delay_source"] = (f"{g['cell']} ({g['library']}) {g['delay_ps']} ps "
                                        f"x level factor {lf}")
        except (OSError, modes.ModeError) as e:
            print(f"[retime] no per-level delay from the library ({e}); "
                  "the pass's default is used", file=sys.stderr)
    if S["syn.retime.delay_model"] == "typed":
        rec.update(_typed(cfg, exclude))
    period = S["syn.retime.target_ps"]
    if period is None:
        period = getattr(cfg.design, "clock_period_ps", None)
    rec["target_ps"] = float(period) if period else 0.0
    try:
        fo = modes.flop_overhead(_libs(cfg), exclude=exclude)
        rec["flop_overhead_ps"] = fo["overhead_ps"]
        rec["flop_overhead_cell"] = fo["cell"]
    except (OSError, modes.ModeError):
        rec["flop_overhead_ps"] = 0.0
    return rec


def _typed(cfg, exclude) -> dict:
    """delay_model typed: per-type delays and the fanout slope (each from
    its option, else the library's cell x TYPED_FACTOR)."""
    S = cfg.settings
    keys = (("and_delay_ps", "and2", "delay_ps"), ("xor_delay_ps", "xor2", "delay_ps"),
            ("mux_delay_ps", "mux2", "delay_ps"), ("fanout_delay_ps", "fanout", "per_load_ps"))
    rec, lib = {}, None
    tf = S["syn.retime.typed_factor"] or TYPED_FACTOR
    for opt, kind, field in keys:
        if S[f"syn.retime.{opt}"] is not None:
            rec[opt] = float(S[f"syn.retime.{opt}"])
            continue
        if lib is None:
            try:
                lib = typed_delays(_libs(cfg), exclude)
            except (OSError, modes.ModeError) as e:
                print(f"[retime] no typed delays from the library ({e}); "
                      "the pass's defaults are used", file=sys.stderr)
                lib = {}
        if kind in lib and field in lib[kind]:
            rec[opt] = round(lib[kind][field] * tf, 3)
            rec[opt.replace("_ps", "_source")] = (f"{lib[kind]['cell']} ({lib[kind]['library']}) "
                                                  f"{lib[kind][field]} ps x typed factor {tf}")
    rec["fanout_limit"] = int(S["syn.retime.fanout_limit"] or 0)
    return rec


def report_path(cfg) -> Path:
    return Path(cfg.out_dir) / "retime_report.json"


def input_arrivals(spec) -> List[str]:
    """syn.retime.input_arrivals as the pass's list: `regex=ps` entries,
    comma separated. The regex goes into a pass-option string, so it cannot
    hold a comma, white space or braces."""
    out = []
    for item in str(spec).split(","):
        item = item.strip()
        if not item:
            continue
        rx, eq, ps = item.rpartition("=")
        try:
            ok = bool(eq and rx) and float(ps) >= 0
        except ValueError:
            ok = False
        if not ok or any(c.isspace() or c in "{}" for c in rx):
            raise ValueError(f"syn.retime.input_arrivals: {item!r} is not regex=ps "
                             "(a regex without spaces, commas or braces, ps >= 0)")
        out.append(f"{rx}={float(ps):g}")
    return out


def pass_args(cfg, *, emit_init: bool = False, witness: bool = False,
              mode: Optional[str] = None,
              report: Optional[Path] = None) -> List[str]:
    S = cfg.settings
    if not S["syn.retime.enable"]:
        return []
    m = model(cfg)
    opts = [f"mode={mode or S['syn.retime.mode'].replace('_', '-')}",
            f"target-ps={m['target_ps']}",
            f"flop-overhead-ps={m['flop_overhead_ps']}",
            f"resets={S['syn.retime.resets']}",
            f"enables={'true' if S['syn.retime.enables'] else 'false'}",
            f"use-datapath={'true' if S['syn.retime.datapath'] else 'false'}",
            f"max-reg-growth={S['syn.retime.max_reg_growth']}",
            f"report={report or report_path(cfg)}"]
    if "node_delay_ps" in m:
        opts.append(f"node-delay-ps={m['node_delay_ps']}")
    if (S["syn.retime.delay_model"] or "levels") != "levels":
        opts.append(f"delay-model={S['syn.retime.delay_model']}")
        for k in ("and_delay_ps", "xor_delay_ps", "mux_delay_ps", "fanout_delay_ps"):
            if k in m:
                opts.append(f"{k.replace('_', '-')}={m[k]}")
        if m.get("fanout_limit"):
            opts.append(f"fanout-limit={m['fanout_limit']}")
    if int(S["syn.retime.rounds"] or 1) > 1:
        opts.append(f"rounds={int(S['syn.retime.rounds'])}")
    if S["syn.retime.modules"]:
        opts.append("modules=" + ",".join(
            x.strip() for x in str(S["syn.retime.modules"]).split(",") if x.strip()))
    if S["syn.retime.min_area"]:
        opts.append("min-area=true")
        if S["syn.retime.min_area_window"]:
            opts.append(f"min-area-window={int(S['syn.retime.min_area_window'])}")
        if S["syn.retime.min_area_rounds"] and int(S["syn.retime.min_area_rounds"]) != 100:
            opts.append(f"min-area-rounds={int(S['syn.retime.min_area_rounds'])}")
    if S["syn.retime.compressor_cells"]:
        opts.append(f"adder-cells=true liberty={cfg.design.lib}")
    if S["syn.retime.adder_arch"]:
        opts.append(f"adder-arch={S['syn.retime.adder_arch']}")
    if S["syn.retime.dont_touch"]:
        opts.append(f"dont-touch={S['syn.retime.dont_touch']}")
    if S["syn.retime.input_arrival_ps"]:
        opts.append(f"input-arrival-ps={S['syn.retime.input_arrival_ps']}")
    if S["syn.retime.input_arrivals"]:
        opts.append("input-arrivals=" + ",".join(input_arrivals(S["syn.retime.input_arrivals"])))
    if S["syn.retime.merge_enables"]:
        opts.append("merge-enables=true")
    if emit_init:
        opts.append("emit-init=true")
    if witness:
        opts.append("witness=true")
    return ["--retime-registers=" + " ".join(opts)]


def verify(cfg, cmd: Sequence, run: Callable) -> dict:
    """Prove the retiming: GOLD is the IR before the pass run through it
    with `mode=none` (inlined, bit-split, bit-blasted, nothing moved), GATE
    the IR the pass retimes, both with `witness=true`: GOLD exposes each
    register as an rtw_* output, GATE the logic over its retimed state that
    must equal it, which makes the property inductive
    (scripts/verify/seq_equiv.py). Its `delay` control must FAIL.

    With syn.retime.verify_lowering the IR before the pass is proved
    equivalent to GOLD too (the pass's lowering rather than its moves).

    Raises RuntimeError unless every proof is PROVED and the control FAILs.
    Single clock domain, clock gating off (seq_equiv.py)."""
    S = cfg.settings
    out = Path(cfg.out_dir) / "retime_verify"
    out.mkdir(parents=True, exist_ok=True)
    idx = next(i for i, a in enumerate(cmd) if str(a).startswith("--retime-registers"))
    tool = cmd[0]
    pre, gold, post = out / "pre.mlir", out / "gold.mlir", out / "post.mlir"
    run([*cmd[:idx], cfg.core_mlir, "-o", pre])
    run([tool, *pass_args(cfg, mode="none", witness=True,
                          report=out / "gold_report.json"), pre, "-o", gold])
    run([tool, *pass_args(cfg, emit_init=True, witness=True,
                          report=out / "retime_report.json"), pre, "-o", post])
    verilog = {}
    for name, src in (("pre", pre), ("gold", gold), ("gate", post)):
        v = out / f"{name}.v"
        run([cfg.circt_opt, src, "--lower-seq-to-sv", "--export-verilog",
             "-o", "/dev/null"], stdout=v)
        verilog[name] = v
    clock = S["syn.retime.verify_clock"] or getattr(cfg.design, "clock_port", None) or "clk"
    common = ["--top", cfg.design.top_module, "--clock", clock]
    for r in (S["syn.retime.verify_resets"] or "").split(","):
        if r.strip():
            common += ["--reset", r.strip()]
    if S["syn.retime.verify_skip"] is not None:
        common += ["--skip", str(S["syn.retime.verify_skip"])]
    checks = [("proof", "gold", "gate", []),
              ("control_delay", "gold", "gate", ["--control", "delay"])]
    if S["syn.retime.verify_lowering"]:
        checks.append(("lowering", "pre", "gold", []))
    res = {}
    for label, a, b, extra in checks:
        p = subprocess.run([sys.executable, str(ROOT / "scripts/verify/seq_equiv.py"),
                            str(verilog[a]), str(verilog[b]), *common, *extra,
                            "--out", str(out / label)],
                           capture_output=True, text=True)
        line = (p.stdout.strip().splitlines() or [p.stderr.strip()])[-1]
        res[label] = line
        print(f"[retime-verify] {line}")
    (out / "verdict.json").write_text(json.dumps(res, indent=2) + "\n")
    for label in ("proof", "lowering"):
        if label in res and "PROVED" not in res[label]:
            raise RuntimeError(f"syn.retime.verify: {label} not proved: {res[label]}")
    if "FAIL" not in res["control_delay"]:
        raise RuntimeError("syn.retime.verify: the delay control did not fail, "
                           f"so the proof means nothing: {res['control_delay']}")
    return res
