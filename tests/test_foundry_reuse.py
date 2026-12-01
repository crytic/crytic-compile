"""Tests for reusing forge's build only when it matches the sources and settings.

forge is faked: it changes nothing on disk, as when its cache invalidation misses a change
(foundry-rs/foundry#18672, #11056, #16682, foundry-rs/compilers#172).
"""

import json
import os
from pathlib import Path
from typing import Any
from unittest import mock

from crytic_compile.platform.foundry import Foundry

BUILD = ["forge", "build", "--build-info", "--skip", "./test/**", "./script/**"]

CONFIG: dict[str, Any] = {
    "solc": "0.8.26",
    "evm_version": "cancun",
    "optimizer": True,
    "optimizer_runs": 200,
    "via_ir": False,
    "libraries": [],
    "remappings": ["forge-std=lib/forge-std/src/"],
    "src": "src",
    "test": "test",
    "script": "script",
    "libs": ["lib"],
    "out": "out",
    "cache": True,
    "cache_path": "cache",
    "skip": [],
}

# foundry-rs/foundry#18672: lib/dep/Lib.sol imports ./Math.sol, which a remapping may redirect
SOURCES = {
    "src/A.sol": 'import "../lib/dep/Lib.sol";\ncontract A {}\n',
    "lib/dep/Lib.sol": 'import "./Math.sol";\nlibrary Lib {}\n',
    "lib/dep/Math.sol": "library Math { function f() internal pure returns (uint) { return 1; } }\n",
    "test/summaries/Math.sol": "library Math { function f() internal pure returns (uint) { return 2; } }\n",
    "test/A.t.sol": 'import "../src/A.sol";\ncontract ATest {}\n',
}
COMPILED = ["src/A.sol", "lib/dep/Lib.sol", "lib/dep/Math.sol"]

OUTPUT_SELECTION = {
    "*": {
        "": ["ast"],
        "*": [
            "abi",
            "evm.bytecode.object",
            "evm.bytecode.sourceMap",
            "evm.deployedBytecode.object",
            "evm.deployedBytecode.sourceMap",
            "metadata",
        ],
    }
}


def _project(tmp_path: Path) -> Path:
    (tmp_path / "foundry.toml").write_text("[profile.default]\n", encoding="utf8")
    for path, content in SOURCES.items():
        Path(tmp_path, path).parent.mkdir(parents=True, exist_ok=True)
        Path(tmp_path, path).write_text(content, encoding="utf8")
    return tmp_path


def _write_build(
    project: Path,
    compiled: list[str],
    build_id: str = "b1",
    version: str = "0.8.26",
    read_from_disk: tuple[str, ...] = (),
    **settings: Any,
) -> None:
    """A complete forge build of `compiled`, embedding the files as they are now on disk.

    `read_from_disk` are sources solc compiled without forge embedding them.
    """
    recorded = {
        "remappings": ["forge-std/=lib/forge-std/src/"],
        "optimizer": {"enabled": True, "runs": 200},
        "evmVersion": "cancun",
        "viaIR": False,
        "libraries": {},
        "outputSelection": OUTPUT_SELECTION,
        **settings,
    }
    build_info = {
        "solcVersion": version,
        "input": {
            "language": "Solidity",
            "sources": {
                path: {"content": Path(project, path).read_text("utf8")} for path in compiled
            },
            "settings": recorded,
        },
        "output": {
            "sources": {path: {"id": i} for i, path in enumerate([*compiled, *read_from_disk])},
            "contracts": {},
        },
    }
    build_dir = project / "out" / "build-info"
    build_dir.mkdir(parents=True, exist_ok=True)
    (build_dir / f"{build_id}.json").write_text(json.dumps(build_info), "utf8")

    cache_file = project / "cache" / "solidity-files-cache.json"
    cache_file.parent.mkdir(exist_ok=True)
    cache = json.loads(cache_file.read_text("utf8")) if cache_file.exists() else {"files": {}}
    for i, path in enumerate(compiled):
        artifact = {"path": f"C{i}.json", "build_id": build_id}
        imports = compiled[i + 1 : i + 2]
        cache["files"][path] = {
            "artifacts": {f"C{i}": {version: {"default": artifact}}},
            "imports": imports,
        }
    cache["builds"] = sorted({build_id, *cache.get("builds", [])})
    cache_file.write_text(json.dumps(cache), "utf8")


def _compile(project: Path, target: Path | None = None, **kwargs: Any) -> list[list[str]]:
    """Compile with forge faked; return the forge commands run"""
    config = {**CONFIG, **kwargs.pop("config", {})}
    platform = Foundry(str(target or project))
    platform._config_json = config
    platform._config = Foundry._platform_config(config)
    with (
        mock.patch("crytic_compile.platform.foundry._get_forge_version", return_value=None),
        mock.patch("crytic_compile.platform.foundry.run") as run,
        mock.patch("crytic_compile.platform.foundry.hardhat_like_parsing") as parse_directory,
        mock.patch("crytic_compile.platform.foundry.parse_build_info") as parse_reused,
    ):
        platform.compile(mock.sentinel.crytic_compile, **kwargs)
    commands = [call.args[0] for call in run.call_args_list]
    # A reused build is parsed from the build-infos already loaded, a forced one from disk
    reused = commands[-1][-1] != "--force"
    assert parse_reused.called is reused
    assert parse_directory.called is not reused
    return commands


def test_unchanged_project_is_reused(tmp_path: Path) -> None:
    project = _project(tmp_path)
    _write_build(project, COMPILED)
    assert _compile(project) == [BUILD]


def test_edited_lib_file_is_rebuilt(tmp_path: Path) -> None:
    project = _project(tmp_path)
    _write_build(project, COMPILED)
    Path(project, "lib/dep/Math.sol").write_text("library Math {}\n", encoding="utf8")
    assert _compile(project) == [BUILD, BUILD + ["--force"]]


def test_remapping_change_is_rebuilt(tmp_path: Path) -> None:
    """foundry-rs/foundry#18672: ./Math.sol is now remapped to test/summaries/Math.sol"""
    project = _project(tmp_path)
    _write_build(project, COMPILED)
    remappings = CONFIG["remappings"] + ["lib/dep/Math.sol=test/summaries/Math.sol"]
    assert _compile(project, config={"remappings": remappings}) == [BUILD, BUILD + ["--force"]]


def test_edited_remap_target_is_rebuilt(tmp_path: Path) -> None:
    """foundry-rs/foundry#18672, reproduction 1: the remap target is edited after the build"""
    project = _project(tmp_path)
    remapping = "lib/dep/Math.sol=test/summaries/Math.sol"
    compiled = ["src/A.sol", "lib/dep/Lib.sol", "test/summaries/Math.sol"]
    _write_build(project, compiled, remappings=["forge-std/=lib/forge-std/src/", remapping])
    config = {"remappings": CONFIG["remappings"] + [remapping]}
    assert _compile(project, config=config) == [BUILD]

    Path(project, "test/summaries/Math.sol").write_text("library Math {}\n", encoding="utf8")
    assert _compile(project, config=config) == [BUILD, BUILD + ["--force"]]


def test_edited_remap_target_read_by_solc_is_rebuilt(tmp_path: Path) -> None:
    """foundry-rs/foundry#18672 as forge 1.10 records it: forge embeds lib/dep/Math.sol, and
    solc reads the remap target test/summaries/Math.sol from disk"""
    project = _project(tmp_path)
    remapping = "lib/dep/Math.sol=test/summaries/Math.sol"
    _write_build(
        project,
        COMPILED,
        read_from_disk=("test/summaries/Math.sol",),
        remappings=["forge-std/=lib/forge-std/src/", remapping],
    )
    config = {"remappings": CONFIG["remappings"] + [remapping]}
    build_info = project / "out" / "build-info" / "b1.json"
    remap_target = project / "test" / "summaries" / "Math.sol"
    os.utime(remap_target, (1000, 1000))
    os.utime(build_info, (2000, 2000))
    assert _compile(project, config=config) == [BUILD]

    remap_target.write_text("library Math {}\n", encoding="utf8")
    os.utime(remap_target, (3000, 3000))
    assert _compile(project, config=config) == [BUILD, BUILD + ["--force"]]


def test_optimizer_change_is_rebuilt(tmp_path: Path) -> None:
    project = _project(tmp_path)
    _write_build(project, COMPILED)
    assert _compile(project, config={"optimizer_runs": 1000}) == [BUILD, BUILD + ["--force"]]
    assert _compile(project, config={"optimizer": False}) == [BUILD, BUILD + ["--force"]]


def test_evm_version_change_is_rebuilt(tmp_path: Path) -> None:
    project = _project(tmp_path)
    _write_build(project, COMPILED)
    assert _compile(project, config={"evm_version": "shanghai"}) == [BUILD, BUILD + ["--force"]]


def test_stale_extra_build_info_is_rebuilt(tmp_path: Path) -> None:
    """foundry-rs/compilers#172: a build-info, still listed in the cache, of a deleted file"""
    project = _project(tmp_path)
    _write_build(project, COMPILED)
    Path(project, "src/Old.sol").write_text("pragma solidity 0.7.6;\ncontract Old {}\n", "utf8")
    _write_build(project, ["src/Old.sol"], build_id="b2", version="0.7.6")
    Path(project, "src/Old.sol").unlink()
    assert _compile(project, config={"solc": None}) == [BUILD, BUILD + ["--force"]]


def test_new_source_missing_from_the_build_is_rebuilt(tmp_path: Path) -> None:
    project = _project(tmp_path)
    _write_build(project, COMPILED)
    Path(project, "src/B.sol").write_text("contract B {}\n", encoding="utf8")
    assert _compile(project) == [BUILD, BUILD + ["--force"]]


def test_foundry_force_rebuilds_once(tmp_path: Path) -> None:
    project = _project(tmp_path)
    _write_build(project, COMPILED)
    assert _compile(project, foundry_force=True) == [BUILD + ["--force"]]


def test_compile_all_is_verified(tmp_path: Path) -> None:
    project = _project(tmp_path)
    _write_build(project, COMPILED + ["test/A.t.sol", "test/summaries/Math.sol"])
    build_all = ["forge", "build", "--build-info"]
    assert _compile(project, foundry_compile_all=True) == [build_all]

    Path(project, "lib/dep/Lib.sol").write_text("library Lib {}\n", encoding="utf8")
    assert _compile(project, foundry_compile_all=True) == [build_all, build_all + ["--force"]]


def test_targeted_build_is_verified(tmp_path: Path) -> None:
    project = _project(tmp_path)
    _write_build(project, COMPILED)
    build_a = ["forge", "build", "--build-info", "src/A.sol"]
    assert _compile(project, target=project / "src" / "A.sol") == [build_a]

    Path(project, "lib/dep/Math.sol").write_text("library Math {}\n", encoding="utf8")
    assert _compile(project, target=project / "src" / "A.sol") == [build_a, build_a + ["--force"]]


def test_targeted_build_of_a_larger_build_is_rebuilt(tmp_path: Path) -> None:
    """A build of the whole project has files the target does not import"""
    project = _project(tmp_path)
    Path(project, "src/B.sol").write_text("contract B {}\n", encoding="utf8")
    _write_build(project, ["src/B.sol"] + COMPILED)
    build_a = ["forge", "build", "--build-info", "src/A.sol"]
    assert _compile(project, target=project / "src" / "A.sol") == [build_a, build_a + ["--force"]]
