"""run_python: a model-written script in a transient, sandboxed systemd user unit.

Each call starts ``systemd-run --user`` with one unit of its own, next to the data:

  PrivateNetwork        no network at all, the host's local proxy included
  ProtectSystem=strict  the whole file system read-only (data roots stay readable
  ProtectHome=read-only through the account's groups; PrivateUsers keeps them)
  PrivateTmp            a private, writable /tmp, gone when the unit ends
  InaccessiblePaths     credential directories and the instance's secrets, env, audit
  MemoryMax, TasksMax,  memory, process and wall-clock limits; LimitFSIZE caps files
  RuntimeMaxSec
  Nice, IOSchedulingClass=idle   yields to everything else on the host

The script runs as ``python -I -B -`` from the tools service's own interpreter, so
it has the same libraries (pyarrow, polars, pandas, numpy) and nothing from the
caller's environment. Output is capped; the run's result line from systemd (exit
status, timeout or out-of-memory, memory peak) is parsed into the response.

Linux with a systemd user manager only. Elsewhere the tool reports that it is
unavailable; the controller uses exec mode bash-sandbox instead.
"""

from __future__ import annotations

import os
import re
import select
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path

MAX_CODE_BYTES = 64 * 1024
DEFAULT_TIMEOUT_S = 60
MAX_TIMEOUT_S = 300
OUTPUT_LIMIT = 12_000
MEMORY_MAX = "2G"
TASKS_MAX = 64
FILE_SIZE_MAX = "512M"
CONCURRENT_RUNS = 2

HIDDEN_HOME = (".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker", ".netrc",
               ".git-credentials", ".config/gh", ".config/sops", ".config/gcloud", ".codex",
               ".pi", ".claude")
HIDDEN_INSTANCE = ("secrets", "env", "audit", "memory", "agents", "sessions", "scratch",
                   "attachments", "state.db", "run")

# systemd-run --wait reports on stderr; these lines are not the script's output.
_STATUS = re.compile(r"^(Running as unit: |Finished with result: |Main processes terminated "
                     r"with: |Service runtime: |CPU time consumed: |Memory peak: |Memory "
                     r"swap peak: |IP traffic |IO bytes )")

_slots = threading.BoundedSemaphore(CONCURRENT_RUNS)


class RunError(Exception):
    pass


def available() -> bool:
    return sys.platform.startswith("linux") and shutil.which("systemd-run") is not None


def hidden_paths(home: Path, instance_home: Path) -> list[Path]:
    return [home / rel for rel in HIDDEN_HOME] + [instance_home / rel for rel in HIDDEN_INSTANCE]


def unit_argv(unit: str, timeout_s: int, python: str, hidden: Sequence[Path],
              env: dict[str, str]) -> list[str]:
    argv = ["systemd-run", "--user", "--pipe", "--wait", "--collect", f"--unit={unit}",
            "--description=discord-agent run_python", "--working-directory=/tmp"]
    props = [
        "PrivateUsers=yes", "PrivateNetwork=yes", "PrivateTmp=yes", "ProtectSystem=strict",
        "ProtectHome=read-only", "NoNewPrivileges=yes", "RestrictAddressFamilies=AF_UNIX",
        "LockPersonality=yes", f"MemoryMax={MEMORY_MAX}", "MemorySwapMax=0",
        f"TasksMax={TASKS_MAX}", f"RuntimeMaxSec={timeout_s}", f"LimitFSIZE={FILE_SIZE_MAX}",
        "LimitCORE=0", "Nice=10", "IOSchedulingClass=idle",
    ]
    props += [f"InaccessiblePaths=-{path}" for path in hidden]
    for prop in props:
        argv += ["-p", prop]
    for key, value in sorted(env.items()):
        argv += [f"--setenv={key}={value}"]
    return argv + ["--", python, "-I", "-B", "-"]


def script_env(data_root: str | None) -> dict[str, str]:
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": "/tmp",
           "TMPDIR": "/tmp", "MPLBACKEND": "Agg", "PYTHONUNBUFFERED": "1",
           "POLARS_MAX_THREADS": "4", "OMP_NUM_THREADS": "4"}
    if data_root:
        env["DAGENT_RUN_PYTHON_DATA"] = data_root
    return env


def parse_status(lines: list[str]) -> dict[str, str]:
    status: dict[str, str] = {}
    for line in lines:
        if line.startswith("Finished with result: "):
            status["result"] = line.split(": ", 1)[1].strip()
        elif line.startswith("Main processes terminated with: "):
            status["terminated"] = line.split(": ", 1)[1].strip()
        elif line.startswith("Memory peak: "):
            status["memory_peak"] = line.split(": ", 1)[1].strip()
        elif line.startswith("Service runtime: "):
            status["runtime"] = line.split(": ", 1)[1].strip()
    return status


def _collect(proc: subprocess.Popen, deadline: float, limit: int,
             on_timeout: Callable[[], None]) -> tuple[bytes, bytes, bytes, int, bool]:
    """Read stdout and stderr until EOF, keeping the first ``limit`` bytes of each and
    the last 4 KB of stderr (where systemd-run reports the result)."""
    assert proc.stdout is not None and proc.stderr is not None
    kept = {proc.stdout.fileno(): bytearray(), proc.stderr.fileno(): bytearray()}
    err_fd = proc.stderr.fileno()
    tail = bytearray()
    total = 0
    open_fds = set(kept)
    timed_out = False
    while open_fds:
        remaining = deadline - time.monotonic()
        if remaining <= 0 and not timed_out:
            timed_out = True
            on_timeout()
            deadline = time.monotonic() + 10  # let the stop finish and the pipes close
            continue
        if remaining <= 0:
            break
        ready, _, _ = select.select(list(open_fds), [], [], min(remaining, 1.0))
        for fd in ready:
            chunk = os.read(fd, 65536)
            if not chunk:
                open_fds.discard(fd)
                continue
            total += len(chunk)
            if fd == err_fd:
                tail.extend(chunk)
                del tail[:-4096]
            buffer = kept[fd]
            if len(buffer) < limit:
                buffer.extend(chunk[: limit - len(buffer)])
    return (bytes(kept[proc.stdout.fileno()]), bytes(kept[err_fd]), bytes(tail), total,
            timed_out)


def run(code: str, timeout_s: int = DEFAULT_TIMEOUT_S, *, home: Path | None = None,
        instance_home: Path | None = None, data_root: str | None = None,
        python: str | None = None, argv_override: list[str] | None = None,
        grace_s: float = 15.0) -> dict:
    """Run ``code``; ``argv_override`` replaces the systemd-run command (tests only)."""
    data = code.encode()
    if not data.strip():
        raise RunError("empty script")
    if len(data) > MAX_CODE_BYTES:
        raise RunError(f"script is {len(data)} bytes; the limit is {MAX_CODE_BYTES}")
    timeout_s = max(1, min(int(timeout_s), MAX_TIMEOUT_S))
    if argv_override is None and not available():
        raise RunError("run_python needs a Linux host with a systemd user manager "
                       "(it needs a Linux tools host with a systemd user manager)")
    unit = f"dagent-run-{uuid.uuid4().hex[:12]}"
    argv = argv_override or unit_argv(
        unit, timeout_s, python or sys.executable,
        hidden_paths(home or Path.home(), instance_home or Path.home()), script_env(data_root))
    if not _slots.acquire(timeout=30):
        raise RunError(f"busy: {CONCURRENT_RUNS} runs are already in progress; retry shortly")
    try:
        started = time.monotonic()
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)

        def feed() -> None:
            assert proc.stdin is not None
            try:
                proc.stdin.write(data)
                proc.stdin.close()
            except (BrokenPipeError, OSError):
                pass

        writer = threading.Thread(target=feed, daemon=True)
        writer.start()

        def stop() -> None:
            if argv_override is None:
                subprocess.run(["systemctl", "--user", "stop", unit], capture_output=True,
                               timeout=15, check=False)
            proc.kill()

        out, err, tail, total, killed = _collect(proc, started + timeout_s + grace_s,
                                                 OUTPUT_LIMIT, stop)
        try:
            exit_code = proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            exit_code = proc.wait()
        writer.join(timeout=1)
        duration = time.monotonic() - started
    finally:
        _slots.release()
    err_lines = err.decode(errors="replace").splitlines()
    status = parse_status(tail.decode(errors="replace").splitlines())
    script_err = "\n".join(line for line in err_lines if not _STATUS.match(line))
    result = status.get("result", "")
    response: dict = {
        "exit_code": exit_code,
        "result": result or ("timeout" if killed else ("success" if exit_code == 0 else "exit-code")),
        "seconds": round(duration, 2),
        "stdout": out.decode(errors="replace"),
        "stderr": script_err,
        "output_bytes": total,
        "truncated": total > len(out) + len(err),
    }
    if status.get("memory_peak"):
        response["memory_peak"] = status["memory_peak"]
    if result == "timeout" or killed:
        response["note"] = f"stopped at the {timeout_s}s limit"
    elif result == "oom-kill":
        response["note"] = f"killed at the {MEMORY_MAX} memory limit"
    return response
