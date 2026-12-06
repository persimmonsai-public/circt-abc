"""syn.retime.* glue (retime.py): the library delay model, the pass's
command line and syn.retime.verify's checks. The pass itself is tested by
mapper/test/retime-registers (lit); the end-to-end proofs by
scripts/verify/seq_equiv.py on the ip-lib corpus (doc/retiming.md)."""
import shutil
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
@pytest.mark.parametrize("name", ["pipeline", "classes", "enable", "self_enable", "aggregates"])
def test_the_pass_is_deterministic(name):
    """Two runs give the same IR (map_cache keys on it; register order and
    _rt<n> names once followed DenseMap pointer order)."""
    src = ROOT / f"mapper/test/retime-registers/{name}.mlir"
    outs = {subprocess.run([str(OPT), str(src), "--retime-registers=witness=true emit-init=true"],
                           capture_output=True, text=True, check=True).stdout for _ in range(3)}
    assert len(outs) == 1
