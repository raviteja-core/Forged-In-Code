import functools
import os
import shutil
import subprocess
import sys

from forgerun_contracts.enums import Language
from pydantic import BaseModel, Field

# Sanitized environment isolating untrusted compilation and execution from host secrets.
SAFE_SUBPROCESS_ENV = {
    "PATH": os.environ.get(
        "PATH", "/usr/local/cargo/bin:/opt/java/openjdk/bin:/usr/local/bin:/usr/bin:/bin"
    ),
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
    "HOME": "/tmp",
    "RUST_BACKTRACE": "0",
}

UNSHARE_BIN = shutil.which("unshare")
SETPRIV_BIN = shutil.which("setpriv")
_UNSHARE_MAP_NOBODY_SUPPORTED: bool | None = None


def _supports_unshare_map_nobody() -> bool:
    """Checks once whether `unshare --map-user=65534 --map-group=65534 -n` is supported."""
    global _UNSHARE_MAP_NOBODY_SUPPORTED
    if _UNSHARE_MAP_NOBODY_SUPPORTED is not None:
        return _UNSHARE_MAP_NOBODY_SUPPORTED
    if not UNSHARE_BIN:
        _UNSHARE_MAP_NOBODY_SUPPORTED = False
        return False
    try:
        probe = subprocess.run(
            [UNSHARE_BIN, "--map-user=65534", "--map-group=65534", "-n", "--", "true"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
            check=False,
        )
        _UNSHARE_MAP_NOBODY_SUPPORTED = probe.returncode == 0
    except Exception:
        _UNSHARE_MAP_NOBODY_SUPPORTED = False
    return _UNSHARE_MAP_NOBODY_SUPPORTED


def wrap_with_sandbox(cmd: list[str]) -> list[str]:
    """Wraps untrusted compilation/execution with unprivileged user+net namespace isolation.

    Never uses `unshare -r -n` because `-r` maps the caller to UID 0 with full capabilities
    inside the new user namespace, allowing raw sockets and no-op setuid(0).
    In hardened containers (`FORGERUN_DISABLE_UNSHARE=1`), container/gVisor supplies the
    namespace and network isolation and the runner still enforces `PR_SET_NO_NEW_PRIVS` +
    `PR_SET_DUMPABLE=0` + rlimits. Fails closed if host `unshare` is missing or lacks
    `--map-user=65534`.
    """
    wrapped = list(cmd)
    if SETPRIV_BIN:
        wrapped = [SETPRIV_BIN, "--no-new-privs", "--"] + wrapped

    if os.environ.get("FORGERUN_DISABLE_UNSHARE") == "1":
        return wrapped

    if not UNSHARE_BIN:
        raise RuntimeError(
            "Host `unshare` binary not found and FORGERUN_DISABLE_UNSHARE!=1. "
            "Refusing to run untrusted code without namespace isolation."
        )

    if not _supports_unshare_map_nobody():
        raise RuntimeError(
            "Host `unshare` does not support `--map-user=65534 --map-group=65534 -n`. "
            "Refusing to fall back to `unshare -r -n` (UID 0 user namespace)."
        )

    return [UNSHARE_BIN, "--map-user=65534", "--map-group=65534", "-n", "--"] + wrapped


class LanguagePolicy(BaseModel):
    """Defines compilation, runtime command, and execution boundaries for a supported language."""

    language: Language
    source_filename: str
    is_compiled: bool
    compile_cmd: list[str] = Field(default_factory=list)
    compile_timeout_sec: float = 15.0
    compile_memory_limit_mb: int = 1536
    compile_apply_rlimit_as: bool = True
    run_cmd: list[str]
    binary_filename: str | None = None
    env_vars: dict[str, str] = Field(default_factory=dict)


@functools.lru_cache(maxsize=1)
def _resolve_rustc_bin() -> str:
    """Bypasses the `rustup` proxy shim when present so compilation works under stripped env.

    `SAFE_SUBPROCESS_ENV` omits `RUSTUP_HOME`/`CARGO_HOME` and sets `HOME=/tmp`. On hosts
    where `rustc` is a symlink to `rustup` (local dev, GitHub Actions), invoking the shim
    fails to pick a toolchain. Resolving `<sysroot>/bin/rustc` executes the real compiler
    directly without leaking toolchain env vars into the subprocess.
    """
    rustc_path = shutil.which("rustc")
    if not rustc_path:
        return "rustc"
    if os.path.basename(os.path.realpath(rustc_path)) != "rustup":
        return "rustc"
    try:
        probe = subprocess.run(
            [rustc_path, "--print", "sysroot"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if probe.returncode == 0:
            sysroot = probe.stdout.strip()
            candidate = os.path.join(sysroot, "bin", "rustc")
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    except Exception:
        pass
    return "rustc"


def get_default_policy(language: Language | str) -> LanguagePolicy:
    """Returns the runtime policy manifest for the requested programming language."""
    lang_str = language.value if isinstance(language, Language) else str(language).lower()

    if lang_str == Language.PYTHON.value:
        return LanguagePolicy(
            language=Language.PYTHON,
            source_filename="solution.py",
            is_compiled=False,
            run_cmd=[sys.executable, "-u", "solution.py"],
        )
    elif lang_str == Language.CPP.value:
        return LanguagePolicy(
            language=Language.CPP,
            source_filename="solution.cpp",
            is_compiled=True,
            compile_cmd=["g++", "-O2", "-std=c++20", "solution.cpp", "-o", "solution"],
            compile_timeout_sec=15.0,
            compile_memory_limit_mb=1536,
            compile_apply_rlimit_as=True,
            run_cmd=["./solution"],
            binary_filename="solution",
        )
    elif lang_str == Language.JAVA.value:
        return LanguagePolicy(
            language=Language.JAVA,
            source_filename="Solution.java",
            is_compiled=True,
            compile_cmd=["javac", "-J-Xmx512m", "Solution.java"],
            compile_timeout_sec=15.0,
            compile_memory_limit_mb=512,
            compile_apply_rlimit_as=False,
            run_cmd=[
                "java",
                "-Xmx{memory_limit_mb}m",
                "-Xms16m",
                "-XX:MaxMetaspaceSize=64m",
                "-XX:CompressedClassSpaceSize=32m",
                "-XX:+UseSerialGC",
                "Solution",
            ],
            binary_filename="Solution.class",
        )
    elif lang_str == Language.RUST.value:
        return LanguagePolicy(
            language=Language.RUST,
            source_filename="solution.rs",
            is_compiled=True,
            compile_cmd=[_resolve_rustc_bin(), "-O", "solution.rs", "-o", "solution"],
            compile_timeout_sec=20.0,
            compile_memory_limit_mb=1536,
            compile_apply_rlimit_as=True,
            run_cmd=["./solution"],
            binary_filename="solution",
        )
    else:
        raise ValueError(f"Unsupported language: {language}")
