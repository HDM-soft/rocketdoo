"""The seeding step of a deploy: dump locally, ship, restore on the server.

Shared by the two deployers; what differs between them (how to run a script,
which restore script to send) arrives as arguments. The scripts themselves
live in `db_seed`.
"""

import shlex
import tempfile
from collections.abc import Callable
from pathlib import Path

from rich.console import Console

from rocketdoo.cli_output import console_progress, print_checks
from rocketdoo.core import history
from rocketdoo.core.odoo_db import db_container, dump_database, dump_filestore
from rocketdoo.core.project_info import read_docker_compose

from . import preflight
from .db_import import export_script, facts_script, inspect_file, parse_filestore, stage_file
from .db_seed import (
    DUMP_FILE,
    FILESTORE_FILE,
    IGNORED_STATEMENTS,
    NEUTRALIZE_SKIPPED,
    RESTORE_WARNING,
    parse_state,
    runs_odoo_neutralize,
)

RunScript = Callable[[str, int], tuple[int, str, str]]

_STATE_TIMEOUT = 600
_RESTORE_TIMEOUT = 7200


def record_run(deployer, kind: str, target_type: str, call: Callable[[], bool], *, source: str = "") -> bool:
    """Run `call` and append one line to the deploy history, whatever its outcome."""
    entry = {"kind": kind, "target": deployer.env, "target_type": target_type, "host": deployer.host}
    if source:
        entry["source"] = source
    with history.recording(deployer.project_path, entry):
        try:
            ok = call()
            entry["outcome"] = "success" if ok else "failed"
            return ok
        finally:
            if entry["outcome"] != "success":
                if kind == "instance" or deployer.step == "backup":
                    entry["failed_step"] = deployer.step
                try:
                    entry["blocking"] = [c["name"] for c in preflight.blocking(deployer.checks)]
                except Exception:
                    entry["blocking"] = []


def seed_dir(env: str) -> str:
    """Where the dump waits on the server: disk-backed, and outside any build context."""
    return f"/var/tmp/rkd-seed-{env}"


_PRIVATE_COPY = ["--chmod=D700,F600"]


def _warning(name: str, detail: str, hint: str) -> dict:
    return {"name": name, "level": "warn", "ok": False, "detail": detail, "hint": hint}


def _neutralize_warning(name: str, db_name: str) -> dict:
    return _warning(
        name,
        f"Odoo's own neutralization did not run on '{db_name}': only rkd's list was applied",
        "odoo neutralize exists from Odoo 16. Check the integrations of third-party modules by hand, "
        "or fix odoo_version in .rkd/instance.yaml if the series is another.",
    )


def seed(
    *,
    project_path: Path,
    env: str,
    source_db: str,
    db_name: str,
    state_script: str,
    restore_script: Callable[[bool], str],
    run: RunScript,
    ssh: Callable[[str], bool],
    rsync: Callable[[str, str, list[str]], bool],
    console: Console,
    before_restore: str = "",
) -> tuple[bool, list[dict]]:
    """Seed `db_name` on the server from the local `source_db`.

    Returns (ok, warnings). A database that already carries the seed mark is
    left alone without dumping or shipping anything: that is what makes a
    redeploy safe, and it is decided on the server because the mark lives in
    the database.
    """
    rc, out, err = run(state_script, _STATE_TIMEOUT)
    if err:
        console.print(err, markup=False, end="")
    state = parse_state(out) if rc == 0 else ""
    if not state:
        console.print("[red]✗ Could not read the state of the database on the server[/red]")
        return False, []
    if state == "seeded":
        console.print(f"[dim]  Database {db_name} was already seeded: left alone.[/dim]")
        return True, []
    if state == "initialised":
        console.print(
            f"[red]✗ Database {db_name} on the server is already initialised and was not seeded from a local "
            "database. Restoring over it would destroy what it holds; drop it on the server to seed it.[/red]"
        )
        return False, []

    compose = read_docker_compose(project_path) or {}
    report = console_progress(console)
    local_db_container = db_container(compose)
    try:
        odoo_container = compose["services"]["web"]["container_name"]
    except (KeyError, TypeError):
        odoo_container = ""
    if not local_db_container or not odoo_container:
        console.print("[red]✗ The local compose does not name the db and web containers to dump from[/red]")
        return False, []

    remote_dir = seed_dir(env)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            dump, tarball = Path(tmp) / DUMP_FILE, Path(tmp) / FILESTORE_FILE
            if not dump_database(local_db_container, source_db, dump, report):
                return False, []
            filestore_ok, _ = dump_filestore(odoo_container, source_db, tarball, report)
            if not filestore_ok:
                console.print("[red]✗ Without its filestore every attachment of the database would be broken[/red]")
                return False, []
            has_filestore = tarball.is_file() and tarball.stat().st_size > 0
            console.print("[dim]  Transferring the dump to the server...[/dim]")
            if not rsync(f"{tmp}/", f"{remote_dir}/", _PRIVATE_COPY):
                console.print("[red]✗ Failed to transfer the dump[/red]")
                return False, []

        rc, out, err = run(before_restore + restore_script(has_filestore), _RESTORE_TIMEOUT)
    finally:
        ssh(f"rm -rf {shlex.quote(remote_dir)}")
    if out:
        console.print(out, markup=False, end="")
    if err:
        console.print(err, markup=False, end="")
    if rc != 0:
        console.print("[red]✗ The restore failed[/red]")
        return False, []
    warnings = []
    if RESTORE_WARNING in err:
        warnings.append(
            _warning(
                "seed restore",
                f"pg_restore reported errors restoring '{source_db}' as '{db_name}' and ignored some statements",
                "Usually roles and ACLs that --no-owner/--no-acl skip, but it can also be lost data: read the "
                "pg_restore output above and compare the instance with the local database.",
            )
        )
    if NEUTRALIZE_SKIPPED in err:
        warnings.append(_neutralize_warning("seed neutralize", db_name))
    return True, warnings


def _describe_import(dest: dict, source: dict | None, file: Path | None, console: Console, backup: bool = False) -> None:
    origin = f"{source['env']} ({source['db_name']})" if source else str(file)
    console.print(f"[bold]Dry-run:[/bold] would import {origin} into {dest['env']} ({dest['db_name']})")
    if backup:
        console.print(f"  - back up the current database and filestore of {dest['env']} first")
    console.print(f"  - stop Odoo on {dest['env']}, replace its database and filestore, start Odoo again")
    if dest["env"] == "stage":
        console.print("  - neutralize it: crons, outgoing and incoming mail and payment providers off")
        if runs_odoo_neutralize(dest["env"], dest["odoo_version"]):
            console.print("  - run odoo neutralize")
    console.print("  - regenerate database.uuid, archive the Mailpit mail server, clear the compiled web assets")
    console.print("[dim]  Nothing was changed.[/dim]")


def run_import(
    *,
    env: str,
    dest: dict,
    source: dict | None,
    file: Path | None,
    dry_run: bool,
    auth: dict,
    vps: dict,
    domain: str,
    restore_script: Callable[..., str],
    run: RunScript,
    ssh: Callable[[str], bool],
    rsync: Callable[[str, str, list[str]], bool],
    verify: Callable[[], bool],
    console: Console,
    backup: Callable[[], str] | None = None,
) -> tuple[bool, list[dict]]:
    """Replace the database of `dest` with another environment's or a file's.

    Returns (ok, checks): the pre-flight checks plus the warnings the restore
    raised. Odoo is stopped and started again by the restore script itself.
    `backup` returns the id of the backup it made, empty if it failed.
    """
    file_facts = inspect_file(file) if file else None
    checks = preflight.import_run(
        auth,
        vps,
        dest=dest,
        source=source,
        file_facts=file_facts,
        script=facts_script(dest, source, backup=backup is not None),
        backup=backup is not None,
    )
    print_checks(console, checks)
    if preflight.blocking(checks):
        return False, checks
    if dry_run:
        _describe_import(dest, source, file, console, backup is not None)
        return True, checks

    backup_id = ""
    if backup and next(c for c in checks if c["name"] == "backup")["ok"]:
        backup_id = backup()
        if not backup_id:
            console.print(f"[red]✗ The backup of {env} failed: nothing was changed[/red]")
            return False, checks

    go_back = f"To go back: rkd instance backup restore --env {env} --backup {backup_id}"
    remote_dir = seed_dir(env)
    warnings: list[dict] = []
    try:
        with tempfile.TemporaryDirectory() as tmp:
            if file:
                dump_format, has_filestore = stage_file(file, Path(tmp), dest["db_name"])
                console.print("[dim]  Transferring the file to the server...[/dim]")
                if not rsync(f"{tmp}/", f"{remote_dir}/", ["--copy-links", *_PRIVATE_COPY]):
                    console.print("[red]✗ Failed to transfer the file[/red]")
                    return False, checks
                source_db, mark = dest["db_name"], file.name
            else:
                rc, out, err = run(export_script(source, remote_dir), _RESTORE_TIMEOUT)
                if rc != 0:
                    console.print(err, markup=False, end="")
                    console.print(f"[red]✗ Could not export {source['env']}[/red]")
                    return False, checks
                has_filestore = bool(parse_filestore(out))
                dump_format, source_db, mark = "custom", source["db_name"], source["env"]
        if not has_filestore:
            warnings.append(
                _warning(
                    "import filestore",
                    "the import carries no filestore: attachments will be missing",
                    "Check that the source database has a filestore, or that the zip has a filestore/ directory.",
                )
            )
        script = restore_script(
            remote_dir,
            env=env,
            source_db=source_db,
            db_name=dest["db_name"],
            db_user=dest["db_user"],
            domain=domain,
            odoo_version=dest["odoo_version"],
            has_filestore=has_filestore,
            replace=True,
            dump_format=dump_format,
            mark=mark,
        )
        rc, out, err = run(script, _RESTORE_TIMEOUT)
    finally:
        ssh(f"rm -rf {shlex.quote(remote_dir)}")
    if out:
        console.print(out, markup=False, end="")
    if err:
        console.print(err, markup=False, end="")
    if rc != 0:
        console.print("[red]✗ The restore failed[/red]")
        if backup_id:
            console.print(go_back)
        return False, [*checks, *warnings]
    if IGNORED_STATEMENTS in err:
        warnings.append(
            _warning(
                "import restore",
                f"the restore of '{dest['db_name']}' reported errors and ignored some statements",
                "Usually roles and ACLs that are skipped, but it can also be lost data: read the output above "
                "and compare the instance with the source.",
            )
        )
    if NEUTRALIZE_SKIPPED in err:
        warnings.append(_neutralize_warning("import neutralize", dest["db_name"]))
    ok = verify()
    if not ok and backup_id:
        console.print(go_back)
    return ok, [*checks, *warnings]
