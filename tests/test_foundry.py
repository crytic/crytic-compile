"""Tests for the structural check of forge's cache before a build is reused."""

import json
from pathlib import Path

import pytest

from crytic_compile.platform.abstract_platform import PlatformConfig
from crytic_compile.platform.foundry import stale_build_info_reason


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
    def is_root(source: str) -> bool:
        return not source.startswith(("test/", "script/", "lib/"))

    return stale_build_info_reason(
        project, PlatformConfig(), project / "out" / "build-info", is_root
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
