"""Describe, inspect and stage the databases `rkd instance import-db` brings in.

Pure and stdlib-only: nothing here prints, asks or touches a server. A file is
recognised by its content and never trusted by its name, and one bad member
rejects the whole archive instead of being skipped.
"""

import json
import os
import re
import shlex
import shutil
import tarfile
import zipfile
from pathlib import Path

from .db_seed import DUMP_FILE, FILESTORE_FILE, FILESTORE_ROOT, SQL_FILE, neutralize_sql

_PG_MAGIC = b"PGDMP"
_DUMP_MEMBER = "dump.sql"
_FILESTORE_DIR = "filestore/"
_DRIVE = re.compile(r"^[A-Za-z]:")
_FILESTORE_FLAG = "rkd_import_filestore="
_NO_STDIN = "</dev/null"
_DOCKER_ROOT = "$(docker info -f '{{.DockerRootDir}}' 2>/dev/null || echo /var/lib/docker)"


def endpoint(env: str, cfg: dict) -> dict:
    """Describe an environment without building its deployer, which may ask for a password."""
    vps = cfg.get("vps") or {}
    db_user = cfg.get("db_user") or f"odoo_{env}"
    is_docker = cfg.get("type") == "docker"
    remote_path = cfg.get("remote_path") or f"/opt/odoo-{env}"
    return {
        "env": env,
        "type": cfg.get("type"),
        "db_user": db_user,
        "db_name": cfg.get("db_name") or db_user,
        "dir": f"{remote_path}/{env}" if is_docker else "",
        "host": (str(vps.get("host", "")).strip().lower(), int(vps.get("port") or 22)),
        "odoo_version": str(cfg.get("odoo_version") or ""),
    }


def _result(fmt="", size=0, has_filestore=False, odoo_version="", error=""):
    return {
        "format": fmt,
        "bytes": size,
        "has_filestore": has_filestore,
        "odoo_version": odoo_version,
        "error": error,
    }


def unsafe_member(name: str) -> bool:
    """True for an archive member name that could land outside the extraction root."""
    return name.startswith("/") or "\\" in name or bool(_DRIVE.match(name)) or ".." in name.split("/")


def _inspect_zip(path: Path) -> dict:
    with zipfile.ZipFile(path) as zf:
        infos = zf.infolist()
        bad = [i.filename for i in infos if unsafe_member(i.filename)]
        if bad:
            return _result(error=f"unsafe path inside the archive: {bad[0]!r}")
        names = {i.filename for i in infos}
        if _DUMP_MEMBER not in names:
            return _result(
                error=f"not an Odoo database zip: it has no {_DUMP_MEMBER} (expected the zip of the Odoo database manager)"
            )
        files = [i for i in infos if i.filename.startswith(_FILESTORE_DIR) and not i.is_dir()]
        size = zf.getinfo(_DUMP_MEMBER).file_size + sum(i.file_size for i in files)
        version = ""
        if "manifest.json" in names:
            try:
                version = str(json.loads(zf.read("manifest.json")).get("major_version") or "")
            except (ValueError, AttributeError):
                version = ""
        return _result("odoo_zip", size, bool(files), version)


def inspect_file(path: Path) -> dict:
    """Read-only: format, uncompressed size, filestore, Odoo series, and `error` if unusable."""
    try:
        neutralize_sql("prod", path.name)
        if zipfile.is_zipfile(path):
            return _inspect_zip(path)
        with open(path, "rb") as fh:
            head = fh.read(len(_PG_MAGIC))
        size = path.stat().st_size
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        return _result(error=f"cannot use {path.name}: {exc}")
    if head == _PG_MAGIC:
        return _result("custom", size)
    if path.suffix.lower() == ".sql":
        return _result("plain", size)
    return _result(error=f"unknown format: {path.name} is not an Odoo zip, a pg_dump custom dump or a .sql file")


def stage_file(path: Path, out_dir: Path, db_name: str) -> tuple[str, bool]:
    """Lay the file out as `db.dump`/`db.sql` plus an optional `filestore.tar.gz`.

    Returns the restore format (`custom` or `plain`) and whether a filestore
    was staged. Dumps are symlinked, not copied: they can be many GB.
    """
    info = inspect_file(path)
    fmt = info["format"]
    if fmt in ("custom", "plain"):
        os.symlink(path.resolve(), out_dir / (DUMP_FILE if fmt == "custom" else SQL_FILE))
        return fmt, False
    if fmt != "odoo_zip":
        raise ValueError(info["error"] or f"unknown format {fmt!r}")
    with zipfile.ZipFile(path) as zf:
        with zf.open(_DUMP_MEMBER) as src, open(out_dir / SQL_FILE, "wb") as dst:
            shutil.copyfileobj(src, dst)
        files = [i for i in zf.infolist() if i.filename.startswith(_FILESTORE_DIR) and not i.is_dir()]
        if not files:
            return "plain", False
        with tarfile.open(out_dir / FILESTORE_FILE, "w:gz") as tar:
            for member in files:
                entry = tarfile.TarInfo(f"{db_name}/{member.filename[len(_FILESTORE_DIR) :]}")
                entry.size = member.file_size
                with zf.open(member) as src:
                    tar.addfile(entry, src)
    return "plain", True


def _filestore_tar(db_name: str) -> str:
    root, db = shlex.quote(FILESTORE_ROOT), shlex.quote(db_name)
    present = shlex.quote(f"{FILESTORE_ROOT}/{db_name}")
    return shlex.quote(f"if [ -d {present} ]; then tar -czf - -C {root} {db}; [ $? -le 1 ]; fi")


def export_script(source: dict, seed_dir: str) -> str:
    """Dump `source` into `seed_dir` on the host that runs it, database before filestore."""
    out = shlex.quote(seed_dir)
    dump, tarball = shlex.quote(f"{seed_dir}/{DUMP_FILE}"), shlex.quote(f"{seed_dir}/{FILESTORE_FILE}")
    db, tar = shlex.quote(source["db_name"]), _filestore_tar(source["db_name"])
    lines = ["{", "set -e", "umask 077", f"rm -rf {out}", f"mkdir -p {out}"]
    if source["type"] == "docker":
        lines += [
            f"cd {shlex.quote(source['dir'])}",
            f"docker compose exec -T db pg_dump -U {shlex.quote(source['db_user'])} --format=custom {db} {_NO_STDIN} > {dump}",
            f"docker compose run --rm -T --no-deps -l traefik.enable=false --entrypoint sh web -c {tar} {_NO_STDIN} > {tarball}",
        ]
    else:
        lines += [
            f"sudo -u postgres pg_dump --format=custom {db} {_NO_STDIN} > {dump}",
            f"sudo -u odoo sh -c {tar} {_NO_STDIN} > {tarball}",
        ]
    lines += [
        f"if [ -s {tarball} ]; then echo {_FILESTORE_FLAG}yes; else rm -f {tarball}; echo {_FILESTORE_FLAG}no; fi",
        "}",
    ]
    return "\n".join(lines) + "\n"


def parse_filestore(stdout: str) -> bool | None:
    """Whether the export found a filestore; `None` if the script did not say."""
    for line in stdout.splitlines():
        if line.startswith(_FILESTORE_FLAG):
            return line[len(_FILESTORE_FLAG) :].strip() == "yes"
    return None


def psql(ep: dict, statement: str, database: str = "") -> str:
    """A `$(...)` that answers `statement` on the server of `ep`, against `postgres` by default."""
    if ep["type"] == "docker":
        return (
            f"$(cd {shlex.quote(ep['dir'])} && docker compose exec -T db psql -U {shlex.quote(ep['db_user'])} "
            f"-d {shlex.quote(database or 'postgres')} -tAc {shlex.quote(statement)} {_NO_STDIN} 2>/dev/null)"
        )
    target = f"-d {shlex.quote(database)} " if database else ""
    return f"$(sudo -n -u postgres psql {target}-tAc {shlex.quote(statement)} 2>/dev/null)"


def data_dir(ep: dict) -> str:
    """Where PostgreSQL keeps the databases of `ep`, as a shell word."""
    return f'"{_DOCKER_ROOT}"' if ep["type"] == "docker" else "/var/lib/postgresql"


def ready_test(ep: dict) -> str:
    """A command line that prints `yes` or `no`: whether `ep` is deployed and can be read."""
    if ep["type"] == "docker":
        compose = shlex.quote(f"{ep['dir']}/docker-compose.yml")
        return (
            f"[ -f {compose} ] && (cd {shlex.quote(ep['dir'])} && "
            f"docker compose ps --status running -q db {_NO_STDIN} | grep -q .) && echo yes || echo no"
        )
    return "systemctl cat odoo >/dev/null 2>&1 && echo yes || echo no"


def size_lines(prefix: str, ep: dict) -> list[str]:
    """Facts on the database of `ep`: whether it exists, its bytes and the KB of its filestore."""
    name = ep["db_name"].replace("'", "''")
    filestore = shlex.quote(f"{FILESTORE_ROOT}/{ep['db_name']}")
    if ep["type"] == "docker":
        du = f"docker compose exec -T web du -sk {filestore} {_NO_STDIN}"
        du = f"$(cd {shlex.quote(ep['dir'])} && {du} 2>/dev/null | cut -f1)"
    else:
        du = f"$(sudo -n du -sk {filestore} 2>/dev/null | cut -f1)"
    exists = f"SELECT 1 FROM pg_database WHERE datname = '{name}'"
    size = f"SELECT pg_database_size('{name}')"
    return [
        f"echo {prefix}_exists={psql(ep, exists)}",
        f"echo {prefix}_db_bytes={psql(ep, size)}",
        f"echo {prefix}_filestore_kb={du}",
    ]


def facts_script(dest: dict, source: dict | None = None, *, backup: bool = False) -> str:
    """One read-only session that prints `key=value` facts about the host, `dest` and `source`."""
    pg_version = "SHOW server_version_num"
    lines = [
        "{",
        "echo free_tmp_kb=$(df -Pk /var/tmp | awk 'NR==2 {print $4}')",
        f"echo free_data_kb=$(df -Pk {data_dir(dest)} | awk 'NR==2 {{print $4}}')",
        f"echo dest_ready=$({ready_test(dest)})",
        f"echo dest_pg_num={psql(dest, pg_version)}",
    ]
    if source is not None:
        exists, size, filestore = size_lines("source", source)
        lines += [exists, size, f"echo source_pg_num={psql(source, pg_version)}", filestore]
    if backup:
        name = dest["db_name"].replace("'", "''")
        count = f"SELECT count(*) FROM pg_database WHERE datname = '{name}'"
        lines += [
            f"echo dest_db_count={psql(dest, count)}",
            *size_lines("dest", dest),
            "echo free_home_kb=$(df -Pk \"$HOME\" | awk 'NR==2 {print $4}')",
        ]
    lines += ["echo done=yes", "exit 0", "}"]
    return "\n".join(lines) + "\n"
