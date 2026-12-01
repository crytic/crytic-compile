"""
Foundry platform
"""

import json
import logging
import re
import subprocess
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from crytic_compile.platform.abstract_platform import AbstractPlatform, PlatformConfig
from crytic_compile.platform.foundry_ast import UnsupportedProject, compile_asts
from crytic_compile.platform.foundry_reuse import (
    changed_build_reason,
    load_build_infos,
    root_sources,
)
from crytic_compile.platform.hardhat import hardhat_like_parsing, parse_build_info
from crytic_compile.platform.types import Type
from crytic_compile.utils.subprocess import run

# Handle cycle
if TYPE_CHECKING:
    from crytic_compile import CryticCompile

T = TypeVar("T")

LOGGER = logging.getLogger("CryticCompile")


def _get_forge_version() -> tuple[int, int, int] | None:
    """Get forge version as tuple, or None if unable to parse.

    Returns:
        Version tuple (major, minor, patch) or None if detection fails.
    """
    try:
        result = subprocess.run(
            ["forge", "--version"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        versions = re.findall(r"\d+\.\d+\.\d+", result.stdout)
        if versions:
            parts = versions[0].split(".")
            return (int(parts[0]), int(parts[1]), int(parts[2]))
    except Exception:  # noqa: BLE001
        pass
    return None


def _build_ids_by_group(cache_files: dict) -> dict[tuple[str, str, str], set[str]]:
    """Build ids of the artifacts in forge's cache, per language, compiler version and profile

    Forge compiles each language (Solidity, Yul, Vyper), compiler version and profile in a
    separate job with its own build-info.

    Args:
        cache_files: "files" of forge's solidity-files-cache.json

    Returns:
        dict: (file extension, version, profile) -> build ids
    """
    groups: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    for source, entry in cache_files.items():
        language = Path(source).suffix
        for versions in entry.get("artifacts", {}).values():
            for version, profiles in versions.items():
                for profile, artifact in profiles.items():
                    groups[(language, version, profile)].add(artifact["build_id"])
    return groups


def _files_not_imported(cache_files: dict, is_root: Callable[[str], bool]) -> list[str]:
    """Cached files that a build of the root files would not compile

    A build compiles its roots and what they import, so, for instance, a test is in the cache
    of a build that skips tests only when an earlier build included the tests.

    Args:
        cache_files: "files" of forge's solidity-files-cache.json
        is_root: whether the build compiles a cached file as a root

    Returns:
        list[str]: the files no root imports, sorted
    """
    reachable = {source for source in cache_files if is_root(source)}
    pending = list(reachable)
    while pending:
        for imported in cache_files.get(pending.pop(), {}).get("imports", []):
            if imported not in reachable:
                reachable.add(imported)
                pending.append(imported)
    return sorted(set(cache_files) - reachable)


def stale_build_info_reason(
    project_root: Path,
    config: PlatformConfig,
    build_directory: Path,
    is_root: Callable[[str], bool],
) -> str | None:
    """Why the build-info on disk does not describe exactly one current build, if it does not

    Forge keeps the build-info of every build that still owns an artifact: an incremental build
    adds a partial build-info next to the previous one, and a build that skips tests reuses a
    build-info that includes them.

    Args:
        project_root: Foundry project root
        config: forge configuration
        build_directory: build-info directory
        is_root: whether the build compiles a cached file (relative to the root) as a root

    Returns:
        Optional[str]: the reason, or None if the build-info can be used as is
    """
    cache_file = Path(project_root, config.cache_path, "solidity-files-cache.json")
    if not config.cache or not cache_file.is_file():
        return "forge's cache is disabled or missing"
    try:
        with open(cache_file, encoding="utf8") as file_desc:
            cache = json.load(file_desc)
        groups = _build_ids_by_group(cache["files"])
        builds = set(cache["builds"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        return f"cannot read {cache_file}: {error!r}"

    on_disk = {path.stem for path in build_directory.glob("*.json")}
    if on_disk != builds:
        return f"{build_directory} does not hold exactly the builds of {cache_file}"
    overlapping = sorted(
        f"{language} {version}/{profile}"
        for (language, version, profile), ids in groups.items()
        if len(ids) > 1
    )
    if overlapping:
        return f"several partial builds for {', '.join(overlapping)}"
    if builds != set().union(*groups.values()):
        return "a cached build owns no artifact (a partial build of files without contracts?)"
    extra = _files_not_imported(cache["files"], is_root)
    if extra:
        return f"the cached build compiled files this build does not select, such as {extra[0]}"
    return None


class Foundry(AbstractPlatform):
    """
    Foundry platform
    """

    NAME = "Foundry"
    PROJECT_URL = "https://github.com/foundry-rs/foundry"
    TYPE = Type.FOUNDRY

    def __init__(self, target: str, **_kwargs: str):
        super().__init__(target, **_kwargs)

        project_root = Foundry.locate_project_root(target)
        # if we are initializing this, it is indeed a foundry project and thus has a root path
        assert project_root is not None
        self._project_root: Path = project_root
        self._config: PlatformConfig | None = None
        self._config_json: dict[str, Any] = {}

    def _get_config(self) -> PlatformConfig | None:
        """Get cached platform config, loading it if needed."""
        if self._config is None:
            self._config_json = self._forge_config_json(self._project_root)
            self._config = self._platform_config(self._config_json)
        return self._config

    def compile(self, crytic_compile: "CryticCompile", **kwargs: str) -> None:
        """Compile

        Args:
            crytic_compile (CryticCompile): CryticCompile object to populate
            **kwargs: optional arguments. Used: "foundry_ignore_compile", "foundry_out_directory",
                "foundry_build_info_directory", "foundry_deny", "foundry_compile_all",
                "foundry_force", "foundry_ast_only"

        """

        ignore_compile = kwargs.get("foundry_ignore_compile", False) or kwargs.get(
            "ignore_compile", False
        )

        foundry_config = None

        if ignore_compile:
            LOGGER.info(
                "--ignore-compile used, if something goes wrong, consider removing the ignore compile flag"
            )
        else:
            foundry_config = self._get_config()

        if foundry_config is not None and kwargs.get("foundry_ast_only", False):
            build_infos = self._compile_asts(foundry_config, kwargs)
            if build_infos is not None:
                for build_info in build_infos:
                    version = build_info["solcVersion"]
                    parse_build_info(
                        crytic_compile,
                        f"ast-only-{version}",
                        build_info,
                        build_info["output"],
                        Path(f"solc {version} output"),
                        str(self._target),
                        str(self._project_root),
                    )
                return

        build_directory = self._build_directory(foundry_config, kwargs)
        reused = None
        if foundry_config is not None:
            reused = self._build(foundry_config, build_directory, kwargs)

        if reused is None:
            hardhat_like_parsing(
                crytic_compile, str(self._target), build_directory, str(self._project_root)
            )
            return
        for path, build_info in reused:
            parse_build_info(
                crytic_compile,
                path.stem,
                build_info,
                build_info["output"],
                path,
                str(self._target),
                str(self._project_root),
            )

    def _compile_asts(self, foundry_config: PlatformConfig, kwargs: dict) -> list[dict] | None:
        """Compile only the ASTs, ABIs and NatSpec by running solc as forge would

        Args:
            foundry_config: forge configuration
            kwargs: crytic-compile options

        Returns:
            Optional[list[dict]]: one build-info per solc job, or None to fall back to forge build
        """
        if self._project_root.samefile(self._target):
            source_dirs = [foundry_config.src_path]
            if kwargs.get("foundry_compile_all", False):
                source_dirs += [foundry_config.tests_path, foundry_config.scripts_path]
        else:
            source_dirs = [str(Path(self._target).resolve().relative_to(self._project_root))]
        try:
            return compile_asts(
                self._project_root,
                self._config_json,
                source_dirs,
                self._config_json.get("skip") or [],
            )
        except UnsupportedProject as error:
            LOGGER.info("AST-only compilation unsupported (%s); running forge build", error)
            return None

    def _build_directory(self, foundry_config: PlatformConfig | None, kwargs: dict) -> Path:
        """Return the build-info directory: CLI override > forge config > <out>/build-info

        Args:
            foundry_config: forge configuration, None if forge does not run
            kwargs: crytic-compile options

        Returns:
            Path: the build-info directory
        """
        build_info_override = kwargs.get("foundry_build_info_directory", None)
        if build_info_override:
            return Path(self._project_root, build_info_override)
        if foundry_config and foundry_config.build_info_path:
            return Path(self._project_root, foundry_config.build_info_path)
        out_directory_detected = foundry_config.out_path if foundry_config else "out"
        out_directory = kwargs.get("foundry_out_directory", None) or out_directory_detected
        return Path(self._project_root, out_directory, "build-info")

    def _build(
        self, foundry_config: PlatformConfig, build_directory: Path, kwargs: dict
    ) -> list[tuple[Path, dict[str, Any]]] | None:
        """Run forge build, reusing forge's cache only when its build-info is verified current

        The build-info is reused when it is one complete build per language, compiler version
        and profile, of exactly the files this build selects, when every source it embeds is
        the file on disk, and when its compiler settings are forge's configuration (see
        foundry_reuse for the forge invalidation bugs this guards against). Otherwise, and
        with --foundry-force, forge rebuilds from scratch (--force clears the cache and the
        artifacts, build-info included).

        Args:
            foundry_config: forge configuration
            build_directory: build-info directory
            kwargs: crytic-compile options

        Returns:
            Optional[list]: the verified (path, build-info) pairs, or None after a forced build
        """
        command = ["forge", "build", "--build-info"]

        deny_level = kwargs.get("foundry_deny")
        if deny_level is None:
            forge_version = _get_forge_version()
            if forge_version and forge_version >= (1, 4, 0):
                deny_level = "never"
        if deny_level:
            command.extend(["--deny", deny_level])

        roots, is_root = self._roots(foundry_config, kwargs)
        if not self._project_root.samefile(self._target):
            command += roots
        elif not kwargs.get("foundry_compile_all", False):
            skipped_dirs = [foundry_config.tests_path, foundry_config.scripts_path]
            command += ["--skip"] + [f"./{directory}/**" for directory in skipped_dirs]

        if not kwargs.get("foundry_force", False):
            self._run_forge(command)
            reason = stale_build_info_reason(
                self._project_root, foundry_config, build_directory, is_root
            )
            if reason is None:
                build_infos = load_build_infos(build_directory)
                sources = root_sources(
                    self._project_root, roots, self._config_json.get("skip") or []
                )
                reason = changed_build_reason(
                    self._project_root, self._config_json, build_infos, sources
                )
                if reason is None:
                    LOGGER.info("Using forge's cached build-info: sources and settings verified")
                    return build_infos
            LOGGER.info("Rebuilding with --force: %s", reason)
        self._run_forge(command + ["--force"])
        return None

    def _roots(
        self, foundry_config: PlatformConfig, kwargs: dict
    ) -> tuple[list[str], Callable[[str], bool]]:
        """What the build compiles as roots: the target file, or the source directories

        Args:
            foundry_config: forge configuration
            kwargs: crytic-compile options

        Returns:
            tuple: the root files or directories relative to the project root, and whether a
            cached file is a root (libraries and skipped directories are not)
        """
        if not self._project_root.samefile(self._target):
            target = Path(self._target).resolve().relative_to(self._project_root).as_posix()
            return [target], lambda source: source == target
        roots = [foundry_config.src_path]
        not_roots = list(foundry_config.libs_path)
        if kwargs.get("foundry_compile_all", False):
            roots += [foundry_config.tests_path, foundry_config.scripts_path]
        else:
            not_roots += [foundry_config.tests_path, foundry_config.scripts_path]
        return (
            roots,
            lambda source: (
                not any(Path(source).is_relative_to(directory) for directory in not_roots)
            ),
        )

    def _run_forge(self, command: list[str]) -> None:
        """Run a forge command in the project root

        Args:
            command: the command
        """
        run(
            command,
            cwd=self._project_root,
            extra_env={"FOUNDRY_DYNAMIC_TEST_LINKING": "false"},
        )

    def clean(self, **kwargs: str) -> None:
        """Nothing to do: the build reuses forge's cache only when it is consistent, and
        rebuilds with --force otherwise, so cleaning up front would only discard the cache.

        Args:
            **kwargs: optional arguments.
        """

    @staticmethod
    def locate_project_root(file_or_dir: str) -> Path | None:
        """Determine the project root (if the target is a Foundry project)

        Foundry projects are detected through the presence of their
        configuration file. See the following for reference:

        https://github.com/foundry-rs/foundry/blob/6983a938580a1eb25d9dbd61eb8cad8cd137a86d/crates/config/README.md#foundrytoml

        Args:
            file_or_dir (str): path to the target

        Returns:
            Optional[Path]: path to the project root, if found
        """

        target = Path(file_or_dir).resolve()

        # if the target is a directory, see if it has a foundry config
        if target.is_dir() and (target / "foundry.toml").is_file():
            return target

        # if the target is a file, it might be a specific contract
        # within a foundry project. Look in parent directories for a
        # config file
        for p in target.parents:
            if (p / "foundry.toml").is_file():
                return p

        return None

    @staticmethod
    def is_supported(target: str, **kwargs: str) -> bool:
        """Check if the target is a foundry project

        Args:
            target (str): path to the target
            **kwargs: optional arguments. Used: "foundry_ignore"

        Returns:
            bool: True if the target is a foundry project
        """
        if kwargs.get("foundry_ignore", False):
            return False

        return Foundry.locate_project_root(target) is not None

    @staticmethod
    def config(working_dir: str | Path) -> PlatformConfig | None:
        """Return configuration data that should be passed to solc, such as remappings.

        Args:
            working_dir (str): path to the working_dir

        Returns:
            Optional[PlatformConfig]: Platform configuration data such as optimization, remappings...
        """
        return Foundry._platform_config(Foundry._forge_config_json(working_dir))

    @staticmethod
    def _forge_config_json(working_dir: str | Path) -> dict[str, Any]:
        """Run `forge config --json`

        Args:
            working_dir: path to the working_dir

        Returns:
            dict: forge's configuration
        """
        LOGGER.info("'forge config --json' running")
        return json.loads(
            subprocess.run(
                ["forge", "config", "--json"], cwd=working_dir, stdout=subprocess.PIPE, check=True
            ).stdout
        )

    @staticmethod
    def _platform_config(json_config: Any) -> PlatformConfig:
        """Extract the platform configuration from forge's configuration

        Args:
            json_config: `forge config --json`

        Returns:
            PlatformConfig: Platform configuration data such as optimization, remappings...
        """
        result = PlatformConfig()

        # Solc configurations
        result.solc_version = json_config.get("solc")
        result.via_ir = json_config.get("via_ir")
        result.allow_paths = json_config.get("allow_paths")
        result.offline = json_config.get("offline")
        result.evm_version = json_config.get("evm_version")
        result.optimizer = json_config.get("optimizer")
        result.optimizer_runs = json_config.get("optimizer_runs")
        result.remappings = json_config.get("remappings")

        # Foundry project configurations
        result.src_path = json_config.get("src")
        result.tests_path = json_config.get("test")
        result.libs_path = json_config.get("libs")
        result.scripts_path = json_config.get("script")
        result.out_path = json_config.get("out")
        result.build_info_path = json_config.get("build_info_path")
        result.cache = json_config.get("cache", True)
        result.cache_path = json_config.get("cache_path", "cache")

        return result

    def is_dependency(self, path: str) -> bool:
        """Check if the path is a dependency

        Args:
            path (str): path to the target

        Returns:
            bool: True if the target is a dependency
        """
        if path in self._cached_dependencies:
            return self._cached_dependencies[path]
        path_parts = Path(path).parts
        config = self._get_config()
        libs_path = (config.libs_path if config else None) or []
        ret = (
            "lib" in path_parts
            or "node_modules" in path_parts
            or any(lib in path_parts for lib in libs_path)
        )
        self._cached_dependencies[path] = ret
        return ret

    def _guessed_tests(self) -> list[str]:
        """Guess the potential unit tests commands

        Returns:
            List[str]: The guessed unit tests commands
        """
        return ["forge test"]
