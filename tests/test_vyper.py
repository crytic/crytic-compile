"""Tests for Vyper standard JSON output."""

from pathlib import Path
from unittest.mock import patch

import pytest

from crytic_compile import CryticCompile
from crytic_compile.platform.vyper import VyperStandardJson


@pytest.mark.parametrize(
    ("compiler", "deployed_object", "source_map", "expected"),
    [
        (
            "vyper-0.3.7",
            "0x5b5b5b5b00",
            "-1:-1:0:-;;284:3;:::i;",
            ["-1:-1:0:-", "", "284:3", ":::i", ""],
        ),
        (
            "vyper-0.4.3",
            # PUSH1 0x01 (2B), PUSH2 0x0002 (3B), JUMPDEST (1B), STOP (1B) -> 7 bytes, 4 instructions
            "0x60016100025b00",
            {
                "pc_ast_map": {},
                "pc_ast_map_item_keys": ["source_id", "node_id"],
                "pc_jump_map": {"5": "i"},
                "pc_pos_map": {},
                "pc_pos_map_compressed": ";".join(
                    [
                        "0:10:0",  # pc=0: PUSH1
                        "-1:-1:-1",  # pc=1: PUSH1 immediate
                        "12:4:0",  # pc=2: PUSH2
                        "-1:-1:-1",  # pc=3: PUSH2 immediate
                        "-1:-1:-1",  # pc=4: PUSH2 immediate
                        "20:5:0:i",  # pc=5: JUMPDEST
                        "-1:-1:-1",  # pc=6: STOP
                    ]
                ),
            },
            ["0:10:0", "12:4:0", "20:5:0:i", "-1:-1:-1"],
        ),
        (
            "vyper-0.4.3",
            # Compressed reset on PUSH1 immediate inherited by following STOP
            "0x600100",
            {"pc_pos_map_compressed": "0:10:0;-1:-1:-1;"},
            ["0:10:0", "-1:-1:-1"],
        ),
        (
            "vyper-0.4.3",
            # PC map omits trailing runtime bytecode byte(s) without source entries
            "0x60010000",
            {"pc_pos_map_compressed": "0:10:0;-1:-1:-1;12:4:0"},
            ["0:10:0", "12:4:0"],
        ),
    ],
)
def test_runtime_source_map(
    compiler: str,
    deployed_object: str,
    source_map: str | dict,
    expected: list[str],
) -> None:
    """Return instruction-indexed runtime source maps for Vyper 0.3.x strings and 0.4+ dicts."""
    path = Path(__file__).parent / "vyper" / "auction.vy"
    contract = {
        "abi": [],
        "userdoc": {},
        "devdoc": {},
        "evm": {
            "bytecode": {"object": "0x00"},
            "deployedBytecode": {"object": deployed_object, "sourceMap": source_map},
        },
    }
    output = {
        "compiler": compiler,
        "contracts": {str(path): {"auction": contract}},
        "sources": {str(path): {}},
    }
    with patch("crytic_compile.platform.vyper._run_vyper_standard_json", return_value=output):
        compilation = CryticCompile(VyperStandardJson(path))

    (source_unit,) = compilation.compilation_units[str(path)].source_units.values()
    assert source_unit.srcmap_runtime("auction") == expected
