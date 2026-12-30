"""Append-only deploy history (.rkd/history.jsonl) and the deploy.log writer (#141)."""

import json
import logging
import os
import re
import subprocess
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import rocketdoo

_log = logging.getLogger(__name__)

HISTORY_FILE = ".rkd/history.jsonl"
SCHEMA_VERSION = 1
NOT_DEPLOYS = ("backup", "restore")
LOG_LEVELS = {"debug": 10, "info": 20, "success": 20, "warning": 30, "error": 40}

_URL_CREDENTIALS = re.compile(r"(\w+://)[^/\s:@]+:[^/\s@]+@")
_SECRET_VALUE = re.compile(r"(?i)\b(\w*(?:password|passwd|token|secret|api_?key|sshpass))(\s*[=:]\s*)\S+")


def redact(text: str) -> str:
    text = _URL_CREDENTIALS.sub(r"\1***@", text)
    return _SECRET_VALUE.sub(r"\1=***", text)


def git_head(project_root) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(project_root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def append_line(path: Path, line: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, line.encode("utf-8"))
    finally:
        os.close(fd)


def log_path(project_root, logging_section: dict) -> Path | None:
    declared = logging_section.get("file")
    if not declared or not isinstance(declared, str):
        return None
    root = Path(project_root).resolve()
    path = (root / declared).resolve()
    return path if path.is_relative_to(root) else None


@contextmanager
def recording(project_root, entry: dict):
    entry.setdefault("v", SCHEMA_VERSION)
    entry.setdefault("started_at", datetime.now(timezone.utc).isoformat(timespec="seconds"))
    entry.setdefault("commit", git_head(project_root))
    entry.setdefault("rkd_version", rocketdoo.__version__)
    entry.setdefault("outcome", "failed")
    entry.setdefault("message", "")
    started = time.monotonic()
    try:
        yield entry
    except KeyboardInterrupt:
        entry["outcome"] = "cancelled"
        raise
    except Exception as exc:
        entry["outcome"] = "failed"
        entry["message"] = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        entry["duration_s"] = round(time.monotonic() - started, 1)
        entry["message"] = redact(str(entry["message"]))[:300]
        rollback = entry.get("rollback")
        if isinstance(rollback, dict) and "message" in rollback:
            rollback["message"] = redact(str(rollback["message"]))
        try:
            line = json.dumps(entry, ensure_ascii=False, default=str) + "\n"
            append_line(Path(project_root) / HISTORY_FILE, line)
        except (OSError, TypeError, ValueError) as exc:
            _log.warning("could not record deploy history: %s", exc)


def read(project_root, *, limit=None, target=None) -> list[dict]:
    try:
        text = (Path(project_root) / HISTORY_FILE).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    entries = []
    for raw in reversed(text.splitlines()):
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(entry, dict) or (target and entry.get("target") != target):
            continue
        entries.append(entry)
        if limit and len(entries) >= limit:
            break
    return entries


def _scope(entry: dict) -> str:
    return "modules" if entry.get("kind") == "modules" else "instance"


def latest(project_root) -> dict[tuple[str, str], dict]:
    found: dict[tuple[str, str], dict] = {}
    for entry in read(project_root):
        if entry.get("kind") not in NOT_DEPLOYS:
            found.setdefault((_scope(entry), entry.get("target", "")), entry)
    return found


def last_deploy(project_root, target: str | None = None, *, kind: str = "", outcome: str = "") -> dict | None:
    """The newest entry that deployed something, optionally of one target, kind or outcome."""
    for entry in read(project_root, target=target):
        if entry.get("kind") in NOT_DEPLOYS or (kind and entry.get("kind") != kind):
            continue
        if not outcome or entry.get("outcome") == outcome:
            return entry
    return None


def status_rows(project_root, *, targets, environments) -> list[dict]:
    last = latest(project_root)
    rows = []
    for scope, names in (("modules", targets), ("instance", environments)):
        for name in names:
            entry = last.get((scope, name), {})
            rows.append(
                {
                    "scope": scope,
                    "name": name,
                    "outcome": entry.get("outcome", ""),
                    "started_at": entry.get("started_at", ""),
                    "commit": entry.get("commit", ""),
                }
            )
    return rows
