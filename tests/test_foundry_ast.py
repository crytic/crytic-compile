"""Tests for the AST-only compilation of Foundry projects (forge and solc are faked)."""

import json
import subprocess
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from crytic_compile.platform.abstract_platform import PlatformConfig
from crytic_compile.platform.foundry import Foundry
from crytic_compile.platform.foundry_ast import (
    AST_ONLY_OUTPUT_SELECTION,
    UnsupportedProject,
    compile_asts,
)

CONFIG: dict[str, Any] = {
    "src": "src",
    "test": "test",
    "script": "script",
    "libs": ["lib"],
    "remappings": ["forge-std/=lib/forge-std/src/"],
    "evm_version": "cancun",
    "via_ir": True,
    "optimizer": True,
    "optimizer_runs": 200,
    "skip": ["*/Skipped*"],
    "include_paths": [],
    "allow_paths": [],
    "compilation_restrictions": [],
    "additional_compiler_profiles": [],
}

PATHS = [
    "src/A.sol",
    "src/SkippedB.sol",
    "src/Y.yul",
    "test/A.t.sol",
    "script/Deploy.s.sol",
    "lib/forge-std/src/Test.sol",
]


class FakeTools:
    """Fake `forge compiler resolve` and solc, recording the solc inputs"""

    def __init__(self, resolved: dict[str, Any], solc_errors: list[dict] | None = None):
        self.resolved = resolved
        self.solc_errors = solc_errors or []
        self.solc_inputs: list[dict[str, Any]] = []
        self.solc_commands: list[list[str]] = []

    def run(self, command: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        if command[0] == "forge":
            return subprocess.CompletedProcess(command, 0, json.dumps(self.resolved), "")
        self.solc_commands.append(command)
        standard_input = json.loads(kwargs["input"])
        self.solc_inputs.append(standard_input)
        output = {
            "errors": self.solc_errors,
            "sources": {
                path: {"id": i, "ast": {"nodeType": "SourceUnit", "absolutePath": path}}
                for i, path in enumerate(standard_input["sources"])
            },
            "contracts": {},
        }
        return subprocess.CompletedProcess(command, 0, json.dumps(output), "")


@pytest.fixture(name="project")
def fixture_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for path in PATHS:
        Path(tmp_path, path).parent.mkdir(parents=True, exist_ok=True)
        Path(tmp_path, path).write_text(f"// {path}\n", encoding="utf8")
    (tmp_path / "foundry.toml").write_text("[profile.default]\n", encoding="utf8")
    home = tmp_path / "home"
    solc = home / ".svm" / "0.8.26" / "solc-0.8.26"
    solc.parent.mkdir(parents=True)
    solc.write_text("", encoding="utf8")
    monkeypatch.setattr(Path, "home", lambda: home)
    return tmp_path


def _solidity_job(paths: list[str]) -> dict[str, Any]:
    return {"Solidity": [{"version": "0.8.26", "evm_version": "Prague", "paths": paths}]}


def _compile(project: Path, tools: FakeTools, **config: Any) -> list[dict[str, Any]]:
    with mock.patch("crytic_compile.platform.foundry_ast.subprocess.run", tools.run):
        return compile_asts(project, {**CONFIG, **config}, ["src"], CONFIG["skip"])


def test_solc_gets_the_sources_forge_would_build(project: Path) -> None:
    tools = FakeTools(_solidity_job(PATHS))

    (build_info,) = _compile(project, tools)

    (standard_input,) = tools.solc_inputs
    assert list(standard_input["sources"]) == ["src/A.sol"]
    assert standard_input["sources"]["src/A.sol"]["content"] == "// src/A.sol\n"
    settings = standard_input["settings"]
    assert settings["outputSelection"] == AST_ONLY_OUTPUT_SELECTION
    assert settings["remappings"] == CONFIG["remappings"]
    # The configured EVM version, not the compiler default that resolve reports
    assert settings["evmVersion"] == "cancun"
    assert settings["viaIR"] is True
    assert tools.solc_commands[0][1:4] == ["--standard-json", "--base-path", str(project)]
    assert build_info["solcVersion"] == "0.8.26"
    assert list(build_info["output"]["sources"]) == ["src/A.sol"]


def test_yul_jobs_are_left_out(project: Path) -> None:
    jobs = {**_solidity_job(["src/A.sol"]), "Yul": [{"version": "0.8.26", "paths": ["src/Y.yul"]}]}
    tools = FakeTools(jobs)
    _compile(project, tools)
    assert [list(i["sources"]) for i in tools.solc_inputs] == [["src/A.sol"]]


@pytest.mark.parametrize(
    ("resolved", "config", "expected"),
    [
        (_solidity_job(["src/A.sol"]), {"compilation_restrictions": [{"paths": "src/*"}]}, "uses"),
        (_solidity_job(["src/A.sol"]), {"additional_compiler_profiles": [{}]}, "uses"),
        (_solidity_job(["src/A.sol"]), {"src": "."}, "src at the project root"),
        ({"Vyper": [{"version": "0.4.0", "paths": ["src/V.vy"]}]}, {}, "Vyper"),
        (_solidity_job(["test/A.t.sol"]), {}, "no Solidity source"),
    ],
    ids=["restrictions", "profiles", "src-root", "vyper", "nothing-to-compile"],
)
def test_unsupported_projects(
    project: Path, resolved: dict, config: dict[str, Any], expected: str
) -> None:
    with pytest.raises(UnsupportedProject, match=expected):
        _compile(project, FakeTools(resolved), **config)


def test_solc_errors_are_unsupported(project: Path) -> None:
    error = {"severity": "error", "formattedMessage": "TypeError: bad"}
    with pytest.raises(UnsupportedProject, match="TypeError: bad"):
        _compile(project, FakeTools(_solidity_job(["src/A.sol"]), [error]))


def test_missing_solc_is_unsupported(project: Path) -> None:
    resolved = {"Solidity": [{"version": "0.8.99", "paths": ["src/A.sol"]}]}
    with pytest.raises(UnsupportedProject, match="solc 0.8.99 is not installed"):
        _compile(project, FakeTools(resolved))


def _foundry_compile(
    project: Path, tools: FakeTools, config: dict[str, Any]
) -> tuple[list[Any], list[Any]]:
    """Compile with --foundry-ast-only; return the forge build calls and the parsed build-infos"""
    platform = Foundry(str(project))
    platform._config = PlatformConfig()
    platform._config_json = config
    with (
        mock.patch("crytic_compile.platform.foundry_ast.subprocess.run", tools.run),
        mock.patch("crytic_compile.platform.foundry._get_forge_version", return_value=None),
        mock.patch("crytic_compile.platform.foundry.run") as forge_build,
        mock.patch("crytic_compile.platform.foundry.hardhat_like_parsing"),
        mock.patch("crytic_compile.platform.foundry.parse_build_info") as parse,
    ):
        platform.compile(mock.sentinel.crytic_compile, foundry_ast_only=True)
    return forge_build.call_args_list, parse.call_args_list


def test_foundry_ast_only_skips_forge_build(project: Path) -> None:
    forge_builds, parsed = _foundry_compile(project, FakeTools(_solidity_job(PATHS)), CONFIG)
    assert forge_builds == []
    (parse_call,) = parsed
    assert parse_call.args[1] == "ast-only-0.8.26"


def test_foundry_ast_only_falls_back_to_forge_build(project: Path) -> None:
    config = {**CONFIG, "compilation_restrictions": [{"paths": "src/*"}]}
    forge_builds, parsed = _foundry_compile(project, FakeTools(_solidity_job(PATHS)), config)
    assert forge_builds[-1].args[0][:3] == ["forge", "build", "--build-info"]
    assert parsed == []
