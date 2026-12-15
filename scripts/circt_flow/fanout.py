"""Pre-placement fanout buffering of a flat mapped netlist.

ABC maps each partition on its own and never sees a net that leaves it,
so a flop or gate whose output fans out to hundreds of pins across
partitions reaches STA unbuffered, its whole load on one output, and on
a large design those nets, not the logic, set the worst path. P&R's
repair_design buffers them on a placement; before P&R this stage builds a
balanced tree instead, so timing (and the vt_swap stage, which can only
change flavours) sees a realistic load on every driver.

Every net driven by one cell output pin with more than `max_fanout` cell
input pins, none of them a clock pin (`clock : true`; clock trees are
CTS's), gets a tree of `buffer` cells: the loads, ordered by instance
name so that pins of one hierarchy branch share a buffer, go in groups of
at most `max_fanout`, each group driven by a buffer, until the driver has
at most `max_fanout` loads. The driver keeps its net, so ports and
`assign`s that read it are untouched; only cell input pins move.

Loads read through an `assign` alias count as loads of the net the alias
copies: `assign w = n;` and the bits of a concatenation `assign bus =
{a, n, b};` (constants and replications included) map back to their
source, transitively, so a gate whose output reaches its loads only through
a bus `assign` (as sv2v writes many) is buffered like any other driver.

Port-driven nets (`port_driven`, on by default). In a hierarchical netlist
(the power flow's stitched one, a block that keeps its outlined residual
module) a net also counts as driven when a module input port or the output
port of a submodule instance (a module defined in the netlist; directions
from its port declarations) drives it, and an input pin of a submodule
instance counts as one load, like a cell pin: the tree then drives the
submodule port, and the port's loads inside are buffered inside that
module (whose input ports count as driven), once for all its instances.
Without it a net that a submodule output drives (a reset that the outlined
ABC residual module computes and the parent fans out to every flop) has no
driver and was never buffered, and a net whose loads are mostly submodule
ports was under-counted. It only adds buffering on nets over the limit: a
net driven by one submodule port and read by one other (a plain
connection through the parent) has one load and is left alone, its loads
being buffered on the far side. A submodule input port that reaches a
clock pin inside (transitively) is a clock load, so a net that only feeds
such ports is left to CTS like any clock net. A submodule on another rail
is foreign: its pins are not moved (they stay on the root net) and a net
it drives is left alone, so no tree ever crosses a rail. A submodule
output that carries a constant (an outlined residual module's `assign
out3 = 4'h0;`, also through `assign` copies and nested submodules) drives
nothing: its net is a constant net, left alone (P&R ties it off). `port_driven:
false` restores the earlier behaviour (cell drivers and cell loads only;
the top's own inputs left alone).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

# The pack's flow.fanout_buffer (and a flow config's fanout_buffer:, which
# overrides it key by key): the buffer cell, its pins and the fanout limit.
SPEC_KEYS = {"enabled", "cell", "input", "output", "max_fanout", "bundle_pins",
             "port_driven"}


@dataclass(frozen=True)
class FanoutSpec:
    cell: str
    input: str = "A"
    output: str = "Y"
    max_fanout: int = 16
    enabled: bool = True
    # Also see the member pins of a liberty bundle (a multibit register's Q0..Qn, D0..Dn): the liberty reader keeps
    # them apart from `pins`, which names the group. On by default; with `bundle_pins: false` only the cells' own
    # pins count, so a net driven by a multibit register is not recognised as driven and is not buffered.
    bundle_pins: bool = True
    # Nets driven by a module input port or a submodule's output port, and submodule input pins as loads (see the
    # module docstring). On by default: it only adds buffering on nets over the limit; `port_driven: false` restores
    # the cell-only view.
    port_driven: bool = True


def parse_spec(pack: Optional[dict], design, where: str
               ) -> Optional[FanoutSpec]:
    """The merged spec, or None when neither sets one or it is disabled.
    `design` may be a mapping, False (off) or None."""
    if design is False or (isinstance(design, dict)
                           and design.get("enabled") is False):
        return None
    merged = {}
    off = False
    for src, w in ((pack, "pack flow.fanout_buffer"),
                   (design, "fanout_buffer")):
        if src is None or src is True:
            continue
        if not isinstance(src, dict):
            raise KeyError(f"{where}: {w} must be a mapping")
        bad = set(src) - SPEC_KEYS
        if bad:
            raise KeyError(f"{where}: {w}: unknown key(s) "
                           f"{', '.join(sorted(bad))}; allowed: "
                           f"{', '.join(sorted(SPEC_KEYS))}")
        merged.update(src)
        if "enabled" in src:
            off = src["enabled"] is False
    merged.pop("enabled", None)
    if off or not merged:
        return None
    if not merged.get("cell"):
        raise KeyError(f"{where}: fanout_buffer needs a cell (the pack's "
                       "flow.fanout_buffer.cell, or the flow config's)")
    mf = merged.get("max_fanout", 16)
    if not isinstance(mf, int) or isinstance(mf, bool) or mf < 2:
        raise KeyError(f"{where}: fanout_buffer.max_fanout must be an "
                       "integer >= 2")
    bp = merged.get("bundle_pins", True)
    if not isinstance(bp, bool):
        raise KeyError(f"{where}: fanout_buffer.bundle_pins must be true or "
                       "false")
    pd = merged.get("port_driven", True)
    if not isinstance(pd, bool):
        raise KeyError(f"{where}: fanout_buffer.port_driven must be true or "
                       "false")
    return FanoutSpec(cell=str(merged["cell"]),
                      input=str(merged.get("input", "A")),
                      output=str(merged.get("output", "Y")),
                      max_fanout=mf,
                      bundle_pins=bp, port_driven=pd)


def rail_specs(prof, design, where: str) -> Dict[str, Optional[FanoutSpec]]:
    """Each rail's spec: its merged flow.fanout_buffer (the pack's, then
    the rail's own key by key) under the flow config's `design` override.
    None for a rail with none, or one that sets `enabled: false`."""
    return {name: parse_spec(r.flow.get("fanout_buffer"), design,
                             f"{where}: rail {name}")
            for name, r in prof.rails.items()}


_STMT = re.compile(r"^[ \t]*([A-Za-z_]\w*)[ \t]+(\\\S+|[A-Za-z_]\w*)\s*\("
                   r"(.*?)\)\s*;", re.M | re.S)
_CONN = re.compile(r"\.(\w+)\s*\(\s*((?:\\\S+\s)?[^()]*?)\s*\)")
_CONST = re.compile(r"^\d*'[bhdoBHDO][0-9a-fA-FxXzZ_]+$|^\d+$")
_DECL = re.compile(r"^[ \t]*(?:wire|input|output|inout|reg)\s+(?:signed\s+)?\[\s*(\d+)\s*:\s*(\d+)\s*\]\s*"
                   r"([^;]+);", re.M)
_ASSIGN = re.compile(r"^[ \t]*assign\s+(.+?)\s*=\s*(.+?)\s*;", re.M | re.S)
_REF = re.compile(r"^(\\\S+|[A-Za-z_][\w$]*)\s*(?:\[\s*(\d+)\s*(?::\s*(\d+)\s*)?\])?$")


def _canon(net: str) -> str:
    """One spelling per net bit: no whitespace around an index; an escaped name keeps the one blank that ends it."""
    net = net.strip()
    if net.startswith("\\"):
        head, _, rest = net.partition(" ")
        return head + " " + rest.replace(" ", "")
    # every whitespace character dropped: str.split() and the regex \s agree
    # on what is whitespace (Py_UNICODE_ISSPACE); millions of calls
    return "".join(net.split())


def _split_top(s: str) -> List[str]:
    out, depth, cur = [], 0, ""
    for ch in s:
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        if ch == "," and depth == 0:
            out.append(cur.strip()); cur = ""
        else:
            cur += ch
    if cur.strip():
        out.append(cur.strip())
    return out


def _bits(expr: str, widths: Dict[str, Tuple[int, int]]) -> Optional[List[Optional[str]]]:
    """The bits of `expr` MSB first (None for a constant bit), or None when it is not a plain net, bit, part select,
    constant, replication or concatenation of those."""
    e = expr.strip()
    rep_e = re.match(r"^(\d+)\s*(\{.*\})$", e, re.S)       # a replication element: N{...}
    if rep_e:
        b = _bits(rep_e.group(2), widths)
        return None if b is None else b * int(rep_e.group(1))
    if e.startswith("{") and e.endswith("}"):
        inner = e[1:-1].strip()
        rep_m = re.match(r"^(\d+)\s*\{(.*)\}$", inner, re.S)
        if rep_m:
            b = _bits("{" + rep_m.group(2) + "}", widths)
            return None if b is None else b * int(rep_m.group(1))
        out: List[Optional[str]] = []
        for part in _split_top(inner):
            b = _bits(part, widths)
            if b is None:
                return None
            out += b
        return out
    c = re.match(r"^(\d+)'[bhdoBHDO]", e)
    if c:
        return [None] * int(c.group(1))
    if _CONST.match(e):
        return [None]
    m = _REF.match(e)
    if not m:
        return None
    name, hi, lo = m.group(1), m.group(2), m.group(3)
    if hi is None:
        if name in widths:
            msb, lsb = widths[name]
            step = -1 if msb >= lsb else 1
            return [_canon(f"{name} [{i}]") for i in range(msb, lsb + step, step)]
        return [_canon(name + " ")]
    if lo is None:
        return [_canon(f"{name} [{hi}]")]
    h, l_ = int(hi), int(lo)
    step = -1 if h >= l_ else 1
    return [_canon(f"{name} [{i}]") for i in range(h, l_ + step, step)]


def assign_aliases(text: str) -> Dict[str, str]:
    """{alias bit: the net bit it copies} of the module's `assign`s (resolved transitively; a cycle is left alone)."""
    widths: Dict[str, Tuple[int, int]] = {}
    for m in _DECL.finditer(text):
        for name in m.group(3).split(","):
            widths[name.strip()] = (int(m.group(1)), int(m.group(2)))
    alias: Dict[str, str] = {}
    for m in _ASSIGN.finditer(text):
        lhs, rhs = _bits(m.group(1), widths), _bits(m.group(2), widths)
        if lhs is None or rhs is None:
            continue
        for dst, src in zip(reversed(lhs), reversed(rhs)):   # aligned at the LSB
            if dst is not None and src is not None and dst != src:
                alias[dst] = src
    out = {}
    for a in alias:
        seen, cur = {a}, alias[a]
        while cur in alias and cur not in seen:
            seen.add(cur)
            cur = alias[cur]
        out[a] = cur
    return out


@dataclass
class Buffering:
    nets: int = 0          # nets buffered
    buffers: int = 0       # buffers inserted
    worst_fanout: int = 0  # largest fanout before
    top: List[Tuple[str, int]] = field(default_factory=list)
    clock_nets: set = field(default_factory=set)   # nets reaching a clock pin (here or inside a submodule)


@dataclass(frozen=True)
class SubModule:
    """A module instantiated in the one being buffered (port_driven).
    `module` is its vnetlist.Module (port directions and widths);
    `clock_bits` the port bits (in _key form) that reach a clock pin inside
    it; `same_rail` False for a module on another rail, whose pins never
    join a tree (a net it drives is left alone); `const_bits` its output
    port bits that carry a constant (an `assign out = 4'h0;` of an outlined
    residual module): they drive nothing, so their nets stay untouched, as
    a constant net in the module itself would."""
    module: object
    clock_bits: frozenset = frozenset()
    same_rail: bool = True
    const_bits: frozenset = frozenset()


def _key(b) -> str:
    """A vnetlist bit in the _canon spelling (an escaped name keeps its blank)."""
    n, i = b
    if n.startswith("\\"):
        return f"{n} " if i is None else f"{n} [{i}]"
    return n if i is None else f"{n}[{i}]"


def _expr(bits, mod) -> str:
    """`bits` (MSB first) as a connection expression."""
    from . import vnetlist as vn
    if not any(n.startswith("\\") for n, _ in bits):
        return vn.expr_of(bits, mod)
    parts = ["1'b" + n[1] if n in vn.CONSTS else _key((n, i)) for n, i in bits]
    return parts[0] if len(parts) == 1 else "{" + ", ".join(parts) + "}"


_INPUT = re.compile(r"^[ \t]*input\s+(?:wire\s+)?(?:\[[^\]]*\]\s*)?([^;]+);", re.M)


def input_ports(text: str) -> List[str]:
    """The input port names declared in `text` (non-ANSI, as sv2v writes them)."""
    return [n.strip() for m in _INPUT.finditer(text) for n in m.group(1).split(",") if n.strip()]


def net_limits_from_mlir(paths) -> Dict[str, int]:
    """Per-driver fanout limits annotated by the mapper passes: instance name
    (as written in the netlist, '/' escaped to '2F') -> the limit N of its
    `circt_abc.max_fanout = N` attribute. A pass that builds a net whose loads
    are one-hot gated (a decoded shift select) sets it; the net then stays
    unbuffered up to N loads instead of the global limit."""
    out: Dict[str, int] = {}
    pat = re.compile(r'hw\.instance "([^"]+)"[^\n]*?circt_abc\.max_fanout = '
                     r'(\d+)')
    for p in paths:
        try:
            text = Path(p).read_text()
        except OSError:
            continue
        for m in pat.finditer(text):
            out[m.group(1).replace("/", "2F")] = int(m.group(2))
    return out


def buffer_fanout(text: str, cells: Dict[str, "object"], buffer: str,
                  buf_in: str, buf_out: str, max_fanout: int = 16,
                  prefix: str = "fob_", driven_ports: Sequence[str] = (),
                  net_limits: Optional[Dict[str, int]] = None,
                  bundle_pins: bool = True,
                  submodules: Optional[Dict[str, SubModule]] = None,
                  parent=None
                  ) -> Tuple[str, Buffering]:
    """Return (`text` with fanout trees, stats). `cells` maps cell name to an
    object with `.pins` {pin: direction} (intent.LibCell) and, with
    `bundle_pins`, `.bundle_pins` {member pin: direction}. Nets of
    `driven_ports` (input ports, bits included) count as driven once: a
    submodule's inputs, driven by a cell in its parent. With `submodules`
    ({module name: SubModule}; `parent` the vnetlist.Module of `text`),
    instances of those modules take part as cells do: an output port bit
    drives its net, an input port bit is one load (port_driven)."""
    if max_fanout < 2:
        raise ValueError("max_fanout must be at least 2")
    subs = submodules or {}
    if subs and parent is None:
        from . import vnetlist as vn
        parent = next(iter(vn.parse(text).values()))
    blocked = set()      # nets a foreign (other-rail) submodule or an inout port drives
    # Pass 1: drivers and loads of every net; a load on an `assign` alias counts on the net it copies.
    alias = assign_aliases(text)
    drivers: Dict[str, int] = {}
    driver_inst: Dict[str, str] = {}
    clock_nets = set()   # nets reaching a clock pin: CTS builds those trees
    loads: Dict[str, List[Tuple[str, str, int]]] = {}  # net -> (inst, pin, stmt)
    stmts = []
    for m in _STMT.finditer(text):
        cell = cells.get(m.group(1))
        if cell is None:
            sub = subs.get(m.group(1))
            if sub is not None:
                _scan_submodule(m, len(stmts), sub, parent, alias, drivers,
                                driver_inst, loads, clock_nets, blocked)
                stmts.append(m)
            continue
        idx = len(stmts)
        stmts.append(m)
        for c in _CONN.finditer(m.group(3)):
            pin, net = c.group(1), c.group(2).strip()
            if not net or _CONST.match(net) or net.startswith("{"):
                continue
            net = _canon(net)
            d = cell.pins.get(pin)
            if d is None and bundle_pins:
                d = getattr(cell, "bundle_pins", {}).get(pin)
            if d == "output":
                drivers[net] = drivers.get(net, 0) + 1
                driver_inst[net] = m.group(2).lstrip("\\")
            elif d == "input":
                src = alias.get(net, net)
                loads.setdefault(src, []).append((m.group(2), pin, idx))
                if pin in getattr(cell, "clock_pins", ()):
                    clock_nets.add(src)
    ports = set(driven_ports)
    for net in loads:
        if net.split("[")[0].strip() in ports and net not in drivers:
            drivers[net] = 1
    taken = set(re.findall(r"\b" + re.escape(prefix) + r"\w+", text))

    def fresh(kind: str, n: int) -> str:
        name = f"{prefix}{kind}{n}"
        if name in taken:
            raise ValueError(f"fanout: {name} already in the netlist")
        return name

    st = Buffering()
    moves: Dict[int, Dict[str, str]] = {}   # stmt -> {pin: new net}
    new_wires: List[str] = []
    new_insts: List[str] = []
    nb = nn = 0
    nl_ = net_limits or {}

    def limit_of(n: str) -> int:
        return max(max_fanout, nl_.get(driver_inst.get(n, ""), 0))

    big = sorted(((n, len(l)) for n, l in loads.items()
                  if len(l) > limit_of(n) and drivers.get(n) == 1
                  and n not in clock_nets and n not in blocked),
                 key=lambda x: -x[1])
    for net, fo in big:
        max_fanout_net = limit_of(net)
        st.nets += 1
        st.worst_fanout = max(st.worst_fanout, fo)
        if len(st.top) < 10:
            st.top.append((net, fo))
        level = sorted(loads[net], key=lambda l: l[0])
        # Leaves: (inst, pin, stmt) pins to drive; build upwards.
        while len(level) > max_fanout_net:
            groups = [level[i:i + max_fanout_net]
                      for i in range(0, len(level), max_fanout_net)]
            # Balance group sizes so no buffer drives a sliver.
            k = len(groups)
            size = -(-len(level) // k)
            groups = [level[i:i + size] for i in range(0, len(level), size)]
            up = []
            for g in groups:
                w = fresh("n", nn); nn += 1
                b = fresh("b", nb); nb += 1
                new_wires.append(w)
                for inst, pin, si in g:
                    if si is None:      # a buffer made one level down
                        new_insts[pin] = new_insts[pin].replace("@IN@", w)
                    else:
                        moves.setdefault(si, {})[pin] = w
                new_insts.append(f"  {buffer} {b} (.{buf_in}(@IN@), "
                                 f".{buf_out}({w}));")
                up.append((b, len(new_insts) - 1, None))
            level = up
        for inst, pin, si in level:   # the driver's own loads
            if si is None:
                new_insts[pin] = new_insts[pin].replace("@IN@", net)
    st.buffers = nb
    st.clock_nets = clock_nets
    if not big:
        return text, st
    # Pass 2: rewrite the moved pins, add the wires and the buffers.
    out, pos = [], 0
    for si, pins in sorted(moves.items()):
        m = stmts[si]
        bitw: Dict[str, Dict[int, str]] = {}    # a submodule pin: {bit position: new net}
        for k, w in pins.items():
            if isinstance(k, tuple):
                bitw.setdefault(k[0], {})[k[1]] = w

        def conn(c, pins=pins, bitw=bitw):
            p = c.group(1)
            if p in bitw:
                from . import vnetlist as vn
                bits = vn.bits_of(c.group(2).strip(), parent)
                for at, w in bitw[p].items():
                    bits[at] = (w, None)
                return f".{p}({_expr(bits, parent)})"
            return f".{p}({pins[p]})" if p in pins else c.group(0)
        body = _CONN.sub(conn, m.group(3))
        out.append(text[pos:m.start(3)])
        out.append(body)
        pos = m.end(3)
    out.append(text[pos:])
    text = "".join(out)
    end = text.rfind("endmodule")
    if end < 0:
        raise ValueError("fanout: no endmodule")
    first = stmts[0].start()
    decl = "".join(f"  wire {w};\n" for w in new_wires)
    text = (text[:first] + decl + text[first:end]
            + "\n".join(new_insts) + "\n" + text[end:])
    return text, st


def _scan_submodule(m, idx, sub: SubModule, parent, alias, drivers,
                    driver_inst, loads, clock_nets, blocked) -> None:
    """Pass 1 of buffer_fanout for one submodule instance (statement `m`,
    number `idx`): its output port bits drive their nets, its input port
    bits are loads (inst, (pin, bit position), idx); a bit of an input port
    that reaches a clock pin inside marks its net as a clock net."""
    from . import vnetlist as vn
    inst = m.group(2)
    for c in _CONN.finditer(m.group(3)):
        pin, expr = c.group(1), c.group(2).strip()
        d = sub.module.decls.get(pin)
        if d is None or not expr or d.kind == "wire":
            continue
        try:
            bits = vn.bits_of(expr, parent)
        except vn.NetlistError:
            continue           # not a plain expression: invisible, as before
        pbits = [_key(b) for b in d.bits()]
        n = len(bits)
        for at, b in enumerate(bits):
            if b[0] in vn.CONSTS:
                continue
            net = _key(b)
            if d.kind != "input":          # output (inout: never buffered)
                k = n - 1 - at
                if (d.kind == "output" and k < len(pbits)
                        and pbits[len(pbits) - 1 - k] in sub.const_bits):
                    continue               # a constant: no driver
                drivers[net] = drivers.get(net, 0) + 1
                driver_inst[net] = inst.lstrip("\\")
                if d.kind != "output" or not sub.same_rail:
                    blocked.add(net)
                continue
            src = alias.get(net, net)
            k = n - 1 - at                 # aligned at the LSB
            if k < len(pbits) and pbits[len(pbits) - 1 - k] in sub.clock_bits:
                clock_nets.add(src)
            if sub.same_rail:
                loads.setdefault(src, []).append((inst, (pin, at), idx))


def used_cells(text: str) -> set:
    return {m.group(1) for m in _STMT.finditer(text)}


def run(cfg, spec: FanoutSpec) -> dict:
    """The flow stage: buffer the run's OpenSTA netlist in place, keeping
    the unbuffered one as <top>_prebuf_openroad.v; writes <out>/fanout.json.
    """
    from . import intent, profile as profile_mod, stages as _st
    _st.record_step("fanout", "fanout.run", repr(spec))
    d = cfg.design
    nl = cfg.openroad_netlist
    if not nl.exists():
        raise ValueError(f"fanout: {nl} is missing (needs sv2v)")
    prof = profile_mod.load(d.profile)
    libs = prof.libs_at(rail=d.rail)
    text = nl.read_text()
    cells = intent.liberty_cells(libs, only=used_cells(text) | {spec.cell})
    if spec.cell not in cells:
        raise ValueError(f"fanout: buffer cell {spec.cell} is in none of "
                         f"{', '.join(str(l) for l in libs)}")
    pins = cells[spec.cell].pins
    if pins.get(spec.input) != "input" or pins.get(spec.output) != "output":
        raise ValueError(f"fanout: {spec.cell} has no input {spec.input} "
                         f"and output {spec.output}")
    if text.count("endmodule") != 1:
        # A hierarchical netlist (a block's top with its outlined residual
        # module): each module is buffered on its own, a module's input
        # ports counting as driven (by the parent), as in a power flow.
        from . import vnetlist as vn
        mods = list(vn.module_spans(text))
        out, per = buffer_modules(text, d.top_module, {m: "" for m in mods},
                                  {"": cells}, spec)
        st = Buffering(nets=sum(p["nets"] for p in per.values()),
                       buffers=sum(p["buffers"] for p in per.values()),
                       worst_fanout=max((p["worst_fanout"] for p in per.values()),
                                        default=0),
                       top=[(x["net"], x["fanout"]) for p in per.values()
                            for x in p["largest"]][:10])
        limits = {}
    else:
        limits = net_limits_from_mlir(cfg.out_dir.glob("*_mapped.mlir"))
        # port_driven: the primary inputs drive their nets (a reset input
        # fanning out to every flop), as a module's inputs do in a
        # hierarchical netlist.
        out, st = buffer_fanout(text, cells, spec.cell, spec.input, spec.output,
                                spec.max_fanout, net_limits=limits,
                                bundle_pins=spec.bundle_pins,
                                driven_ports=(input_ports(text)
                                              if spec.port_driven else ()))
    keep = cfg.synth_dir / f"{d.top_module}_prebuf_openroad.v"
    keep.write_text(text)
    nl.write_text(out)
    res = {"cell": spec.cell, "max_fanout": spec.max_fanout,
           "nets": st.nets, "buffers": st.buffers,
           "worst_fanout": st.worst_fanout, "annotated_nets": len(limits),
           "largest": [{"net": n, "fanout": f} for n, f in st.top],
           "unbuffered_netlist": str(keep), "netlist": str(nl)}
    (cfg.out_dir / "fanout.json").write_text(json.dumps(res, indent=2)
                                             + "\n")
    print(f"[fanout] {st.nets} net(s) over {spec.max_fanout} loads (worst "
          f"{st.worst_fanout}): {st.buffers} {spec.cell} -> {nl} "
          f"(unbuffered: {keep})")
    return res


def _children_first(mods, names) -> List[str]:
    """`names` and the modules they instantiate, each after every module it
    instantiates."""
    order, seen = [], set()
    for root in names:
        if root in seen or root not in mods:
            continue
        seen.add(root)
        stack = [(root, iter(mods[root].instances))]
        while stack:
            m, it = stack[-1]
            nxt = next((i.cell for i in it if i.cell in mods and i.cell not in seen), None)
            if nxt is None:
                order.append(m)
                stack.pop()
            else:
                seen.add(nxt)
                stack.append((nxt, iter(mods[nxt].instances)))
    return order


def _const_outputs(mod, mods, const_bits: Dict[str, frozenset]) -> frozenset:
    """The output port bits (in _key form) of `mod` that carry a constant:
    assigned one, directly or through `assign` copies, or connected to a
    submodule output that carries one (`const_bits`, children first)."""
    from . import vnetlist as vn
    const = set()
    for i in mod.instances:
        cb = const_bits.get(i.cell)
        if not cb:
            continue
        sub = mods[i.cell]
        for pin, e in i.conns:
            d = sub.decls.get(pin)
            if d is None or d.kind != "output":
                continue
            try:
                bits = vn.bits_of(e, mod)
            except vn.NetlistError:
                continue
            for b, pb in zip(reversed(bits), reversed(d.bits())):   # aligned at the LSB
                if b[0] not in vn.CONSTS and _key(pb) in cb:
                    const.add(_key(b))
    pairs = []
    for lhs, rhs in mod.assigns:
        try:
            lb, rb = vn.bits_of(lhs, mod), vn.bits_of(rhs, mod)
        except vn.NetlistError:
            continue
        pairs += [(_key(x), y) for x, y in zip(reversed(lb), reversed(rb)) if x[0] not in vn.CONSTS]
    changed = True
    while changed:
        changed = False
        for dst, src in pairs:
            if dst not in const and (src[0] in vn.CONSTS or _key(src) in const):
                const.add(dst)
                changed = True
    return frozenset(k for q in mod.ports if mod.decls[q].kind == "output"
                     for k in map(_key, mod.decls[q].bits()) if k in const)


def buffer_modules(text: str, top: str, rail_of: Dict[str, str],
                   cells_of: Dict[str, dict], spec, mods=None
                   ) -> Tuple[str, dict]:
    """Buffer each module of `text` named in `rail_of` on its own, with the
    cells and the buffer of its rail (`cells_of[rail]`; `spec` is one
    FanoutSpec, or {rail: FanoutSpec or None}, None leaving the rail's
    modules alone); returns (text, {module: stats}) for the modules that
    changed.

    Modules go children first, so that with port_driven a parent knows
    which of a submodule's input ports reach a clock pin inside it; a
    submodule counts as a driver and a load only when it is on the
    module's own rail. `mods`: vn.parse(text), when the caller has it."""
    from . import vnetlist as vn
    spans = vn.module_spans(text)
    if mods is None:
        mods = vn.parse(text)
    per = {}
    new_text: Dict[str, str] = {}
    clock_bits: Dict[str, frozenset] = {}
    const_bits: Dict[str, frozenset] = {}
    any_cells = next(iter(cells_of.values()), {})
    for m in _children_first(mods, [top] + sorted(rail_of)):
        if m not in spans:
            continue
        a, b = spans[m]
        rail = rail_of.get(m)
        sp = (spec.get(rail) if isinstance(spec, dict) else spec) if rail is not None else None
        pd = sp.port_driven if sp is not None else True
        subs = None
        if pd:
            subs = {i.cell: SubModule(mods[i.cell], clock_bits.get(i.cell, frozenset()),
                                      rail is not None and rail_of.get(i.cell) == rail,
                                      const_bits.get(i.cell, frozenset()))
                    for i in mods[m].instances if i.cell in mods}
        ins = [q for q in mods[m].ports if mods[m].decls[q].kind == "input"]
        if sp is None:
            # Not buffered (another rail's, or no spec): scanned only, for
            # the clock ports its parents need.
            _, st = buffer_fanout(text[a:b], cells_of.get(rail, any_cells), "-", "-", "-",
                                  1 << 60, driven_ports=ins, submodules=subs, parent=mods[m])
        else:
            # A module's inputs are driven by its parent; the top's
            # (primary inputs) too with port_driven, else left alone as
            # in a flat run.
            new, st = buffer_fanout(text[a:b], cells_of[rail], sp.cell,
                                    sp.input, sp.output, sp.max_fanout,
                                    driven_ports=ins if (m != top or pd) else [],
                                    bundle_pins=sp.bundle_pins,
                                    submodules=subs, parent=mods[m])
            if st.nets:
                new_text[m] = new
                per[m] = {"rail": rail, "cell": sp.cell,
                          "max_fanout": sp.max_fanout, "nets": st.nets,
                          "buffers": st.buffers, "worst_fanout": st.worst_fanout,
                          "largest": [{"net": n, "fanout": f}
                                      for n, f in st.top]}
        clock_bits[m] = frozenset(
            k for q in ins for k in map(_key, mods[m].decls[q].bits())
            if k in st.clock_nets)
        const_bits[m] = _const_outputs(mods[m], mods, const_bits)
    # the changed modules spliced in, in one join (not one copy of the
    # whole text per module)
    pieces, pos = [], 0
    for m, (a, b) in sorted(spans.items(), key=lambda kv: kv[1][0]):
        if m in new_text:
            pieces += [text[pos:a], new_text[m]]
            pos = b
    pieces.append(text[pos:])
    return "".join(pieces), per


def run_power(cfg, spec, power_summary: dict, memo=None) -> dict:
    """The power flow's stage: buffer each module of the stitched OpenSTA
    netlist on its own, with its rail's libraries (the top and the glue on
    the default rail, each domain's modules on the domain's). Nets that
    cross a module boundary end on module ports, which are not cell pins,
    so a net is buffered on the side of its loads: a submodule's input
    port counts as a driver (a flop's net enters the ABC residual module
    through one), and the tree is built inside the submodule, on its rail.
    Domain crossings keep their level shifters; a tree only follows them.
    A module under domains of two rails is not buffered.

    `spec` is one FanoutSpec for every rail, or {rail: spec or None}
    (rail_specs): a module is buffered with the cell, pins and limit of
    the rail its instances live on, and checked against that rail's
    libraries. `memo`: vnetlist.parse's, from the earlier stages of the
    run (the Modules are only read here)."""
    from . import intent, profile as profile_mod, sta, vnetlist as vn
    d = cfg.design
    prof = profile_mod.load(d.profile)
    nl = cfg.openroad_netlist
    if not nl.exists():
        raise ValueError(f"fanout: {nl} is missing (needs sv2v)")
    top = d.top_module
    text = nl.read_text()
    mods = vn.parse(text, memo)
    doms = intent.domain_infos(prof, prof.default_rail,
                               power_summary["domains"])
    rail_of = {m: prof.default_rail for m in sta.submodules(mods, top)}
    owners: dict = {}
    for dom in doms:
        if dom.module is not None:
            for m in sta.submodules(mods, dom.module):
                rail_of[m] = dom.rail
                owners.setdefault(m, set()).add(dom.rail)
    shared = {m for m, o in owners.items() if len(o) > 1}
    for m in sorted(shared):
        print(f"[fanout] WARNING: module {m} is under domains on rails "
              f"{', '.join(sorted(owners[m]))}; not buffered")
    specs = (dict(spec) if isinstance(spec, dict)
             else {r: spec for r in set(rail_of.values())})
    specs = {r: sp for r, sp in specs.items()
             if sp is not None and r in set(rail_of.values())}
    used = used_cells(text) | {sp.cell for sp in specs.values()}
    corner = prof.setup_corner
    cells_of = {}
    for rail in sorted(specs):
        sp = specs[rail]
        libs = list(prof.libs_at(corner, rail=rail)) + \
            list(prof.level_shifters)
        cells = intent.liberty_cells(libs, only=used)
        c = cells.get(sp.cell)
        if c is None or c.pins.get(sp.input) != "input" or \
                c.pins.get(sp.output) != "output":
            raise ValueError(f"fanout: rail {rail} has no buffer {sp.cell} "
                             f"with input {sp.input} and output "
                             f"{sp.output}")
        cells_of[rail] = cells
    out, per = buffer_modules(text, top, {m: r for m, r in rail_of.items()
                                     if m not in shared}, cells_of, specs,
                              mods=mods)
    keep = cfg.synth_dir / f"{top}_prebuf_openroad.v"
    keep.write_text(text)
    nl.write_text(out)
    res = {"rails": {r: {"cell": sp.cell, "max_fanout": sp.max_fanout}
                     for r, sp in sorted(specs.items())},
           "nets": sum(v["nets"] for v in per.values()),
           "buffers": sum(v["buffers"] for v in per.values()),
           "modules": per, "shared_modules": sorted(shared),
           "unbuffered_netlist": str(keep), "netlist": str(nl)}
    if len(set(specs.values())) == 1:   # one buffer everywhere: as before
        sp = next(iter(specs.values()))
        res = {"cell": sp.cell, "max_fanout": sp.max_fanout, **res}
    (cfg.out_dir / "fanout.json").write_text(json.dumps(res, indent=2)
                                             + "\n")
    cellsum = ", ".join(f"{r}: {sp.cell} over {sp.max_fanout}"
                        for r, sp in sorted(specs.items()))
    print(f"[fanout] {res['nets']} net(s) in {len(per)} module(s), "
          f"{res['buffers']} buffer(s) ({cellsum}) -> {nl} "
          f"(unbuffered: {keep})")
    return res
