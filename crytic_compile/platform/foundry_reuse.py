"""
Verification of a Foundry build before crytic-compile reuses it

Forge decides what to recompile from its cache, and that invalidation has had bugs that leave a
complete-looking but stale build: foundry-rs/foundry#18672 (a remapped relative import is not
recompiled), #11056 (stale ASTs of unchanged dependencies), #16682 (dynamic test linking skips
changed files), #4981 (partial builds), and foundry-rs/compilers#172 (stale build-info files).
A build-info is therefore reused only if the sources it embeds are the files on disk and its
compiler settings are the ones forge is configured with.
"""

import json
from pathlib import Path
from typing import Any

from crytic_compile.platform.foundry_ast import is_skipped

# Output crytic-compile reads from a full build (natspec comes with the metadata)
REQUIRED_CONTRACT_OUTPUT = {
    "abi",
    "evm.bytecode.object",
    "evm.bytecode.sourceMap",
    "evm.deployedBytecode.object",
    "evm.deployedBytecode.sourceMap",
}


def load_build_infos(build_directory: Path) -> list[tuple[Path, dict[str, Any]]]:
    """Load the build-info files of a directory, oldest first

    Args:
        build_directory: build-info directory

    Returns:
        list: (path, build-info) pairs
    """
    paths = sorted(build_directory.glob("*.json"), key=lambda path: path.stat().st_mtime)
    build_infos = []
    for path in paths:
        if path.name.endswith(".output.json"):
            continue
        with open(path, encoding="utf8") as file_desc:
            build_infos.append((path, json.load(file_desc)))
    return build_infos


def _normalized_remapping(remapping: str) -> str:
    """A remapping as forge records it: the prefix ends with / when the target does

    Args:
        remapping: [context:]prefix=target

    Returns:
        str: the normalized remapping
    """
    left, _, target = remapping.partition("=")
    context, colon, prefix = left.rpartition(":")
    if target.endswith("/") and not prefix.endswith("/"):
        prefix += "/"
    return f"{context}{colon}{prefix}={target}"


def _libraries(config_libraries: list[str]) -> dict[str, dict[str, str]]:
    """Forge's `libraries` setting (path:Name:address) as solc's settings.libraries

    Args:
        config_libraries: `libraries` of `forge config --json`

    Returns:
        dict: path -> library name -> address
    """
    libraries: dict[str, dict[str, str]] = {}
    for library in config_libraries:
        path, name, address = library.rsplit(":", 2)
        libraries.setdefault(path, {})[name] = address
    return libraries


def _settings_mismatch(build_info: dict[str, Any], config: dict[str, Any]) -> str | None:
    """The first recorded compiler setting that differs from forge's configuration

    Args:
        build_info: a build-info
        config: `forge config --json`

    Returns:
        Optional[str]: the differing setting, or None
    """
    settings = build_info["input"]["settings"]
    optimizer = settings.get("optimizer", {})
    solc = config.get("solc")
    recorded = {
        "solc": build_info.get("solcVersion"),
        "optimizer": optimizer.get("enabled", False),
        "via_ir": settings.get("viaIR", False),
        "libraries": settings.get("libraries", {}),
    }
    expected = {
        # A path (or an auto-detected version) cannot be compared with the recorded version
        "solc": solc if isinstance(solc, str) and "/" not in solc else recorded["solc"],
        "optimizer": bool(config.get("optimizer")),
        "via_ir": bool(config.get("via_ir")),
        "libraries": _libraries(config.get("libraries") or []),
    }
    if "runs" in optimizer:
        recorded["optimizer_runs"] = optimizer["runs"]
        expected["optimizer_runs"] = config.get("optimizer_runs")
    if config.get("evm_version"):
        recorded["evm_version"] = settings.get("evmVersion")
        expected["evm_version"] = config["evm_version"].lower()
    if build_info["input"]["language"] == "Solidity":
        recorded["remappings"] = sorted(settings.get("remappings", []))
        expected["remappings"] = sorted(
            _normalized_remapping(remapping) for remapping in config.get("remappings") or []
        )
    for key, value in recorded.items():
        if value != expected[key]:
            return f"{key} is {value!r}, forge is configured with {expected[key]!r}"

    selection = settings.get("outputSelection", {}).get("*", {})
    missing = REQUIRED_CONTRACT_OUTPUT - set(selection.get("*", []))
    if "ast" not in selection.get("", []):
        missing.add("ast")
    if missing:
        return f"the output selection lacks {', '.join(sorted(missing))}"
    return None


def _sources_mismatch(project_root: Path, path: Path, build_info: dict[str, Any]) -> str | None:
    """The first compiled source that is not the file on disk

    Source names are forge's resolved paths (remappings and libraries applied), relative to the
    project root. The embedded content of each source must be the file. Solc may also read a
    source from disk without forge embedding it: a remapped relative import
    (foundry-rs/foundry#18672). With no recorded content, such a file must at least not have
    been modified after the build-info was written.

    Args:
        project_root: Foundry project root
        path: the build-info file
        build_info: a build-info

    Returns:
        Optional[str]: the differing source, or None
    """
    embedded = build_info["input"]["sources"]
    for source, info in embedded.items():
        content = info.get("content")
        if content is None:
            return f"{source} has no embedded content"
        try:
            on_disk = Path(project_root, source).read_bytes()
        except OSError:
            return f"{source} is not on disk"
        if on_disk != content.encode("utf8"):
            return f"{source} changed since it was compiled"

    written = path.stat().st_mtime
    for source in build_info.get("output", {}).get("sources", {}):
        if source in embedded:
            continue
        try:
            modified = Path(project_root, source).stat().st_mtime
        except OSError:
            return f"{source} is not on disk"
        if modified > written:
            return f"{source}, which solc read from disk, changed after the build"
    return None


def root_sources(project_root: Path, roots: list[str], skip_globs: list[str]) -> set[str]:
    """The Solidity and Yul files a build compiles as roots

    Args:
        project_root: Foundry project root
        roots: directories or files, relative to the root
        skip_globs: `skip` globs of forge's configuration

    Returns:
        set[str]: paths relative to the root
    """
    files: set[str] = set()
    for root in roots:
        path = Path(project_root, root)
        candidates = [path] if path.is_file() else [*path.rglob("*.sol"), *path.rglob("*.yul")]
        files.update(candidate.relative_to(project_root).as_posix() for candidate in candidates)
    return {path for path in files if not is_skipped(path, skip_globs)}


def changed_build_reason(
    project_root: Path,
    config: dict[str, Any],
    build_infos: list[tuple[Path, dict[str, Any]]],
    roots: set[str],
) -> str | None:
    """Why the build-infos are not a build of the current sources and settings, if they are not

    Args:
        project_root: Foundry project root
        config: `forge config --json`
        build_infos: (path, build-info) pairs
        roots: files the build compiles as roots, relative to the root

    Returns:
        Optional[str]: the reason, or None if the build-infos can be reused
    """
    compiled: set[str] = set()
    for path, build_info in build_infos:
        reason = _settings_mismatch(build_info, config) or _sources_mismatch(
            project_root, path, build_info
        )
        if reason is not None:
            return f"{path.name}: {reason}"
        compiled.update(build_info["input"]["sources"])
    missing = sorted(roots - compiled)
    if missing:
        return f"{missing[0]} is in no build-info"
    return None
