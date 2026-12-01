"""Tests for parsing Hardhat/Foundry build-info files."""

import json
from pathlib import Path

import pytest

from crytic_compile import CryticCompile
from crytic_compile.platform.exceptions import InvalidCompilation

SOLIDITY_SOURCE = "contract A {}\n"
PREPROCESSED_SOURCE = "contract DeployHelper {}\n"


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


def test_source_only_in_build_info_uses_embedded_content(tmp_path: Path) -> None:
    """Forge preprocessor sources missing on disk are read from the build-info input"""
    project = _foundry_project(tmp_path)
    sources = {"src/A.sol": SOLIDITY_SOURCE, "foundry-pp/DeployHelper1.sol": PREPROCESSED_SOURCE}
    contracts = {"src/A.sol": "A", "foundry-pp/DeployHelper1.sol": "DeployHelper"}
    _write_build_info(project, "sol", _build_info("Solidity", sources, contracts))

    crytic_compile = _compile(project)

    helper = (project / "foundry-pp" / "DeployHelper1.sol").resolve().as_posix()
    on_disk = (project / "src" / "A.sol").resolve().as_posix()
    assert crytic_compile.src_content[helper] == PREPROCESSED_SOURCE
    assert crytic_compile.src_content[on_disk] == SOLIDITY_SOURCE
    shorts = {filename.short for filename in crytic_compile.filenames}
    assert shorts == {"src/A.sol", "foundry-pp/DeployHelper1.sol"}


def test_source_missing_everywhere_still_fails(tmp_path: Path) -> None:
    """A source neither on disk nor embedded in the build-info is still an error"""
    project = _foundry_project(tmp_path)
    build_info = _build_info("Solidity", {"src/Gone.sol": SOLIDITY_SOURCE}, {})
    del build_info["input"]["sources"]["src/Gone.sol"]["content"]
    _write_build_info(project, "sol", build_info)

    with pytest.raises(InvalidCompilation):
        _compile(project)


def test_ast_only_build_info_has_no_bytecode(tmp_path: Path) -> None:
    """Contracts without an evm section (AST-only output selection) parse, bytecode unknown"""
    project = _foundry_project(tmp_path)
    build_info = _build_info("Solidity", {"src/A.sol": SOLIDITY_SOURCE}, {"src/A.sol": "A"})
    build_info["output"]["contracts"]["src/A.sol"]["A"] = _contract(with_evm=False)
    _write_build_info(project, "sol", build_info)

    (unit,) = _compile(project).compilation_units.values()
    (source_unit,) = unit.source_units.values()

    assert source_unit.contracts_names == ["A"]
    assert source_unit.bytecodes_init == {}
    assert source_unit.srcmaps_runtime == {}
    assert source_unit.bytecode_init("A") == ""
