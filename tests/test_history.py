"""Deploy history and deploy.log writer (#141)."""

import json
import logging
import os
import shutil
import subprocess

import pytest

import rocketdoo
from rocketdoo.core import history

RF2_KEYS = {"v", "kind", "target", "outcome", "message", "started_at", "duration_s", "commit", "rkd_version"}


def _record(root, **fields):
    entry = {"kind": "modules", "target": "prod", "outcome": "success", **fields}
    with history.recording(root, entry):
        pass
    return entry


def _lines(root):
    return (root / ".rkd" / "history.jsonl").read_text().splitlines()


class TestRecording:
    def test_roundtrip_has_the_schema_keys(self, tmp_path):
        _record(tmp_path, target_type="vps", host="h")
        entry = json.loads(_lines(tmp_path)[0])
        assert RF2_KEYS <= set(entry)
        assert entry["v"] == 1
        assert entry["rkd_version"] == rocketdoo.__version__
        assert history.read(tmp_path) == [entry]

    def test_outcome_defaults_to_failed(self, tmp_path):
        with history.recording(tmp_path, {"kind": "modules", "target": "prod"}):
            pass
        assert history.read(tmp_path)[0]["outcome"] == "failed"

    def test_exception_is_recorded_redacted_and_reraised(self, tmp_path):
        with pytest.raises(RuntimeError):
            with history.recording(tmp_path, {"kind": "modules", "target": "prod"}):
                raise RuntimeError("clone https://u:tok@host/x.git password=hunter2")
        entry = history.read(tmp_path)[0]
        assert entry["outcome"] == "failed"
        assert entry["message"].startswith("RuntimeError: ")
        assert "tok" not in entry["message"] and "hunter2" not in entry["message"]

    def test_message_is_truncated(self, tmp_path):
        with pytest.raises(ValueError):
            with history.recording(tmp_path, {"kind": "modules", "target": "prod"}):
                raise ValueError("x" * 1000)
        assert len(history.read(tmp_path)[0]["message"]) <= 300

    def test_long_credentials_url_is_redacted_before_truncating(self, tmp_path):
        url = "https://user:" + "s3cr3t" * 60 + "@host/x.git"
        with pytest.raises(RuntimeError):
            with history.recording(tmp_path, {"kind": "modules", "target": "prod"}):
                raise RuntimeError("x" * 270 + url)
        message = history.read(tmp_path)[0]["message"]
        assert "s3cr3t" not in message and len(message) <= 300

    def test_normal_path_message_is_truncated(self, tmp_path):
        _record(tmp_path, message="y" * 1000)
        assert len(history.read(tmp_path)[0]["message"]) == 300

    def test_keyboard_interrupt_is_cancelled_and_reraised(self, tmp_path):
        with pytest.raises(KeyboardInterrupt):
            with history.recording(tmp_path, {"kind": "instance", "target": "prod"}):
                raise KeyboardInterrupt
        assert history.read(tmp_path)[0]["outcome"] == "cancelled"

    def test_rollback_message_is_redacted(self, tmp_path):
        _record(tmp_path, rollback={"success": False, "message": "token=abc123"})
        assert "abc123" not in _lines(tmp_path)[0]

    def test_file_mode_is_600_and_rkd_dir_is_created(self, tmp_path):
        _record(tmp_path)
        assert (tmp_path / ".rkd" / "history.jsonl").stat().st_mode & 0o777 == 0o600

    def test_unwritable_history_does_not_raise(self, tmp_path, caplog):
        (tmp_path / ".rkd").write_text("not a directory")
        with caplog.at_level(logging.WARNING, logger=history.__name__):
            _record(tmp_path)
        assert "could not record" in caplog.text

    def test_unserializable_entry_does_not_raise(self, tmp_path, caplog):
        with caplog.at_level(logging.WARNING, logger=history.__name__):
            _record(tmp_path, extra={1, 2}, bad={(1, 2): 1})
        assert "could not record" in caplog.text


class TestRead:
    def test_missing_file_is_empty(self, tmp_path):
        assert history.read(tmp_path) == []

    def test_corrupt_lines_are_skipped_and_order_is_newest_first(self, tmp_path):
        _record(tmp_path, target="a")
        with (tmp_path / ".rkd" / "history.jsonl").open("a") as fh:
            fh.write("{truncated\n[1, 2]\n")
        _record(tmp_path, target="b")
        assert [e["target"] for e in history.read(tmp_path)] == ["b", "a"]

    def test_limit_and_target(self, tmp_path):
        for target in ("a", "b", "a"):
            _record(tmp_path, target=target)
        assert len(history.read(tmp_path, limit=2)) == 2
        assert [e["target"] for e in history.read(tmp_path, target="b")] == ["b"]
        assert len(history.read(tmp_path, target="a", limit=1)) == 1


class TestRedact:
    def test_url_credentials(self):
        assert history.redact("git clone https://u:tok@host/x.git") == "git clone https://***@host/x.git"

    @pytest.mark.parametrize(
        "text",
        [
            "password=hunter2",
            "TOKEN: x",
            "api_key = k",
            "apikey=k",
            "db_password=hunter2",
            "admin_passwd =hunter2",
            "PGPASSWORD=hunter2",
            "access_token: hunter2",
            "SSHPASS=hunter2",
            "client_secret=hunter2",
        ],
    )
    def test_secret_values(self, text):
        redacted = history.redact(text)
        assert redacted.endswith("=***") and "hunter2" not in redacted

    def test_compound_names_keep_their_prefix(self):
        assert history.redact("PGPASSWORD=hunter2 ok") == "PGPASSWORD=*** ok"

    def test_clean_text_is_untouched(self):
        assert history.redact("Deployment to prod completed") == "Deployment to prod completed"


class TestLogPath:
    def test_relative_and_absolute_inside(self, tmp_path):
        assert history.log_path(tmp_path, {"file": ".rkd/deploy.log"}) == (tmp_path / ".rkd" / "deploy.log").resolve()
        inside = str(tmp_path / "x.log")
        assert history.log_path(tmp_path, {"file": inside}) == (tmp_path / "x.log").resolve()

    @pytest.mark.parametrize("declared", ["../x", "/tmp/x"])
    def test_outside_is_rejected(self, tmp_path, declared):
        assert history.log_path(tmp_path, {"file": declared}) is None

    def test_without_file(self, tmp_path):
        assert history.log_path(tmp_path, {}) is None


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
class TestGitHead:
    def test_empty_outside_a_repo(self, tmp_path):
        assert history.git_head(tmp_path) == ""

    def test_hash_inside_a_repo(self, tmp_path):
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
        }
        subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
        subprocess.run(["git", "-C", str(tmp_path), "commit", "-q", "--allow-empty", "-m", "x"], check=True, env=env)
        assert len(history.git_head(tmp_path)) == 40


class TestLatest:
    def test_instance_and_import_db_share_a_scope(self, tmp_path):
        _record(tmp_path, kind="instance", target="prod", outcome="failed")
        _record(tmp_path, kind="import-db", target="prod", outcome="success")
        _record(tmp_path, kind="modules", target="prod", outcome="partial")
        last = history.latest(tmp_path)
        assert last[("instance", "prod")]["outcome"] == "success"
        assert last[("modules", "prod")]["outcome"] == "partial"

    def test_status_rows_marks_never_deployed(self, tmp_path):
        _record(tmp_path, kind="modules", target="prod")
        rows = history.status_rows(tmp_path, targets=["prod"], environments=["stage"])
        assert rows[0]["outcome"] == "success" and rows[0]["scope"] == "modules"
        assert rows[1] == {"scope": "instance", "name": "stage", "outcome": "", "started_at": "", "commit": ""}


class TestProjectStatus:
    def _project(self, tmp_path):
        import yaml

        rkd = tmp_path / ".rkd"
        rkd.mkdir()
        (rkd / "deploy.yaml").write_text(yaml.safe_dump({"targets": {"prod": {"type": "vps"}}}))
        (rkd / "instance.yaml").write_text(
            yaml.safe_dump(
                {
                    "environments": {
                        env: {"type": "docker", "vps": {"host": "h", "user": "u"}, "odoo_version": "18.0"}
                        for env in ("stage", "prod")
                    }
                }
            )
        )
        _record(tmp_path, kind="modules", target="prod")

    def test_deployments_are_listed_with_never_deployed(self, tmp_path):
        from rocketdoo.core.status import project_status

        self._project(tmp_path)
        rows = {(r["scope"], r["name"]): r["outcome"] for r in project_status(tmp_path)["deployments"]}
        assert rows == {("modules", "prod"): "success", ("instance", "stage"): "", ("instance", "prod"): ""}

    def test_no_config_files_means_no_rows(self, tmp_path):
        from rocketdoo.core.status import project_status

        assert project_status(tmp_path)["deployments"] == []

    def test_unreadable_instance_yaml_does_not_abort(self, tmp_path):
        from rocketdoo.core.status import project_status

        self._project(tmp_path)
        (tmp_path / ".rkd" / "instance.yaml").write_text("environments: [unclosed")
        rows = project_status(tmp_path)["deployments"]
        assert [r["scope"] for r in rows] == ["modules"]

    @pytest.mark.parametrize("raw", ["- a\n- b\n", "just text", "targets: [a, b]\n", "targets: x\n"])
    def test_non_mapping_deploy_yaml_is_omitted(self, tmp_path, raw):
        from rocketdoo.core.status import project_status

        self._project(tmp_path)
        (tmp_path / ".rkd" / "deploy.yaml").write_text(raw)
        assert [r["scope"] for r in project_status(tmp_path)["deployments"]] == ["instance", "instance"]

    def test_instance_environments_as_a_list_is_omitted(self, tmp_path):
        from rocketdoo.core.status import project_status

        self._project(tmp_path)
        (tmp_path / ".rkd" / "instance.yaml").write_text("environments: [stage, prod]\n")
        assert [r["scope"] for r in project_status(tmp_path)["deployments"]] == ["modules"]

    def test_compose_that_is_a_list_is_ignored(self, tmp_path, monkeypatch):
        from rocketdoo.core import status

        (tmp_path / "docker-compose.yaml").write_text("- a\n- b\n")
        monkeypatch.setattr(status, "docker_available", lambda: True)
        assert status.service_states(tmp_path) == []

    def test_ps_error_means_no_comparison(self, tmp_path, monkeypatch):
        from rocketdoo.core import status

        (tmp_path / "docker-compose.yaml").write_text("services:\n  web: {}\n")
        monkeypatch.setattr(status, "docker_available", lambda: True)
        monkeypatch.setattr(status, "compose_ps_result", lambda **kw: ([], "daemon down"))
        assert status.service_states(tmp_path) == []

    def test_declared_service_missing_from_ps_is_not_running(self, tmp_path, monkeypatch):
        from rocketdoo.core import status

        (tmp_path / "docker-compose.yaml").write_text("services:\n  web: {}\n  db: {}\n")
        monkeypatch.setattr(status, "docker_available", lambda: True)
        monkeypatch.setattr(status, "compose_ps_result", lambda **kw: ([{"Service": "db", "State": "running"}], ""))
        assert status.service_states(tmp_path) == [
            {"name": "web", "running": False},
            {"name": "db", "running": True},
        ]

    def test_services_cannot_be_compared_without_docker(self, tmp_path, monkeypatch):
        from rocketdoo.core import status

        (tmp_path / "docker-compose.yaml").write_text("services:\n  web: {}\n")
        monkeypatch.setattr(status, "docker_available", lambda: False)
        assert status.service_states(tmp_path) == []


class TestCli:
    def _invoke(self, monkeypatch, tmp_path, *args):
        from click.testing import CliRunner

        from rocketdoo.cli import main

        monkeypatch.chdir(tmp_path)
        return CliRunner().invoke(main, list(args))

    def test_history_without_a_file(self, tmp_path, monkeypatch):
        result = self._invoke(monkeypatch, tmp_path, "deploy", "history")
        assert result.exit_code == 0 and "No deployments recorded yet." in result.output

    def test_history_filters_and_survives_a_corrupt_line(self, tmp_path, monkeypatch):
        _record(tmp_path, target="alpha", modules=["a", "b"])
        with (tmp_path / ".rkd" / "history.jsonl").open("a") as fh:
            fh.write("{broken\n")
        _record(tmp_path, target="beta", message="[red]boom")

        everything = self._invoke(monkeypatch, tmp_path, "deploy", "history")
        assert everything.exit_code == 0
        assert "alpha" in everything.output and "beta" in everything.output

        only_alpha = self._invoke(monkeypatch, tmp_path, "deploy", "history", "-t", "alpha")
        assert "alpha" in only_alpha.output and "beta" not in only_alpha.output

        newest = self._invoke(monkeypatch, tmp_path, "deploy", "history", "--limit", "1")
        assert "beta" in newest.output and "alpha" not in newest.output
        assert "[red]boom" in newest.output

    def _status(self, monkeypatch, tmp_path, docker):
        from rocketdoo import docker_cli

        monkeypatch.setattr(docker_cli, "docker_available", lambda: docker)
        monkeypatch.setattr(docker_cli, "run_compose", lambda *a, **k: 0)
        return self._invoke(monkeypatch, tmp_path, "status")

    def test_status_table_without_docker_exits_1(self, tmp_path, monkeypatch):
        TestProjectStatus()._project(tmp_path)
        result = self._status(monkeypatch, tmp_path, docker=False)
        assert result.exit_code == 1
        assert "success" in result.output and result.output.count("never deployed") == 2

    def test_status_survives_a_record_without_started_at(self, tmp_path, monkeypatch):
        TestProjectStatus()._project(tmp_path)
        (tmp_path / ".rkd" / "history.jsonl").write_text('{"kind": "modules", "target": "prod", "outcome": "success"}\n')
        result = self._status(monkeypatch, tmp_path, docker=True)
        assert result.exit_code == 0 and "success" in result.output

    def test_history_survives_an_invalid_started_at(self, tmp_path, monkeypatch):
        (tmp_path / ".rkd").mkdir()
        (tmp_path / ".rkd" / "history.jsonl").write_text('{"kind": "modules", "target": "prod", "started_at": 5}\n')
        result = self._invoke(monkeypatch, tmp_path, "deploy", "history")
        assert result.exit_code == 0 and "prod" in result.output

    def test_status_without_config_prints_no_table(self, tmp_path, monkeypatch):
        result = self._status(monkeypatch, tmp_path, docker=True)
        assert result.exit_code == 0 and "Deployments" not in result.output

    def test_status_with_unreadable_instance_yaml(self, tmp_path, monkeypatch):
        TestProjectStatus()._project(tmp_path)
        (tmp_path / ".rkd" / "instance.yaml").write_text("environments: [unclosed")
        result = self._status(monkeypatch, tmp_path, docker=True)
        assert result.exit_code == 0 and "Deployments" in result.output


class TestBackupsAreNotDeploys:
    def _entry(self, root, kind, outcome):
        entry = {"kind": kind, "target": "prod", "target_type": "docker"}
        with history.recording(root, entry):
            entry["outcome"] = outcome

    def test_a_later_failed_backup_does_not_hide_the_deploy(self, tmp_path):
        self._entry(tmp_path, "instance", "success")
        self._entry(tmp_path, "backup", "failed")
        self._entry(tmp_path, "restore", "failed")

        assert history.latest(tmp_path)[("instance", "prod")]["kind"] == "instance"
        assert history.last_deploy(tmp_path)["outcome"] == "success"
        assert [e["kind"] for e in history.read(tmp_path)] == ["restore", "backup", "instance"]

    def test_last_deploy_filters(self, tmp_path):
        self._entry(tmp_path, "instance", "success")
        self._entry(tmp_path, "import-db", "failed")

        assert history.last_deploy(tmp_path, "prod")["kind"] == "import-db"
        assert history.last_deploy(tmp_path, "prod", kind="instance", outcome="success")["kind"] == "instance"
        assert history.last_deploy(tmp_path, "prod", kind="instance", outcome="failed") is None
        assert history.last_deploy(tmp_path, "stage") is None
