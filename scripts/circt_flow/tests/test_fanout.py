"""circt_flow.fanout: pre-placement fanout buffering."""
import re
from types import SimpleNamespace

import pytest

from circt_flow import fanout

CELLS = {
    "INV": SimpleNamespace(pins={"A": "input", "Y": "output"}),
    "BUF": SimpleNamespace(pins={"A": "input", "Y": "output"}),
    "DFF": SimpleNamespace(pins={"CK": "input", "D": "input", "Q": "output"},
                           clock_pins={"CK"}),
}


def _netlist(n):
    lines = ["module top (clk, a, y);", "  input clk;", "  input a;",
             "  output y;", "  wire hot;"]
    lines += [f"  wire o{i};" for i in range(n)]
    lines.append("  DFF src (.CK(clk), .D(a), .Q(hot));")
    lines += [f"  INV \\u_x/g{i}  (.A(hot), .Y(o{i}));" for i in range(n)]
    lines.append("  assign y = hot;")
    lines.append("endmodule")
    return "\n".join(lines) + "\n"


def _graph(text):
    """net -> driver inst, net -> [load insts], inst -> cell."""
    drv, ld, cell = {}, {}, {}
    for m in fanout._STMT.finditer(text):
        if m.group(1) not in CELLS:
            continue
        cell[m.group(2)] = m.group(1)
        for c in fanout._CONN.finditer(m.group(3)):
            pin, net = c.group(1), c.group(2).strip()
            if CELLS[m.group(1)].pins[pin] == "output":
                drv[net] = m.group(2)
            else:
                ld.setdefault(net, []).append(m.group(2))
    return drv, ld, cell


@pytest.mark.parametrize("n,f", [(5, 4), (17, 4), (100, 16), (300, 16)])
def test_tree_reaches_every_load_within_the_limit(n, f):
    text = _netlist(n)
    out, st = fanout.buffer_fanout(text, CELLS, "BUF", "A", "Y", f)
    drv, ld, cell = _graph(out)
    if n <= f:
        assert out == text and st.nets == 0
        return
    assert st.nets == 1 and st.worst_fanout == n and st.buffers > 0
    assert all(len(v) <= f for v in ld.values())
    # Every INV is reached from src through buffers only.
    def root(inst_net):
        net, hops = inst_net, 0
        while drv[net] != "src":
            b = drv[net]
            assert cell[b] == "BUF"
            net = next(k for k, v in ld.items() if b in v)
            hops += 1
        return hops
    sinks = [i for i, c in cell.items() if c == "INV"]
    assert len(sinks) == n
    for s in sinks:
        net = next(k for k, v in ld.items() if s in v)
        root(net)
    # The driver keeps its net (the port assign reads it); everything
    # outside the moved pins is byte for byte the same.
    assert "assign y = hot;" in out and ".Q(hot)" in out
    assert len(re.findall(r"^\s*wire fob_n\d+;", out, re.M)) == st.buffers
    stripped = re.sub(r"\.A\([^)]*\)", ".A()", out)
    for line in text.splitlines():
        if line.startswith("  INV"):
            assert re.sub(r"\.A\([^)]*\)", ".A()", line) in stripped


def test_multi_driver_and_constant_nets_are_left_alone():
    text = _netlist(40).replace("  assign y = hot;\n",
                                "  DFF src2 (.CK(clk), .D(a), .Q(hot));\n")
    out, st = fanout.buffer_fanout(text, CELLS, "BUF", "A", "Y", 8)
    assert st.nets == 0 and out == text
    const = _netlist(0).replace(
        "endmodule", "".join(f"  INV k{i} (.A(1'b0), .Y());\n"
                             for i in range(40)) + "endmodule")
    out, st = fanout.buffer_fanout(const, CELLS, "BUF", "A", "Y", 8)
    assert st.nets == 0


def test_clock_nets_are_left_to_cts():
    text = _netlist(4).replace("endmodule", "".join(
        f"  DFF r{i} (.CK(hot), .D(a), .Q());\n" for i in range(40))
        + "endmodule")
    out, st = fanout.buffer_fanout(text, CELLS, "BUF", "A", "Y", 8)
    assert st.nets == 0 and out == text


def test_name_clash_is_an_error():
    text = _netlist(40).replace("wire hot;", "wire hot;\n  wire fob_n0;")
    with pytest.raises(ValueError, match="fob_n0"):
        fanout.buffer_fanout(text, CELLS, "BUF", "A", "Y", 8)


def test_parse_spec():
    pack = {"cell": "BUF_D4", "max_fanout": 24}
    s = fanout.parse_spec(pack, None, "w")
    assert s.cell == "BUF_D4" and s.max_fanout == 24 and s.input == "A"
    assert fanout.parse_spec(pack, {"max_fanout": 8}, "w").max_fanout == 8
    assert fanout.parse_spec(pack, False, "w") is None
    assert fanout.parse_spec(pack, {"enabled": False}, "w") is None
    assert fanout.parse_spec(None, None, "w") is None
    with pytest.raises(KeyError, match="needs a cell"):
        fanout.parse_spec(None, {"max_fanout": 8}, "w")
    with pytest.raises(KeyError, match="unknown key"):
        fanout.parse_spec({"cell": "B", "fanout": 3}, None, "w")
    with pytest.raises(KeyError, match=">= 2"):
        fanout.parse_spec({"cell": "B", "max_fanout": 1}, None, "w")


def test_modules_are_buffered_on_their_own_rail():
    # dom's net fans out inside dom (buffered with dom's rail's cell);
    # top's net reaches dom only through a module port (left alone).
    dom = ["module dom (clk, x, o);", "  input clk;", "  input x;",
           "  output o;", "  wire h;"]
    dom.append("  DFF s (.CK(clk), .D(x), .Q(h));")
    dom += [f"  INV i{i} (.A(h), .Y());" for i in range(20)]
    dom += ["  assign o = h;", "endmodule"]
    top = ["module top (clk, a);", "  input clk;", "  input a;", "  wire t;",
           "  DFF s (.CK(clk), .D(a), .Q(t));"]
    top += [f"  dom u{i} (.clk(clk), .x(t), .o());" for i in range(20)]
    top += ["endmodule"]
    text = "\n".join(dom + top) + "\n"
    spec = fanout.FanoutSpec(cell="BUF", max_fanout=8)
    out, per = fanout.buffer_modules(text, "top", {"dom": "LV", "top": "HV"},
                                     {"LV": CELLS, "HV": CELLS}, spec)
    assert set(per) == {"dom"} and per["dom"]["rail"] == "LV"
    assert per["dom"]["nets"] == 1 and per["dom"]["buffers"] == 3
    # A submodule input fanning out inside it is buffered there; the top's
    # own inputs are too with port_driven (the default), and not without.
    res = ["module res (x, a);", "  input [1:0] x;", "  input a;"]
    res += [f"  INV r{i} (.A(x[1]), .Y());" for i in range(20)]
    res += [f"  INV q{i} (.A(a), .Y());" for i in range(20)]
    res += ["endmodule"]
    t2 = "\n".join(res) + "\n" + "\n".join(
        ["module top (a);", "  input a;"]
        + [f"  INV p{i} (.A(a), .Y());" for i in range(20)]
        + ["  res u (.x(2'b0), .a(a));", "endmodule"]) + "\n"
    old = fanout.FanoutSpec(cell="BUF", max_fanout=8, port_driven=False)
    _, per2 = fanout.buffer_modules(t2, "top", {"res": "HV", "top": "HV"},
                                    {"HV": CELLS}, old)
    assert set(per2) == {"res"} and per2["res"]["nets"] == 2
    _, per3 = fanout.buffer_modules(t2, "top", {"res": "HV", "top": "HV"},
                                    {"HV": CELLS}, spec)
    assert set(per3) == {"res", "top"} and per3["top"]["worst_fanout"] == 21
    i = out.index("module top")
    assert out[i:] == text[text.index("module top"):]
    assert out.count("BUF fob_b") == 3 and "assign o = h;" in out


def test_annotated_driver_keeps_its_loads_up_to_its_own_limit(tmp_path):
    """A driver annotated circt_abc.max_fanout=N (mapper attribute, read from the mapped MLIR) is
    left unbuffered up to N loads and buffered to N beyond; other nets keep the global limit."""
    mlir = tmp_path / "x_mapped.mlir"
    mlir.write_text('    %a = hw.instance "u_x/src" @DFF(CK: %c: i1, D: %d: i1) -> (Q: i1) '
                    '{circt_abc.max_fanout = 24 : i32}\n')
    lim = fanout.net_limits_from_mlir([mlir])
    assert lim == {"u_x2Fsrc": 24}
    text = _netlist(20).replace("DFF src", "DFF u_x2Fsrc")
    out, st = fanout.buffer_fanout(text, CELLS, "BUF", "A", "Y", 8, net_limits=lim)
    assert out == text and st.nets == 0           # 20 loads <= 24: untouched
    out, st = fanout.buffer_fanout(text, CELLS, "BUF", "A", "Y", 8)
    assert st.nets == 1                           # without the annotation: buffered
    out, st = fanout.buffer_fanout(_netlist(60).replace("DFF src", "DFF u_x2Fsrc"), CELLS,
                                   "BUF", "A", "Y", 8, net_limits=lim)
    drv, ld, cell = _graph(out)
    assert max(len(v) for v in ld.values()) <= 24


def test_multibit_register_output_is_buffered_unless_bundle_pins_off():
    """A multibit register's Q0..Qn are bundle members: known to the cell under `bundle_pins`, not `pins` (which names the group).
    Seen by default; with bundle_pins=False the member pins are unknown (the net is not seen)."""
    mb = SimpleNamespace(pins={"CK": "input", "D": "input", "Q": "output"}, clock_pins={"CK"},
                         bundle_pins={"D0": "input", "Q0": "output", "Q1": "output"})
    cells = dict(CELLS, MB=mb)
    lines = ["module top (clk, a, y);", "  input clk;", "  input a;", "  output y;", "  wire hot;"]
    lines += [f"  wire o{i};" for i in range(20)]
    lines.append("  MB src (.CK(clk), .D0(a), .Q0(hot));")
    lines += [f"  INV \\u_x/g{i}  (.A(hot), .Y(o{i}));" for i in range(20)]
    lines.append("endmodule")
    text = "\n".join(lines) + "\n"
    out0, st0 = fanout.buffer_fanout(text, cells, "BUF", "A", "Y", 8, bundle_pins=False)
    assert st0.nets == 0 and out0 == text            # switched off: the net is not seen
    out1, st1 = fanout.buffer_fanout(text, cells, "BUF", "A", "Y", 8)
    assert st1.nets == 1 and st1.buffers >= 2 and st1.worst_fanout == 20
    out2, st2 = fanout.buffer_fanout(text, cells, "BUF", "A", "Y", 8, bundle_pins=True)
    assert out2 == out1 and st2.nets == 1            # the explicit key gives the default's netlist
    # a cell without bundle members (single-bit flops, plain gates) is not affected by the switch
    plain = text.replace("MB src (.CK(clk), .D0(a), .Q0(hot));", "DFF src (.CK(clk), .D(a), .Q(hot));")
    assert fanout.buffer_fanout(plain, cells, "BUF", "A", "Y", 8, bundle_pins=False)[0] == \
        fanout.buffer_fanout(plain, cells, "BUF", "A", "Y", 8)[0]


def test_parse_spec_bundle_pins_key():
    sp = fanout.parse_spec(None, {"cell": "BUF", "bundle_pins": True}, "t")
    assert sp.bundle_pins is True
    assert fanout.parse_spec(None, {"cell": "BUF"}, "t").bundle_pins is True      # the default
    assert fanout.parse_spec(None, {"cell": "BUF", "bundle_pins": False}, "t").bundle_pins is False
    # the pack can switch it off and a flow config back on, key by key
    assert fanout.parse_spec({"cell": "BUF", "bundle_pins": False}, None, "t").bundle_pins is False
    assert fanout.parse_spec({"cell": "BUF", "bundle_pins": False}, {"bundle_pins": True}, "t").bundle_pins is True
    for bad in ("yes", 1, None):
        with pytest.raises(KeyError, match="bundle_pins"):
            fanout.parse_spec(None, {"cell": "BUF", "bundle_pins": bad}, "t")


def test_power_flow_modules_see_bundle_pins():
    """buffer_modules (the power flow's per-module stage) follows the spec's bundle_pins like the flat stage."""
    mb = SimpleNamespace(pins={"CK": "input", "D": "input", "Q": "output"}, clock_pins={"CK"},
                         bundle_pins={"D0": "input", "Q0": "output"})
    cells = dict(CELLS, MB=mb)
    lines = ["module top (clk, a);", "  input clk;", "  input a;", "  wire hot;"]
    lines += [f"  wire o{i};" for i in range(20)]
    lines.append("  MB src (.CK(clk), .D0(a), .Q0(hot));")
    lines += [f"  INV g{i} (.A(hot), .Y(o{i}));" for i in range(20)]
    lines.append("endmodule")
    text = "\n".join(lines) + "\n"
    on = fanout.FanoutSpec(cell="BUF")
    off = fanout.FanoutSpec(cell="BUF", bundle_pins=False)
    out_on, per_on = fanout.buffer_modules(text, "top", {"top": "R"}, {"R": cells}, on)
    out_off, per_off = fanout.buffer_modules(text, "top", {"top": "R"}, {"R": cells}, off)
    assert per_on["top"]["nets"] == 1 and out_on != text
    assert per_off == {} and out_off == text


# Loads read through `assign` aliases (sv2v writes buses built by concatenation)
def _alias_netlist(n, assign, load_net, extra_wires=()):
    lines = ["module top (clk, a);", "  input clk;", "  input a;", "  wire hot;", "  wire g;"]
    lines += list(extra_wires)
    lines += [f"  wire o{i};" for i in range(n)]
    lines.append("  DFF src (.CK(clk), .D(a), .Q(hot));")
    lines.append("  INV drv (.A(hot), .Y(g));")
    lines.append(assign)
    lines += [f"  INV \\u_x/g{i}  (.A({load_net}), .Y(o{i}));" for i in range(n)]
    lines.append("endmodule")
    return "\n".join(lines) + "\n"


def _reached_from(out, inst, net):
    """Every INV load reaches `inst`'s output through buffers only (after resolving the aliases)."""
    drv, ld, cell = _graph(out)
    alias = fanout.assign_aliases(out)
    for k in list(ld):
        src = alias.get(fanout._canon(k), fanout._canon(k))
        if src != k:
            ld.setdefault(src, []).extend(ld.pop(k))
    loads = [i for i in cell if cell[i] == "INV" and i != inst]
    for l in loads:
        n_ = next(k for k, v in ld.items() if l in v)
        while drv.get(n_) != inst:
            b = drv[n_]
            assert cell[b] == "BUF"
            n_ = next(k for k, v in ld.items() if b in v)
    return drv, ld


def test_loads_through_a_bus_concatenation_are_buffered():
    text = _alias_netlist(40, "  assign bus = {o0, g, 1'b0};", "bus[1]", ["  wire [2:0] bus;"])
    out, st = fanout.buffer_fanout(text, CELLS, "BUF", "A", "Y", 8)
    assert st.nets == 1 and st.worst_fanout == 40 and st.buffers > 0
    assert "assign bus = {o0, g, 1'b0};" in out             # the alias stays; only cell pins move
    drv, ld = _reached_from(out, "drv", "g")
    assert all(len(v) <= 8 for v in ld.values())


def test_alias_chain_and_part_selects():
    wires = ["  wire [3:0] w;", "  wire [7:0] v;", "  wire x;"]
    assign = "  assign w = {g, 3'b101};\n  assign v = {w[3:2], 6'h0};\n  assign x = v[7];"
    text = _alias_netlist(20, assign, "x", wires)
    out, st = fanout.buffer_fanout(text, CELLS, "BUF", "A", "Y", 8)
    assert st.nets == 1 and st.worst_fanout == 20
    assert fanout.assign_aliases(text)["x"] == "g"


def test_replication_and_whole_bus_elements():
    wires = ["  wire [1:0] p;", "  wire [5:0] q;"]
    assign = "  assign p = {g, a};\n  assign q = {2{p}, 2'b11};"
    al = fanout.assign_aliases(_alias_netlist(1, assign, "q[4]", wires))
    assert (al["q[5]"], al["q[4]"], al["q[3]"], al["q[2]"]) == ("g", "a", "g", "a") and "q[0]" not in al


def test_escaped_driver_names_keep_their_blank():
    text = ("module top (clk, a);\n  input clk;\n  input a;\n  wire [1:0] b;\n" +
            "".join(f"  wire o{i};\n" for i in range(12)) +
            "  DFF \\s/rc  (.CK(clk), .D(a), .Q(\\h/n ));\n  assign b = {\\h/n , a};\n" +
            "".join(f"  INV l{i} (.A(b[1]), .Y(o{i}));\n" for i in range(12)) + "endmodule\n")
    out, st = fanout.buffer_fanout(text, CELLS, "BUF", "A", "Y", 4)
    assert st.nets == 1 and st.worst_fanout == 12
    assert re.search(r"\(\.A\(\\h/n \)", out)                # a buffer fed by the escaped net, blank kept


def test_an_assign_with_logic_is_not_an_alias():
    al = fanout.assign_aliases("  wire [1:0] b;\n  assign b = {g & a, a};\n  assign c = ~g;\n")
    assert al == {}


def test_stage_buffers_a_hierarchical_netlist_per_module(tmp_path, monkeypatch):
    """The flow stage on a block netlist that keeps its outlined residual
    module (not flat): each module is buffered on its own instead of the
    stage failing."""
    from circt_flow import intent, profile
    res = ["module top_residual (x, y);", "  input x;", "  output y;"]
    res += [f"  INV r{i} (.A(x), .Y());" for i in range(20)]
    res += ["  INV o (.A(x), .Y(y));", "endmodule"]
    top = ["module top (clk, a, q);", "  input clk;", "  input a;", "  output q;",
           "  wire t;", "  DFF s (.CK(clk), .D(a), .Q(t));",
           "  top_residual u_residual (.x(t), .y(q));", "endmodule"]
    synth = tmp_path / "1_synth"
    synth.mkdir()
    nl = synth / "top_openroad.v"
    nl.write_text("\n".join(res + top) + "\n")
    monkeypatch.setattr(profile, "load", lambda p: SimpleNamespace(libs_at=lambda rail=None: []))
    monkeypatch.setattr(intent, "liberty_cells", lambda libs, only=None: CELLS)
    cfg = SimpleNamespace(openroad_netlist=nl, out_dir=tmp_path, synth_dir=synth,
                          design=SimpleNamespace(profile="p", rail=None, top_module="top"))
    rec = fanout.run(cfg, fanout.FanoutSpec(cell="BUF", max_fanout=8))
    assert rec["nets"] == 1 and rec["buffers"] >= 3
    out = nl.read_text()
    assert out.count("BUF fob_b") == rec["buffers"]
    assert (synth / "top_prebuf_openroad.v").read_text().count("BUF") == 0


# port_driven: submodule ports as drivers and loads, module input ports as drivers
from circt_flow import vnetlist as vn   # noqa: E402

SPEC8 = fanout.FanoutSpec(cell="BUF", max_fanout=8)


def _pin_dir(mods):
    def f(cell, pin):
        if cell in CELLS:
            return CELLS[cell].pins.get(pin)
        return mods[cell].decls[pin].kind
    return f


def _check_tree(out, module, root, limit):
    """In `module` of `out`: every net drives at most `limit` pins, and every
    load of the original net `root` (a vnetlist endpoint driving it) reaches
    it through BUF instances only. Returns the number of loads reached."""
    mods = vn.parse(out)
    mod = mods[module]
    nets, where = vn.connectivity(mod, _pin_dir(mods))
    inst_cell = {i.name: i.cell for i in mod.instances}
    seen, reached = set(), 0
    for n in nets.values():
        if id(n) in seen:
            continue
        seen.add(id(n))
        pins = [ep for ep in n.loads if ep[0] == "pin"]
        if any(ep[2] == "CK" for ep in pins):
            continue                          # a clock net: CTS's
        assert len(pins) <= limit, (n.bits, len(pins))
        if n.driver is None:
            continue
        for ep in pins:
            if inst_cell[ep[1]] == "BUF":
                continue
            drv = n.driver
            while drv[0] == "pin" and inst_cell[drv[1]] == "BUF":
                drv = nets[where[("pin", drv[1], "A", 0)]].driver
            if drv == root:
                reached += 1
    return reached


def _residual_reset(n_loads, n_subs, sub_pin="  sink s{i} (.r(rst), .v({{rst, 1'b0}}));"):
    """A parent whose reset `rst` comes from the output port of an outlined
    residual module (one inverter inside), loaded by flops and submodules."""
    res = ["module top_residual (rst_ni, out8);", "  input rst_ni;", "  output out8;",
           "  INV g (.A(rst_ni), .Y(out8));", "endmodule"]
    sink = ["module sink (r, v);", "  input r;", "  input [1:0] v;",
            "  INV k (.A(r), .Y());", "  INV j (.A(v[1]), .Y());", "endmodule"]
    top = ["module top (clk, rst_ni, d);", "  input clk;", "  input rst_ni;", "  input d;",
           "  wire rst;", "  top_residual u_residual (.rst_ni(rst_ni), .out8(rst));"]
    top += [f"  DFF f{i} (.CK(clk), .D(rst), .Q());" for i in range(n_loads)]
    top += [sub_pin.format(i=i) for i in range(n_subs)]
    top += ["endmodule"]
    return "\n".join(res + sink + top) + "\n"


def test_net_driven_by_a_submodule_output_gets_a_tree():
    text = _residual_reset(40, 12)
    rails = {"top": "R", "top_residual": "R", "sink": "R"}
    out, per = fanout.buffer_modules(text, "top", rails, {"R": CELLS}, SPEC8)
    # 40 flop pins + 12 x (r and one bit of v): 64 loads, driven by the residual's port
    assert per["top"]["nets"] == 1 and per["top"]["worst_fanout"] == 64
    assert per["top"]["largest"][0]["net"] == "rst"
    root = ("pin", "u_residual", "out8", 0)
    assert _check_tree(out, "top", root, 8) == 64
    # The submodule pins moved into the tree; the bus keeps its constant bit.
    assert re.search(r"sink s3 \(\.r\(fob_n\d+\), \.v\(\{fob_n\d+, 1'b0\}\)\)", out)
    # The residual and the sinks are untouched (nothing over the limit inside).
    assert out[:out.index("module top (")] == text[:text.index("module top (")]
    # port_driven off: the earlier view (no driver, never buffered)
    off = fanout.FanoutSpec(cell="BUF", max_fanout=8, port_driven=False)
    out0, per0 = fanout.buffer_modules(text, "top", rails, {"R": CELLS}, off)
    assert per0 == {} and out0 == text


def test_whole_bus_and_escaped_connections_are_rewritten_bit_by_bit():
    text = _residual_reset(0, 20, "  sink \\s/{i}  (.r(d), .v(bus{i}));")
    text = text.replace("  wire rst;", "  wire rst;\n" + "".join(
        f"  wire [1:0] bus{i};\n  assign bus{i} = {{rst, d}};\n" for i in range(20)))
    out, per = fanout.buffer_modules(text, "top", {"top": "R", "top_residual": "R", "sink": "R"},
                                     {"R": CELLS}, SPEC8)
    assert {"net": "rst", "fanout": 20} in per["top"]["largest"]
    assert _check_tree(out, "top", ("pin", "u_residual", "out8", 0), 8) == 20
    # bus{i} = {rst, d} is an alias: both bits of the whole-bus pin move, each to its own tree
    # (the primary input d drives 20 r pins and 20 bus bits); the assign stays.
    assert re.search(r"\\s/7  \(\.r\(fob_n\d+\), \.v\(\{fob_n\d+, fob_n\d+\}\)\)", out)
    assert "assign bus7 = {rst, d};" in out
    assert per["top"]["nets"] == 2
    assert _check_tree(out, "top", ("port", "d", None), 8) == 40


def test_escaped_net_in_a_rewritten_concatenation_keeps_its_blank():
    text = _residual_reset(0, 12, "  sink s{i} (.r(d), .v({{\\r/x , 1'b1}}));")
    text = text.replace("wire rst;", "wire \\r/x ;").replace(".out8(rst)", ".out8(\\r/x )")
    out, per = fanout.buffer_modules(text, "top", {"top": "R", "top_residual": "R", "sink": "R"},
                                     {"R": CELLS}, SPEC8)
    assert {"net": "\\r/x ", "fanout": 12} in per["top"]["largest"]
    assert re.search(r"\.v\(\{fob_n\d+, 1'b1\}\)", out)
    assert _check_tree(out, "top", ("pin", "u_residual", "out8", 0), 8) == 12


def test_one_port_to_one_port_is_left_alone():
    """A net from one submodule's output to one other submodule's input has
    one load: left alone; its loads are buffered inside the receiving module."""
    sink = ["module wide (r);", "  input r;"] + [f"  INV k{i} (.A(r), .Y());" for i in range(30)] \
        + ["endmodule"]
    res = ["module top_residual (a, y);", "  input a;", "  output y;",
           "  INV g (.A(a), .Y(y));", "endmodule"]
    top = ["module top (a);", "  input a;", "  wire w;",
           "  top_residual u_residual (.a(a), .y(w));", "  wide u_w (.r(w));", "endmodule"]
    text = "\n".join(sink + res + top) + "\n"
    out, per = fanout.buffer_modules(text, "top", {"top": "R", "top_residual": "R", "wide": "R"},
                                     {"R": CELLS}, SPEC8)
    assert set(per) == {"wide"} and per["wide"]["worst_fanout"] == 30
    assert out[out.index("module top ("):] == text[text.index("module top ("):]


def test_submodule_clock_ports_are_left_to_cts():
    """A gated clock that a submodule drives into other submodules' clock
    ports (two levels down) is a clock net: no tree, though no clock pin is
    in the module itself."""
    leaf = ["module leaf (c, d);", "  input c;", "  input d;",
            "  DFF r (.CK(c), .D(d), .Q());", "endmodule"]
    mid = ["module mid (ck, d);", "  input ck;", "  input d;",
           "  leaf l (.c(ck), .d(d));", "endmodule"]
    icg = ["module gate (ci, co);", "  input ci;", "  output co;",
           "  BUF g (.A(ci), .Y(co));", "endmodule"]
    top = ["module top (clk, d);", "  input clk;", "  input d;", "  wire gck;",
           "  gate u_g (.ci(clk), .co(gck));"]
    top += [f"  mid m{i} (.ck(gck), .d(d));" for i in range(30)] + ["endmodule"]
    text = "\n".join(leaf + mid + icg + top) + "\n"
    rails = {"top": "R", "mid": "R", "leaf": "R", "gate": "R"}
    out, per = fanout.buffer_modules(text, "top", rails, {"R": CELLS}, SPEC8)
    # gck stays; d (a primary input to 30 data ports) is buffered
    assert set(per) == {"top"} and per["top"]["nets"] == 1
    assert per["top"]["largest"][0]["net"] == "d"
    assert out.count(".ck(gck)") == 30


def test_submodule_on_another_rail_never_joins_a_tree():
    text = _residual_reset(40, 12)
    rails = {"top": "R", "top_residual": "LV", "sink": "LV"}
    out, per = fanout.buffer_modules(text, "top", rails, {"R": CELLS, "LV": CELLS}, SPEC8)
    assert per == {} and out == text        # driver on LV: rst left alone
    text2 = text.replace(".out8(rst)", ".out8()").replace("  wire rst;",
                         "  wire rst;\n  DFF src (.CK(clk), .D(d), .Q(rst));")
    out2, per2 = fanout.buffer_modules(text2, "top", {"top": "R", "top_residual": "R", "sink": "LV"},
                                       {"R": CELLS, "LV": CELLS}, SPEC8)
    # the 40 flops are buffered; the LV sinks' pins stay on the root net
    assert per2["top"]["worst_fanout"] == 40
    assert out2.count("sink s3 (.r(rst), .v({rst, 1'b0}))") == 1


def test_multi_driver_through_a_submodule_is_left_alone():
    text = _residual_reset(40, 0).replace("  wire rst;",
                                          "  wire rst;\n  DFF src (.CK(clk), .D(d), .Q(rst));")
    out, per = fanout.buffer_modules(text, "top", {"top": "R", "top_residual": "R", "sink": "R"},
                                     {"R": CELLS}, SPEC8)
    assert per == {} and out == text


def test_buffer_fanout_parses_its_own_module_for_submodules():
    text = _residual_reset(20, 0)
    mods = vn.parse(text)
    top = text[text.index("module top ("):]
    subs = {"top_residual": fanout.SubModule(mods["top_residual"])}
    out, st = fanout.buffer_fanout(top, CELLS, "BUF", "A", "Y", 8, submodules=subs)
    assert st.nets == 1 and st.worst_fanout == 20
    assert fanout.buffer_fanout(top, CELLS, "BUF", "A", "Y", 8)[1].nets == 0


def test_flat_run_buffers_primary_inputs_unless_port_driven_off(tmp_path, monkeypatch):
    from circt_flow import intent, profile
    lines = ["module top (clk, rst);", "  input clk;", "  input rst;"]
    lines += [f"  DFF f{i} (.CK(clk), .D(rst), .Q());" for i in range(30)] + ["endmodule"]
    synth = tmp_path / "1_synth"
    synth.mkdir()
    nl = synth / "top_openroad.v"
    monkeypatch.setattr(profile, "load", lambda p: SimpleNamespace(libs_at=lambda rail=None: []))
    monkeypatch.setattr(intent, "liberty_cells", lambda libs, only=None: CELLS)
    cfg = SimpleNamespace(openroad_netlist=nl, out_dir=tmp_path, synth_dir=synth,
                          design=SimpleNamespace(profile="p", rail=None, top_module="top"))
    for pd, nets in ((True, 1), (False, 0)):
        nl.write_text("\n".join(lines) + "\n")
        rec = fanout.run(cfg, fanout.FanoutSpec(cell="BUF", max_fanout=8, port_driven=pd))
        assert rec["nets"] == nets      # clk (clock pins) never


def test_parse_spec_port_driven_key():
    assert fanout.parse_spec(None, {"cell": "BUF"}, "t").port_driven is True
    assert fanout.parse_spec({"cell": "BUF", "port_driven": False}, None, "t").port_driven is False
    assert fanout.parse_spec({"cell": "BUF", "port_driven": False},
                             {"port_driven": True}, "t").port_driven is True
    with pytest.raises(KeyError, match="port_driven"):
        fanout.parse_spec(None, {"cell": "BUF", "port_driven": "no"}, "t")


def test_a_constant_submodule_output_is_not_a_driver():
    """An outlined residual module that only assigns constants (ABC's tie-offs)
    drives nothing: the parent's net is a constant net, left alone, also
    through an assign copy inside and a module nested one level deeper."""
    res = ["module top_residual (o, p);", "  output [1:0] o;", "  output p;", "  wire w;",
           "  assign o = 2'h1;", "  assign w = 1'b0;", "  assign p = w;", "endmodule"]
    mid = ["module mid (q);", "  output q;", "  top_residual r (.o(), .p(q));", "endmodule"]
    top = ["module top (clk);", "  input clk;", "  wire [1:0] c;", "  wire n;",
           "  top_residual u_residual (.o(c), .p());", "  mid u_mid (.q(n));"]
    top += [f"  DFF f{i} (.CK(clk), .D(c[{i % 2}]), .Q());" for i in range(40)]
    top += [f"  DFF g{i} (.CK(clk), .D(n), .Q());" for i in range(40)]
    top += ["endmodule"]
    text = "\n".join(res + mid + top) + "\n"
    rails = {"top": "R", "top_residual": "R", "mid": "R"}
    out, per = fanout.buffer_modules(text, "top", rails, {"R": CELLS}, SPEC8)
    assert per == {} and out == text
    # the same residual output computed by a cell is a driver
    text2 = text.replace("  assign w = 1'b0;", "  INV k (.A(1'b1), .Y(w));")
    _, per2 = fanout.buffer_modules(text2, "top", rails, {"R": CELLS}, SPEC8)
    assert [x["net"] for x in per2["top"]["largest"]] == ["n"]
