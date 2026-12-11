"""Shared `docker compose` helpers.

Locating the compose file, invoking compose and reading `compose ps` were
reimplemented in each command module and again in three GUI endpoints, each
with slightly different file-name lists and error handling. They live here so
`rkd mail`, `rkd traefik` and the GUI agree on what "this project" means.
"""

import json
import logging
import shutil
import subprocess
from pathlib import Path

_log = logging.getLogger(__name__)

TIMEOUT_EXIT = 124

# Ordered by precedence, matching what Docker Compose itself looks for.
COMPOSE_NAMES = (
    "docker-compose.yaml",
    "docker-compose.yml",
    "compose.yaml",
    "compose.yml",
)


def compose_path(base: Path | None = None) -> Path | None:
    """Return the project's compose file, or None if there is none."""
    root = Path(base) if base else Path.cwd()
    for name in COMPOSE_NAMES:
        candidate = root / name
        if candidate.exists():
            return candidate
    return None


def run_compose(*args: str, cwd: Path | None = None, check: bool = False, timeout: int | None = 60) -> int:
    """Run `docker compose <args>`, inheriting stdio, and return its exit code.

    `check=True` raises `CalledProcessError` on a non-zero exit instead of
    returning it, for callers (`build --rebuild`) that treat a failed build as
    a raised exception rather than a silent success.

    `timeout` caps the call so a hung daemon cannot hold a GUI worker thread
    forever; the CLI and any command that legitimately pulls or builds pass
    `timeout=None`. On expiry the `docker` CLI is killed, a warning is logged
    and `TIMEOUT_EXIT` is returned (or raised as `CalledProcessError` with
    `check`). The compose plugin is a separate process and may outlive it:
    the timeout frees the caller, it does not guarantee the daemon-side work
    stopped.

    `cwd` stays a `Path` in both branches (an explicit `cwd` used to be cast
    to `str` here while the default fell through as a `Path`), so a caller
    that always passes `cwd` explicitly (RF1.1) does not observe a type
    change depending on whether the value happens to equal the process cwd.
    """
    argv = ["docker", "compose", *args]
    try:
        result = subprocess.run(argv, cwd=Path(cwd) if cwd else Path.cwd(), check=check, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        _log.warning("%s timed out after %ss; the compose plugin may still be running", " ".join(argv), timeout)
        if check:
            raise subprocess.CalledProcessError(TIMEOUT_EXIT, argv) from exc
        return TIMEOUT_EXIT
    return result.returncode


def run_compose_result(*args: str, cwd: Path | None = None, timeout: int | None = 60) -> dict:
    """Run `docker compose <args>` capturing output, for callers that need to
    report it back rather than let it reach the terminal (the GUI).

    Mirrors the historic `_run` helper duplicated across `docker_ops.py`: same
    three keys, same three failure branches. The JSON shape the SPA reads
    must not change.

    `timeout=None` disables the cap, for callers whose command legitimately
    takes minutes: `subprocess.run` does not just report a timeout, it kills
    the child, so a default cap on a `compose up` that is pulling or building
    an image would abort the build.
    """
    try:
        result = subprocess.run(
            ["docker", "compose", *args],
            cwd=str(cwd) if cwd else Path.cwd(),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return {
            "ok": result.returncode == 0,
            "stdout": result.stdout.strip(),
            "stderr": result.stderr.strip(),
        }
    except FileNotFoundError:
        return {"ok": False, "stdout": "", "stderr": "docker not found"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "stdout": "", "stderr": "command timed out"}
    except Exception as exc:
        return {"ok": False, "stdout": "", "stderr": str(exc)}


def docker_available() -> bool:
    """Whether the `docker` binary is on PATH, with no side effects."""
    return shutil.which("docker") is not None


def compose_ps(*args: str, cwd: Path | None = None, timeout: int = 15) -> list[dict]:
    """Return `docker compose ps --format json` as a list of dicts.

    Any failure — no daemon, no compose file, unparseable output — yields an
    empty list, since most callers treat "cannot tell" the same as "nothing
    running". Use compose_ps_result() when the reason matters.
    """
    return compose_ps_result(*args, cwd=cwd, timeout=timeout)[0]


def compose_ps_result(*args: str, cwd: Path | None = None, timeout: int = 15) -> tuple[list[dict], str]:
    """`compose_ps` plus the reason it came back empty, for callers that surface it.

    Compose has emitted this output as newline-delimited objects and, in some
    versions, as a single JSON array; both are accepted.
    """
    try:
        result = subprocess.run(
            ["docker", "compose", "ps", "--format", "json", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=str(cwd) if cwd else None,
        )
    except FileNotFoundError:
        return [], "docker not found"
    except (OSError, subprocess.SubprocessError) as exc:
        return [], str(exc)

    if result.returncode != 0:
        return [], result.stderr.strip()

    return _parse_json_objects(result.stdout)


def _parse_json_objects(stdout: str) -> tuple[list[dict], str]:
    """Parse Compose's JSON output, either a single array or one object per line."""
    output = stdout.strip()
    if not output:
        return [], ""

    if output.startswith("["):
        try:
            parsed = json.loads(output)
        except json.JSONDecodeError:
            return [], "unparseable compose output"
        return [item for item in parsed if isinstance(item, dict)], ""

    items = []
    for line in output.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            items.append(item)
    return items, ""


def compose_ls(*args: str, timeout: int = 15) -> tuple[list[dict], str]:
    """`docker compose ls --format json` as a list of dicts, plus the reason it came back empty.

    A host-wide query to the daemon, so it takes no `cwd`.
    """
    result = run_compose_result("ls", "--format", "json", *args, timeout=timeout)
    if not result["ok"]:
        return [], result["stderr"]
    return _parse_json_objects(result["stdout"])


def is_running(container: dict) -> bool:
    """Whether a `compose ps` entry describes a running container.

    `State` is preferred but Compose sometimes reports it empty and puts the
    information in `Status` ("Up 3 minutes"), so an empty State falls through
    rather than being taken at face value.
    """
    state = str(container.get("State") or container.get("Status") or "").lower()
    return "running" in state or "up" in state


def container_running(service: str, cwd: Path | None = None) -> bool:
    """Whether a compose service currently has a running container."""
    return any(is_running(c) for c in compose_ps(service, cwd=cwd))
