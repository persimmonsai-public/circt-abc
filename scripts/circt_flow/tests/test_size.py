"""syn.size (size.py): constants held by tie cells across OpenROAD, the
OpenROAD script, the record, and the options. OpenROAD itself is not run."""
import re
from pathlib import Path

import pytest

from circt_flow import options, size

TIE = {"hi": "TH:Y", "lo": "TL:Y"}

NETLIST = """module sub (a, out0, out1, out2);
\tinput a;
\toutput out0;
\toutput out1;
\toutput out2;
\tNAND2 g0(
\t\t.A(a),
\t\t.B(1'b1),
\t\t.Y(out2)
\t);
\tassign out0 = 1'h1;
\tassign out1 = 1'h0;
endmodule
module top (a, y, z);
\tinput a;
\toutput y;
\toutput [1:0] z;
\twire w0;
\tsub u(.a(a), .out0(w0), .out1(z[0]), .out2(y));
\tassign z[1] = 1'b0;
endmodule
"""


def test_tie_constants_replaces_every_constant():
    text, n = size.tie_constants(NETLIST, TIE)
    assert n == 4
    assert "1'" not in text
    assert "\tTH circt_size_tie_0 (.Y(out0));" in text
    assert "\tTL circt_size_tie_1 (.Y(out1));" in text
    # a pin constant gets its own net in its module
    assert ".B(circt_size_tie_2_y)" in text
    assert "\twire circt_size_tie_2_y;\n\tTH circt_size_tie_2 (.Y(circt_size_tie_2_y));" in text
    # a bit select keeps its index
    assert "TL circt_size_tie_3 (.Y(z[1]));" in text
    sub_end = text.index("endmodule")
    assert text.index("circt_size_tie_2_y;") < sub_end


def test_untie_restores_assigns_as_openroad_writes_them():
    written = (" TH \\u/circt_size_tie_0  (.Y(w0));\n"
               " TL \\u/circt_size_tie_1  (.Y(\\z[0] ));\n"
               " TL circt_size_tie_3 (.Y(\\z[1] ));\n"
               " TH tie_other (.Y(n1));\n"
               " NAND2 g (.A(a), .B(n2), .Y(y));\n")
    text, n = size.untie(written, TIE)
    assert n == 3
    assert " assign w0 = 1'b1;" in text
    assert " assign \\z[0] = 1'b0;" in text
    assert " assign \\z[1] = 1'b0;" in text
    # a tie cell this step did not make stays
    assert " TH tie_other (.Y(n1));" in text


def test_tie_needs_pack_tie_cells():
    with pytest.raises(size.SizeError, match="tie.lo"):
        size.tie_constants(NETLIST, {"hi": "TH:Y"})


def test_tcl_order_and_switches(tmp_path):
    spec = size.SizeSpec(lefs=[Path("/t/tech.lef"), Path("/t/c.lef")],
                         libs=[Path("/l/a.lib")], sdc_text="", dont_use=["*_X"],
                         max_fanout=8, repair_tns=50, effort="high")
    t = size.tcl(spec, Path("/n.v"), "top", Path("/s.sdc"), Path("/o.v"), Path("/r"))
    order = [t.index(x) for x in ("read_lef {/t/tech.lef}", "read_lef {/t/c.lef}",
                                  "read_liberty {/l/a.lib}", "read_verilog {/n.v}",
                                  "link_design top", "read_sdc {/s.sdc}",
                                  "set_dont_use [get_lib_cells {*_X}]", "set_dont_touch",
                                  "set_max_fanout 8 [current_design]", "repair_design",
                                  "repair_timing -setup", "write_verilog {/o.v}")]
    assert order == sorted(order)
    assert "-repair_tns 50" in t and "-effort high" in t
    off = size.tcl(size.SizeSpec(lefs=[], libs=[], sdc_text="", repair_design=False,
                                 repair_tns=-1), Path("/n.v"), "top", Path("/s"),
                   Path("/o"), Path("/r"))
    assert "repair_design" not in off and "repair_timing" not in off


def test_parse_record():
    r = size.parse_record("start -1.5 -20.0 100\ndesign -1.2 -10 120\ntiming -0.1 -0.2 130\n")
    assert r["start"] == {"wns": -1.5, "tns": -20.0, "cells": 100}
    assert r["timing"]["cells"] == 130


def test_lef_files(tmp_path):
    (tmp_path / "tech.lef").write_text("")
    (tmp_path / "b.lef").write_text("")
    (tmp_path / "a.lef").write_text("")
    got = size.lef_files(f"{tmp_path}/tech.lef, {tmp_path}/*.lef")
    assert [p.name for p in got] == ["tech.lef", "a.lef", "b.lef"]
    with pytest.raises(size.SizeError, match="matches no file"):
        size.lef_files(f"{tmp_path}/none*.lef")
    with pytest.raises(size.SizeError, match="needs syn.size.lef"):
        size.lef_files("")


def test_options_registered():
    names = {o.name for o in options.OPTIONS}
    for n in ("syn.size.enable", "syn.size.lef", "syn.size.dont_use", "syn.size.sdc",
              "syn.size.max_fanout", "syn.size.repair_tns", "syn.size.effort",
              "syn.retime.adder_cells", "syn.retime.half_adder_cells"):
        assert n in names


def _cfg(tmp_path, opts):
    import yaml
    from circt_flow.config import FlowConfig
    doc = {"design": {"top_module": "top", "clock_period_ps": 1000},
           "pdk": {"synth_lib_tt": [str(tmp_path / "a.lib")]}, "pnr": {"clock_port": "clk"}}
    if opts:
        doc["options"] = opts
    (tmp_path / "f.yaml").write_text(yaml.safe_dump(doc))
    return FlowConfig.load(tmp_path / "f.yaml", tmp_path / "o", circt_abc_opt="/BIN/opt",
                           circt_opt="/BIN/copt", abc_bin="/BIN/abc")


def test_size_options_reach_the_openroad_script(tmp_path):
    """Every syn.size.* option is read by size.run / size.spec_from and reaches
    OpenROAD's script or command (the options test cannot see it: no stage
    command line carries them)."""
    (tmp_path / "a.lib").write_text("")
    (tmp_path / "tech.lef").write_text("")
    (tmp_path / "c.lef").write_text("")
    sdc = tmp_path / "my.sdc"
    sdc.write_text("create_clock -period 1 [get_ports clk]\n")
    off = _cfg(tmp_path, {})
    assert size.run(off) is None            # syn.size.enable off: nothing runs
    cfg = _cfg(tmp_path, {"syn.size.enable": True,
                          "syn.size.lef": f"{tmp_path}/tech.lef,{tmp_path}/c.lef",
                          "syn.size.dont_use": "*_SLOW, *_X0",
                          "syn.size.sdc": str(sdc),
                          "syn.size.repair_design": False,
                          "syn.size.max_fanout": 8,
                          "syn.size.repair_tns": 40,
                          "syn.size.max_passes": 7,
                          "syn.size.rounds": 2,
                          "syn.size.effort": "high",
                          "syn.size.image": "",
                          "syn.size.openroad": "/opt/or/openroad"})
    spec = size.spec_from(cfg)
    assert [p.name for p in spec.lefs] == ["tech.lef", "c.lef"]
    assert spec.dont_use[-2:] == ["*_SLOW", "*_X0"]
    assert spec.sdc_text == sdc.read_text()
    assert spec.image == "" and spec.openroad == "/opt/or/openroad"
    t = size.tcl(spec, Path("/n.v"), "top", Path("/s"), Path("/o"), Path("/r"))
    assert "repair_design" not in t and "set_max_fanout" not in t   # repair_design off
    assert "-repair_tns 40 -max_passes 7 -effort high" in t
    assert t.count("repair_timing -setup") == 2
    assert "set_dont_use [get_lib_cells {*_X0}]" in t
    spec.repair_design = True
    assert "set_max_fanout 8 [current_design]" in size.tcl(
        spec, Path("/n.v"), "top", Path("/s"), Path("/o"), Path("/r"))
    # the default SDC is the design's own (its clock)
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "a.lib").write_text("")
    d = _cfg(tmp_path / "d", {"syn.size.enable": True, "syn.size.lef": f"{tmp_path}/tech.lef"})
    assert "create_clock" in size.spec_from(d).sdc_text
    # no tie cells (no profile): refused before OpenROAD runs
    with pytest.raises(size.SizeError, match="tie cells"):
        size.run(cfg)


def test_tie_keeps_the_space_after_an_escaped_identifier():
    text, n = size.tie_constants("module m (o);\n\toutput \\o[a] ;\n\tassign \\o[a]  = 1'b0;\nendmodule\n", TIE)
    assert n == 1
    assert "(.Y(\\o[a] ));" in text


def test_rounds_repeat_repair_timing():
    one = size.tcl(size.SizeSpec(lefs=[], libs=[], sdc_text=""), Path("/n.v"), "top",
                   Path("/s"), Path("/o"), Path("/r"))
    three = size.tcl(size.SizeSpec(lefs=[], libs=[], sdc_text="", rounds=3), Path("/n.v"), "top",
                     Path("/s"), Path("/o"), Path("/r"))
    assert one.count("repair_timing -setup") == 1 and three.count("repair_timing -setup") == 3
    assert three.index("write_verilog") > three.rindex("repair_timing")


def test_split_constants_makes_every_dropped_literal_single_bit():
    src = ("module m (a, o, p);\n\tinput a;\n\toutput [3:0] o;\n\toutput [2:0] p;\n"
           "\tassign o = 4'h5;\n\tassign p = {a, 2'b10};\n\tassign q = 1'b1;\n"
           "\tCELL u (.A(2'b01), .B(1'b0), .C({1'b1, a}));\nendmodule\n")
    out, bits = size.split_constants(src)
    assert bits == 4 + 2 + 2 + 1                       # o, the 2-bit term, .A, the 1-bit term in .C
    assert "assign q = 1'b1;" in out                   # a whole 1-bit assign is left to tie_constants
    assert ".B(1'b0)" in out                            # so is a whole 1-bit pin
    assert re.search(r"assign circt_size_k0\[0\] = 1'b1;", out) and re.search(r"assign circt_size_k0\[1\] = 1'b0;", out)
    assert "4'h5" not in out and "2'b10" not in out and "2'b01" not in out and "{1'b1" not in out


def test_tie_constants_ties_multibit_and_concatenated_constants():
    src = "module m (a, o, p);\n\tinput a;\n\toutput [1:0] o;\n\toutput [1:0] p;\n\tassign o = 2'h2;\n\tassign p = {a, 1'b1};\nendmodule\n"
    text, n = size.tie_constants(src, TIE)
    assert n == 3                                       # 2 bits of o, 1 bit inside the concatenation
    assert "'h" not in text and "1'b" not in text


def test_untie_accepts_an_escaped_name_with_a_bit_select():
    written = "module m ();\n TL circt_size_tie_7 (.Y(\\u_x/circt_size_k0 [3]));\nendmodule\n"
    text, n = size.untie(written, TIE)
    assert n == 1 and "assign \\u_x/circt_size_k0 [3] = 1'b0;" in text
