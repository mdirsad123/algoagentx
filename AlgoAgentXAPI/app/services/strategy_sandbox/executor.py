"""Parent side of the strategy sandbox: start ``runner.py`` as an isolated child process.

Isolation layers (defence in depth; the AST/import policy in dynamic_strategy_loader is
only the innermost layer and is not relied on alone):

* Separate OS process - user code never runs in the API or worker interpreter.
* Scrubbed environment - only PATH/locale/thread settings; no DATABASE_URL, REDIS_URL,
  SECRET_KEY, broker or payment credentials. ``python -I`` also ignores PYTHON* vars
  and the user site directory; ``-B`` disables bytecode writes.
* Empty throw-away working directory, removed afterwards.
* POSIX hard resource limits (RLIMIT_AS memory, RLIMIT_CPU, RLIMIT_FSIZE, RLIMIT_NOFILE,
  RLIMIT_CORE) set by the runner as its first action, before numpy or any user code is
  loaded (hard == soft, so they cannot be raised again); its own session/process group;
  and a wall-clock timeout that kills the whole group.
* If the parent runs as root, the child drops to an unprivileged uid/gid (nobody).
* Network: production runs verification in a dedicated container attached only to an
  internal Docker network (see docker-compose ``strategy_verify_worker``).

On non-POSIX hosts (local Windows development) rlimits are unavailable. That is allowed
only when STRATEGY_SANDBOX_REQUIRE_RLIMITS is false (the default off POSIX); results then
report ``isolation.rlimits = false``.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .seccomp import make_process_non_dumpable

RUNNER_PATH = Path(__file__).resolve().with_name("runner.py")
IS_POSIX = os.name == "posix"
MAX_RESPONSE_BYTES = 256 * 1024 * 1024


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, default)))
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class SandboxLimits:
    timeout_s: int
    cpu_s: int
    memory_mb: int


def verification_limits() -> SandboxLimits:
    return SandboxLimits(
        timeout_s=_env_int("STRATEGY_VERIFY_TIMEOUT_SECONDS", 120),
        cpu_s=_env_int("STRATEGY_VERIFY_CPU_SECONDS", 90),
        memory_mb=_env_int("STRATEGY_SANDBOX_MEMORY_MB", 1024),
    )


def backtest_limits() -> SandboxLimits:
    return SandboxLimits(
        timeout_s=_env_int("STRATEGY_BACKTEST_SANDBOX_TIMEOUT_SECONDS", 1800),
        cpu_s=_env_int("STRATEGY_BACKTEST_SANDBOX_CPU_SECONDS", 1800),
        memory_mb=_env_int("STRATEGY_BACKTEST_SANDBOX_MEMORY_MB", 1024),
    )


def _require_rlimits() -> bool:
    raw = os.getenv("STRATEGY_SANDBOX_REQUIRE_RLIMITS")
    if raw is None:
        return IS_POSIX
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _require_seccomp() -> bool:
    """Kernel syscall filter (no network/exec) is mandatory wherever rlimits are."""
    raw = os.getenv("STRATEGY_SANDBOX_REQUIRE_SECCOMP")
    if raw is None:
        return _require_rlimits() and sys.platform.startswith("linux")
    return raw.strip().lower() in {"1", "true", "yes", "on"}


class SandboxUnavailableError(RuntimeError):
    """The host cannot provide the required isolation; nothing was executed."""


def _child_env(workdir: str) -> dict[str, str]:
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin" if IS_POSIX else os.environ.get("PATH", ""),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "HOME": workdir,
        "TMPDIR": workdir,
        "PYTHONHASHSEED": "0",
        "PYTHONDONTWRITEBYTECODE": "1",
        # One BLAS/OpenMP thread keeps memory predictable under RLIMIT_AS.
        "OMP_NUM_THREADS": "1",
        "OPENBLAS_NUM_THREADS": "1",
        "MKL_NUM_THREADS": "1",
        "NUMEXPR_NUM_THREADS": "1",
    }
    if not IS_POSIX:
        # The Windows CRT needs these to start an interpreter; they hold no secrets.
        for key in ("SYSTEMROOT", "SystemRoot", "WINDIR", "TEMP", "TMP"):
            if os.environ.get(key):
                env[key] = os.environ[key] if key not in ("TEMP", "TMP") else workdir
    return env


def isolation_report(limits: SandboxLimits) -> dict[str, Any]:
    return {
        "process": True,
        "env_scrubbed": True,
        "rlimits": IS_POSIX,
        "uid_dropped": bool(IS_POSIX and os.getuid() == 0),
        "syscall_filter": _require_seccomp(),
        "timeout_s": limits.timeout_s,
        "cpu_s": limits.cpu_s,
        "memory_mb": limits.memory_mb,
    }


def run_sandbox(request: dict[str, Any], limits: SandboxLimits) -> dict[str, Any]:
    """Run one sandbox request synchronously. Always returns a dict with ``ok``.

    Raises SandboxUnavailableError only when required isolation is unavailable.
    """
    if _require_rlimits() and not IS_POSIX:
        raise SandboxUnavailableError("Resource-limited sandbox is required but unavailable on this host.")

    payload = json.dumps(request, separators=(",", ":")).encode("utf-8")
    workdir = tempfile.mkdtemp(prefix="aax_sbx_")
    if IS_POSIX:
        os.chmod(workdir, 0o777 if os.getuid() == 0 else 0o700)
    started = time.monotonic()
    kwargs: dict[str, Any] = {
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "cwd": workdir,
        "env": _child_env(workdir),
        "close_fds": True,
    }
    if IS_POSIX:
        # The child runs as this process's OS user: make this process non-dumpable so
        # the child cannot read our environment (secrets) or memory through /proc.
        make_process_non_dumpable()
        # No preexec_fn (unsafe in threaded parents). The runner applies its own
        # hard rlimits before importing numpy or loading any user code.
        kwargs["start_new_session"] = True
        if os.getuid() == 0:
            kwargs.update(user=65534, group=65534, extra_groups=[])
    else:
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)

    try:
        command = [sys.executable, "-I", "-B", str(RUNNER_PATH), "--memory-mb", str(limits.memory_mb), "--cpu-s", str(limits.cpu_s),
                   "--require-seccomp", "1" if _require_seccomp() else "0"]
        proc = subprocess.Popen(command, **kwargs)
        try:
            stdout, stderr = proc.communicate(payload, timeout=limits.timeout_s)
        except subprocess.TimeoutExpired:
            _kill(proc)
            proc.communicate()
            return {"ok": False, "error": f"Strategy exceeded the {limits.timeout_s}s time limit.", "code": "timeout"}
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    elapsed = round(time.monotonic() - started, 3)
    if proc.returncode != 0 or not stdout:
        return {"ok": False, "error": _describe_exit(proc.returncode, limits), "code": "crashed", "elapsed_s": elapsed,
                "stderr_tail": (stderr or b"")[-2000:].decode("utf-8", "replace")}
    if len(stdout) > MAX_RESPONSE_BYTES:
        return {"ok": False, "error": "Sandbox response too large.", "code": "response_too_large"}
    try:
        response = json.loads(stdout)
    except ValueError:
        return {"ok": False, "error": "Sandbox returned an invalid response.", "code": "invalid_response"}
    if not isinstance(response, dict):
        return {"ok": False, "error": "Sandbox returned an invalid response.", "code": "invalid_response"}
    response.setdefault("elapsed_s", elapsed)
    return response


def _kill(proc: subprocess.Popen) -> None:
    try:
        if IS_POSIX:
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass


def _describe_exit(returncode: int | None, limits: SandboxLimits) -> str:
    if IS_POSIX and returncode is not None and returncode < 0:
        sig = -returncode
        if sig == getattr(signal, "SIGXCPU", -1):
            return f"Strategy exceeded the {limits.cpu_s}s CPU time limit."
        if sig == signal.SIGKILL:
            return "Strategy was killed (CPU or memory limit exceeded)."
        if sig == signal.SIGSEGV:
            return f"Strategy crashed (likely exceeded the {limits.memory_mb} MB memory limit)."
        return f"Strategy process terminated by signal {sig}."
    return "Strategy sandbox process failed to start or exited unexpectedly."
