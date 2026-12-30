"""`seeding.run_import`: the orchestration of `rkd instance import-db` (#357)."""

import subprocess
import zipfile

import pytest
from click.testing import CliRunner
from rich.console import Console

from rocketdoo.cli import main
from rocketdoo.core import history
from rocketdoo.core.instance import config_manager, db_seed, deployer_docker, deployer_native, preflight, seeding

GREEN = [{"name": "x", "level": "block", "ok": True, "detail": "ok", "hint": ""}]
RED = [{"name": "x", "level": "block", "ok": False, "detail": "no", "hint": "fix"}]
DEST = {
    "env": "stage",
    "type": "docker",
    "db_user": "odoo_stage",
    "db_name": "odoo_stage",
    "dir": "/d",
    "host": ("h", 22),
    "odoo_version": "17.0",
}
SOURCE = {**DEST, "env": "prod", "db_user": "odoo_prod", "db_name": "odoo_prod"}


class Fakes:
    def __init__(self, restore_rc=0, restore_err="", export_out="rkd_import_filestore=yes\n", export_rc=0):
        self.calls = []
        self.restore_kwargs = {}
        self.restore_rc, self.restore_err = restore_rc, restore_err
        self.export_out, self.export_rc = export_out, export_rc

    def restore_script(self, seed_dir, **kwargs):
        self.restore_kwargs = kwargs
        return "RESTORE"

    def run(self, script, timeout):
        self.calls.append(("run", script))
        if script == "RESTORE":
            return self.restore_rc, "", self.restore_err
        return self.export_rc, self.export_out, "export failed" if self.export_rc else ""

    def ssh(self, command):
        self.calls.append(("ssh", command))
        return True

    def rsync(self, local, remote, opts):
        self.calls.append(("rsync", remote, opts))
        return True

    def verify(self):
        self.calls.append(("verify",))
        return True

    def kinds(self):
        return [c[0] for c in self.calls]


@pytest.fixture
def green(monkeypatch):
    monkeypatch.setattr(seeding.preflight, "import_run", lambda *a, **k: list(GREEN))


def _go(fakes, *, source=None, file=None, dry_run=False):
    return seeding.run_import(
        env="stage",
        dest=DEST,
        source=source,
        file=file,
        dry_run=dry_run,
        auth={},
        vps={},
        domain="erp.example.com",
        restore_script=fakes.restore_script,
        run=fakes.run,
        ssh=fakes.ssh,
        rsync=fakes.rsync,
        verify=fakes.verify,
        console=Console(quiet=True),
    )


def _names(checks):
    return [c["name"] for c in checks]


def test_a_dump_file_is_shipped_private_and_restored_as_custom(green, tmp_path):
    dump = tmp_path / "prod.dump"
    dump.write_bytes(b"PGDMPdata")
    fakes = Fakes()

    ok, _ = _go(fakes, file=dump)

    assert ok
    assert fakes.calls[0] == ("rsync", "/var/tmp/rkd-seed-stage/", ["--copy-links", "--chmod=D700,F600"])
    assert fakes.restore_kwargs["replace"] is True
    assert fakes.restore_kwargs["dump_format"] == "custom"
    assert fakes.restore_kwargs["mark"] == "prod.dump"
    assert fakes.restore_kwargs["source_db"] == "odoo_stage"
    assert fakes.kinds() == ["rsync", "run", "ssh", "verify"]


def test_an_odoo_zip_is_restored_as_plain_with_its_filestore(green, tmp_path):
    path = tmp_path / "b.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("dump.sql", "x")
        zf.writestr("filestore/a/b", "y")
    fakes = Fakes()

    ok, _ = _go(fakes, file=path)

    assert ok
    assert fakes.restore_kwargs["dump_format"] == "plain"
    assert fakes.restore_kwargs["has_filestore"] is True


def test_from_env_exports_on_the_server_and_ships_nothing(green):
    fakes = Fakes()

    ok, _ = _go(fakes, source=SOURCE)

    assert ok
    assert "rsync" not in fakes.kinds()
    assert fakes.calls[0][0] == "run" and "pg_dump" in fakes.calls[0][1]
    assert fakes.restore_kwargs["mark"] == "prod"
    assert fakes.restore_kwargs["source_db"] == "odoo_prod"
    assert fakes.restore_kwargs["dump_format"] == "custom"


def test_a_failed_restore_still_cleans_up_and_does_not_verify(green):
    fakes = Fakes(restore_rc=2)

    ok, _ = _go(fakes, source=SOURCE)

    assert not ok
    assert ("ssh", "rm -rf /var/tmp/rkd-seed-stage") in fakes.calls
    assert "verify" not in fakes.kinds()


def test_a_failed_export_stops_before_the_restore_and_cleans_up(green):
    fakes = Fakes(export_rc=1)

    ok, _ = _go(fakes, source=SOURCE)

    assert not ok
    assert fakes.restore_kwargs == {}
    assert ("ssh", "rm -rf /var/tmp/rkd-seed-stage") in fakes.calls


def test_a_dry_run_touches_nothing(green):
    fakes = Fakes()

    ok, _ = _go(fakes, source=SOURCE, dry_run=True)

    assert ok
    assert fakes.calls == []


def test_a_blocking_check_stops_everything(monkeypatch):
    monkeypatch.setattr(seeding.preflight, "import_run", lambda *a, **k: list(RED))
    fakes = Fakes()

    ok, checks = _go(fakes, source=SOURCE)

    assert not ok and checks == RED
    assert fakes.calls == []


def test_ignored_statements_become_a_warning(green):
    ok, checks = _go(Fakes(restore_err=db_seed.RESTORE_WARNING), source=SOURCE)

    assert ok
    warning = [c for c in checks if c["name"] == "import restore"]
    assert warning and warning[0]["level"] == "warn"


def test_a_missing_filestore_is_a_warning_and_is_restored_without_one(green):
    fakes = Fakes(export_out="rkd_import_filestore=no\n")

    ok, checks = _go(fakes, source=SOURCE)

    assert ok
    assert "import filestore" in _names(checks)
    assert fakes.restore_kwargs["has_filestore"] is False


def test_the_destination_series_reaches_the_restore_script(green):
    fakes = Fakes()

    _go(fakes, source=SOURCE)

    assert fakes.restore_kwargs["odoo_version"] == "17.0"


def test_a_skipped_odoo_neutralize_is_a_warning(green):
    fakes = Fakes(restore_err=db_seed.NEUTRALIZE_SKIPPED + "\n")

    ok, checks = _go(fakes, source=SOURCE)

    assert ok
    warning = next(c for c in checks if c["name"] == "import neutralize")
    assert warning["level"] == "warn" and not warning["ok"]


def test_the_real_preflight_is_the_one_called():
    assert seeding.preflight is preflight


FACTS = {
    "free_tmp_kb": str(500 * 1024 * 1024),
    "free_data_kb": str(500 * 1024 * 1024),
    "dest_ready": "yes",
    "dest_pg_num": "160000",
    "source_exists": "1",
    "source_db_bytes": str(1024 * 1024),
    "source_pg_num": "160000",
    "source_filestore_kb": "1024",
    "done": "yes",
}


class _Vps:
    """subprocess.run stand-in: records every script and answers the facts probe and the export."""

    def __init__(self):
        self.calls = []

    def __call__(self, args, **kwargs):
        self.calls.append((list(args), kwargs))
        script = kwargs.get("input") or ""
        if "free_tmp_kb" in script:
            stdout = "".join(f"{k}={v}\n" for k, v in FACTS.items())
        elif "pg_dump" in script:
            stdout = "rkd_import_filestore=yes\n"
        else:
            stdout = ""
        return subprocess.CompletedProcess(args, returncode=0, stdout=stdout, stderr="")

    def scripts(self):
        return [kw["input"] for _, kw in self.calls if kw.get("input")]

    def rsyncs(self):
        return [args for args, _ in self.calls if args[0] == "rsync"]


VPS_CFG = {"host": "vps.example.com", "user": "ubuntu", "port": 22, "auth_method": "ssh_key", "ssh_key": "~/.ssh/id_rsa"}


def _cfg(env, kind="docker"):
    cfg = {
        "type": kind,
        "vps": VPS_CFG,
        "odoo_version": "18.0",
        "domain": f"{env}.example.com",
        "db_user": f"odoo_{env}",
    }
    if kind == "docker":
        cfg.update(odoo_tag="18.0", db_version="16", pg_profile="small", remote_path=f"/opt/odoo-acme-{env}")
    return cfg


@pytest.fixture
def vps(monkeypatch):
    fake = _Vps()
    monkeypatch.setattr(subprocess, "run", fake)
    for cls in (deployer_docker.DockerInstanceDeployer, deployer_native.NativeInstanceDeployer):
        monkeypatch.setattr(cls, "_verify_odoo_answers", lambda self: True)
    return fake


def _deployer(tmp_path, kind, env="stage"):
    cls = deployer_docker.DockerInstanceDeployer if kind == "docker" else deployer_native.NativeInstanceDeployer
    return cls(env, _cfg(env, kind), tmp_path)


KINDS = pytest.mark.parametrize("kind", ["docker", "native"])


@pytest.mark.usefixtures("green_preflight")
class TestImportDatabase:
    @pytest.mark.parametrize(("kind", "source_kind"), [("docker", "docker"), ("docker", "native"), ("native", "docker")])
    def test_from_env_exports_the_source_and_restores_the_destination(self, tmp_path, vps, kind, source_kind):
        deployer = _deployer(tmp_path, kind)

        assert deployer.import_database(source_env="prod", source_cfg=_cfg("prod", source_kind))

        export, restore = [s for s in vps.scripts() if "free_tmp_kb" not in s]
        if source_kind == "docker":
            assert "cd /opt/odoo-acme-prod/prod" in export
        else:
            assert "sudo -u postgres pg_dump" in export
        if kind == "docker":
            assert "cd /opt/odoo-acme-stage/stage" in restore
            assert "docker compose stop web" in restore
            assert "docker compose up -d web" in restore
        else:
            assert "sudo systemctl stop odoo" in restore
            assert "sudo systemctl start odoo" in restore
        assert vps.rsyncs() == []
        assert preflight.blocking(deployer.checks) == []

    @KINDS
    def test_a_file_is_shipped_with_copy_links_to_the_seed_dir(self, tmp_path, vps, kind):
        dump = tmp_path / "prod.dump"
        dump.write_bytes(b"PGDMPdata")

        assert _deployer(tmp_path, kind).import_database(file=dump)

        (rsync,) = vps.rsyncs()
        assert "--copy-links" in rsync
        assert rsync[-1].endswith(":/var/tmp/rkd-seed-stage/")

    @KINDS
    def test_a_dry_run_only_reads(self, tmp_path, vps, kind):
        assert _deployer(tmp_path, kind).import_database(source_env="prod", source_cfg=_cfg("prod", "docker"), dry_run=True)

        assert len(vps.scripts()) == 1 and "free_tmp_kb" in vps.scripts()[0]
        assert vps.rsyncs() == []

    @pytest.mark.parametrize(("host", "blocked"), [("vps.example.com", "native pair"), ("other.example.com", "same host")])
    def test_two_native_environments_are_blocked_before_anything_is_sent(self, tmp_path, vps, host, blocked):
        source = {**_cfg("prod", "native"), "vps": {**VPS_CFG, "host": host}}
        deployer = _deployer(tmp_path, "native")

        assert not deployer.import_database(source_env="prod", source_cfg=source)

        assert blocked in [c["name"] for c in preflight.blocking(deployer.checks)]
        assert vps.calls == []


class _FakeConfig:
    def __init__(self, project_path):
        pass

    def exists(self):
        return True

    def get_env(self, env):
        return {**_cfg(env), "db_name": f"db_{env}"}


class _FakeDeployer:
    instances = []
    outcome = True

    def __init__(self, env, cfg, path):
        self.checks = [
            {"name": "import filestore", "level": "warn", "ok": False, "detail": "no filestore here", "hint": "check it"}
        ]
        self.kwargs = None
        _FakeDeployer.instances.append(self)

    def import_database(self, **kwargs):
        self.kwargs = kwargs
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


class TestTheCommand:
    @pytest.fixture(autouse=True)
    def _fakes(self, tmp_path, monkeypatch):
        _FakeDeployer.instances = []
        _FakeDeployer.outcome = True
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(config_manager, "InstanceConfigManager", _FakeConfig)
        monkeypatch.setattr(deployer_docker, "DockerInstanceDeployer", _FakeDeployer)
        self.tmp_path = tmp_path

    def _invoke(self, *args, input=None):
        return CliRunner().invoke(main, ["instance", "import-db", *args], input=input)

    @pytest.mark.parametrize("args", [["--env", "stage"], ["--env", "stage", "--from-env", "prod", "--file", "x.sql"]])
    def test_exactly_one_source_is_required(self, args):
        (self.tmp_path / "x.sql").write_text("SELECT 1;")

        result = self._invoke(*args)

        assert result.exit_code != 0
        assert _FakeDeployer.instances == []

    def test_an_environment_cannot_import_from_itself(self):
        result = self._invoke("--env", "stage", "--from-env", "stage")

        assert result.exit_code != 0
        assert _FakeDeployer.instances == []

    def test_prod_needs_the_word_prod(self):
        result = self._invoke("--env", "prod", "--from-env", "stage", input="stage\n")

        assert result.exit_code == 1
        assert "PRODUCTION" in result.output
        assert _FakeDeployer.instances == []

    def test_yes_and_dry_run_do_not_ask(self):
        assert self._invoke("--env", "prod", "--from-env", "stage", "--yes").exit_code == 0
        dry = self._invoke("--env", "prod", "--from-env", "stage", "--dry-run")

        assert dry.exit_code == 0
        assert "Type 'prod'" not in dry.output
        assert _FakeDeployer.instances[-1].kwargs["dry_run"] is True
        assert "nothing was imported" in dry.output

    def test_a_declined_stage_prompt_cancels(self):
        result = self._invoke("--env", "stage", "--from-env", "prod", input="n\n")

        assert result.exit_code == 1 and _FakeDeployer.instances == []

    def test_a_failure_exits_1_and_an_interrupt_130(self):
        _FakeDeployer.outcome = False
        assert self._invoke("--env", "stage", "--from-env", "prod", "-y").exit_code == 1
        _FakeDeployer.outcome = KeyboardInterrupt()
        assert self._invoke("--env", "stage", "--from-env", "prod", "-y").exit_code == 130

    def test_success_names_the_source_and_the_secrets_file_and_repeats_warnings(self):
        result = self._invoke("--env", "stage", "--from-env", "prod", "-y")

        assert result.exit_code == 0
        assert "prod (db_prod)" in result.output
        assert "instance_stage_db.env" in result.output
        assert "no filestore here" in result.output
        assert _FakeDeployer.instances[0].kwargs["source_cfg"]["db_name"] == "db_prod"
        assert _FakeDeployer.instances[0].kwargs["source_env"] == "prod"

    @pytest.mark.parametrize(("version", "named"), [("18.0", True), ("15.0", False)])
    def test_the_panel_names_odoo_neutralize_only_when_it_ran(self, monkeypatch, version, named):
        monkeypatch.setattr(_FakeConfig, "get_env", lambda self, env: {**_cfg(env), "odoo_version": version})

        result = self._invoke("--env", "stage", "--from-env", "prod", "-y")

        assert result.exit_code == 0
        assert ("ran odoo neutralize" in result.output) is named

    def test_a_file_reaches_the_deployer_as_a_path(self):
        dump = self.tmp_path / "b.dump"
        dump.write_bytes(b"PGDMP")

        result = self._invoke("--env", "stage", "--file", str(dump), "-y")

        assert result.exit_code == 0
        kwargs = _FakeDeployer.instances[0].kwargs
        assert kwargs["file"] == dump and kwargs["source_env"] == ""


BACKUP_CHECK = {"name": "backup", "level": "block", "ok": True, "detail": "d", "hint": ""}


class TestBackupFirst:
    def _go(self, fakes, monkeypatch, *, ok=True, check=BACKUP_CHECK, dry_run=False):
        monkeypatch.setattr(seeding.preflight, "import_run", lambda *a, **k: [*GREEN, check])

        def backup():
            fakes.calls.append(("backup",))
            return "20260101T000000Z" if ok else ""

        return seeding.run_import(
            env="stage",
            dest=DEST,
            source=SOURCE,
            file=None,
            dry_run=dry_run,
            auth={},
            vps={},
            domain="",
            restore_script=fakes.restore_script,
            run=fakes.run,
            ssh=fakes.ssh,
            rsync=fakes.rsync,
            verify=fakes.verify,
            console=Console(quiet=True),
            backup=backup,
        )

    def test_the_backup_comes_before_the_export_and_the_restore(self, monkeypatch):
        fakes = Fakes()

        ok, _ = self._go(fakes, monkeypatch)

        assert ok
        assert fakes.kinds() == ["backup", "run", "run", "ssh", "verify"]
        assert fakes.calls[2] == ("run", "RESTORE")

    def test_a_failed_backup_sends_nothing_else(self, monkeypatch):
        fakes = Fakes()

        ok, _ = self._go(fakes, monkeypatch, ok=False)

        assert not ok
        assert fakes.kinds() == ["backup"]

    def test_without_a_database_it_warns_and_goes_on(self, monkeypatch):
        fakes = Fakes()

        ok, _ = self._go(fakes, monkeypatch, check={**BACKUP_CHECK, "level": "warn", "ok": False})

        assert ok and "backup" not in fakes.kinds()

    def test_a_dry_run_does_not_back_up(self, monkeypatch):
        fakes = Fakes()

        assert self._go(fakes, monkeypatch, dry_run=True)[0]

        assert fakes.calls == []

    @pytest.mark.parametrize("answers", [True, False])
    def test_a_failure_after_the_backup_names_the_way_back(self, monkeypatch, answers):
        fakes = Fakes(restore_rc=1 if answers else 0)
        fakes.verify = lambda: answers
        console = Console(width=200)
        monkeypatch.setattr(seeding.preflight, "import_run", lambda *a, **k: [*GREEN, BACKUP_CHECK])

        with console.capture() as captured:
            ok, _ = seeding.run_import(
                env="stage",
                dest=DEST,
                source=SOURCE,
                file=None,
                dry_run=False,
                auth={},
                vps={},
                domain="",
                restore_script=fakes.restore_script,
                run=fakes.run,
                ssh=fakes.ssh,
                rsync=fakes.rsync,
                verify=fakes.verify,
                console=console,
                backup=lambda: "20260101T000000Z",
            )

        assert not ok
        assert "rkd instance backup restore --env stage --backup 20260101T000000Z" in captured.get()


@pytest.mark.usefixtures("green_preflight")
@KINDS
def test_import_with_backup_records_one_entry(tmp_path, monkeypatch, vps, kind):
    deployer = _deployer(tmp_path, kind)
    made = []
    monkeypatch.setattr(deployer, "_create_backup", lambda backup_id, keep: made.append((backup_id, keep)) or True)
    extra = {
        "dest_exists": "1",
        "dest_db_count": "1",
        "dest_db_bytes": "1024",
        "dest_filestore_kb": "1",
        "free_home_kb": str(500 * 1024 * 1024),
    }
    for key, value in extra.items():
        monkeypatch.setitem(FACTS, key, value)

    assert deployer.import_database(source_env="prod", source_cfg=_cfg("prod", "docker"), backup=True)

    ((_, keep),) = made
    assert keep is None
    (entry,) = history.read(tmp_path)
    assert entry["kind"] == "import-db"


@pytest.mark.usefixtures("green_preflight")
@KINDS
def test_every_import_takes_the_lock_of_the_environment(tmp_path, vps, kind):
    deployer = _deployer(tmp_path, kind)

    assert deployer.import_database(source_env="prod", source_cfg=_cfg("prod", "docker"))

    restore = vps.scripts()[-1]
    assert restore.index("flock -n 9") < restore.index("dropdb")
