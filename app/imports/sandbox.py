"""Launch the isolated sandbox for imported (untrusted) code. Trusted code.

Every run is a fresh process (`python -I app/imports/sandbox_boot.py`) with:
- an empty environment: no API keys, secrets, DATABASE_URL or proxy settings
- a fresh scratch directory as cwd/HOME/TMPDIR, owned by a random unprivileged uid used only
  for this run (so concurrent runs, even of the same customer, can't see each other)
- the network blocked by seccomp (no AF_INET/AF_INET6 sockets; so no database either)
- limits on memory, CPU, processes, file size and open files, plus a wall-clock timeout that
  kills the whole process group

COGNEX_SANDBOX=strict (default) requires Linux x86-64 and starting as root; otherwise imports
fail with sandbox_unavailable. COGNEX_SANDBOX=insecure-dev skips the lockdown: local
development and tests only, never production.
"""
from __future__ import annotations

import json
import os
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.config import ROOT

BOOT = Path(__file__).resolve().with_name("sandbox_boot.py")
MAX_RESULT = 8 * 1024 * 1024


def mode() -> str:
    value = os.environ.get("COGNEX_SANDBOX", "strict").strip().lower()
    return "insecure-dev" if value == "insecure-dev" else "strict"


def _env(scratch: str) -> Dict[str, str]:
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": scratch, "TMPDIR": scratch, "TMP": scratch,
           "TEMP": scratch, "LANG": "C.UTF-8", "PYTHONHASHSEED": "0", "PYTHONDONTWRITEBYTECODE": "1",
           "PYTHONIOENCODING": "utf-8", "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1",
           "MKL_NUM_THREADS": "1", "NUMEXPR_NUM_THREADS": "1", "MPLBACKEND": "Agg",
           # WebAssembly normally reserves ~10 GB of address space per instance; under the sandbox's
           # address-space limit that fails, so use bounds checks instead (Node 22.2+).
           "NODE_OPTIONS": "--disable-wasm-trap-handler",
           "MALLOC_ARENA_MAX": "2",
           # every parallel runtime on one thread: CPU time is counted across all threads
           "NUMBA_NUM_THREADS": "1", "NUMEXPR_MAX_THREADS": "1", "VECLIB_MAXIMUM_THREADS": "1", "BLIS_NUM_THREADS": "1",
           "GOTO_NUM_THREADS": "1", "RAYON_NUM_THREADS": "1", "POLARS_MAX_THREADS": "1",
           "TF_NUM_INTRAOP_THREADS": "1", "TF_NUM_INTEROP_THREADS": "1", "JAX_NUM_THREADS": "1"}   # one 64 MB malloc arena per thread adds up fast under a memory limit
    if sys.platform == "win32":  # insecure-dev on Windows: the interpreter needs these to start
        for k in ("SYSTEMROOT", "WINDIR", "PATH"):
            if k in os.environ:
                env[k] = os.environ[k]
    return env


# Resource presets: quick calls, builds (compilers, package managers), dependency fetches.
PROFILES = {
    "call": {"memory_mb": 2048, "file_mb": 64, "open_files": 256, "processes": 64},
    "build": {"memory_mb": 6144, "file_mb": 1024, "open_files": 4096, "processes": 512},
    "fetch": {"memory_mb": 4096, "file_mb": 1024, "open_files": 4096, "processes": 256},
    "serve": {"memory_mb": 8192, "file_mb": 256, "open_files": 1024, "processes": 256},
}


def _own(paths: List[Path], uid: int) -> None:
    """chown -R (and, for root, drop group/other write) so a build's files can't be changed later."""
    for top in paths:
        for dirpath, dirnames, filenames in os.walk(top):
            for name in [dirpath, *[os.path.join(dirpath, n) for n in dirnames + filenames]]:
                try:
                    os.lchown(name, uid, uid)
                    if uid == 0 and not os.path.islink(name):
                        os.chmod(name, os.stat(name).st_mode & ~0o022)
                except OSError:
                    pass


HEAVY_MB = 4096                     # runs asking for this much memory or more take turns
_HEAVY = threading.Semaphore(1)


def run(sandbox_mode: str, payload: Dict[str, Any], *, paths: List[str], timeout: float,
        memory_mb: Optional[int] = None, cpu_seconds: Optional[int] = None, scratch_root: Optional[Path] = None,
        on_start=None, profile: str = "call", network=False,
        writable: Optional[List[Path]] = None) -> Dict[str, Any]:
    """Run runner.MODES[sandbox_mode](payload) in the sandbox (see _run). Heavy runs (large models,
    builds) go one at a time: two of them at once would compete for the container's memory."""
    if profile != "call" or (memory_mb or PROFILES[profile]["memory_mb"]) < HEAVY_MB:   # builds/fetches: not gated
        return _run(sandbox_mode, payload, paths=paths, timeout=timeout, memory_mb=memory_mb, cpu_seconds=cpu_seconds,
                    scratch_root=scratch_root, on_start=on_start, profile=profile, network=network, writable=writable)
    if not _HEAVY.acquire(timeout=max(1.0, timeout)):
        return {"ok": False, "error_type": "timeout", "code": "timeout",
                "error": "another large operation was running for the whole time limit; try again",
                "reason": "waited for another large operation to finish"}
    try:
        return _run(sandbox_mode, payload, paths=paths, timeout=timeout, memory_mb=memory_mb, cpu_seconds=cpu_seconds,
                    scratch_root=scratch_root, on_start=on_start, profile=profile, network=network, writable=writable)
    finally:
        _HEAVY.release()


def _run(sandbox_mode: str, payload: Dict[str, Any], *, paths: List[str], timeout: float,
        memory_mb: Optional[int] = None, cpu_seconds: Optional[int] = None, scratch_root: Optional[Path] = None,
        on_start=None, profile: str = "call", network=False,
        writable: Optional[List[Path]] = None) -> Dict[str, Any]:
    """Run runner.MODES[sandbox_mode](payload) in the sandbox; returns its (untrusted) result dict.

    `writable` folders are handed to the run's uid for its duration (builds) and given back to root
    afterwards, read-only for everyone else. `network` is only for the dependency-fetch step."""
    uid = random.randint(20000, 59999)
    root = Path(scratch_root or tempfile.gettempdir())
    root.mkdir(parents=True, exist_ok=True)
    scratch = tempfile.mkdtemp(prefix="sbx-", dir=root)
    strict = mode() == "strict"
    owns = strict and hasattr(os, "chown") and os.geteuid() == 0
    prof = PROFILES[profile]
    free = _container_free_mb()
    if free is not None:   # a limit above what the container has would end in the kernel's SIGKILL
        memory_mb = max(512, min(memory_mb or prof["memory_mb"], free - CONTAINER_RESERVE_MB))
    try:
        if owns:
            os.chown(scratch, uid, uid)
            os.chmod(scratch, 0o700)
            _own([Path(p) for p in writable or []], uid)
        cfg = {"mode": sandbox_mode, "payload": {**payload, "scratch": scratch}, "uid": uid, "strict": strict,
               "app_dir": str(ROOT), "paths": [str(p) for p in paths],
               "network": "serve" if network == "serve" else bool(network),
               "limits": {"memory_bytes": (memory_mb or prof["memory_mb"]) * 1024 * 1024,
                          "cpu_seconds": int(cpu_seconds or timeout + 5),
                          "file_bytes": prof["file_mb"] * 1024 * 1024,
                          "open_files": prof["open_files"], "processes": prof["processes"]}}
        out_path, err_path = Path(scratch) / ".result", Path(scratch) / ".stderr"
        with open(out_path, "wb") as out, open(err_path, "wb") as err:
            kwargs = {"start_new_session": True} if os.name == "posix" else {}
            proc = subprocess.Popen([sys.executable, "-I", str(BOOT)], stdin=subprocess.PIPE, stdout=out,
                                    stderr=err, env=_env(scratch), cwd=scratch, **kwargs)
            if on_start is not None:
                on_start()
            cap = memory_mb or prof["memory_mb"]
            stopped = _wait(proc, json.dumps(cfg).encode(), timeout, cap)
            if stopped == "timeout":
                where = _crash_context(Path(scratch))   # what was running when time ran out
                return {"ok": False, "error_type": "timeout", "code": "timeout",
                        "error": f"operation exceeded {timeout:g}s{where}", "reason": f"exceeded {timeout:g}s{where}"}
            if stopped:   # over its memory limit: stopped before it could starve the server and other runs
                why = f"it used {stopped} MB of memory, more than the {cap} MB it is allowed, so it was stopped"
                why += _crash_context(Path(scratch))
                return {"ok": False, "error_type": "operation_failed", "code": "insufficient_resources",
                        "error": why, "reason": why}
        with open(out_path, "rb") as fh:
            raw = fh.read(MAX_RESULT + 1)
        result = None
        for line in reversed(raw.decode("utf-8", "replace").splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    result = json.loads(line)
                    break
                except json.JSONDecodeError:
                    continue
        if len(raw) > MAX_RESULT:
            return {"ok": False, "error_type": "operation_failed", "code": "unsupported_output",
                    "error": "the result is larger than 8 MB", "reason": "the result is larger than 8 MB"}
        if not isinstance(result, dict):
            tail = err_path.read_bytes()[-600:].decode("utf-8", "replace") if err_path.exists() else ""
            why = _crash_reason(proc.returncode, tail, memory_mb or prof["memory_mb"], int(cpu_seconds or timeout + 5))
            why += _crash_context(Path(scratch))
            return {"ok": False, "error_type": "worker_crashed", "code": "sandbox_crashed",
                    "error": why, "reason": why, "stderr_tail": tail}
        return result
    finally:
        if owns and writable:
            _own([Path(p) for p in writable], 0)
        shutil.rmtree(scratch, ignore_errors=True)


MEMORY_POLL_S = 0.5


def _wait(proc, data: bytes, timeout: float, cap_mb: int):
    """Feed the run its config and wait: None when it finished, "timeout", or the memory (MB) it reached
    when the processes it runs together held more than `cap_mb` (resident, not address space)."""
    import time
    try:
        proc.stdin.write(data)
        proc.stdin.close()
    except (BrokenPipeError, OSError):
        pass
    deadline = time.monotonic() + timeout
    while True:
        rss = _session_rss_mb(proc.pid)
        if rss > cap_mb:
            _kill(proc)
            return rss
        if time.monotonic() > deadline:
            _kill(proc)
            return "timeout"
        try:
            proc.wait(timeout=min(MEMORY_POLL_S, max(0.01, deadline - time.monotonic())))
            return None
        except subprocess.TimeoutExpired:
            pass


def _session_rss_mb(sid: int) -> int:
    """Resident memory of every process in the run's session (it starts one; Linux only, else 0)."""
    if not os.path.isdir("/proc"):
        return 0
    total, page = 0, os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/stat", "rb") as fh:
                fields = fh.read().rsplit(b")", 1)[1].split()
            if int(fields[3]) != sid:   # state ppid pgrp session ...
                continue
            with open(f"/proc/{pid}/statm", "rb") as fh:
                total += int(fh.read().split()[1]) * page
        except (OSError, ValueError, IndexError):
            continue
    return total // (1024 * 1024)


CONTAINER_RESERVE_MB = 768   # kept free for the server itself


CGROUP = Path("/sys/fs/cgroup")


def _container_free_mb(root: Path = CGROUP) -> Optional[int]:
    """Memory the container can still give a new process, or None when there is no limit.
    Uses the working set (usage minus inactive page cache, as Kubernetes does): disk cache from
    builds and model weights counts as "used" but the kernel reclaims it the moment it's needed."""
    for limit, used, stat, inactive in (
            (root / "memory.max", root / "memory.current", root / "memory.stat", "inactive_file"),
            (root / "memory" / "memory.limit_in_bytes", root / "memory" / "memory.usage_in_bytes",
             root / "memory" / "memory.stat", "total_inactive_file")):
        try:
            lim = limit.read_text().strip()
            if lim == "max" or int(lim) > 1 << 50:
                return None
            usage = int(used.read_text().strip())
        except (OSError, ValueError):
            continue
        cache = 0
        try:
            for line in stat.read_text().splitlines():
                k, _, v = line.partition(" ")
                if k == inactive:
                    cache = int(v)
        except (OSError, ValueError):
            pass
        return (int(lim) - max(0, usage - cache)) // (1024 * 1024)
    return None


def _server_memory() -> str:
    """The container's memory limit and use (cgroup v2, else v1), else the machine's."""
    for limit, used in (("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory.current"),
                        ("/sys/fs/cgroup/memory/memory.limit_in_bytes", "/sys/fs/cgroup/memory/memory.usage_in_bytes")):
        try:
            lim = Path(limit).read_text().strip()
            cur = int(Path(used).read_text().strip()) // (1024 * 1024)
            lim_mb = "no limit" if lim == "max" or int(lim) > 1 << 50 else f"{int(lim) // (1024 * 1024)} MB"
            return f"the server's memory: {cur} MB in use of {lim_mb}"
        except (OSError, ValueError):
            continue
    try:
        info = dict(l.split(":", 1) for l in Path("/proc/meminfo").read_text().splitlines() if ":" in l)
        total, avail = (int(info[k].split()[0]) // 1024 for k in ("MemTotal", "MemAvailable"))
        return f"the server's memory: {avail} MB available of {total} MB"
    except (OSError, KeyError, ValueError):
        return ""


def _crash_context(scratch: Path) -> str:
    """Peak memory and the step that was running, from the files the run kept up to date."""
    parts = []
    try:
        peak, kids = (int(x) for x in (scratch / ".mem").read_text().split())
        parts.append(f"peak memory {peak} MB" + (f" (+{kids} MB in processes it started)" if kids else ""))
    except (OSError, ValueError):
        pass
    try:
        parts.append("while " + (scratch / ".progress").read_text(encoding="utf-8")[:200])
    except OSError:
        pass
    server = _server_memory()
    if server:
        parts.append(server)
    return ("; " + "; ".join(parts)) if parts else ""


def _crash_reason(code: Optional[int], tail: str, memory_mb: int, cpu_seconds: int) -> str:
    """Which limit stopped the process, as precisely as the exit status and its last output allow."""
    low = tail.lower()
    if any(m in low for m in ("memoryerror", "bad_alloc", "cannot allocate memory", "out of memory",
                              "failed to allocate")):
        return f"the process ran out of memory (the worker allows {memory_mb} MB of address space)"
    if code == -24:   # SIGXCPU
        return f"the process used up its CPU time ({cpu_seconds} s)"
    if code == -9:    # SIGKILL: the CPU hard limit, or the server's out-of-memory killer
        return f"the process was killed (CPU hard limit of {cpu_seconds} s, or the server ran out of memory)"
    if code is not None and code < 0:
        import signal
        try:
            name = signal.Signals(-code).name
        except ValueError:
            name = f"signal {-code}"
        return f"the process was stopped by {name}" + (" (often a failed memory allocation)" if -code in (6, 11) else "")
    return f"the process exited with code {code}"


def _kill(proc: subprocess.Popen) -> None:
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:  # local development on Windows: stop this run's process tree (a service's server child too)
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, timeout=30)
            proc.kill()
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        proc.wait(5)
    except subprocess.TimeoutExpired:
        pass


class Service:
    """A long-running sandboxed process (an imported HTTP service): started by serve(), stopped by
    stop(). It runs under the "serve" seccomp mode: it may listen on TCP but never connect out."""

    def __init__(self, proc: subprocess.Popen, scratch: str, err_path: Path, writable: List[Path], owns: bool):
        self.proc, self.scratch, self.err_path, self.writable, self.owns = proc, scratch, err_path, writable, owns

    def alive(self) -> bool:
        return self.proc.poll() is None

    def stderr_tail(self, n: int = 1500) -> str:
        try:
            return self.err_path.read_bytes()[-n:].decode("utf-8", "replace")
        except OSError:
            return ""

    def stop(self) -> None:
        _kill(self.proc)
        if self.owns and self.writable:
            _own([Path(p) for p in self.writable], 0)
        shutil.rmtree(self.scratch, ignore_errors=True)


def serve(payload: Dict[str, Any], *, paths: List[str], memory_mb: int, cpu_seconds: int,
          scratch_root: Optional[Path] = None, writable: Optional[List[Path]] = None) -> Service:
    uid = random.randint(20000, 59999)
    root = Path(scratch_root or tempfile.gettempdir())
    root.mkdir(parents=True, exist_ok=True)
    scratch = tempfile.mkdtemp(prefix="svc-", dir=root)
    strict = mode() == "strict"
    owns = strict and hasattr(os, "chown") and os.geteuid() == 0
    prof = PROFILES["serve"]
    if owns:
        os.chown(scratch, uid, uid)
        os.chmod(scratch, 0o700)
        _own([Path(p) for p in writable or []], uid)
    cfg = {"mode": "serve", "payload": {**payload, "scratch": scratch}, "uid": uid, "strict": strict,
           "app_dir": str(ROOT), "paths": [str(p) for p in paths], "network": "serve",
           "limits": {"memory_bytes": memory_mb * 1024 * 1024, "cpu_seconds": int(cpu_seconds),
                      "file_bytes": prof["file_mb"] * 1024 * 1024, "open_files": prof["open_files"],
                      "processes": prof["processes"]}}
    err_path = Path(scratch) / ".stderr"
    out = open(Path(scratch) / ".result", "wb")
    err = open(err_path, "wb")
    kwargs = {"start_new_session": True} if os.name == "posix" else {}
    proc = subprocess.Popen([sys.executable, "-I", str(BOOT)], stdin=subprocess.PIPE, stdout=out, stderr=err,
                            env=_env(scratch), cwd=scratch, **kwargs)
    proc.stdin.write(json.dumps(cfg).encode())
    proc.stdin.close()
    out.close()
    err.close()
    return Service(proc, scratch, err_path, list(writable or []), owns)
