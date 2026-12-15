"""The flow config's power: section, hierarchy resolution, the MLIR split
and the netlist stitch (no tools needed)."""
import textwrap

import pytest
import yaml

from circt_flow import power
from circt_flow.config import DesignConfig, FlowConfig
from circt_flow.power import PowerError


def flow_yaml(tmp_path, pack, power_sec=None, rail=None, top="top"):
    d = {"design": {"top_module": top, "clock_period_ps": 1000,
                    "manifest": "m.yaml"},
         "pdk": {"profile": str(pack)}}
    if rail is not None:
        d["pdk"]["rail"] = rail
    if power_sec is not None:
        d["power"] = power_sec
    f = tmp_path / "flow.yaml"
    f.write_text(yaml.safe_dump(d))
    return f


def doms(*entries):
    return {"domains": list(entries)}


# ---- flow config ----------------------------------------------------------


def test_power_ok(tmp_path, rails_pack):
    cfg = DesignConfig.from_yaml(flow_yaml(tmp_path, rails_pack, doms(
        {"name": "lo", "rail": "LO", "instances": ["u_a", "u_b.u_c"]},
        {"name": "hi", "rail": "HI", "module": "blk"},
        {"name": "one", "rail": "LO", "instance": "u_d"})))
    assert cfg.power == (
        power.Domain("lo", "LO", ("u_a", "u_b.u_c")),
        power.Domain("hi", "HI", (), "blk"),
        power.Domain("one", "LO", ("u_d",)))
    # The top-level run is on the default rail.
    assert cfg.rail == "HI" and cfg.voltage == 0.8
    assert [p.split("/")[-1] for p in cfg.synth_lib_tt] == ["hi_a.lib",
                                                            "hi_b.lib"]


def test_no_power_section(tmp_path, rails_pack):
    cfg = DesignConfig.from_yaml(flow_yaml(tmp_path, rails_pack))
    assert cfg.power is None and cfg.core_mlir is None


def test_pdk_rail_selects_libraries(tmp_path, rails_pack):
    f = flow_yaml(tmp_path, rails_pack, rail="LO")
    cfg = DesignConfig.from_yaml(f)
    assert cfg.rail == "LO" and cfg.voltage == 0.5
    assert [p.split("/")[-1] for p in cfg.synth_lib_tt] == ["lo_a.lib"]
    assert cfg.flow_defaults["abc_read_lib_args"] == "-l"
    fc = FlowConfig.load(f, tmp_path / "out", env={})
    assert fc.abc_read_lib_args == "-l"
    assert fc.abc_script_file.name == "lo.abc"
    assert fc.design.lib.endswith("lo_a.lib")


def test_pdk_rail_unknown(tmp_path, rails_pack):
    with pytest.raises(ValueError, match="pdk.rail 'MID' is not a rail"):
        DesignConfig.from_yaml(flow_yaml(tmp_path, rails_pack, rail="MID"))


@pytest.mark.parametrize("sec,err", [
    (doms({"name": "a", "rail": "MID", "instances": ["u"]}),
     r"unknown rail 'MID'; tstrails has rails HI, LO"),
    (doms({"name": "a", "rail": "LO"}), "exactly one of"),
    (doms({"name": "a", "rail": "LO", "instances": ["u"], "module": "m"}),
     "exactly one of"),
    (doms({"name": "a", "rail": "LO", "instances": []}), "non-empty list"),
    (doms({"name": "a", "rail": "LO", "instances": ["u/x"]}),
     "instance paths"),
    (doms({"name": "a b", "rail": "LO", "instances": ["u"]}),
     "must be an identifier"),
    (doms({"name": "a", "rail": "LO", "instances": ["u"], "vdd": 1}),
     "unknown key 'vdd'"),
    (doms({"name": "a", "rail": "LO", "instances": ["u"]},
          {"name": "a", "rail": "HI", "instances": ["v"]}), "used twice"),
    (doms({"name": "a", "rail": "LO", "instances": ["u"]},
          {"name": "b", "rail": "HI", "instances": ["u"]}),
     "overlapping domains: instance u is also in domain a"),
    (doms({"name": "a", "rail": "LO", "instances": ["u"]},
          {"name": "b", "rail": "HI", "instances": ["u.v"]}),
     "domains a and b overlap: u.v is inside u"),
    (doms({"name": "a", "rail": "LO", "module": "m"},
          {"name": "b", "rail": "HI", "module": "m"}),
     "module m is also domain a"),
    ({"domains": []}, "non-empty list"),
    ({"domain": []}, "one key"),
])
def test_power_errors(tmp_path, rails_pack, sec, err):
    with pytest.raises(PowerError, match=err):
        DesignConfig.from_yaml(flow_yaml(tmp_path, rails_pack, sec))


def test_power_needs_schema2(tmp_path):
    from conftest import write_lib, CELLS
    write_lib(tmp_path / "a.lib", "a", CELLS)
    pack = tmp_path / "techpack.yaml"
    pack.write_text("schema: 1\nname: one\nliberties: [a.lib]\n"
                    "icg: {cell: TSTICG_X1}\n")
    with pytest.raises(PowerError, match="needs a schema-2 tech pack"):
        DesignConfig.from_yaml(flow_yaml(tmp_path, pack, doms(
            {"name": "a", "rail": "default", "instances": ["u"]})))


def test_power_needs_profile(tmp_path):
    f = tmp_path / "flow.yaml"
    f.write_text(yaml.safe_dump({
        "design": {"top_module": "t", "clock_period_ps": 1},
        "pdk": {"synth_lib_tt": ["x.lib"]},
        "power": doms({"name": "a", "rail": "LO", "instances": ["u"]})}))
    with pytest.raises(ValueError, match="need a pdk.profile"):
        DesignConfig.from_yaml(f)


# ---- hierarchy -------------------------------------------------------------

MLIR = textwrap.dedent('''\
    module {
      hw.module.extern private @CELL(in %A : i1, out Y : i1)
      hw.module private @leaf(in %a : i8, out y : i8) {
        hw.output %a : i8
      }
      hw.module private @leaf_0(in %a : i4, out y : i4) {
        %c.Y = hw.instance "c" @CELL(A: %x: i1) -> (Y: i1)
        hw.output %a : i4
      }
      hw.module private @mid(in %a : i4, out y : i4) {
        %u_leaf.y = hw.instance "u_leaf" @leaf_0(a: %a: i4) -> (y: i4)
        hw.output %u_leaf.y : i4
      }
      hw.module private @blk(in %a : i1, out y : i1) {
        hw.output %a : i1
      }
      hw.module @top(in %a : i4, out y : i4, out z : i8) {
        %u_mid.y = hw.instance "u_mid" @mid(a: %a: i4) -> (y: i4)
        %u_p.y = hw.instance "u_p" @leaf(a: %0: i8) -> (y: i8)
        %u_b0.y = hw.instance "u_b0" @blk(a: %1: i1) -> (y: i1)
        %u_b1.y = hw.instance "u_b1" sym @s @blk(a: %1: i1) -> (y: i1)
        hw.output %u_mid.y, %u_p.y : i4, i8
      }
    }
    ''')


def test_parse_hierarchy():
    mods = power.parse_hierarchy(MLIR)
    assert mods["CELL"].extern and not mods["CELL"].public
    assert mods["top"].public and not mods["mid"].public
    assert mods["top"].instances == [("u_mid", "mid"), ("u_p", "leaf"),
                                     ("u_b0", "blk"), ("u_b1", "blk")]
    assert power.instance_paths(mods, "top") == {
        "u_mid": "mid", "u_mid.u_leaf": "leaf_0", "u_p": "leaf",
        "u_b0": "blk", "u_b1": "blk"}


def D(name, rail="LO", instances=(), module=None):
    return power.Domain(name, rail, tuple(instances), module)


def test_resolve_ok():
    mods = power.parse_hierarchy(MLIR)
    r = power.resolve([D("a", instances=["u_mid.u_leaf"]),
                       D("b", module="blk"), D("c", instances=["u_p"])],
                      mods, "top")
    assert [(x.domain.name, x.module, x.instances) for x in r] == [
        ("a", "leaf_0", ["u_mid.u_leaf"]), ("b", "blk", ["u_b0", "u_b1"]),
        ("c", "leaf", ["u_p"])]


@pytest.mark.parametrize("ds,err", [
    ([D("a", instances=["u_x"])],
     "unknown instance u_x; instances of top: u_b0, u_b1, u_mid, u_p"),
    ([D("a", instances=["u_mid.u_nope"])],
     "unknown instance u_mid.u_nope; instances of u_mid: u_leaf"),
    ([D("a", instances=["u_b0"])],
     "module blk is also instantiated at u_b1, outside the domain"),
    ([D("a", instances=["u_b0"]), D("b", instances=["u_b1"])],
     "both hold module blk"),
    ([D("a", instances=["u_mid", "u_p"])], "different modules"),
    ([D("a", module="leafy")], "not instantiated under top"),
    ([D("a", module="leaf_9")], "not instantiated"),
    ([D("a", module="top")], "is the top"),
    ([D("a", instances=["u_mid"]), D("b", module="leaf_0")],
     "domains a and b overlap: u_mid.u_leaf is inside u_mid"),
])
def test_resolve_errors(ds, err):
    with pytest.raises(PowerError, match=err):
        power.resolve(ds, power.parse_hierarchy(MLIR), "top")


def test_make_top_and_blackbox():
    mods = power.parse_hierarchy(MLIR)
    t = power.make_top(MLIR, mods, "mid")
    m2 = power.parse_hierarchy(t)
    assert [n for n, m in m2.items() if m.public and not m.extern] == ["mid"]
    assert m2["CELL"].extern and not m2["CELL"].public  # externs untouched
    b = power.blackbox(power.make_top(MLIR, mods, "top"), ["mid", "blk"])
    m3 = power.parse_hierarchy(b)
    assert m3["mid"].extern and m3["blk"].extern and not m3["top"].extern
    assert "hw.module.extern private @mid(in %a : i4, out y : i4)\n" in b
    assert m3["top"].instances == mods["top"].instances
    with pytest.raises(PowerError, match="could not black-box"):
        power.blackbox(b, ["nosuch"])


# ---- stitch ----------------------------------------------------------------

REM = textwrap.dedent('''\
    // Generated by CIRCT x
    module top_residual(	// a.mlir:1:1
      input  [3:0] in0,
      output       out0
    );
      INV_X1 u0 (.A (in0[0]), .Y (out0));
    endmodule

    module top(	// a.mlir:2:2
      input        clk,
      input  [3:0] a,
      output [3:0] y,
                   z
    );
      wire _r;
      lo_blk u_lo (	// a.mlir:3:3
        .clk (clk),
        .a   (a),
        .y   (y)
      );
      hi_blk u_hi (
        .a (y),
        .y (z)
      );
      top_residual u_residual (.in0 (a), .out0 (_r));
    endmodule
    ''')

LO = textwrap.dedent('''\
    // Generated by CIRCT x
    module lo_blk(	// b.mlir:1:1
      input        clk,
      input  [3:0] a,	// b.mlir:1:2
      output [3:0] y
    );
      DFF_X1 q (.CK (clk), .D (a[0]), .Q (y[0]));
    endmodule
    ''')

HI = textwrap.dedent('''\
    module hi_blk(
      input  [3:0] a,
      output [3:0] y
    );
      hi_blk_residual u_residual (.in0 (a), .out0 (y));
    endmodule
    module hi_blk_residual(input [3:0] in0, output [3:0] out0);
      INV_X1 u0 (.A (in0[0]), .Y (out0[0]));
    endmodule
    ''')


def test_verilog_modules():
    m = power.verilog_modules(REM)
    assert list(m) == ["top_residual", "top"]
    assert m["top"][0] == ["clk", "a", "y", "z"]
    assert power.verilog_modules(HI)["hi_blk_residual"][0] == ["in0", "out0"]


def test_stitch_ok():
    text, insts = power.stitch(REM, "top", {"lo_blk": LO, "hi_blk": HI})
    assert insts == {"lo_blk": ["u_lo"], "hi_blk": ["u_hi"]}
    mods = power.verilog_modules(text)
    assert list(mods) == ["top_residual", "top", "lo_blk", "hi_blk",
                          "hi_blk_residual"]
    assert text.index("module top(") < text.index("module lo_blk(")


def test_stitch_port_mismatch():
    bad = LO.replace("input        clk,\n", "")
    with pytest.raises(PowerError, match=r"top.u_lo connects port\(s\) clk"):
        power.stitch(REM, "top", {"lo_blk": bad, "hi_blk": HI})


def test_stitch_duplicate_module():
    dup = HI.replace("hi_blk_residual", "top_residual")
    with pytest.raises(PowerError, match="top_residual is defined by both"):
        power.stitch(REM, "top", {"lo_blk": LO, "hi_blk": dup})


def test_stitch_missing():
    with pytest.raises(PowerError, match="does not instantiate domain "
                                         "module other"):
        power.stitch(REM, "top", {"other": LO.replace("lo_blk", "other")})
    with pytest.raises(PowerError, match="does not define it"):
        power.stitch(REM, "top", {"lo_blk": HI})
    with pytest.raises(PowerError, match="does not define top"):
        power.stitch(LO, "top", {})


# ---- synthesis units (power.units) ----------------------------------------

def test_units_option():
    assert power.parse_options({"units": ["a", "b"]}, "f")["units"] == ["a", "b"]
    assert "units" not in power.parse_options({}, "f")
    with pytest.raises(PowerError, match="list of module names"):
        power.parse_options({"units": "a"}, "f")
    with pytest.raises(PowerError, match="names a module twice"):
        power.parse_options({"units": ["a", "a"]}, "f")
    assert power.parse_options({"prepare_only": True}, "f")["prepare_only"] is True
    assert "prepare_only" not in power.parse_options({}, "f")
    with pytest.raises(PowerError, match="prepare_only must be true or false"):
        power.parse_options({"prepare_only": "yes"}, "f")


def test_plan_units_rails_and_order():
    mods = power.parse_hierarchy(MLIR)
    dom = power.resolve([D("a", rail="LO", instances=["u_mid"])], mods, "top")
    plan = power.plan_units(["blk", "leaf_0"], mods, "top", dom, "HI")
    assert [(u.module, u.rail, u.domain, u.instances) for u in plan] == [
        ("blk", "HI", None, ["u_b0", "u_b1"]),
        ("leaf_0", "LO", "a", ["u_mid.u_leaf"])]
    nested = power.plan_units(["mid", "leaf_0"], mods, "top", [], "HI")
    assert [u.module for u in nested] == ["leaf_0", "mid"]       # inside first
    assert nested[1].inner == ["leaf_0"] and nested[0].inner == []


MLIR_SPLIT = textwrap.dedent('''\
    module {
      hw.module private @leaf(in %a : i1, out y : i1) {
        hw.output %a : i1
      }
      hw.module private @mid(in %a : i1, out y : i1) {
        %l0.y = hw.instance "l0" @leaf(a: %a: i1) -> (y: i1)
        hw.output %l0.y : i1
      }
      hw.module @top(in %a : i1, out y : i1, out z : i1) {
        %m0.y = hw.instance "m0" @mid(a: %a: i1) -> (y: i1)
        %l1.y = hw.instance "l1" @leaf(a: %a: i1) -> (y: i1)
        hw.output %m0.y, %l1.y : i1, i1
      }
    }
    ''')


@pytest.mark.parametrize("units,doms,err", [
    (["top"], [], "unit top is the top"),
    (["mid"], [D("a", instances=["u_mid"])], "is domain a's module"),
    (["mid"], [D("a", instances=["u_mid.u_leaf"])], "unit mid holds domain a's module leaf_0"),
    (["nosuch"], [], "unit nosuch is not instantiated"),
    (["leaf"], [], None),
])
def test_plan_units_errors(units, doms, err):
    mods = power.parse_hierarchy(MLIR)
    dom = power.resolve(doms, mods, "top")
    if err is None:
        assert [u.module for u in power.plan_units(units, mods, "top", dom, "HI")] == units
        return
    with pytest.raises(PowerError, match=err):
        power.plan_units(units, mods, "top", dom, "HI")


def test_plan_units_split_across_domains():
    mods = power.parse_hierarchy(MLIR_SPLIT)
    dom = power.resolve([D("a", instances=["m0"])], mods, "top")
    with pytest.raises(PowerError, match=r"unit leaf has instances in different domains \(a, the top's\)"):
        power.plan_units(["leaf"], mods, "top", dom, "HI")


UNIT = textwrap.dedent('''\
    module pe(
      input  a,
      output y
    );
      INV_X1 u0 (.A (a), .Y (y));
    endmodule
    ''')


def test_stitch_units():
    lo = LO.replace("DFF_X1 q (.CK (clk), .D (a[0]), .Q (y[0]));",
                    "pe u_pe0 (.a (a[0]), .y (y[0]));\n  pe u_pe1 (.a (a[1]), .y (y[1]));")
    text, insts = power.stitch(REM, "top", {"lo_blk": lo, "hi_blk": HI}, {"pe": UNIT})
    assert insts == {"lo_blk": ["u_lo"], "hi_blk": ["u_hi"]}
    assert list(power.verilog_modules(text))[-1] == "pe" and "// ---- synthesis unit pe ----" in text
    with pytest.raises(PowerError, match="no netlist instantiates unit pe"):
        power.stitch(REM, "top", {"lo_blk": LO, "hi_blk": HI}, {"pe": UNIT})
    with pytest.raises(PowerError, match=r"lo_blk.u_pe0 connects port\(s\) a"):
        power.stitch(REM, "top", {"lo_blk": lo, "hi_blk": HI}, {"pe": UNIT.replace("input  a", "input  b")})
    with pytest.raises(PowerError, match="defined by both"):
        power.stitch(REM, "top", {"lo_blk": lo, "hi_blk": HI}, {"pe": UNIT + UNIT.replace("module pe(", "module hi_blk_residual(")})


def test_cells_outside_black_boxes(tmp_path):
    lib = tmp_path / "a.lib"
    lib.write_text("library(a) {\n cell(INV_X1) {\n  area : 1;\n  pin(A) { direction : input; }\n"
                   "  pin(Y) { direction : output; function : \"!A\"; }\n }\n}\n")
    net = tmp_path / "n.v"
    net.write_text("module t(input a, output y);\n  INV_X1 u0 (.A (a), .Y (y));\n  SRAM_X m0 (.D (a));\n"
                   "  SRAM_X m1 (.D (a));\n  ODD_X q (.A (a));\nendmodule\n")
    n, outside, boxes = power._cells_outside(net, [lib], black_boxes=["SRAM_X"])
    assert (n, outside, boxes) == (1, ["ODD_X"], {"SRAM_X": 2})


def test_unit_settings_option(tmp_path):
    o = power.parse_options({"units": ["a", {"module": "b", "partitions": 4,
                                              "abc_script_file": "x.abc"}]}, "f")
    assert o["units"] == ["a", "b"]
    assert o["unit_settings"] == {"b": {"partitions": 4, "abc_script_file": "x.abc"}}
    assert "unit_settings" not in power.parse_options({"units": ["a"]}, "f")
    with pytest.raises(PowerError, match="give module and optionally"):
        power.parse_options({"units": [{"module": "b", "seed": 3}]}, "f")
    with pytest.raises(PowerError, match="partitions must be a positive integer"):
        power.parse_options({"units": [{"module": "b", "partitions": 0}]}, "f")
    with pytest.raises(PowerError, match="names a module twice"):
        power.parse_options({"units": ["b", {"module": "b", "partitions": 2}]}, "f")
    script = tmp_path / "light.abc"
    script.write_text("strash\n")
    cfgp = tmp_path / "flow.yaml"
    assert power._unit_extra({"abc_script_file": "light.abc", "partitions": 4}, cfgp) == {
        "abc_script_file": str(script), "partitions": 4}
    assert power._unit_extra(None, cfgp) is None
    with pytest.raises(PowerError, match="not found"):
        power._unit_extra({"abc_script_file": "nope.abc"}, cfgp)
    f = tmp_path / "w.yaml"
    power._write_flow(f, "m", 1000, tmp_path / "c.mlir", tmp_path / "p.yaml", "R", "n")
    plain = f.read_text()
    power._write_flow(f, "m", 1000, tmp_path / "c.mlir", tmp_path / "p.yaml", "R", "n",
                      extra={"partitions": 4})
    assert "partitions: 4" in f.read_text() and "partitions" not in plain


def test_flow_yaml_abc_settings(tmp_path, rails_pack):
    script = tmp_path / "light.abc"
    script.write_text("strash\n")
    f = flow_yaml(tmp_path, rails_pack)
    d = yaml.safe_load(f.read_text())
    d.update({"partitions": 3, "abc_script_file": "light.abc"})
    f.write_text(yaml.safe_dump(d))
    cfg = FlowConfig.load(f, tmp_path / "o")
    assert cfg.partitions == 3 and cfg.abc_script_file == script
    assert FlowConfig.load(f, tmp_path / "o", partitions=5).partitions == 5   # the argument wins
    d["abc_script_file"] = "missing.abc"
    f.write_text(yaml.safe_dump(d))
    with pytest.raises(FileNotFoundError, match="abc_script_file"):
        FlowConfig.load(f, tmp_path / "o")


CORE_A = textwrap.dedent('''\
    module {
      hw.module.extern @SRAM(in %a : i1, out y : i1)
      hw.module private @rnd_632(in %a : i4, out y : i4) {
        hw.output %a : i4
      }
      hw.module @unit(in %a : i4, out y : i4) {
        %r.y = hw.instance "r" @rnd_632(a: %a: i4) -> (y: i4)
        %m.y = hw.instance "m" @SRAM(a: %b: i1) -> (y: i1)
        hw.output %r.y : i4
      }
    }
    ''')


def test_canonical_core_ignores_renumbering_and_unused_externs():
    renamed = CORE_A.replace("rnd_632", "rnd_629")
    extra = CORE_A.replace("module {\n", "module {\n  hw.module.extern @OTHER_BB(in %a : i32, out z : i32)\n")
    c = power.canonical_core(CORE_A)
    assert power.canonical_core(renamed) == c and power.canonical_core(extra) == c
    assert "@__m0" in c and "@unit(" in c and "@SRAM(" in c and "rnd_632" not in c
    # a used external module and the top keep their names: renaming them is another input
    assert power.canonical_core(CORE_A.replace("SRAM", "SRAM2")) != c
    assert power.canonical_core(CORE_A.replace("@unit(", "@unit2(")) != c


def test_part_key_accepts_the_earlier_scheme_and_sets_results_aside(tmp_path, monkeypatch):
    core, fy = tmp_path / "c.mlir", tmp_path / "flow.yaml"
    core.write_text(CORE_A)
    fy.write_text("design: {}\n")
    key, old = power._part_keys(core, fy)
    assert key.startswith("v2:") and not old.startswith("v2:")
    core.write_text(CORE_A.replace("rnd_632", "rnd_7"))
    assert power._part_keys(core, fy)[0] == key and power._part_keys(core, fy)[1] != old
    # _prepare_part: an earlier-scheme key for the same inputs is kept (and upgraded),
    # another key moves the netlists aside
    import types
    net = tmp_path / "1_synth" / "unit.v"
    net.parent.mkdir()
    sub = types.SimpleNamespace(netlist=net, openroad_netlist=net.with_name("unit_openroad.v"))
    monkeypatch.setattr(power, "_sub_config", lambda *a: sub)
    monkeypatch.setattr(power, "_symbol_dce", lambda tool, src, dst: dst.write_text(src.read_text()))
    monkeypatch.setattr(power, "_sub_options", lambda *a: None)
    monkeypatch.setattr(power, "_write_flow", lambda path, *a, **k: path.write_text("design: {}\n"))
    cfg = types.SimpleNamespace(circt_opt="x")
    pdir = tmp_path

    def prep():
        return power._prepare_part(cfg, "unit", "unit", "unit", "R", pdir, CORE_A, 1000, None, "p", "n")
    net.write_text("module unit(); endmodule\n")
    (pdir / power._PART_KEY).write_text(power._part_keys(pdir / "unit_extracted.mlir", fy)[1]
                                        if (pdir / "unit_extracted.mlir").exists() else "")
    prep()                                      # writes unit_extracted.mlir; key file was not a match
    assert not net.exists() and net.with_name("unit.v.superseded").exists()
    net.write_text("module unit(); endmodule\n")
    (pdir / power._PART_KEY).write_text(power._part_keys(pdir / "unit_extracted.mlir", fy)[1] + "\n")
    prep()                                      # the earlier scheme's key for the same input: kept
    assert net.exists() and (pdir / power._PART_KEY).read_text().startswith("v2:")


def test_remainder_settings_option():
    o = power.parse_options({"remainder": {"abc_script_file": "x.abc", "partitions": 4}}, "f")
    assert o["remainder_settings"] == {"abc_script_file": "x.abc", "partitions": 4}
    assert "remainder_settings" not in power.parse_options({}, "f")
    with pytest.raises(PowerError, match="power.remainder takes"):
        power.parse_options({"remainder": {"seed": 1}}, "f")
    with pytest.raises(PowerError, match="power.remainder: partitions must be a positive integer"):
        power.parse_options({"remainder": {"partitions": True}}, "f")


def test_extern_ports_and_intent_black_boxes():
    t = textwrap.dedent('''\
        module {
          hw.module.extern @MEM(in %clk : i1, in %"a.b" : i8, out q : i4, inout %pad : i1)
          hw.module @top() { hw.output }
        }
        ''')
    assert power.extern_ports(t) == {"MEM": {"clk": "input", "a.b": "input",
                                             "q": "output", "pad": "inout"}}
    from circt_flow import intent
    nl = "module top(input clk, output [3:0] y);\n  MEM m (.clk(clk), .q(y));\nendmodule\n"
    doms = [intent.DomainInfo(name="top", module=None, instances=[], rail="R", voltage=0.75)] \
        if "voltage" in intent.DomainInfo.__dataclass_fields__ else None
    if doms is None:
        pytest.skip("DomainInfo fields differ")
    with pytest.raises(intent.IntentError, match="cells not in the liberties: MEM"):
        intent.Design(nl, "top", doms, [])
    d = intent.Design(nl, "top", doms, [], black_boxes=power.extern_ports(t))
    assert d.pin_dir("MEM", "q") == "output" and d.pin_dir("MEM", "clk") == "input"


def test_clock_port_checked_at_the_start():
    from circt_flow import intent, modes
    m = modes.shorthand_mode(1000, None)
    with pytest.raises(intent.IntentError, match="no clock port"):
        intent.check_clock_ports([m], None)
    intent.check_clock_ports([m], "clk_i")
    intent.check_clock_ports([modes.shorthand_mode(1000, "clk")], None)


def test_power_run_stops_before_elaboration_without_a_clock_port(monkeypatch, tmp_path):
    import types
    from circt_flow import modes, profile, stages
    monkeypatch.setenv("SV2V", "sv2v")
    monkeypatch.setattr(profile, "load", lambda *a: None)
    monkeypatch.setattr(stages, "run_lower_ibex",
                        lambda *a: pytest.fail("elaborated before the check"))
    d = types.SimpleNamespace(top_module="t", profile="p", power_options={},
                              clock_port=None,
                              effective_modes=lambda: (modes.shorthand_mode(1000, None),))
    cfg = types.SimpleNamespace(design=d, out_dir=tmp_path, sv2v_docker_image="x",
                                directives=types.SimpleNamespace(dont_touch_names=(),
                                                                 dont_gate_names=()))
    with pytest.raises(PowerError, match="no clock port.*per-mode SDCs"):
        power.run(cfg)


def test_instances_at_named_positions():
    # stitch tries a part module's instance pattern only where a line names
    # the module (_named_in): the same instances as a scan of the whole body
    body = ("\n\n  lo_blk u_a (.clk(clk), .a(x));\n"
            "  lo_blk_x u_b (.a(y));\n"
            "\n   \n  lo_blk\n    u_c (.a(z)\n   );\n"
            "  lo_blk u_d broken\n  hi_blk u_e (\n .in0(a), // c\n .out0(b));\n"
            "  lo_blk #(.W(2)) u_f (.a(w));\n  wire lo_blk_q;\n lo_blk\tu_g();\n")
    names = ["lo_blk", "hi_blk", "lo_blk_x", "other"]
    at = power._named_in({"b": body}, names)["b"]
    assert sorted(at) == ["hi_blk", "lo_blk", "lo_blk_x"]
    for n in names:
        assert power._instances_of(body, n, at.get(n, [])) == \
            power._instances_of(body, n), n
    assert [i for i, _ in power._instances_of(body, "lo_blk", at["lo_blk"])] \
        == ["u_a", "u_c", "u_f", "u_g"]
