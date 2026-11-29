"""Tests for parsing Hardhat/Foundry build-info files."""

import json
from pathlib import Path

import pytest

from crytic_compile import CryticCompile
from crytic_compile.platform.exceptions import InvalidCompilation

SOLIDITY_SOURCE = "contract A {}\n"


def _contract(with_evm: bool = True) -> dict:
    contract: dict = {"abi": [], "userdoc": {}, "devdoc": {}}
    if with_evm:
        contract["evm"] = {
            "bytecode": {"object": "6080", "sourceMap": "0:1:0:-"},
            "deployedBytecode": {"object": "6080", "sourceMap": "0:1:0:-"},
        }
    return contract


def _write_build_info(project: Path, name: str, build_info: dict) -> None:
    build_info_dir = project / "out" / "build-info"
    build_info_dir.mkdir(parents=True, exist_ok=True)
    (build_info_dir / f"{name}.json").write_text(json.dumps(build_info), encoding="utf8")


def _build_info(language: str, sources: dict[str, str], contracts: dict[str, str]) -> dict:
    """Build-info with one contract per entry of `contracts` (path -> contract name)."""
    with_ast = language == "Solidity"
    return {
        "solcVersion": "0.8.26",
        "input": {
            "language": language,
            "sources": {path: {"content": content} for path, content in sources.items()},
            "settings": {"optimizer": {"enabled": False}, "viaIR": False},
        },
        "output": {
            "sources": {
                path: {"id": i, "ast": {"nodeType": "SourceUnit", "absolutePath": path}}
                for i, path in enumerate(sources)
                if with_ast
            },
            "contracts": {path: {name: _contract()} for path, name in contracts.items()},
        },
    }


def _foundry_project(tmp_path: Path) -> Path:
    (tmp_path / "foundry.toml").write_text("[profile.default]\n", encoding="utf8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "A.sol").write_text(SOLIDITY_SOURCE, encoding="utf8")
    (tmp_path / "src" / "Y.yul").write_text('object "Y" { code { } }\n', encoding="utf8")
    return tmp_path


def _compile(project: Path) -> CryticCompile:
    return CryticCompile(str(project), foundry_ignore_compile=True)


def test_yul_build_info_is_a_yul_unit(tmp_path: Path) -> None:
    """A Yul build-info is not read as Vyper"""
    project = _foundry_project(tmp_path)
    _write_build_info(project, "sol", _build_info("Solidity", {"src/A.sol": SOLIDITY_SOURCE}, {}))
    _write_build_info(project, "yul", _build_info("Yul", {"src/Y.yul": ""}, {"src/Y.yul": "Y"}))

    compilers = {
        unit_id: unit.compiler_version.compiler
        for unit_id, unit in _compile(project).compilation_units.items()
    }

    assert compilers == {"sol": "solc", "yul": "yul"}


def test_unknown_build_info_language_is_rejected(tmp_path: Path) -> None:
    """A build-info in an unknown language fails with the language named"""
    project = _foundry_project(tmp_path)
    _write_build_info(project, "x", _build_info("Fe", {}, {}))

    with pytest.raises(InvalidCompilation, match="'Fe'"):
        _compile(project)
