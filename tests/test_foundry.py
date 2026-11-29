"""Tests for the Foundry compilation platform."""

import json
from pathlib import Path
from unittest import mock

import pytest

from crytic_compile.platform.abstract_platform import PlatformConfig
from crytic_compile.platform.foundry import Foundry, stale_build_info_reason

BUILD = ["forge", "build", "--build-info", "--skip", "./test/**", "./script/**"]


def _artifact(build_id: str, version: str = "0.8.26") -> dict:
    return {"C": {version: {"default": {"path": "C.sol/C.json", "build_id": build_id}}}}


def _write_cache(project: Path, files: dict[str, str], on_disk: list[str]) -> None:
    """Forge cache whose `files` maps each source to the build id owning its artifact."""
    (project / "cache").mkdir(exist_ok=True)
    cache = {
        "files": {source: {"artifacts": _artifact(build_id)} for source, build_id in files.items()},
        "builds": sorted(set(files.values())),
    }
    (project / "cache" / "solidity-files-cache.json").write_text(json.dumps(cache), "utf8")
    build_info = project / "out" / "build-info"
    build_info.mkdir(parents=True, exist_ok=True)
    for build_id in on_disk:
        (build_info / f"{build_id}.json").write_text("{}", "utf8")


def _reason(project: Path) -> str | None:
    return stale_build_info_reason(
        project, PlatformConfig(), project / "out" / "build-info", ["test", "script"]
    )


def test_one_complete_build_is_reused(tmp_path: Path) -> None:
    _write_cache(tmp_path, {"src/A.sol": "b1", "src/B.sol": "b1"}, ["b1"])
    assert _reason(tmp_path) is None


def test_skipped_file_imported_by_a_source_is_reused(tmp_path: Path) -> None:
    """A build that skips tests still compiles the test files a source imports"""
    _write_cache(tmp_path, {"src/A.sol": "b1", "test/utils/C.sol": "b1"}, ["b1"])
    cache_file = tmp_path / "cache" / "solidity-files-cache.json"
    cache = json.loads(cache_file.read_text("utf8"))
    cache["files"]["src/A.sol"]["imports"] = ["test/utils/C.sol"]
    cache_file.write_text(json.dumps(cache), "utf8")
    assert _reason(tmp_path) is None


def test_yul_build_is_reused(tmp_path: Path) -> None:
    """Forge compiles Yul sources in their own job, with the same version and profile"""
    _write_cache(tmp_path, {"src/A.sol": "b1", "src/Y.yul": "b2"}, ["b1", "b2"])
    assert _reason(tmp_path) is None


def test_builds_per_compiler_version_are_reused(tmp_path: Path) -> None:
    _write_cache(tmp_path, {"src/A.sol": "b1"}, ["b1", "b2"])
    cache_file = tmp_path / "cache" / "solidity-files-cache.json"
    cache = json.loads(cache_file.read_text("utf8"))
    cache["files"]["src/Old.sol"] = {"artifacts": _artifact("b2", version="0.7.6")}
    cache["builds"] = ["b1", "b2"]
    cache_file.write_text(json.dumps(cache), "utf8")
    assert _reason(tmp_path) is None


@pytest.mark.parametrize(
    ("files", "on_disk", "expected"),
    [
        ({"src/A.sol": "b1", "src/B.sol": "b2"}, ["b1", "b2"], "several partial builds"),
        ({"src/A.sol": "b1", "test/A.t.sol": "b1"}, ["b1"], "test/A.t.sol"),
        ({"src/A.sol": "b1", "lib/forge-std/Test.sol": "b1"}, ["b1"], "lib/forge-std"),
        ({"src/A.sol": "b1"}, [], "does not hold exactly"),
        ({"src/A.sol": "b1"}, ["b1", "stale"], "does not hold exactly"),
    ],
    ids=[
        "incremental",
        "includes-tests",
        "includes-test-only-lib",
        "build-info-missing",
        "extra-build-info",
    ],
)
def test_stale_build_info_is_detected(
    tmp_path: Path, files: dict[str, str], on_disk: list[str], expected: str
) -> None:
    _write_cache(tmp_path, files, on_disk)
    reason = _reason(tmp_path)
    assert reason is not None and expected in reason


def test_missing_cache_is_stale(tmp_path: Path) -> None:
    reason = _reason(tmp_path)
    assert reason is not None and "missing" in reason


def _compile(project: Path, **kwargs: object) -> list[list[str]]:
    """Compile the Foundry project at `project`; return the forge commands run."""
    (project / "foundry.toml").write_text("[profile.default]\n", encoding="utf8")
    platform = Foundry(str(project))
    platform._config = PlatformConfig()
    with (
        mock.patch("crytic_compile.platform.foundry._get_forge_version", return_value=None),
        mock.patch("crytic_compile.platform.foundry.run") as run,
        mock.patch("crytic_compile.platform.foundry.hardhat_like_parsing"),
    ):
        platform.compile(mock.sentinel.crytic_compile, **kwargs)
    for call in run.call_args_list:
        assert call.kwargs["extra_env"] == {"FOUNDRY_DYNAMIC_TEST_LINKING": "false"}
    return [call.args[0] for call in run.call_args_list]


def test_consistent_cache_is_reused(tmp_path: Path) -> None:
    _write_cache(tmp_path, {"src/A.sol": "b1"}, ["b1"])
    assert _compile(tmp_path) == [BUILD]


def test_stale_cache_triggers_a_forced_rebuild(tmp_path: Path) -> None:
    _write_cache(tmp_path, {"src/A.sol": "b1", "src/B.sol": "b2"}, ["b1", "b2"])
    assert _compile(tmp_path) == [BUILD, BUILD + ["--force"]]


def test_foundry_force_rebuilds_once(tmp_path: Path) -> None:
    _write_cache(tmp_path, {"src/A.sol": "b1"}, ["b1"])
    assert _compile(tmp_path, foundry_force=True) == [BUILD + ["--force"]]


def test_compile_all_does_not_skip_tests(tmp_path: Path) -> None:
    _write_cache(tmp_path, {"src/A.sol": "b1", "test/A.t.sol": "b1"}, ["b1"])
    assert _compile(tmp_path, foundry_compile_all=True) == [["forge", "build", "--build-info"]]


def test_targeted_build_is_forced(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "A.sol").write_text("contract A {}\n", encoding="utf8")
    (tmp_path / "foundry.toml").write_text("[profile.default]\n", encoding="utf8")
    platform = Foundry(str(tmp_path / "src" / "A.sol"))
    platform._config = PlatformConfig()
    with (
        mock.patch("crytic_compile.platform.foundry._get_forge_version", return_value=None),
        mock.patch("crytic_compile.platform.foundry.run") as run,
        mock.patch("crytic_compile.platform.foundry.hardhat_like_parsing"),
    ):
        platform.compile(mock.sentinel.crytic_compile)
    assert [call.args[0] for call in run.call_args_list] == [
        ["forge", "build", "--build-info", "src/A.sol", "--force"]
    ]
