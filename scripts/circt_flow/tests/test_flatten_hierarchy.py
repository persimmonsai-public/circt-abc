"""syn.cleanup.flatten_hierarchy: stage 1 inlines the private modules (hw-flatten-modules) before de-aggregation."""
import contextlib
import io
from pathlib import Path

import pytest

from circt_flow import options, stages
from circt_flow.tests.test_pipeline_edit import CIRCT_OPT, _cfg

# a private module whose input the parent ties to a constant and whose second output the parent never reads
HIER = """hw.module private @child(in %clk : !seq.clock, in %a : i8, in %k : i8, out y : i8, out z : i8) {
  %r = seq.compreg %k, %clk : i8
  %s = comb.xor %a, %r : i8
  hw.output %s, %r : i8, i8
}
hw.module @top(in %clk : !seq.clock, in %a : i8, out y : i8) {
  %c = hw.constant 5 : i8
  %y, %z = hw.instance "u" @child(clk: %clk : !seq.clock, a: %a : i8, k: %c : i8) -> (y: i8, z: i8)
  hw.output %y : i8
}
"""


def test_option_registered():
    o = {x.name: x for x in options.OPTIONS}["syn.cleanup.flatten_hierarchy"]
    assert o.type == "bool" and o.default is False


@pytest.mark.skipif(not CIRCT_OPT, reason="needs circt-opt")
@pytest.mark.parametrize("flatten", [False, True])
def test_stage1_flattens_on_request(tmp_path, flatten):
    cfg = _cfg(tmp_path, circt_opt=str(CIRCT_OPT), yaml_extra={"options": {
        "syn.cleanup.localize_rmw": False, "syn.cleanup.flatten_hierarchy": flatten}})
    Path(cfg.out_dir).mkdir(parents=True)
    Path(cfg.core_mlir_raw).write_text(HIER)
    stages.EXECUTED.clear()
    with contextlib.redirect_stdout(io.StringIO()):
        stages.hw_aggregate_to_comb(cfg)
    out = Path(cfg.core_mlir).read_text()
    cmd = [c for c in stages.EXECUTED if c and c[0] == str(CIRCT_OPT)][0]
    assert ("--hw-flatten-modules" in cmd) is flatten
    assert ("hw.instance" in out) is (not flatten)
    assert ("@child" in out) is (not flatten)
