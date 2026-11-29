"""
AST-only compilation of a Foundry project, running solc directly

Forge has no option to stop after analysis (foundry-rs/foundry#7212), and code generation is most
of a build: selecting only the AST, the ABI and the NatSpec is about 4.5x faster on OpenZeppelin,
13x with via-IR. This module reproduces what `forge build` hands solc (sources, remappings,
compiler version and EVM version per job) from `forge config --json` and
`forge compiler resolve --json`, and runs solc with that output selection.

Anything it does not reproduce raises UnsupportedProject, and the caller falls back to forge.
"""

import fnmatch
import json
import logging
import os
import subprocess
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger("CryticCompile")

AST_ONLY_OUTPUT_SELECTION = {"*": {"": ["ast"], "*": ["abi", "userdoc", "devdoc"]}}


class UnsupportedProject(Exception):
    """The project needs something only forge build does"""


def _unsupported_settings(config: dict[str, Any]) -> list[str]:
    """Settings that make forge split or transform the compilation in ways not reproduced here

    Args:
        config: `forge config --json`

    Returns:
        list[str]: names of the settings in use
    """
    reasons = [
        key
        for key in ("compilation_restrictions", "additional_compiler_profiles")
        if config.get(key)
    ]
    if Path(config.get("src") or ".") == Path("."):
        reasons.append("src at the project root")
    return reasons


def _is_skipped(path: str, globs: list[str]) -> bool:
    """Whether forge's skip globs (`skip` in foundry.toml, --skip) match a source path

    Forge matches globs whose `*` also matches `/`, as fnmatch does.

    Args:
        path: source path, relative to the project root
        globs: skip globs

    Returns:
        bool: True if a glob matches
    """
    return any(fnmatch.fnmatchcase(path, glob.removeprefix("./")) for glob in globs)


def _solc_binary(version: str, config: dict[str, Any]) -> Path:
    """The solc binary forge uses for a version: `solc` from the config if it is a path,
    otherwise the one svm installed (~/.svm, or the platform's data directory)

    Args:
        version: solc version
        config: `forge config --json`

    Raises:
        UnsupportedProject: if the binary is not installed

    Returns:
        Path: solc binary
    """
    configured = config.get("solc")
    if isinstance(configured, str) and "/" in configured:
        candidates = [Path(configured)]
    else:
        data_home = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
        svm_dirs = [
            Path.home() / ".svm",
            data_home / "svm",
            Path.home() / "Library" / "Application Support" / "svm",
        ]
        candidates = [svm / version / f"solc-{version}" for svm in svm_dirs]
    for binary in candidates:
        if binary.is_file():
            return binary
    raise UnsupportedProject(
        f"solc {version} is not installed in {', '.join(map(str, candidates))}"
    )


def _standard_json_input(
    project_root: Path, roots: list[str], config: dict[str, Any]
) -> dict[str, Any]:
    """The standard JSON input of one job; solc reads the imports from disk

    Args:
        project_root: Foundry project root
        roots: sources to compile, relative to the project root
        config: `forge config --json`

    Returns:
        dict: standard JSON input
    """
    sources = {
        path: {"content": Path(project_root, path).read_text(encoding="utf8")} for path in roots
    }
    settings: dict[str, Any] = {
        "remappings": config.get("remappings") or [],
        "optimizer": {
            "enabled": bool(config.get("optimizer")),
            "runs": config.get("optimizer_runs") or 200,
        },
        "viaIR": bool(config.get("via_ir")),
        "outputSelection": AST_ONLY_OUTPUT_SELECTION,
    }
    # `forge compiler resolve` reports the compiler's default EVM version, not the one forge
    # builds with. Forge lowers the configured one to what the solc version supports; solc
    # rejects one it does not support, and the build falls back to forge.
    evm_version = config.get("evm_version")
    if evm_version:
        settings["evmVersion"] = evm_version.lower()
    return {"language": "Solidity", "sources": sources, "settings": settings}


def _run_solc(
    solc: Path, project_root: Path, standard_input: dict[str, Any], config: dict[str, Any]
) -> dict[str, Any]:
    """Run solc on a standard JSON input

    Args:
        solc: solc binary
        project_root: Foundry project root, solc's base path
        standard_input: standard JSON input
        config: `forge config --json`

    Raises:
        UnsupportedProject: if solc fails or reports an error

    Returns:
        dict: standard JSON output
    """
    allowed = [str(project_root)] + [
        str(Path(project_root, path)) for path in config.get("allow_paths") or []
    ]
    command = [str(solc), "--standard-json", "--base-path", str(project_root)]
    command += ["--allow-paths", ",".join(allowed)]
    for include_path in config.get("include_paths") or []:
        command += ["--include-path", str(Path(project_root, include_path))]
    LOGGER.info("'%s' running", " ".join(command))
    process = subprocess.run(
        command,
        input=json.dumps(standard_input),
        cwd=project_root,
        capture_output=True,
        text=True,
        check=False,
    )
    try:
        output = json.loads(process.stdout)
    except json.JSONDecodeError as error:
        raise UnsupportedProject(f"{solc} gave no JSON: {process.stderr.strip()}") from error
    errors = [e for e in output.get("errors", []) if e.get("severity") == "error"]
    if errors:
        message = errors[0].get("formattedMessage") or errors[0].get("message")
        raise UnsupportedProject(f"solc reported {len(errors)} error(s), first: {message}")
    return output


def _resolve(project_root: Path) -> dict[str, list[dict[str, Any]]]:
    """Run `forge compiler resolve`: the compiler jobs forge would run and their sources

    Args:
        project_root: Foundry project root

    Raises:
        UnsupportedProject: if forge fails

    Returns:
        dict: language -> [{"version", "evm_version", "paths"}]
    """
    process = subprocess.run(
        ["forge", "compiler", "resolve", "--json", "-vv"],
        cwd=project_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if process.returncode != 0:
        raise UnsupportedProject(f"forge compiler resolve failed: {process.stderr.strip()}")
    return json.loads(process.stdout)


def compile_asts(
    project_root: Path, config: dict[str, Any], source_dirs: list[str], skip_globs: list[str]
) -> list[dict[str, Any]]:
    """Compile the ASTs of a Foundry project, one Hardhat-style build-info per solc job

    Args:
        project_root: Foundry project root
        config: `forge config --json`
        source_dirs: directories whose sources forge compiles (src, and test and script unless
            skipped), relative to the root
        skip_globs: skip globs (`skip` in foundry.toml, --skip)

    Raises:
        UnsupportedProject: if the project needs forge build

    Returns:
        list[dict]: build-infos with solcVersion, input and output
    """
    unsupported = _unsupported_settings(config)
    if unsupported:
        raise UnsupportedProject(f"uses {', '.join(unsupported)}")
    jobs = _resolve(project_root)
    for language, language_jobs in jobs.items():
        if language in ("Solidity", "Yul") or not any(job.get("paths") for job in language_jobs):
            continue
        raise UnsupportedProject(f"has {language} sources")
    if jobs.get("Yul"):
        LOGGER.info("AST-only compilation leaves out the Yul sources, which have no AST")

    build_infos = []
    for job in jobs.get("Solidity", []):
        roots = [
            path
            for path in job.get("paths", [])
            if path.endswith(".sol")
            and any(Path(path).is_relative_to(directory) for directory in source_dirs)
            and not _is_skipped(path, skip_globs)
        ]
        if not roots:
            continue
        version = job["version"]
        standard_input = _standard_json_input(project_root, roots, config)
        output = _run_solc(_solc_binary(version, config), project_root, standard_input, config)
        build_infos.append({"solcVersion": version, "input": standard_input, "output": output})
    if not build_infos:
        raise UnsupportedProject("forge resolved no Solidity source to compile")
    return build_infos
