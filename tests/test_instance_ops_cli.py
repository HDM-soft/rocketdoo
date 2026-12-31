"""`rkd instance health`, `logs`, `backup` and `status --remote` (#404)."""

import subprocess

import pytest
import yaml
from click.testing import CliRunner

from rocketdoo import instance_cli
from rocketdoo.cli import main
from rocketdoo.core import history
from rocketdoo.core.instance import deployer_docker, deployer_native, health, ssh_utils

ID_NEW, ID_OLD = "20270102T000000Z", "20270101T000000Z"


def _write(root, **environments):
    (root / ".rkd").mkdir(exist_ok=True)
    cfg = {
        "environments": environments
        or {
            "stage": {"type": "docker", "vps": {"host": "h", "ssh_key": "k"}, "domain": "s.example.com"},
            "prod": {"type": "native", "vps": {"host": "h2", "ssh_key": "k"}},
        }
    }
    (root / ".rkd" / "instance.yaml").write_text(yaml.safe_dump(cfg))


def _rkd(*args, **kwargs):
    return CliRunner().invoke(main, ["instance", *args], **kwargs)


def _check(name="x", level="block", ok=True):
    return {"name": name, "level": level, "ok": ok, "detail": f"{name} detail", "hint": ""}


@pytest.fixture
def project(project_dir):
    _write(project_dir)
    return project_dir


class TestHealth:
    @pytest.mark.parametrize(
        ("checks", "code", "last"),
        [
            ([_check()], 0, "Healthy"),
            ([_check(level="warn", ok=False)], 0, "Healthy"),
            ([_check("http", ok=False)], 1, "Problems found"),
        ],
    )
    def test_exit_codes(self, project, monkeypatch, checks, code, last):
        monkeypatch.setattr(health, "run", lambda *a, **k: checks)

        result = _rkd("health", "--env", "stage")

        assert result.exit_code == code, result.output
        assert result.output.rstrip().endswith(last)

    def test_ctrl_c_is_130(self, project, monkeypatch):
        def interrupt(*a, **k):
            raise KeyboardInterrupt

        monkeypatch.setattr(health, "run", interrupt)

        assert _rkd("health", "--env", "stage").exit_code == 130

    def test_a_missing_environment_is_1(self, project_dir):
        _write(project_dir, stage={"vps": {"host": "h"}})

        result = _rkd("health", "--env", "prod")

        assert result.exit_code == 1 and 'Environment "prod" not found' in result.output

    def test_without_instance_yaml_is_1(self, project_dir):
        assert _rkd("health", "--env", "prod").exit_code == 1


class TestLogs:
    @pytest.fixture
    def calls(self, monkeypatch):
        calls = []

        def run(args, **kwargs):
            calls.append((args, kwargs))
            return subprocess.CompletedProcess(args, calls_rc[0])

        calls_rc = [0]
        monkeypatch.setattr(instance_cli.subprocess, "run", run)
        return calls

    def test_the_output_is_inherited_and_stdin_closed(self, project, calls):
        result = _rkd("logs", "--env", "stage", "--tail", "7", "-f")

        assert result.exit_code == 0, result.output
        ((args, kwargs),) = calls
        assert args[-1] == "cd /opt/odoo-stage/stage && docker compose logs --tail 7 -f web"
        assert "capture_output" not in kwargs and "stdout" not in kwargs
        assert kwargs["stdin"] is subprocess.DEVNULL

    def test_a_password_never_reaches_argv(self, project_dir, monkeypatch, calls):
        monkeypatch.setattr(ssh_utils, "check_sshpass", lambda: True)
        monkeypatch.setenv("INSTANCE_STAGE_PASSWORD", "s3cr3t-value")
        _write(project_dir, stage={"vps": {"host": "h", "auth_method": "password", "password": "${INSTANCE_STAGE_PASSWORD}"}})

        assert _rkd("logs", "--env", "stage").exit_code == 0

        ((args, kwargs),) = calls
        assert "s3cr3t-value" not in " ".join(args)
        assert kwargs["env"]["SSHPASS"] == "s3cr3t-value"

    def test_a_remote_failure_is_1(self, project, monkeypatch):
        monkeypatch.setattr(instance_cli.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 255))

        assert _rkd("logs", "--env", "stage").exit_code == 1

    def test_ctrl_c_is_130(self, project, monkeypatch):
        def interrupt(*a, **k):
            raise KeyboardInterrupt

        monkeypatch.setattr(instance_cli.subprocess, "run", interrupt)

        assert _rkd("logs", "--env", "stage", "--follow").exit_code == 130

    def test_an_unsafe_remote_path_does_not_connect(self, project_dir, calls):
        _write(project_dir, stage={"vps": {"host": "h"}, "remote_path": "/opt/a;b"})

        assert _rkd("logs", "--env", "stage").exit_code == 1
        assert calls == []

    def test_tail_must_be_positive(self, project):
        assert _rkd("logs", "--env", "stage", "--tail", "0").exit_code == 2


class FakeDeployer:
    backups = [{"id": ID_NEW, "kb": 2048, "filestore": True}, {"id": ID_OLD, "kb": 1, "filestore": False}]
    ok = True
    calls: list = []

    def __init__(self, env, cfg, path):
        pass

    def create_backup(self, keep):
        self.calls.append(("create", keep))
        return self.ok

    def list_backups(self):
        self.calls.append(("list",))
        return self.backups

    def restore_backup(self, backup_id):
        self.calls.append(("restore", backup_id))
        return self.ok


@pytest.fixture
def fake(project, monkeypatch):
    cls = type("Fake", (FakeDeployer,), {"calls": []})
    monkeypatch.setattr(deployer_docker, "DockerInstanceDeployer", cls)
    monkeypatch.setattr(deployer_native, "NativeInstanceDeployer", cls)
    return cls


class TestBackupCli:
    def test_create_passes_keep(self, fake):
        assert _rkd("backup", "create", "--env", "stage").exit_code == 0
        assert _rkd("backup", "create", "--env", "stage", "--keep", "5").exit_code == 0
        assert fake.calls == [("create", 3), ("create", 5)]

    def test_keep_has_a_minimum_of_one(self, fake):
        assert _rkd("backup", "create", "--env", "stage", "--keep", "0").exit_code == 2

    def test_a_failed_create_is_1(self, fake):
        fake.ok = False
        assert _rkd("backup", "create", "--env", "stage").exit_code == 1

    def test_list(self, fake):
        result = _rkd("backup", "list", "--env", "stage")

        assert result.exit_code == 0
        assert ID_NEW in result.output and "2027-01-02 00:00:00" in result.output

    @pytest.mark.parametrize(("found", "code"), [([], 0), (None, 1)])
    def test_list_without_backups_or_connection(self, fake, found, code):
        fake.backups = found
        assert _rkd("backup", "list", "--env", "stage").exit_code == code

    def test_restore_uses_the_newest_after_confirmation(self, fake):
        result = _rkd("backup", "restore", "--env", "stage", input="y\n")

        assert result.exit_code == 0, result.output
        assert fake.calls[-1] == ("restore", ID_NEW)

    def test_declining_is_1(self, fake):
        assert _rkd("backup", "restore", "--env", "stage", input="n\n").exit_code == 1
        assert fake.calls == [("list",)]

    def test_prod_needs_the_word_typed(self, fake):
        assert _rkd("backup", "restore", "--env", "prod", input="y\n").exit_code == 1
        assert _rkd("backup", "restore", "--env", "prod", input="prod\n").exit_code == 0

    def test_yes_skips_the_confirmation_and_picks_the_given_id(self, fake):
        assert _rkd("backup", "restore", "--env", "prod", "--backup", ID_OLD, "-y").exit_code == 0
        assert fake.calls[-1] == ("restore", ID_OLD)

    def test_a_malformed_id_is_rejected_before_connecting(self, fake):
        assert _rkd("backup", "restore", "--env", "stage", "--backup", "../x", "-y").exit_code == 1
        assert fake.calls == []

    def test_an_unknown_id_is_rejected_before_confirming(self, fake):
        result = _rkd("backup", "restore", "--env", "stage", "--backup", "20200101T000000Z")

        assert result.exit_code == 1
        assert "REPLACED" not in result.output
        assert fake.calls == [("list",)]

    def test_without_backups_restore_does_not_ask(self, fake):
        fake.backups = []

        result = _rkd("backup", "restore", "--env", "stage")

        assert result.exit_code == 1 and "REPLACED" not in result.output


class TestImportBackupFlag:
    @pytest.mark.parametrize(("flags", "expected"), [(["--backup"], True), ([], False)])
    def test_the_argument_is_passed_only_when_set(self, project, monkeypatch, flags, expected):
        seen = {}

        class Fake(FakeDeployer):
            def import_database(self, **kwargs):
                seen.update(kwargs)
                return True

        monkeypatch.setattr(deployer_docker, "DockerInstanceDeployer", Fake)
        monkeypatch.setattr(deployer_native, "NativeInstanceDeployer", Fake)

        result = _rkd("import-db", "--env", "stage", "--from-env", "prod", "-y", *flags)

        assert result.exit_code == 0, result.output
        assert seen.get("backup") is expected


def _record(root, env, kind, outcome, commit="", started="2027-01-01T10:00:00+00:00"):
    entry = {"kind": kind, "target": env, "outcome": outcome, "commit": commit, "started_at": started}
    with history.recording(root, entry):
        entry["outcome"] = outcome


class TestStatusRemote:
    @pytest.fixture
    def states(self, monkeypatch):
        states = {"stage": [_check()], "prod": [_check()]}

        def run(auth, vps, ep, **kwargs):
            found = states[ep["env"]]
            if isinstance(found, Exception):
                raise found
            return found

        monkeypatch.setattr(health, "run", run)
        return states

    def test_without_the_flag_nothing_connects_and_the_output_is_the_same(self, project, monkeypatch):
        monkeypatch.setattr(health, "run", lambda *a, **k: pytest.fail("connected"))
        monkeypatch.setattr(ssh_utils, "resolve_auth", lambda *a, **k: pytest.fail("connected"))

        result = _rkd("status")

        assert result.exit_code == 0
        assert "Health" not in result.output

    def test_all_ok_is_0(self, project, states):
        result = _rkd("status", "--remote")

        assert result.exit_code == 0, result.output
        assert "Health" in result.output and " ok " in result.output

    def test_warnings_alone_are_ok_and_are_listed(self, project, states):
        states["stage"] = [_check("disk space", "warn", False)]

        result = _rkd("status", "--remote")

        assert result.exit_code == 0 and "disk space detail" in result.output

    def test_one_environment_failing_does_not_cut_the_others(self, project, states):
        states["stage"] = RuntimeError("no sshpass")
        states["prod"] = [_check("http", ok=False)]

        result = _rkd("status", "--remote")

        assert result.exit_code == 1
        assert "unreachable" in result.output and "problems" in result.output
        assert "no sshpass" in result.output and "http detail" in result.output

    @pytest.mark.parametrize(
        ("head", "commit", "relation"),
        [("a" * 40, "a" * 40, "same"), ("b" * 40, "a" * 40, "differs"), ("", "a" * 40, "unknown"), ("b" * 40, "", "unknown")],
    )
    def test_the_deployed_commit_against_head(self, project, states, monkeypatch, head, commit, relation):
        monkeypatch.setattr(history, "git_head", lambda root: commit)
        _record(project, "stage", "instance", "success", commit)
        _record(project, "stage", "import-db", "failed", "c" * 40)
        monkeypatch.setattr(history, "git_head", lambda root: head)

        result = _rkd("status", "--remote", env={"COLUMNS": "200"})

        row = next(line for line in result.output.splitlines() if line.startswith("│ STAGE") and relation in line)
        assert "failed" in row
        assert (commit[:8] or "—") in row

    @pytest.mark.parametrize("content", [None, "environments: {}\n", "environments: ["])
    def test_nothing_to_query_is_1(self, project_dir, content):
        if content is not None:
            (project_dir / ".rkd").mkdir()
            (project_dir / ".rkd" / "instance.yaml").write_text(content)

        assert _rkd("status", "--remote").exit_code == 1
        assert _rkd("status").exit_code == 0
