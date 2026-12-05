#!/usr/bin/env python3
"""Sequential equivalence without register correspondence (for retiming).

    seq_equiv.py GOLD.v GATE.v --top TOP --clock CLK [--reset NAME=ACTIVE ...]
                 [--skip N] [--bmc-depth D] [--control MODE] [--out DIR]

GOLD and GATE are PRE-REGISTER-MAPPER Verilog of the same top (export with
`circt-opt --lower-seq-to-sv --export-verilog`): a mapped netlist with empty
cell stubs passes vacuously (README.md, "three ways this has produced a false
pass").

The two are compared inside a wrapper with an initial-cycle counter:

* every `--reset` port is forced to its active level in cycle 0, so
  registers with an async reset start from their reset values on both sides
  (async resets are modelled by Yosys `async2sync`);
* outputs are compared from cycle `--skip` on (default 1 with a reset, else
  0). A design without a reset compares from its initial values: the
  retimed side must carry `retime-registers{emit-init=true}` presets, or use
  `--skip <latency>` to compare after the pipeline has flushed.

The miter goes to ABC as an AIGER with zero (or preset) initial states:
`bmc3 -F <bmc-depth>` first (finds a mismatch fast, and is the base case),
then k-induction (`ind -F k`, k = 1, 2, 4 .. up to the frames BMC cleared),
then `dprove` and `pdr`. The verdict is one line:

    PROVED (bmc D + k-induction|dprove|pdr) | BOUNDED(D) | FAIL (frame F) | UNKNOWN

`--control` injects a bug on the gate side; the run must then FAIL:
  output   invert bit 0 of the first output in the wrapper (instrument check)
  delay    add a register on bit 0 of the first output (latency change)
  init     flip the initial value of the first preset register in GATE
A PROVED without its paired FAILs means nothing.

Witnesses. Outputs named rtw_* (retime-registers{witness=true}) are compared
like any other output when both sides have them: GOLD from a `mode=none` run
exposes each original register, GATE the logic over its retimed state that
must equal it. Proving those equal as well is a stronger property, and an
inductive one where the outputs alone are not (a stalled pipeline: the
retimed design computes no single signal equal to an inner original
register). GOLD's witnesses GATE lacks are left out; GATE's extra outputs
are ignored.

Single clock domain only (AIGER has one implicit clock): run with clock
gating off, or with clock-gate-inference's `verify-with-mux`.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

R = Path(__file__).resolve().parents[2]
YOSYS = os.environ.get("YOSYS", str(R / "third_party/yosys/build/yosys"))
ABC = os.environ.get("YOSYS_ABC", str(R / "third_party/yosys/build/yosys-abc"))


def ports(verilog: Path, top: str, work: Path):
    js = work / "ports.json"
    subprocess.run([YOSYS, "-q", "-p",
                    f"read_verilog -sv -DSYNTHESIS {verilog}; hierarchy -top {top}; "
                    f"proc; write_json {js}"], check=True)
    mod = json.loads(js.read_text())["modules"][top]
    return [(n, p["direction"], len(p["bits"])) for n, p in mod["ports"].items()]


WITNESS = "rtw_"


def wrapper(pl, clock, resets, skip, control, gate_ports=None) -> str:
    """`pl`: GOLD's ports. GATE gets the same inputs; GOLD's outputs are
    compared, except witness outputs (rtw_*, retime-registers{witness})
    GATE does not have. Outputs GATE has beyond GOLD's stay open."""
    ins = [p for p in pl if p[1] == "input"]
    outs = [p for p in pl if p[1] == "output"]
    if gate_ports is not None:
        have = {n for n, d, _ in gate_ports if d == "output"}
        outs = [p for p in outs if not p[0].startswith(WITNESS) or p[0] in have]
    # the control mutates the first real output, not a witness
    outs.sort(key=lambda p: p[0].startswith(WITNESS))
    if not outs:
        raise SystemExit("top has no outputs")
    decl = []
    for n, _, w in ins:
        rng = f"[{w - 1}:0] " if w > 1 else ""
        decl.append(f"  input {rng}{n}_in,")
    lines = ["module seq_miter(", *decl, "  output bad);",
             "  reg [7:0] cyc = 8'd0;",
             f"  always @(posedge {clock}_in) if (cyc != 8'hff) cyc <= cyc + 8'd1;"]
    conn = []
    for n, _, w in ins:
        if n in resets:
            lines.append(f"  wire {n} = (cyc == 8'd0) ? 1'b{resets[n]} : {n}_in;")
        else:
            rng = f"[{w - 1}:0] " if w > 1 else ""
            lines.append(f"  wire {rng}{n} = {n}_in;")
        conn.append(f".{n}({n})")
    for side in ("g", "t"):
        for n, _, w in outs:
            rng = f"[{w - 1}:0] " if w > 1 else ""
            lines.append(f"  wire {rng}{side}_{n};")
    lines.append(f"  gold g({', '.join(conn + [f'.{n}(g_{n})' for n, _, _ in outs])});")
    lines.append(f"  gate t({', '.join(conn + [f'.{n}(t_{n})' for n, _, _ in outs])});")
    first, _, fw = outs[0]
    tcmp = {n: f"t_{n}" for n, _, _ in outs}
    if control == "output":
        tcmp[first] = f"(t_{first} ^ {fw}'d1)"
    elif control == "delay":
        lines.append(f"  reg dly = 1'b0; always @(posedge {clock}_in) dly <= t_{first}[0];")
        tcmp[first] = (f"{{t_{first}[{fw - 1}:1], dly}}" if fw > 1 else "dly")
    diff = " | ".join(f"(g_{n} != {tcmp[n]})" for n, _, _ in outs)
    lines.append(f"  assign bad = (cyc >= 8'd{skip}) && ({diff});")
    lines.append("endmodule")
    return "\n".join(lines) + "\n"


def flip_first_init(src: Path, dst: Path) -> bool:
    text = src.read_text()
    m = re.search(r"(reg\s+\S+\s*=\s*1'h)([01])", text)
    if not m:
        return False
    flipped = "1" if m.group(2) == "0" else "0"
    dst.write_text(text[:m.start(2)] + flipped + text[m.end(2):])
    return True


def run(gold: Path, gate: Path, top: str, clock: str, resets: dict,
        skip: int, depth: int, control: str | None, out: Path) -> str:
    out.mkdir(parents=True, exist_ok=True)
    work = out
    if control == "init":
        bad = work / "gate_bad_init.v"
        if not flip_first_init(gate, bad):
            return "NO CONTROL (no preset register to flip)"
        gate = bad
    pl = ports(gold, top, work)
    gl = ports(gate, top, work)
    missing = [n for n, d, _ in pl if d == "output" and not n.startswith(WITNESS)
               and n not in {m for m, e, _ in gl if e == "output"}]
    if missing:
        raise SystemExit(f"GATE lacks outputs {missing}")
    (work / "wrapper.v").write_text(wrapper(pl, clock, resets, skip, control, gl))
    aig = work / "miter.aig"
    ys = f"""
read_verilog -sv -DSYNTHESIS {gold}
hierarchy -top {top}
proc; flatten; opt_clean
rename {top} gold
design -stash g
read_verilog -sv -DSYNTHESIS {gate}
hierarchy -top {top}
proc; flatten; opt_clean
rename {top} gate
design -stash t
read_verilog -sv {work / 'wrapper.v'}
design -copy-from g -as gold gold
design -copy-from t -as gate gate
hierarchy -top seq_miter
proc; flatten; opt_clean
setundef -zero -init
memory -nomap
memory_map
async2sync
techmap
opt -fast
dffunmap
aigmap
opt_clean
stat
write_aiger -zinit {aig}
"""
    (work / "miter.ys").write_text(ys)
    p = subprocess.run([YOSYS, "-q", "-s", str(work / "miter.ys")],
                       capture_output=True, text=True)
    (work / "yosys.log").write_text(p.stdout + p.stderr)
    if p.returncode != 0:
        return "ERROR (yosys, see yosys.log)"
    tmo = int(os.environ.get("SEQ_EQUIV_TIMEOUT", "1800"))

    def abc(cmd: str, label: str) -> str:
        try:
            p = subprocess.run([ABC, "-c", f"read_aiger {aig}; print_stats; {cmd}"],
                               capture_output=True, text=True, timeout=tmo)
            log = p.stdout + p.stderr
        except subprocess.TimeoutExpired as e:
            log = (e.stdout or b"").decode(errors="ignore") + "\n[timeout]\n"
        (work / f"abc_{label}.log").write_text(log)
        return log

    # 1. BMC: a real mismatch (and every control) fails here, fast; a clean
    #    run is also the base case of the k-induction below.
    log = abc(f"bmc3 -F {depth}", "bmc")
    if "Does not work for combinational networks" in log:
        # no state left after Yosys' clean-up (nothing to compare over time)
        log = abc("iprove", "iprove")
        if re.search(r"Networks are equivalent|UNSATISFIABLE", log):
            return "PROVED (combinational, iprove)"
        if re.search(r"NOT EQUIVALENT|Networks are not equivalent|SATISFIABLE", log):
            return "FAIL (frame 0, iprove)"
        return "UNKNOWN"
    m = re.search(r"was asserted in frame (\d+)", log)
    if m:
        return f"FAIL (frame {m.group(1)}, bmc)"
    base = re.search(r"No output asserted in (\d+) frames", log)
    base_frames = int(base.group(1)) if base else 0
    # 2. k-induction (inductive with retime-registers' witnesses), sound
    #    for k <= the frames BMC cleared.
    for k in (1, 2, 4, 8, 16):
        if k > base_frames:
            break
        log = abc(f"ind -F {k}", f"ind{k}")
        if re.search(r"Networks are equivalent", log):
            return f"PROVED (bmc {base_frames} + {k}-induction)"
    # 3. Engines that need no invariant from us.
    for cmd, label in (("dprove", "dprove"), ("pdr -T 600", "pdr")):
        log = abc(cmd, label)
        if re.search(r"Networks are equivalent|Property proved", log):
            return f"PROVED ({label})"
        m = re.search(r"NOT EQUIVALENT|was asserted in frame (\d+)", log)
        if m:
            fr = next((g for g in m.groups() if g), "?")
            return f"FAIL (frame {fr}, {label})"
    return f"BOUNDED({base_frames})" if base_frames else "UNKNOWN"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("gold", type=Path)
    ap.add_argument("gate", type=Path)
    ap.add_argument("--top", required=True)
    ap.add_argument("--clock", required=True)
    ap.add_argument("--reset", action="append", default=[], help="NAME=0|1 (active level)")
    ap.add_argument("--skip", type=int)
    ap.add_argument("--bmc-depth", type=int, default=20)
    ap.add_argument("--control", choices=["output", "delay", "init"])
    ap.add_argument("--out", type=Path)
    a = ap.parse_args()
    resets = dict(r.split("=", 1) for r in a.reset)
    skip = a.skip if a.skip is not None else (1 if resets else 0)
    out = a.out or Path(tempfile.mkdtemp(prefix="seq_equiv_"))
    v = run(a.gold.resolve(), a.gate.resolve(), a.top, a.clock, resets, skip,
            a.bmc_depth, a.control, out.resolve())
    tag = f"control[{a.control}]" if a.control else "seq_equiv"
    print(f"{tag} {a.top}: {v}  ({out})")
    if a.control:
        return 0 if v.startswith("FAIL") else 1
    return 0 if v.startswith("PROVED") else 1


if __name__ == "__main__":
    sys.exit(main())
