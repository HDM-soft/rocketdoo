"""Backups of a deployed instance, kept in the home of the SSH user on its own VPS.

Pure, like `db_seed.py`: the functions read facts and return `bash -s` scripts.
"""

import re
import shlex
from datetime import datetime, timezone

from . import preflight
from .config_manager import invalid_identifiers, invalid_remote_path
from .db_import import data_dir, export_script, psql, ready_test, size_lines
from .db_seed import DUMP_FILE, FILESTORE_FILE

ID = re.compile(r"\d{8}T\d{6}Z")
PRUNE_WARNING = "warning: could not prune old backups"
LOCKED = "another backup or restore of this environment is running"
_UNMEASURED_HINT = "Check `df` and, on a Docker host, the Docker root directory on the VPS."

_GIB_KB = 1024 * 1024
_MARGIN_KB = _GIB_KB
_PARTIAL_MAX_AGE_MINUTES = 24 * 60

Check = preflight.Check


def new_id(now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")


def relative_dir(env: str, remote_path: str) -> str:
    """Where the backups of an environment live, relative to the SSH user's home."""
    return f".rkd/instance_backups/{env}-{remote_path.strip('/').replace('/', '_')}"


def facts_script(ep: dict, relative: str, *, measure_filestore: bool = True) -> str:
    """One read-only session: the host, the database of `ep` and the backups it already has."""
    exists, size, filestore = size_lines("dest", ep)
    records = (
        f'for d in "$HOME"/{shlex.quote(relative)}/*/; do '
        f'[ -f "${{d}}{DUMP_FILE}" ] || continue; '
        "printf '%s;%s;%s;%s ' "
        '"$(basename "$d")" "$(du -sk "$d" | cut -f1)" '
        f'"$([ -f "${{d}}{FILESTORE_FILE}" ] && echo yes || echo no)" '
        '"$(head -n 1 "${d}meta" 2>/dev/null)"; done'
    )
    lines = [
        "{",
        'echo "home=$HOME"',
        "echo free_home_kb=$(df -Pk \"$HOME\" | awk 'NR==2 {print $4}')",
        f"echo free_data_kb=$(df -Pk {data_dir(ep)} | awk 'NR==2 {{print $4}}')",
        f"echo dest_ready=$({ready_test(ep)})",
        f"echo dest_pg_num={psql(ep, 'SHOW server_version_num')}",
        exists,
        size,
        *([filestore] if measure_filestore else []),
        f'echo "backups=$({records})"',
        "echo done=yes",
        "exit 0",
        "}",
    ]
    return "\n".join(lines) + "\n"


def parse(remote: dict) -> list[dict]:
    """The backups reported by `facts_script`, the newest first."""
    found = []
    for record in str(remote.get("backups", "")).split():
        fields = record.split(";")
        if len(fields) != 4 or not ID.fullmatch(fields[0]) or not fields[1].isdigit():
            continue
        backup_id, kb, filestore, meta = fields
        db_name, _, data_kb = meta.partition(":")
        found.append(
            {
                "id": backup_id,
                "kb": int(kb),
                "filestore": filestore == "yes",
                "db_name": db_name,
                "data_kb": int(data_kb) if data_kb.isdigit() else 0,
            }
        )
    return sorted(found, key=lambda backup: backup["id"], reverse=True)


def _int(value) -> int | None:
    value = str(value or "").strip()
    return int(value) if value.isdigit() else None


def _gib(kb: int) -> str:
    return f"{kb / _GIB_KB:.1f} GiB"


def home_checks(remote: dict) -> list[Check]:
    checks = [preflight.connection_check(remote)]
    if not checks[0]["ok"]:
        return checks
    home = remote.get("home", "")
    usable = not invalid_remote_path(home)
    checks.append(
        preflight._check(
            "home directory",
            "block",
            usable,
            f"backups live under {home}" if usable else f"the home of the SSH user is not usable: {home!r}",
            "The SSH user needs a home directory given as an absolute path without spaces.",
        )
    )
    return checks


def _destination_check(ep: dict, remote: dict) -> Check:
    ready = remote.get("dest_ready") == "yes"
    return preflight._check(
        "destination",
        "block",
        ready,
        f"{ep['env']} is deployed and running" if ready else f"{ep['env']} is not deployed or not running",
        f"Run rkd instance deploy --env {ep['env']} first.",
    )


def create_checks(ep: dict, remote: dict) -> list[Check]:
    checks = home_checks(remote)
    if not checks[0]["ok"]:
        return checks
    checks.append(_destination_check(ep, remote))
    queried = bool(remote.get("dest_pg_num"))
    exists = queried and remote.get("dest_exists") == "1"
    name = ep["db_name"]
    checks.append(
        preflight._check(
            "database",
            "block",
            exists,
            f"{name} exists"
            if exists
            else (f"{name} does not exist" if queried else "PostgreSQL could not be queried on the server"),
            f"There is nothing to back up until rkd instance deploy --env {ep['env']} has created the database.",
        )
    )
    if not exists:
        return checks
    free = _int(remote.get("free_home_kb"))
    db_bytes = _int(remote.get("dest_db_bytes"))
    filestore = _int(remote.get("dest_filestore_kb"))
    hint = "Free some space on the VPS or remove old backups under .rkd/instance_backups."
    if free is None or db_bytes is None:
        checks.append(
            preflight._check("disk space", "block", False, "the space needed or free could not be measured", _UNMEASURED_HINT)
        )
        return checks
    needed = db_bytes // 1024 + (filestore or 0) + _MARGIN_KB
    note = "" if filestore is not None else "; the filestore could not be measured (is the web container running?)"
    checks.append(
        preflight._check("disk space", "block", free >= needed, f"{_gib(free)} free, {_gib(needed)} needed{note}", hint)
    )
    return checks


def restore_checks(ep: dict, remote: dict, backup: dict) -> list[Check]:
    checks = home_checks(remote)
    if not checks[0]["ok"]:
        return checks
    checks.append(_destination_check(ep, remote))
    name = backup["db_name"]
    valid = bool(name) and not invalid_identifiers(name)
    checks.append(
        preflight._check(
            "backup metadata",
            "block",
            valid and bool(backup["data_kb"]),
            f"backup of {name}" if valid and backup["data_kb"] else "the meta file of the backup is missing or invalid",
            "This backup is incomplete or was edited by hand: choose another one.",
        )
    )
    free = _int(remote.get("free_data_kb"))
    # The current database is dropped before the new one is created.
    current = (_int(remote.get("dest_db_bytes")) or 0) // 1024
    needed = max(backup["data_kb"], backup["kb"]) + _MARGIN_KB
    checks.append(
        preflight._check(
            "disk space",
            "block",
            free is not None and free + current >= needed,
            "free space on the VPS could not be measured"
            if free is None
            else f"{_gib(free)} free plus {_gib(current)} of the current database, {_gib(needed)} needed",
            "Free some space on the VPS." if free is not None else _UNMEASURED_HINT,
        )
    )
    if not backup["filestore"]:
        checks.append(
            preflight._check(
                "filestore",
                "warn",
                False,
                "the backup carries no filestore: the one on the server is kept",
                "Attachments uploaded after the backup stay on disk; missing ones are not recovered.",
            )
        )
    return checks


def lock_lines(directory: str) -> list[str]:
    """Shell lines that take the lock of a backup directory, on a host that has `flock`.

    `directory` is a shell word. The lock lives in the descriptor, so it goes
    away with the script.
    """
    return [
        f"if command -v flock >/dev/null 2>&1 && (umask 077; mkdir -p {directory}) && [ -r {directory} ]; then",
        f"  exec 9<{directory}",
        f'  flock -n 9 || {{ echo "{LOCKED}" >&2; exit 4; }}',
        "fi",
    ]


def lock_script(env: str, remote_path: str) -> str:
    """The lock as a block to send before a script of its own."""
    directory = f'"$HOME"/{shlex.quote(relative_dir(env, remote_path))}'
    return "\n".join(["{", *lock_lines(directory), "}"]) + "\n"


def create_script(ep: dict, root: str, backup_id: str, keep: int | None, size_kb: int) -> str:
    """Export into `<id>.partial`, verify it, rename it, then prune if `keep` is given."""
    partial, final = f"{root}/{backup_id}.partial", f"{root}/{backup_id}"
    q_partial, q_final, q_root = shlex.quote(partial), shlex.quote(final), shlex.quote(root)
    dump, meta = shlex.quote(f"{partial}/{DUMP_FILE}"), shlex.quote(f"{partial}/meta")
    tarball = shlex.quote(f"{partial}/{FILESTORE_FILE}")
    server = "docker compose exec -T db" if ep["type"] == "docker" else "sudo -u postgres"
    warn = f'echo "{PRUNE_WARNING}" >&2'
    prune = [
        f"{{ cd {q_root} && ls | grep -E '^[0-9]{{8}}T[0-9]{{6}}Z$' | {{ grep -vx {shlex.quote(backup_id)} || true; }}"
        f' | sort -r | tail -n +{int(keep or 0)} | while read -r old; do rm -rf "$old" || {warn}; done; }} || {warn}',
    ]
    lines = [
        "{",
        "set -e",
        "umask 077",
        *lock_lines(q_root),
        f"trap {shlex.quote(f'rm -rf {q_partial}')} EXIT",
        "trap 'exit 129' HUP INT TERM",
        export_script(ep, partial).rstrip("\n"),
        f"[ -s {dump} ]",
        f"{server} pg_restore -f /dev/null < {dump}",
        f"[ ! -f {tarball} ] || gzip -t {tarball}",
        f"printf '%s\\n' {shlex.quote(ep['db_name'] + ':' + str(int(size_kb)))} > {meta}",
        f"[ ! -e {q_final} ]",
        f"mv {q_partial} {q_final}",
        *(prune if keep else []),
        f"find {q_root} -maxdepth 1 -name '*.partial' -mmin +{_PARTIAL_MAX_AGE_MINUTES} -exec rm -rf {{}} + || {warn}",
        "}",
    ]
    return "\n".join(lines) + "\n"
