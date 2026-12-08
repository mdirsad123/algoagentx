"""Kernel-level syscall filter for the strategy sandbox child (Phase F).

Python-level restrictions on untrusted strategy code are bypassable (ctypes,
importlib tricks), so the child installs a seccomp-BPF filter on itself right
before user code loads. After that, for this process and anything it forks:

  * socket()          -> EPERM   (no network: no Postgres, Redis, Celery broker
                                   or internet access, whatever the container's
                                   network allows)
  * execve/execveat   -> EPERM   (no shelling out to curl, sh, python, ...)
  * io_uring_setup    -> EPERM   (io_uring can create sockets and bypass the above)
  * x32 ABI syscalls  -> EPERM   (x86_64 only; closes the classic seccomp bypass)
  * a foreign syscall architecture -> process killed

Everything numpy/pandas need (memory, files in the private temp dir, threads)
stays allowed. PR_SET_NO_NEW_PRIVS is set first, which is what lets an
unprivileged process install a filter. Filters cannot be removed once installed.

Pure ctypes, no third-party dependency. Linux x86_64 and aarch64 only.
"""
from __future__ import annotations

import ctypes
import errno
import platform
import struct
import sys

PR_SET_NO_NEW_PRIVS = 38
PR_SET_SECCOMP = 22
SECCOMP_MODE_FILTER = 2

SECCOMP_RET_KILL_PROCESS = 0x80000000
SECCOMP_RET_ERRNO = 0x00050000
SECCOMP_RET_ALLOW = 0x7FFF0000

BPF_LD_W_ABS = 0x20
BPF_JEQ_K = 0x15
BPF_JGE_K = 0x35
BPF_RET_K = 0x06

X32_SYSCALL_BIT = 0x40000000

# arch audit id, socket, execve, execveat, io_uring_setup
_ARCHES = {
    "x86_64": (0xC000003E, 41, 59, 322, 425),
    "amd64": (0xC000003E, 41, 59, 322, 425),
    "aarch64": (0xC00000B7, 198, 221, 281, 425),
    "arm64": (0xC00000B7, 198, 221, 281, 425),
}


class SeccompUnavailable(RuntimeError):
    pass


def _insn(code: int, jt: int, jf: int, k: int) -> bytes:
    return struct.pack("=HBBI", code, jt, jf, k & 0xFFFFFFFF)


def build_filter(machine: str | None = None) -> bytes:
    machine = (machine or platform.machine() or "").lower()
    if machine not in _ARCHES:
        raise SeccompUnavailable(f"Unsupported architecture for the sandbox syscall filter: {machine!r}")
    arch, nr_socket, nr_execve, nr_execveat, nr_io_uring = _ARCHES[machine]
    deny = SECCOMP_RET_ERRNO | errno.EPERM
    program = [
        _insn(BPF_LD_W_ABS, 0, 0, 4),                 # 0: A = seccomp_data.arch
        _insn(BPF_JEQ_K, 0, 8, arch),                 # 1: arch mismatch -> 10 (kill)
        _insn(BPF_LD_W_ABS, 0, 0, 0),                 # 2: A = seccomp_data.nr
        _insn(BPF_JGE_K, 5, 0, X32_SYSCALL_BIT),      # 3: x32 ABI -> 9 (deny)
        _insn(BPF_JEQ_K, 4, 0, nr_socket),            # 4: socket -> 9
        _insn(BPF_JEQ_K, 3, 0, nr_execve),            # 5: execve -> 9
        _insn(BPF_JEQ_K, 2, 0, nr_execveat),          # 6: execveat -> 9
        _insn(BPF_JEQ_K, 1, 0, nr_io_uring),          # 7: io_uring_setup -> 9
        _insn(BPF_RET_K, 0, 0, SECCOMP_RET_ALLOW),    # 8
        _insn(BPF_RET_K, 0, 0, deny),                 # 9
        _insn(BPF_RET_K, 0, 0, SECCOMP_RET_KILL_PROCESS),  # 10
    ]
    return b"".join(program)


class _SockFprog(ctypes.Structure):
    _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_void_p)]


def install() -> None:
    """Install the filter on the calling process. Raises SeccompUnavailable on failure."""
    if not sys.platform.startswith("linux"):
        raise SeccompUnavailable("seccomp is only available on Linux")
    program = build_filter()
    try:
        libc = ctypes.CDLL(None, use_errno=True)
    except OSError as exc:  # pragma: no cover - libc always present on Linux
        raise SeccompUnavailable(f"libc unavailable: {exc}") from exc
    prctl = libc.prctl
    prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
    prctl.restype = ctypes.c_int

    if prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        raise SeccompUnavailable(f"PR_SET_NO_NEW_PRIVS failed: errno {ctypes.get_errno()}")
    buffer = ctypes.create_string_buffer(program, len(program))
    fprog = _SockFprog(len(program) // 8, ctypes.cast(buffer, ctypes.c_void_p))
    if prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, ctypes.addressof(fprog), 0, 0) != 0:
        raise SeccompUnavailable(f"PR_SET_SECCOMP failed: errno {ctypes.get_errno()}")


def make_process_non_dumpable() -> bool:
    """PR_SET_DUMPABLE=0 on the calling (parent/worker) process.

    The kernel then makes /proc/<pid>/environ, /mem, /maps etc. root-owned and refuses
    ptrace from same-uid processes, so a sandbox child running as the same OS user
    cannot read the worker's secrets out of its environment or memory. Forked
    children inherit the flag. Returns False when unsupported (non-Linux).
    """
    if not sys.platform.startswith("linux"):
        return False
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        PR_SET_DUMPABLE = 4
        return libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) == 0
    except Exception:
        return False
