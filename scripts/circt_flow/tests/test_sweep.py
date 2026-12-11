"""syn.cleanup.sweep_dead_cells (sweep.py): library cells whose outputs reach no live endpoint are removed, across a
top module and its outlined child, cycles included; everything observable stays."""
from types import SimpleNamespace as NS

from circt_flow import options, sweep, vnetlist as vn

CELLS = {
    "INV": NS(pins={"A": "input", "Y": "output"}, area=1.0),
    "AND2": NS(pins={"A": "input", "B": "input", "Y": "output"}, area=2.0),
    "DFF": NS(pins={"CK": "input", "D": "input", "SI": "input", "Q": "output"}, area=4.0),
    "ICG": NS(pins={"CK": "input", "E": "input", "ECK": "output"}, area=3.0),
}

# top: r_live feeds an output through the child; r_dead's Q only feeds child logic that reaches nothing and its own
# scan input; r_loop is a counter bit whose next state depends only on itself (a dead cycle); its clock gate dies
# with it; u_bb is a black box whose inputs keep their drivers alive.
NETLIST = """module child (in0, in1, in2, out0, out1);
	input in0;
	input in1;
	input in2;
	output out0;
	output out1;
	wire n1;
	wire n2;
	INV g1 (.A(in0), .Y(out0));
	AND2 g2 (.A(in1), .B(in0), .Y(n1));
	INV g3 (.A(n1), .Y(n2));
	INV g4 (.A(in2), .Y(out1));
endmodule
module top (clk, en, a, b, y, z);
	input clk;
	input en;
	input a;
	input b;
	output y;
	output z;
	wire q_live;
	wire q_dead;
	wire q_loop;
	wire d_loop;
	wire gclk;
	wire c0;
	wire c1;
	wire w_bb;
	DFF r_live (.CK(clk), .D(a), .SI(q_live), .Q(q_live));
	DFF r_dead (.CK(clk), .D(b), .SI(q_dead), .Q(q_dead));
	ICG cg (.CK(clk), .E(en), .ECK(gclk));
	DFF r_loop (.CK(gclk), .D(d_loop), .SI(q_loop), .Q(q_loop));
	INV g_loop (.A(q_loop), .Y(d_loop));
	child u (.in0(q_live), .in1(q_dead), .in2(q_loop), .out0(c0), .out1(c1));
	INV g_y (.A(c0), .Y(y));
	INV g_bb (.A(b), .Y(w_bb));
	BLACKBOX u_bb (.I(w_bb), .O(z));
endmodule
"""


def test_dead_cells_across_the_hierarchy_and_cycles():
    dead = sweep.dead_cells(NETLIST, CELLS, "top")
    assert dead["top"] == {"r_dead", "r_loop", "g_loop", "cg"}
    assert dead["child"] == {"g2", "g3", "g4"}


def test_sweep_removes_only_dead_cells_and_keeps_the_rest_parseable():
    out, st = sweep.sweep(NETLIST, CELLS, "top")
    assert st["removed"] == 7 and st["area"] == 4 + 4 + 1 + 3 + 2 + 1 + 1
    mods = vn.parse(out)
    assert {i.name for i in mods["top"].instances} == {"r_live", "u", "g_y", "g_bb", "u_bb"}
    assert {i.name for i in mods["child"].instances} == {"g1"}
    # a second sweep finds nothing more
    assert sweep.sweep(out, CELLS, "top")[1]["removed"] == 0


def test_keep_names_survive():
    dead = sweep.dead_cells(NETLIST, CELLS, "top", keep=["r_dead"])
    assert "r_dead" not in dead["top"] and "r_loop" in dead["top"]
    # r_dead kept: its loads inside the child are not live, so they still go
    assert "g2" in dead["child"]


def test_option_registered():
    o = {x.name: x for x in options.OPTIONS}["syn.cleanup.sweep_dead_cells"]
    assert o.type == "bool" and o.default is False


def test_the_flow_step_sweeps_on_request(tmp_path, monkeypatch):
    from pathlib import Path
    from circt_flow import intent
    from circt_flow.tests.test_size import _cfg
    (tmp_path / "a.lib").write_text("")
    monkeypatch.setattr(intent, "liberty_cells", lambda libs, only=None: CELLS)
    off = _cfg(tmp_path, {})
    assert sweep.run(off) is None
    cfg = _cfg(tmp_path, {"syn.cleanup.sweep_dead_cells": True})
    assert cfg.design.top_module == "top"
    nl = Path(cfg.openroad_netlist)
    nl.parent.mkdir(parents=True, exist_ok=True)
    Path(cfg.out_dir).mkdir(parents=True, exist_ok=True)
    nl.write_text(NETLIST)
    st = sweep.run(cfg)
    assert st["removed"] == 7
    assert "r_dead" not in nl.read_text() and "r_live" in nl.read_text()
    assert (Path(cfg.synth_dir) / "top_presweep_openroad.v").read_text() == NETLIST
