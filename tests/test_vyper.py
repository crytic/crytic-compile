"""Tests for Vyper standard JSON output."""

from pathlib import Path
from unittest.mock import patch

import pytest

from crytic_compile import CryticCompile
from crytic_compile.platform.vyper import VyperStandardJson


@pytest.mark.parametrize(
    ("compiler", "source_map"),
    [
        ("vyper-0.3.7", "-1:-1:0:-;;284:3;:::i;"),
        (
            "vyper-0.4.3",
            {
                "breakpoints": [],
                "error_map": {},
                "pc_ast_map": {},
                "pc_ast_map_item_keys": ["source_id", "lineno", "col_offset"],
                "pc_breakpoints": [],
                "pc_jump_map": {"0": "-"},
                "pc_pos_map": {},
                "pc_pos_map_compressed": "-1:-1:0:-;;284:3;:::i;",
            },
        ),
    ],
)
def test_runtime_source_map(compiler: str, source_map: str | dict) -> None:
    """Preserve instruction positions, including repeated and trailing entries."""
    path = Path(__file__).parent / "vyper" / "auction.vy"
    contract = {
        "abi": [],
        "userdoc": {},
        "devdoc": {},
        "evm": {
            "bytecode": {"object": "0x00"},
            "deployedBytecode": {"object": "0x5b5b5b5b00", "sourceMap": source_map},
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
    assert source_unit.srcmap_runtime("auction") == ["-1:-1:0:-", "", "284:3", ":::i", ""]
