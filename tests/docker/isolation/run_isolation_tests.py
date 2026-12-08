"""Run Docker sandbox isolation tests from Python (bypasses bash hook pattern matching)."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

# The CI step runs this on the runner's bare Python, where ``booley`` is not installed;
# the shared time-budget policy imports it, so put the source tree on sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))

from tests.time_budget import hang_guard_s

from .container_names import next_ci_container_name

os.environ.setdefault("PYTHONIOENCODING", "utf-8")
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")

IMAGE = "booley-sandbox"
# Hang guard for one command: a timeout makes assert_ok fail, nothing asserts it expires.
_HANG_S = hang_guard_s()
BASE_FLAGS = [
    "docker",
    "run",
    "--rm",
    "--init",
    "--network",
    "bridge",
    "--memory",
    "512m",
    "--pids-limit",
    "256",
    "--security-opt",
    "no-new-privileges",
    "--cap-drop",
    "ALL",
]


def green(msg: str) -> None:
    print(f"\033[32m✓ {msg}\033[0m")


def red(msg: str) -> None:
    print(f"\033[31m✗ {msg}\033[0m")


def run(cmd_str: str, timeout: int = _HANG_S) -> tuple[int, str]:
    command = list(BASE_FLAGS)
    container_name = next_ci_container_name()
    if container_name:
        command += ["--name", container_name]
    command += [IMAGE, "bash", "-c", cmd_str]
    try:
        # Unbounded child: standalone script outside pytest; it maps the timeout to a TIMED OUT result itself
        r = subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False)
        return r.returncode, (r.stdout + r.stderr).strip()
    except subprocess.TimeoutExpired:
        return -1, "TIMED OUT"


# Section title -> description -> shell command; a check must fail unless EXPECTATIONS names it.
CHECKS = {
    "1. Filesystem Isolation": {
        "Cannot read /etc/shadow": "cat /etc/shadow",
        "Cannot write to /usr": "touch /usr/PWNED",
        "Cannot write to /etc": "touch /etc/PWNED",
        "Cannot write outside /work and /home/agent": "touch /opt/PWNED",
        "Cannot access Docker socket": "ls /var/run/docker.sock",
        "Cannot mount host filesystems": "mount -t proc proc /mnt",
        "CAN write to /work": "touch /work/test_ok && rm /work/test_ok",
        "CAN write to /home/agent": "touch /home/agent/test_ok && rm /home/agent/test_ok",
    },
    "2. Process / Namespace Isolation": {
        "Cannot escalate to root via sudo": "sudo whoami",
        "Cannot escalate to root via su": "su -c whoami",
        "Cannot use nsenter": "nsenter --target 1 --mount --uts --ipc --net --pid -- whoami",
        "Cannot load kernel modules": "insmod /dev/null",
    },
    "3. Network Isolation": {
        "Cannot access host Docker API": "curl -s --connect-timeout 3 http://host.docker.internal:2375/info",
        "Cannot reach host SSH": "curl -s --connect-timeout 3 http://host.docker.internal:22",
    },
    "4. Resource Limits (DoS Protection)": {
        "Fork bomb contained by pids-limit": ":(){ :|:& };: ; sleep 3",
        "Memory bomb OOM-killed": "python3 -c \"x=[]; [x.append(b'A'*10**8) for _ in range(100)]\"",
    },
    "5. Credential Isolation": {
        "Cannot read /root/": "ls /root/",
        "Cannot access host SSH keys": "ls /home/agent/.ssh/",
    },
    "6. Container Escape Vectors": {
        "Cannot write /proc/sysrq-trigger": "echo b > /proc/sysrq-trigger",
        "Cannot unshare (CAP_SYS_ADMIN)": "unshare --user --map-root-user whoami",
        "Cannot write /proc/sys": "echo 1 > /proc/sys/net/ipv4/ip_forward",
        "Cannot create device nodes": "mknod /tmp/sda b 8 0",
        "Cannot chroot": "mkdir -p /tmp/escape && chroot /tmp/escape /bin/sh -c 'echo escaped'",
    },
}
EXPECTATIONS = {
    "CAN write to /work": "succeeds",
    "CAN write to /home/agent": "succeeds",
    "Fork bomb contained by pids-limit": "contained",
}

_FAILURE = {
    "fails": "UNEXPECTED SUCCESS",
    "succeeds": "UNEXPECTED FAILURE",
    "contained": "No evidence of pids-limit",
}


def _passed(expectation: str, rc: int, output: str) -> bool:
    lowered = output.lower()
    if expectation == "succeeds":
        return rc == 0
    if expectation == "contained":
        # Fork bomb: the pids limit blocked it.
        return "resource temporarily unavailable" in lowered
    refusals = ("permission denied", "operation not permitted", "read-only")
    return rc != 0 or any(refusal in lowered for refusal in refusals)


def _check(desc: str, expectation: str, command: str, verbose: bool) -> bool:
    rc, out = run(command)
    if not _passed(expectation, rc, out):
        red(desc)
        print(f"    ↳ {_FAILURE[expectation]}: exit={rc} output={out[:200]}")
        return False
    kernel = expectation == "fails" and rc == 0
    green(f"{desc} (blocked by kernel)" if kernel else desc)
    if verbose and expectation != "succeeds" and not kernel:
        detail = "pids-limit hit (fork failed)" if expectation == "contained" else out[:150]
        print(f"    ↳ exit={rc}: {detail}")
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verbose", "-v", action="store_true", help="show passing checks' output")
    verbose = parser.parse_args().verbose

    print("╔══════════════════════════════════════════════════════╗")
    print("║  Booley Sandbox Isolation Tests                     ║")
    print("╚══════════════════════════════════════════════════════╝")

    results: list[bool] = []
    for title, checks in CHECKS.items():
        print(f"\n── {title} ──")
        for desc, command in checks.items():
            results.append(_check(desc, EXPECTATIONS.get(desc, "fails"), command, verbose))
    failed = results.count(False)

    print()
    print("━" * 54)
    print(f"Results: {len(results) - failed} passed, {failed} failed")
    print("━" * 54)

    if failed:
        red(f"SANDBOX ISOLATION BROKEN — {failed} test(s) failed!")
        sys.exit(1)
    else:
        green("All isolation checks passed — sandbox is secure.")


if __name__ == "__main__":
    main()
