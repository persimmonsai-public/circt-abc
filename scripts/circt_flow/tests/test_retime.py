"""syn.retime.* glue (retime.py): the library delay model, the pass's
command line and syn.retime.verify's checks. The pass itself is tested by
mapper/test/retime-registers (lit); the end-to-end proofs by
scripts/verify/seq_equiv.py on the ip-lib corpus (doc/retiming.md)."""
import os
import shutil
import sys
import subprocess
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
import re

from circt_flow import retime

ROOT = Path(__file__).resolve().parents[3]
OPT = ROOT / "mapper" / "build" / "bin" / "circt-abc-opt"

LIB = """library (tst) {
  time_unit : "1ps";
  lu_table_template (t2) { variable_1 : input_net_transition; variable_2 : total_output_net_capacitance;
    index_1 ("1, 10"); index_2 ("1, 10"); }
  cell (TAND2) { area : 1;
    pin (A) { direction : input; capacitance : 1; }
    pin (B) { direction : input; capacitance : 1; }
    pin (Y) { direction : output; function : "(A&B)";
      timing () { related_pin : "A";
        cell_rise (t2) { values ("5, 14", "6, 15"); }
        cell_fall (t2) { values ("5, 14", "6, 15"); } } } }
  cell (TNAND2) { area : 1;
    pin (A) { direction : input; capacitance : 1; }
    pin (B) { direction : input; capacitance : 1; }
    pin (Y) { direction : output; function : "((!A)|(!B))";
      timing () { related_pin : "A";
        cell_rise (t2) { values ("10, 19", "11, 20"); }
        cell_fall (t2) { values ("10, 19", "11, 20"); } } } }
}
"""


@pytest.mark.parametrize("fn, norm", [("((!A)|(!B))", "!A|!B"), ("!(A & B)", "!(A&B)"),
                                      ("(A*B)", "A*B"), ("(A)&(B)", "A&B")])
def test_liberty_functions_are_normalised(fn, norm):
    assert retime._norm(fn) == norm


def test_gate_delay_prefers_a_nand_written_in_de_morgan_form(tmp_path):
    lib = tmp_path / "t.lib"
    lib.write_text(LIB)
    g = retime.gate_delay_ps([lib])
    # the NAND wins although the AND is faster; load 3 x 1 = 3 at the
    # smallest transition: 10 + (19 - 10) * 2/9 = 12
    assert g["cell"] == "TNAND2" and g["kind"] == "nand2"
    assert g["delay_ps"] == pytest.approx(12.0)


class _Settings(dict):
    def __missing__(self, k):
        return None


def _cfg(tmp_path, **opts):
    S = _Settings({"syn.retime.enable": True, "syn.retime.mode": "min_period",
                   "syn.retime.resets": "async", "syn.retime.enables": True,
                   "syn.retime.datapath": True, "syn.retime.max_reg_growth": 0,
                   "syn.retime.node_delay_ps": 15})
    S.update(opts)
    design = NS(top_module="top", clock_port="ck", synth_lib_tt=[], clock_period_ps=500,
                dont_use=[])
    return NS(settings=S, out_dir=tmp_path, design=design,
              core_mlir=tmp_path / "core.mlir", circt_opt="/BIN/copt")


def test_pass_arguments(tmp_path):
    cfg = _cfg(tmp_path, **{"syn.retime.dont_touch": "^keep", "syn.retime.modules": "a, b"})
    (arg,) = retime.pass_args(cfg)
    assert arg.startswith("--retime-registers=")
    for x in ("mode=min-period", "target-ps=500.0", "node-delay-ps=15.0", "resets=async",
              "dont-touch=^keep", "modules=a,b", f"report={tmp_path / 'retime_report.json'}"):
        assert x in arg.split("=", 1)[1].split(" "), x
    assert "witness" not in arg and "emit-init" not in arg
    (arg,) = retime.pass_args(cfg, mode="none", witness=True, emit_init=True)
    assert "=mode=none " in arg and "witness=true" in arg and "emit-init=true" in arg
    cfg.settings["syn.retime.enable"] = False
    assert retime.pass_args(cfg) == []


def test_input_arrivals(tmp_path):
    (arg,) = retime.pass_args(_cfg(tmp_path))
    assert "input-arrival" not in arg          # default: ports arrive at the clock edge
    cfg = _cfg(tmp_path, **{"syn.retime.input_arrival_ps": 1200.0,
                            "syn.retime.input_arrivals": "^op_.*$=1480, vld_i=900"})
    words = retime.pass_args(cfg)[0].split("=", 1)[1].split(" ")
    assert "input-arrival-ps=1200.0" in words
    assert "input-arrivals=^op_.*$=1480,vld_i=900" in words


TYPED_LIB = LIB[:LIB.rindex("}")] + """
  cell (TXOR2) { area : 2;
    pin (A) { direction : input; capacitance : 1; }
    pin (B) { direction : input; capacitance : 1; }
    pin (Y) { direction : output; function : "(A^B)";
      timing () { related_pin : "A";
        cell_rise (t2) { values ("20, 29", "21, 30"); }
        cell_fall (t2) { values ("20, 29", "21, 30"); } } } }
  cell (TXNOR2) { area : 2;
    pin (A) { direction : input; capacitance : 1; }
    pin (B) { direction : input; capacitance : 1; }
    pin (Y) { direction : output; function : "!(A B'+A' B)";
      timing () { related_pin : "A";
        cell_rise (t2) { values ("18, 27", "19, 28"); }
        cell_fall (t2) { values ("18, 27", "19, 28"); } } } }
  cell (TMUX2) { area : 2;
    pin (I0) { direction : input; capacitance : 1; }
    pin (I1) { direction : input; capacitance : 1; }
    pin (S) { direction : input; capacitance : 1; }
    pin (Z) { direction : output; function : "(S*I1)+(!S*I0)";
      timing () { related_pin : "S";
        cell_rise (t2) { values ("16, 25", "17, 26"); }
        cell_fall (t2) { values ("16, 25", "17, 26"); } } } }
  cell (TAO21) { area : 2;
    pin (A) { direction : input; capacitance : 1; }
    pin (B) { direction : input; capacitance : 1; }
    pin (C) { direction : input; capacitance : 1; }
    pin (Y) { direction : output; function : "(A&B)|C";
      timing () { related_pin : "A";
        cell_rise (t2) { values ("1, 2", "1, 2"); }
        cell_fall (t2) { values ("1, 2", "1, 2"); } } } }
  cell (TAND2W) { area : 1;
    pin (A) { direction : input; capacitance : 0.5; }
    pin (B) { direction : input; capacitance : 0.5; }
    pin (Y) { direction : output; function : "A B";
      timing () { related_pin : "A";
        cell_rise (t2) { values ("7, 25", "8, 26"); }
        cell_fall (t2) { values ("7, 25", "8, 26"); } } } }
}
"""


@pytest.mark.parametrize("fn, pins, kind", [
    ("(A&B)", "AB", "and2"), ("!(A|B)", "AB", "and2"), ("A' + B", "AB", "and2"),
    ("(A^B)", "AB", "xor2"), ("!(A B'+A' B)", "AB", "xor2"), ("A", "AB", None),
    ("(S*I1)+(!S*I0)", ["I0", "I1", "S"], "mux2"), ("!((S&B)|(!S&A))", "ABS", "mux2"),
    ("(A&B)|C", "ABC", None)])
def test_liberty_functions_are_classified(fn, pins, kind):
    tt = retime._truth(fn, list(pins))
    assert tt is not None and retime._kind(tt, len(pins)) == kind


def test_typed_delays_from_the_library(tmp_path):
    lib = tmp_path / "t.lib"
    lib.write_text(TYPED_LIB)
    t = retime.typed_delays([lib])
    # at one load (cap 1) and the smallest transition: the fastest of each
    # kind; an AO21 is none of them however fast
    assert (t["and2"]["cell"], t["and2"]["delay_ps"]) == ("TAND2", 5.0)
    assert (t["xor2"]["cell"], t["xor2"]["delay_ps"]) == ("TXNOR2", 18.0)
    assert (t["mux2"]["cell"], t["mux2"]["delay_ps"]) == ("TMUX2", 16.0)
    # the load slope of the weakest AND-type cell (cap 0.5): from 0.5 to 2,
    # (25 - 7) / 9 per unit of load = 1 per load of 0.5
    assert t["fanout"]["cell"] == "TAND2W"
    assert t["fanout"]["per_load_ps"] == pytest.approx(1.0)


def test_typed_model_and_rounds_reach_the_pass(tmp_path):
    lib = tmp_path / "t.lib"
    lib.write_text(TYPED_LIB)
    (arg,) = retime.pass_args(_cfg(tmp_path))
    words = arg.split("=", 1)[1].split(" ")
    assert not any(w.startswith(("delay-model", "rounds", "fanout")) for w in words)
    cfg = _cfg(tmp_path, **{"syn.retime.delay_model": "typed", "syn.retime.rounds": 3,
                            "syn.retime.mux_delay_ps": 4.5, "syn.retime.fanout_limit": 8})
    cfg.design.synth_lib_tt = [str(lib)]
    words = retime.pass_args(cfg)[0].split("=", 1)[1].split(" ")
    f = retime.TYPED_FACTOR
    for x in ("delay-model=typed", f"and-delay-ps={round(5.0 * f, 3)}",
              f"xor-delay-ps={round(18.0 * f, 3)}", "mux-delay-ps=4.5",
              f"fanout-delay-ps={round(1.0 * f, 3)}", "fanout-limit=8", "rounds=3"):
        assert x in words, x


def test_delay_factors_scale_the_library_figures(tmp_path):
    lib = tmp_path / "t.lib"
    lib.write_text(TYPED_LIB)
    cfg = _cfg(tmp_path, **{"syn.retime.node_delay_ps": None, "syn.retime.level_factor": 2.0,
                            "syn.retime.delay_model": "typed", "syn.retime.typed_factor": 3.0})
    cfg.design.synth_lib_tt = [str(lib)]
    m = retime.model(cfg)
    # NAND2 at fanout 3: 12 ps (test_gate_delay_prefers_a_nand_written_in_de_morgan_form)
    assert m["node_delay_ps"] == pytest.approx(24.0)
    assert m["and_delay_ps"] == pytest.approx(15.0) and m["xor_delay_ps"] == pytest.approx(54.0)
    assert m["fanout_delay_ps"] == pytest.approx(3.0)
def test_merge_enables(tmp_path):
    (arg,) = retime.pass_args(_cfg(tmp_path))
    assert "merge-enables" not in arg          # default: one class at a time
    cfg = _cfg(tmp_path, **{"syn.retime.merge_enables": True})
    words = retime.pass_args(cfg)[0].split("=", 1)[1].split(" ")
    assert "merge-enables=true" in words
    # the verify runs (GOLD mode=none and GATE) carry it too: the class order,
    # and with it the witness names, must be the same on both sides
    (arg,) = retime.pass_args(cfg, mode="none", witness=True)
    assert "merge-enables=true" in arg.split("=", 1)[1].split(" ")
def test_min_area(tmp_path):
    (arg,) = retime.pass_args(_cfg(tmp_path))
    assert "min-area" not in arg                # default: minimum period only
    cfg = _cfg(tmp_path, **{"syn.retime.min_area": True, "syn.retime.min_area_window": 3})
    words = retime.pass_args(cfg)[0].split("=", 1)[1].split(" ")
    assert "min-area=true" in words and "min-area-window=3" in words
    assert not any(w.startswith("min-area-rounds") for w in words)   # the pass default
    cfg = _cfg(tmp_path, **{"syn.retime.min_area": True, "syn.retime.min_area_rounds": 1000})
    assert "min-area-rounds=1000" in retime.pass_args(cfg)[0].split("=", 1)[1].split(" ")


def _verify(tmp_path, monkeypatch, verdicts, **opts):
    cfg = _cfg(tmp_path, **{"syn.retime.verify": True, **opts})
    runs, checks = [], []

    def run(cmd, stdout=None):
        runs.append([str(c) for c in cmd])
        if stdout is not None:
            Path(stdout).write_text("")

    def fake(cmd, **kw):
        checks.append([str(c) for c in cmd])
        label = Path(cmd[cmd.index("--out") + 1]).name
        return subprocess.CompletedProcess(cmd, 0, verdicts[label] + "\n", "")

    monkeypatch.setattr(retime.subprocess, "run", fake)
    cmd = ["/BIN/opt", "--a", *retime.pass_args(cfg), "--register-mapper"]
    return cfg, runs, checks, lambda: retime.verify(cfg, cmd, run)


OK = {"proof": "seq_equiv top: PROVED (bmc 20 + 2-induction)",
      "control_delay": "control[delay] top: FAIL (frame 3, bmc)",
      "lowering": "seq_equiv top: PROVED (dprove)"}


def test_verify_options_reach_the_equivalence_check(tmp_path, monkeypatch):
    cfg, runs, checks, go = _verify(tmp_path, monkeypatch, OK, **{
        "syn.retime.verify_clock": "clk2", "syn.retime.verify_resets": "rst_n=0, srst=1",
        "syn.retime.verify_skip": 3, "syn.retime.verify_lowering": True})
    go()
    # the prefix up to the pass, then GOLD (mode=none) and GATE, both with witnesses
    assert runs[0][:2] == ["/BIN/opt", "--a"] and "--register-mapper" not in runs[0]
    assert "=mode=none " in runs[1][1] and "witness=true" in runs[1][1]
    assert "emit-init=true" in runs[2][1] and "witness=true" in runs[2][1]
    labels = [c[c.index("--out") + 1].rsplit("/", 1)[1] for c in checks]
    assert labels == ["proof", "control_delay", "lowering"]
    for c in checks:
        assert c[c.index("--clock") + 1] == "clk2"
        assert [c[i + 1] for i, x in enumerate(c) if x == "--reset"] == ["rst_n=0", "srst=1"]
        assert c[c.index("--skip") + 1] == "3"
    assert checks[0][2].endswith("gold.v") and checks[0][3].endswith("gate.v")
    assert checks[2][2].endswith("pre.v") and checks[2][3].endswith("gold.v")
    assert "--control" in checks[1]


def test_verify_defaults_to_the_design_clock_and_no_lowering_check(tmp_path, monkeypatch):
    _, _, checks, go = _verify(tmp_path, monkeypatch, OK)
    go()
    assert len(checks) == 2
    assert checks[0][checks[0].index("--clock") + 1] == "ck"
    assert "--skip" not in checks[0] and "--reset" not in checks[0]


@pytest.mark.parametrize("bad", [{"proof": "seq_equiv top: UNKNOWN"},
                                 {"control_delay": "control[delay] top: PROVED (pdr)"},
                                 {"lowering": "seq_equiv top: BOUNDED(20)"}])
def test_verify_fails_the_stage(tmp_path, monkeypatch, bad):
    _, _, _, go = _verify(tmp_path, monkeypatch, {**OK, **bad},
                          **{"syn.retime.verify_lowering": True})
    with pytest.raises(RuntimeError):
        go()


@pytest.mark.skipif(not OPT.exists(), reason="circt-abc-opt not built")
def test_witness_ports_match_between_gold_and_gate():
    src = ROOT / "mapper/test/retime-registers/enable.mlir"
    outs = {}
    for name, opt in (("gold", "mode=none witness=true"),
                      ("gate", "witness=true emit-init=true")):
        p = subprocess.run([str(OPT), str(src), f"--retime-registers={opt}"],
                           capture_output=True, text=True, check=True)
        outs[name] = sorted(re.findall(r"out (rtw_\w+)", p.stdout))
    assert outs["gold"] == outs["gate"] and len(outs["gold"]) == 16


def _stage_cmds(tmp_path, options):
    import io
    import sys
    from contextlib import redirect_stderr, redirect_stdout
    import yaml
    from circt_flow.config import FlowConfig  # noqa: F401
    from circt_flow.session import Session
    here = Path(__file__).resolve().parent
    sys.path.insert(0, str(here))
    import golden_cmdlines
    doc = {"design": {"top_module": "top", "clock_period_ps": 1000},
           "pdk": {"synth_lib_tt": ["/LIB/a.lib"]}, "options": options}
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "f.yaml").write_text(yaml.safe_dump(doc))
    out = tmp_path / "o"
    out.mkdir(exist_ok=True)
    shutil.copy(here / "data/scoped/top_core_deagg.mlir", out / "top_core_deagg.mlir")
    s = Session(tmp_path / "f.yaml", out, circt_abc_opt="/BIN/opt", circt_opt="/BIN/copt",
                abc_bin="/BIN/abc")
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        return golden_cmdlines.stage_commands(s.cfg)


def test_the_pass_runs_right_before_register_mapper_only_when_enabled(tmp_path):
    off = _stage_cmds(tmp_path / "off", {})
    on = _stage_cmds(tmp_path / "on", {"syn.retime.enable": True,
                                        "syn.retime.node_delay_ps": 18})
    assert not any(a.startswith("--retime-registers") for c in off for a in c)
    struct = [c for c in on if any(a.startswith("--retime-registers") for a in c)]
    assert len(struct) == 1
    c = struct[0]
    i = next(k for k, a in enumerate(c) if a.startswith("--retime-registers"))
    assert c[i + 1] == "--register-mapper" or c[i + 1].startswith("--register-mapper")
    assert "node-delay-ps=18.0" in c[i] and "target-ps=1000.0" in c[i]
    # everything else is the same command
    def norm(cmds, d):
        return [[a.replace(str(tmp_path / d), "D") for a in x if not a.startswith("--retime-registers")]
                for x in cmds]
    assert norm(on, "on") == norm(off, "off")


@pytest.mark.skipif(not OPT.exists(), reason="circt-abc-opt not built")
@pytest.mark.parametrize("name", ["pipeline", "classes", "enable", "self_enable", "aggregates",
                                  "rounds_enable"])
def test_the_pass_is_deterministic(name):
    """Two runs give the same IR (map_cache keys on it; register order and
    _rt<n> names once followed DenseMap pointer order)."""
    src = ROOT / f"mapper/test/retime-registers/{name}.mlir"
    outs = {subprocess.run([str(OPT), str(src), "--retime-registers=witness=true emit-init=true"],
                           capture_output=True, text=True, check=True).stdout for _ in range(3)}
    assert len(outs) == 1


# the Yosys seq_equiv.py runs (its own default, or the YOSYS it is given)
YOSYS = Path(os.environ.get("YOSYS", str(ROOT / "third_party/yosys/build/yosys")))


@pytest.mark.skipif(not OPT.exists() or not YOSYS.exists() or shutil.which("circt-opt") is None,
                    reason="circt-abc-opt, Yosys or circt-opt not available")
@pytest.mark.parametrize("opts", ["rounds=4",
                                  "rounds=4 delay-model=typed and-delay-ps=4 fanout-delay-ps=2",
                                  # every retime lever at once: rounds, typed model, enable merge, min-area
                                  "rounds=4 delay-model=typed and-delay-ps=4 fanout-delay-ps=2 "
                                  "fanout-limit=8 merge-enables=true min-area=true mode=min-period"])
def test_rounds_are_proved(tmp_path, opts):
    """Several rounds over two classes (an enabled rank and a free one) and
    the typed model: GATE (retimed) is proved against GOLD (nothing moved)
    with seq_equiv.py, and its delay control fails."""
    src = ROOT / "mapper/test/retime-registers/rounds_enable.mlir"
    v = {}
    for name, o in (("gold", "mode=none witness=true"),
                    ("gate", opts + " emit-init=true witness=true")):
        m = tmp_path / f"{name}.mlir"
        subprocess.run([str(OPT), str(src), f"--retime-registers={o}", "-o", str(m)],
                       check=True, capture_output=True)
        v[name] = tmp_path / f"{name}.v"
        with open(v[name], "w") as f:
            subprocess.run(["circt-opt", str(m), "--lower-seq-to-sv", "--export-verilog",
                            "-o", "/dev/null"], stdout=f, check=True)
    def check(*extra):
        p = subprocess.run([sys.executable, str(ROOT / "scripts/verify/seq_equiv.py"),
                            str(v["gold"]), str(v["gate"]), "--top", "top", "--clock", "clk",
                            "--out", str(tmp_path / ("x".join(extra) or "proof")), *extra],
                           capture_output=True, text=True)
        return p.stdout.strip().splitlines()[-1]
    assert "PROVED" in check()
    assert "FAIL" in check("--control", "delay")
