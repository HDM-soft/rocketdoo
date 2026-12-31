"""Backups of a deployed instance: the scripts, run for real, and the deployer operations (#404)."""

import fcntl
import os
import re
import shutil
import stat
import subprocess
from datetime import datetime, timezone

import pytest

from rocketdoo.core import history
from rocketdoo.core.instance import backups, base, db_seed, preflight
from tests.test_instance_import import KINDS, _deployer

NATIVE = {"env": "prod", "type": "native", "db_user": "odoo_prod", "db_name": "odoo_prod", "dir": ""}
RELATIVE = ".rkd/instance_backups/prod-opt_odoo"
NEW = "20270101T000000Z"
GIB = 1024 * 1024


class Host:
    """A home directory and fake binaries the scripts run against."""

    def __init__(self, tmp_path, *, home="home", dump_status=0, read_status=0, gzip_status=0):
        self.home = tmp_path / home
        self.bin = tmp_path / "bin"
        filestore = tmp_path / "filestore"
        (filestore / "odoo_prod").mkdir(parents=True)
        self.bin.mkdir()
        self.home.mkdir()
        self.filestore = filestore
        stubs = {
            "sudo": '[ "$1" = -n ] && shift\n[ "$1" = -u ] && shift 2\nexec "$@"',
            "pg_dump": f"printf PGDMPdata\nexit {dump_status}",
            "psql": 'case "$*" in *server_version*) echo 160000;; *pg_database_size*) echo 2048;; *) echo 1;; esac',
            "systemctl": "exit 0",
            "tar": "printf tarbytes",
            "pg_restore": f"exit {read_status}",
            "gzip": f"exit {gzip_status}",
        }
        for name, body in stubs.items():
            (self.bin / name).write_text(f"#!/bin/sh\n{body}\n")
            (self.bin / name).chmod(0o755)

    @property
    def root(self):
        return self.home / RELATIVE

    def run(self, script):
        return subprocess.run(
            ["bash", "-s"],
            input=script.replace("/var/lib/odoo/filestore", str(self.filestore)),
            text=True,
            capture_output=True,
            env={"PATH": f"{self.bin}:/usr/bin:/bin", "HOME": str(self.home)},
        )

    def create(self, backup_id=NEW, keep=3):
        return self.run(backups.create_script(NATIVE, str(self.root), backup_id, keep, 10))

    def old(self, *ids):
        for backup_id in ids:
            (self.root / backup_id).mkdir(parents=True)
            (self.root / backup_id / "db.dump").write_text("x")

    def names(self):
        return sorted(p.name for p in self.root.iterdir())


OLD = ["20260101T000000Z", "20260102T000000Z", "20260103T000000Z", "20260104T000000Z"]


def test_new_id_and_directory():
    assert backups.new_id(datetime(2027, 1, 2, 3, 4, 5, tzinfo=timezone.utc)) == "20270102T030405Z"
    assert backups.ID.fullmatch(backups.new_id())
    assert backups.relative_dir("prod", "/opt/odoo-prod/") == ".rkd/instance_backups/prod-opt_odoo-prod"


def test_a_backup_holds_the_three_files_private(tmp_path):
    host = Host(tmp_path)

    result = host.create()

    assert result.returncode == 0, result.stderr
    final = host.root / NEW
    assert (final / "db.dump").read_bytes() == b"PGDMPdata"
    assert (final / "filestore.tar.gz").read_bytes() == b"tarbytes"
    assert (final / "meta").read_text() == "odoo_prod:10\n"
    assert stat.S_IMODE(final.stat().st_mode) == 0o700
    assert {stat.S_IMODE(p.stat().st_mode) for p in final.iterdir()} == {0o600}


@pytest.mark.parametrize(("keep", "kept"), [(1, [NEW]), (3, [*OLD[2:], NEW])])
def test_pruning_keeps_the_new_one_and_the_newest_before_it(tmp_path, keep, kept):
    host = Host(tmp_path)
    host.old(*OLD)
    (host.root / "manual-copy").mkdir()
    (host.root / "notes.txt").write_text("mine")

    assert host.create(keep=keep).returncode == 0

    assert host.names() == sorted([*kept, "manual-copy", "notes.txt"])


def test_a_failed_export_leaves_no_partial_and_prunes_nothing(tmp_path):
    host = Host(tmp_path, dump_status=1)
    host.old(*OLD)

    assert host.create(keep=1).returncode != 0

    assert host.names() == OLD


def test_an_existing_id_fails_and_is_left_as_it_was(tmp_path):
    host = Host(tmp_path)
    host.old(NEW)

    assert host.create().returncode != 0

    assert host.names() == [NEW]
    assert (host.root / NEW / "db.dump").read_text() == "x"


def test_only_stale_partials_are_removed(tmp_path):
    host = Host(tmp_path)
    stale, recent = host.root / "20260101T000000Z.partial", host.root / "20260102T000000Z.partial"
    stale.mkdir(parents=True)
    recent.mkdir()
    subprocess.run(["touch", "-d", "2 days ago", str(stale)], check=True)

    assert host.create().returncode == 0

    assert host.names() == sorted([recent.name, NEW])


def test_the_facts_list_complete_backups_only(tmp_path):
    host = Host(tmp_path)
    assert host.create().returncode == 0
    host.old(OLD[0])
    (host.root / f"{OLD[1]}.partial").mkdir()
    (host.root / f"{OLD[1]}.partial" / "db.dump").write_text("x")

    result = host.run(backups.facts_script(NATIVE, RELATIVE))

    assert result.returncode == 0, result.stderr
    remote = preflight._parse(result.stdout)
    assert remote["home"] == str(host.home) and remote["dest_exists"] == "1"
    found = backups.parse(remote)
    assert [b["id"] for b in found] == [NEW, OLD[0]]
    assert (found[0]["filestore"], found[0]["db_name"], found[0]["data_kb"]) == (True, "odoo_prod", 10)
    assert (found[1]["filestore"], found[1]["db_name"]) == (False, "")


def test_a_home_with_special_characters(tmp_path):
    host = Host(tmp_path, home="ho me's $x")

    assert host.create().returncode == 0
    remote = preflight._parse(host.run(backups.facts_script(NATIVE, RELATIVE)).stdout)

    assert [b["id"] for b in backups.parse(remote)] == [NEW]


@pytest.mark.parametrize("ep", [NATIVE, {**NATIVE, "type": "docker", "dir": "/opt/a b/prod"}])
def test_the_scripts_are_braced_valid_bash(ep):
    for script in (backups.facts_script(ep, RELATIVE), backups.create_script(ep, "/home/u s/r", NEW, 3, 1)):
        assert script.startswith("{\n") and script.endswith("}\n")
        subprocess.run(["bash", "-n"], input=script, text=True, check=True)


def test_parse_drops_malformed_records():
    record = "bad;1;yes;a:1 20260101T000000Z;x;yes;a:1 20260101T000000Z;1;yes 20260102T000000Z;1;no;a:2"

    assert [b["id"] for b in backups.parse({"backups": record})] == ["20260102T000000Z"]


FACTS = {
    "reachable": "yes",
    "home": "/home/ubuntu",
    "free_home_kb": str(100 * GIB),
    "free_data_kb": str(100 * GIB),
    "dest_ready": "yes",
    "dest_pg_num": "160000",
    "dest_exists": "1",
    "dest_db_bytes": str(GIB * 1024),
    "dest_filestore_kb": str(GIB),
}


def _failing(checks):
    return [c["name"] for c in preflight.blocking(checks)]


@pytest.mark.parametrize(
    ("facts", "failed"),
    [
        ({}, []),
        ({"home": "/home/a b"}, ["home directory"]),
        ({"dest_ready": "no"}, ["destination"]),
        ({"dest_pg_num": ""}, ["database"]),
        ({"dest_exists": ""}, ["database"]),
        ({"free_home_kb": str(3 * GIB - 1)}, ["disk space"]),
        ({"free_home_kb": str(3 * GIB)}, []),
        ({"free_home_kb": ""}, ["disk space"]),
        ({"dest_db_bytes": ""}, ["disk space"]),
    ],
)
def test_create_checks(facts, failed):
    assert _failing(backups.create_checks(NATIVE, {**FACTS, **facts})) == failed


def test_create_checks_say_when_the_filestore_was_not_measured():
    checks = backups.create_checks(NATIVE, {**FACTS, "dest_filestore_kb": ""})

    assert "could not be measured" in checks[-1]["detail"] and checks[-1]["ok"]


BACKUP = {"id": NEW, "kb": 1, "filestore": True, "db_name": "odoo_prod", "data_kb": 4 * GIB}


@pytest.mark.parametrize(
    ("facts", "backup", "failed"),
    [
        ({}, {}, []),
        ({"dest_ready": "no"}, {}, ["destination"]),
        ({}, {"db_name": ""}, ["backup metadata"]),
        ({}, {"db_name": "a;b"}, ["backup metadata"]),
        ({"free_data_kb": str(4 * GIB)}, {}, []),
        ({"free_data_kb": str(4 * GIB - 1)}, {}, ["disk space"]),
        ({"free_data_kb": ""}, {}, ["disk space"]),
    ],
)
def test_restore_checks(facts, backup, failed):
    assert _failing(backups.restore_checks(NATIVE, {**FACTS, **facts}, {**BACKUP, **backup})) == failed


def test_a_backup_without_a_filestore_only_warns():
    checks = backups.restore_checks(NATIVE, FACTS, {**BACKUP, "filestore": False})

    assert not preflight.blocking(checks)
    assert [c["name"] for c in checks if not c["ok"]] == ["filestore"]


class Vps:
    """subprocess.run stand-in: answers the facts probe and records every script."""

    def __init__(self, facts=FACTS, rc=0, err="", out=""):
        self.facts, self.rc, self.err, self.out = facts, rc, err, out
        self.scripts = []

    def __call__(self, args, **kwargs):
        script = kwargs.get("input") or ""
        self.scripts.append(script)
        if "free_home_kb" in script:
            records = f"{NEW};1;yes;odoo_old:10"
            out = "".join(f"{k}={v}\n" for k, v in {**self.facts, "backups": records, "done": "yes"}.items())
            return subprocess.CompletedProcess(args, 0, out, "")
        return subprocess.CompletedProcess(args, self.rc, self.out, self.err)


def _wire(monkeypatch, tmp_path, kind, **kwargs):
    vps = Vps(**kwargs)
    monkeypatch.setattr(base.subprocess, "run", vps)
    deployer = _deployer(tmp_path, kind, "prod")
    monkeypatch.setattr(deployer, "_verify_odoo_answers", lambda: True)
    return deployer, vps


@KINDS
class TestDeployerBackups:
    def test_create_exports_and_records_the_id(self, tmp_path, monkeypatch, kind):
        deployer, vps = _wire(monkeypatch, tmp_path, kind)

        assert deployer.create_backup(keep=2)

        (entry,) = history.read(tmp_path)
        assert (entry["kind"], entry["outcome"]) == ("backup", "success")
        assert "/home/ubuntu/.rkd/instance_backups/prod-" in vps.scripts[-1] and entry["source"] in vps.scripts[-1]

    def test_a_blocker_exports_nothing(self, tmp_path, monkeypatch, kind):
        deployer, vps = _wire(monkeypatch, tmp_path, kind, facts={**FACTS, "free_home_kb": "1"})

        assert not deployer.create_backup()

        assert len(vps.scripts) == 1
        assert history.read(tmp_path)[0]["blocking"] == ["disk space"]

    def test_a_failed_prune_is_a_warning(self, tmp_path, monkeypatch, kind):
        deployer, _ = _wire(monkeypatch, tmp_path, kind, err=backups.PRUNE_WARNING)

        assert deployer.create_backup()

        assert deployer.checks[-1]["name"] == "backup prune"

    def test_an_invalid_identifier_opens_no_session(self, tmp_path, monkeypatch, kind):
        deployer, vps = _wire(monkeypatch, tmp_path, kind)
        deployer.db_name = "a;b"

        assert not deployer.create_backup()
        assert deployer.list_backups() is None
        assert not deployer.restore_backup(NEW)

        assert vps.scripts == []

    def test_a_malformed_id_opens_no_session(self, tmp_path, monkeypatch, kind):
        deployer, vps = _wire(monkeypatch, tmp_path, kind)

        assert not deployer.restore_backup("../x")

        assert vps.scripts == []

    def test_an_unknown_id_restores_nothing(self, tmp_path, monkeypatch, kind):
        deployer, vps = _wire(monkeypatch, tmp_path, kind)

        assert not deployer.restore_backup("20200101T000000Z")

        assert len(vps.scripts) == 1

    def test_list_reads_the_backups(self, tmp_path, monkeypatch, kind):
        deployer, _ = _wire(monkeypatch, tmp_path, kind)

        assert [b["id"] for b in deployer.list_backups()] == [NEW]
        assert history.read(tmp_path) == []

    def test_restore_never_removes_the_backup_and_is_recorded(self, tmp_path, monkeypatch, kind):
        deployer, vps = _wire(monkeypatch, tmp_path, kind)

        assert deployer.restore_backup(NEW)

        script = vps.scripts[-1]
        assert "instance_backups/prod-" in script and "odoo_old" in script
        assert not re.search(r"rm [^;\n']*instance_backups", script)
        assert "dropdb" in script and "database.uuid" not in script
        (entry,) = history.read(tmp_path)
        assert (entry["kind"], entry["source"], entry["outcome"]) == ("restore", NEW, "success")

    def test_a_restore_that_ignored_statements_is_not_a_success(self, tmp_path, monkeypatch, kind):
        deployer, _ = _wire(monkeypatch, tmp_path, kind, err=db_seed.RESTORE_WARNING)

        assert not deployer.restore_backup(NEW)

        assert history.read(tmp_path)[0]["blocking"] == ["backup restore"]

    def test_a_failed_restore_says_the_backup_is_still_there(self, tmp_path, monkeypatch, kind):
        deployer, _ = _wire(monkeypatch, tmp_path, kind, rc=1)

        with base.console.capture() as captured:
            assert not deployer.restore_backup(NEW)

        out = " ".join(captured.get().split())
        assert "still on the server" in out and f"--backup {NEW}" in out


@pytest.mark.parametrize("failing", ["read_status", "gzip_status"])
def test_an_archive_that_does_not_read_back_is_not_kept_and_prunes_nothing(tmp_path, failing):
    host = Host(tmp_path, **{failing: 1})
    host.old(*OLD)

    result = host.create(keep=1)

    assert result.returncode != 0
    assert host.names() == OLD


def test_without_keep_nothing_is_pruned(tmp_path):
    host = Host(tmp_path)
    host.old(*OLD)

    assert host.create(keep=None).returncode == 0
    assert host.names() == [*OLD, NEW]


def test_every_backup_that_cannot_be_removed_is_reported(tmp_path):
    host = Host(tmp_path)
    host.old(*OLD)
    rm = host.bin / "rm"
    rm.write_text(f'#!/bin/sh\ncase "$*" in *{OLD[2]}*) exit 1;; esac\nexec /bin/rm "$@"\n')
    rm.chmod(0o755)

    result = host.create(keep=1)

    assert result.returncode == 0, result.stderr
    assert backups.PRUNE_WARNING in result.stderr
    assert host.names() == [OLD[2], NEW]


@pytest.mark.skipif(not shutil.which("flock"), reason="flock not installed")
def test_a_locked_directory_is_left_alone(tmp_path):
    host = Host(tmp_path)
    host.old(*OLD)
    descriptor = os.open(host.root, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)

        create = host.create(keep=1)
        restore = host.run(backups.lock_script("prod", "/opt/odoo") + "echo restoring\n")
    finally:
        os.close(descriptor)

    for result in (create, restore):
        assert result.returncode == 4
        assert backups.LOCKED in result.stderr
    assert "restoring" not in restore.stdout
    assert host.names() == OLD
    assert host.create().returncode == 0


def test_the_restore_needs_the_largest_of_the_two_sizes():
    backup = {"id": NEW, "kb": 50 * 1024 * 1024, "filestore": True, "db_name": "odoo_prod", "data_kb": 1}
    remote = {**FACTS, "free_data_kb": str(10 * 1024 * 1024)}

    assert "disk space" in _failing(backups.restore_checks(NATIVE, remote, backup))


def test_the_filestore_is_only_measured_when_asked():
    assert "du -sk" not in backups.facts_script(NATIVE, RELATIVE, measure_filestore=False).split("backups=")[0]
    assert "du -sk" in backups.facts_script(NATIVE, RELATIVE).split("backups=")[0]


@KINDS
class TestDeployerBackupMessages:
    def test_a_backup_without_filestore_warns_and_hides_the_raw_line(self, tmp_path, monkeypatch, kind, capsys):
        deployer, _ = _wire(monkeypatch, tmp_path, kind, out="rkd_import_filestore=no\n")

        assert deployer.create_backup()

        assert deployer.checks[-1]["name"] == "backup filestore"
        assert "rkd_import_filestore" not in capsys.readouterr().out

    def test_listing_does_not_measure_the_filestore_and_restoring_takes_the_lock(self, tmp_path, monkeypatch, kind, capsys):
        deployer, vps = _wire(monkeypatch, tmp_path, kind)

        assert deployer.list_backups() is not None
        assert deployer.restore_backup(NEW)

        assert "filestore_kb=" not in vps.scripts[0]
        assert "flock -n 9" in vps.scripts[-1]
        assert "(database odoo_old)" in capsys.readouterr().out

    def test_a_failed_restore_says_the_remote_process_may_be_running(self, tmp_path, monkeypatch, kind, capsys):
        deployer, _ = _wire(monkeypatch, tmp_path, kind, rc=1)

        assert not deployer.restore_backup(NEW)

        assert "rkd instance health" in " ".join(capsys.readouterr().out.split())

    def test_a_failed_backup_before_an_import_leaves_a_trace(self, tmp_path, monkeypatch, kind):
        deployer, _ = _wire(monkeypatch, tmp_path, kind)
        monkeypatch.setattr(deployer, "_create_backup", lambda backup_id, keep: False)
        monkeypatch.setattr(base, "run_import", lambda **kwargs: (kwargs["backup"](), []))

        assert not deployer.import_database(source_env="", source_cfg=None, file=tmp_path / "a.dump", backup=True)

        assert history.read(tmp_path)[0]["failed_step"] == "backup"
