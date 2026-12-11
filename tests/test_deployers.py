"""Backup, validations and rollback of the module deployers (#329)."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from rocketdoo.core.deploy import odoo_sh, vps
from rocketdoo.core.deploy.base import BaseDeployer, DeploymentResult
from rocketdoo.core.deploy.module_packager import ModulePackager
from rocketdoo.core.deploy.odoo_sh import OdooSHDeployer
from rocketdoo.core.deploy.vps import VPSDeployer


class _Deployer(BaseDeployer):
    def __init__(self, *args, deploy_ok=True, precheck=True, **kwargs):
        super().__init__(*args, **kwargs)
        self.calls = []
        self.deploy_ok = deploy_ok
        self.precheck = precheck

    def validate_config(self):
        return []

    def pre_deploy_check(self):
        self.calls.append("precheck")
        return self.precheck

    def create_backup(self, modules):
        self.calls.append("backup")
        return True

    def deploy_modules(self, modules):
        self.calls.append("deploy")
        return DeploymentResult(success=self.deploy_ok, message="x")

    def post_deploy_actions(self):
        return DeploymentResult(success=True, message="x")

    def rollback(self):
        self.calls.append("rollback")
        return DeploymentResult(success=True, message="x")


def _module(root: Path, name="mod_a", body="x = 1\n"):
    path = root / name
    path.mkdir(parents=True, exist_ok=True)
    (path / "__manifest__.py").write_text("{}")
    (path / "model.py").write_text(body)
    return {"name": name, "full_path": str(path)}


class TestSectionPrecedence:
    def test_top_level_backup_disabled_skips_backup(self, tmp_path):
        deployer = _Deployer("t", {}, tmp_path, deploy_config={"backup": {"enabled": False}})

        deployer.execute([_module(tmp_path)])

        assert "backup" not in deployer.calls
        assert "deploy" in deployer.calls

    def test_top_level_validations_apply(self, tmp_path):
        deployer = _Deployer("t", {}, tmp_path, deploy_config={"validations": {"check_python_syntax": True}})

        result = deployer.execute([_module(tmp_path, body="def (:\n")])

        assert result.message == "Module validation failed"
        assert "deploy" not in deployer.calls

    def test_target_section_wins_even_when_empty(self, tmp_path):
        top = {"backup": {"enabled": False}, "validations": {"check_python_syntax": True}}
        deployer = _Deployer("t", {"backup": {}, "validations": {}}, tmp_path, deploy_config=top)

        result = deployer.execute([_module(tmp_path, body="def (:\n")])

        assert result.success
        assert "backup" in deployer.calls

    def test_override_written_after_construction_is_honoured(self, tmp_path):
        target = {}
        deployer = _Deployer("t", target, tmp_path, deploy_config={"backup": {"enabled": True}})
        target["backup"] = {"enabled": False}

        deployer.execute([_module(tmp_path)])

        assert "backup" not in deployer.calls

    def test_none_section_counts_as_empty(self, tmp_path):
        deployer = _Deployer("t", {}, tmp_path, deploy_config={"backup": None})

        deployer.execute([_module(tmp_path)])

        assert "backup" in deployer.calls

    def test_backup_runs_after_the_connectivity_check(self, tmp_path):
        deployer = _Deployer("t", {}, tmp_path, precheck=False)

        result = deployer.execute([_module(tmp_path)])

        assert result.message == "Pre-deploy check failed"
        assert deployer.calls == ["precheck"]

    def test_failed_deploy_triggers_rollback(self, tmp_path):
        deployer = _Deployer("t", {}, tmp_path, deploy_ok=False)

        deployer.execute([_module(tmp_path)])

        assert deployer.calls[-1] == "rollback"

    def test_default_rollback_does_not_claim_success(self, tmp_path):
        class Bare(_Deployer):
            rollback = BaseDeployer.rollback

        assert Bare("t", {}, tmp_path).rollback().success is False

    def test_default_backup_is_a_noop_hook(self, tmp_path):
        class Bare(_Deployer):
            create_backup = BaseDeployer.create_backup

        assert Bare("t", {}, tmp_path).create_backup([]) is True


class TestPackager:
    def test_yaml_patterns_add_to_the_defaults(self, tmp_path):
        packager = ModulePackager(tmp_path, ["*.md"])

        assert packager.should_exclude(tmp_path / ".git")
        assert packager.should_exclude(tmp_path / ".env")
        assert packager.should_exclude(tmp_path / "README.md")

    def test_vps_deployer_gets_the_top_level_patterns(self, tmp_path):
        deployer = VPSDeployer("t", _vps_target(), tmp_path, deploy_config={"modules": {"exclude_patterns": ["*.md"]}})

        assert "*.md" in deployer.packager.exclude_patterns
        assert ".git" in deployer.packager.exclude_patterns

    def test_odoo_sh_deployer_gets_the_top_level_patterns(self, tmp_path):
        deployer = OdooSHDeployer("t", {"odoo_sh": {}}, tmp_path, deploy_config={"modules": {"exclude_patterns": ["*.md"]}})

        assert "*.md" in deployer.packager.exclude_patterns


def _vps_target(**extra):
    target = {
        "type": "vps",
        "connection": {"host": "h", "user": "u", "ssh_key": "k"},
        "deployment_type": "docker",
        "docker": {"addons_mount": "/mnt/extra-addons", "compose_path": "/opt/odoo"},
    }
    target.update(extra)
    return target


class TestVpsConstruction:
    def test_three_positional_arguments_still_work(self, tmp_path):
        assert VPSDeployer("t", _vps_target(), tmp_path).deploy_config == {}

    def test_interactive_password_is_stored_under_the_project(self, tmp_path, monkeypatch):
        other = tmp_path / "elsewhere"
        other.mkdir()
        project = tmp_path / "project"
        project.mkdir()
        monkeypatch.chdir(other)
        monkeypatch.delenv("NOT_SET_ANYWHERE", raising=False)
        monkeypatch.setattr(vps, "getpass", lambda *a: "s3cret")
        target = _vps_target(connection={"host": "h", "user": "u", "password": "${NOT_SET_ANYWHERE}"})

        VPSDeployer("prod", target, project)

        assert (project / ".rkd" / "secrets" / "vps_prod.env").read_text() == "VPS_PASSWORD=s3cret\n"
        assert not (other / ".rkd").exists()


@pytest.fixture
def server(tmp_path, monkeypatch):
    """A fake VPS: the remote scripts run with a real `sh` against tmp dirs."""
    home = tmp_path / "home"
    addons = tmp_path / "srv" / "addons"
    home.mkdir()
    addons.mkdir(parents=True)
    target = _vps_target(docker={"addons_mount": str(addons), "compose_path": "/opt/odoo", "container_name": "odoo"})
    project = tmp_path / "project"
    project.mkdir()
    deployer = VPSDeployer("prod", target, project, deploy_config={})
    commands = []

    def run(command, timeout=300, use_sudo=False):
        commands.append(command)
        if "docker-compose restart" in command or "systemctl" in command:
            return subprocess.CompletedProcess(command, 0, "", "")
        return subprocess.run(
            ["sh", "-c", command], cwd=tmp_path, capture_output=True, text=True, env={**os.environ, "HOME": str(home)}
        )

    monkeypatch.setattr(deployer, "_run_ssh_command", run)
    key = tmp_path / "key"
    key.write_text("k")
    deployer.ssh_key = str(key)
    deployer.home = home
    deployer.addons = addons
    deployer.commands = commands
    return deployer


def _seed(addons: Path, name: str, content: str):
    (addons / name).mkdir(exist_ok=True)
    (addons / name / "f.txt").write_text(content)


def _backups(deployer):
    roots = list((deployer.home / ".rkd" / "deploy_backups").iterdir())
    assert len(roots) == 1
    return sorted(roots[0].iterdir())


class TestRemoteBackup:
    def test_only_existing_modules_are_copied(self, server):
        _seed(server.addons, "mod_a", "old")

        assert server.create_backup([{"name": "mod_a"}, {"name": "mod_b"}]) is True

        (backup,) = _backups(server)
        assert (backup / "mod_a" / "f.txt").read_text() == "old"
        assert not (backup / "mod_b").exists()
        assert server._backup_dir.endswith(backup.name)

    def test_keep_last_prunes_old_backups(self, server):
        server.config["backup"] = {"keep_last": 2}

        for _ in range(4):
            assert server.create_backup([{"name": "mod_a"}])

        assert len(_backups(server)) == 2

    def test_a_newer_looking_entry_never_prunes_the_fresh_backup(self, server):
        server.config["backup"] = {"keep_last": 1}
        root = server.home / ".rkd" / "deploy_backups" / server._backup_key()
        (root / "29991231_000000_000000").mkdir(parents=True)
        _seed(server.addons, "mod_a", "old")

        assert server.create_backup([{"name": "mod_a"}])

        assert (root / Path(server._backup_dir).name / "mod_a" / "f.txt").read_text() == "old"
        assert server.rollback().success
        assert (server.addons / "mod_a" / "f.txt").read_text() == "old"

    def test_backup_stamp_is_utc(self, server):
        from datetime import datetime, timezone

        server.create_backup([{"name": "mod_a"}])

        stamp = datetime.strptime(Path(server._backup_dir).name, "%Y%m%d_%H%M%S_%f")
        assert abs((datetime.now(timezone.utc).replace(tzinfo=None) - stamp).total_seconds()) < 60

    def test_empty_backup_path_uses_the_default(self, server):
        server.config["backup"] = {"path": ""}

        assert server.create_backup([{"name": "mod_a"}])

        assert server._backup_dir.startswith(".rkd/deploy_backups/")
        assert len(_backups(server)) == 1

    def test_the_script_runs_under_sh_whatever_the_login_shell(self, server):
        server.create_backup([{"name": "mod_a"}])

        assert server.commands[0].startswith("sh -c ")

    def test_failure_returns_false_and_registers_nothing(self, server, monkeypatch):
        monkeypatch.setattr(server, "_run_ssh_command", lambda *a, **k: subprocess.CompletedProcess("", 1, "", "disk full"))

        assert server.create_backup([{"name": "mod_a"}]) is False
        assert server._backup_dir is None

    def test_module_names_are_quoted(self, server):
        _seed(server.addons, "odd name; touch pwned", "x")

        assert server.create_backup([{"name": "odd name; touch pwned"}])

        assert not (server.home / "pwned").exists()
        assert (_backups(server)[0] / "odd name; touch pwned" / "f.txt").exists()


class TestRemoteRollback:
    def test_restores_the_old_content_and_removes_new_modules(self, server):
        _seed(server.addons, "mod_a", "old")
        server.create_backup([{"name": "mod_a"}, {"name": "mod_b"}])
        _seed(server.addons, "mod_a", "new")
        _seed(server.addons, "mod_b", "brand new")

        result = server.rollback()

        assert result.success
        assert (server.addons / "mod_a" / "f.txt").read_text() == "old"
        assert not (server.addons / "mod_b").exists()

    @pytest.mark.parametrize("restart", [False, True])
    def test_restart_only_when_configured(self, server, restart):
        server.post_deploy_config = {"restart_service": restart}
        server.create_backup([{"name": "mod_a"}])

        server.rollback()

        assert any("docker-compose restart" in c for c in server.commands) is restart

    def test_restore_without_the_backup_directory_deletes_nothing(self, server):
        _seed(server.addons, "mod_a", "live")
        server.create_backup([{"name": "mod_a"}])
        shutil.rmtree(server.home / ".rkd")

        result = server.rollback()

        assert result.success is False
        assert (server.addons / "mod_a" / "f.txt").read_text() == "live"

    def test_failed_restart_fails_the_rollback(self, server, monkeypatch):
        server.post_deploy_config = {"restart_service": True}
        server.create_backup([{"name": "mod_a"}])
        monkeypatch.setattr(server, "_restart_odoo", lambda: DeploymentResult(success=False, message="no restart"))

        assert server.rollback().success is False

    def test_without_a_backup_nothing_runs_on_the_server(self, server, monkeypatch):
        monkeypatch.setattr(server, "_run_ssh_command", lambda *a, **k: pytest.fail("no ssh expected"))

        result = server.rollback()

        assert result.success is False
        assert not any("Rollback completed" in entry["message"] for entry in server.logs)
        assert any("nothing was reverted" in entry["message"] for entry in server.logs)

    def test_failed_restore_is_reported(self, server, monkeypatch):
        server.create_backup([{"name": "mod_a"}])
        monkeypatch.setattr(server, "_run_ssh_command", lambda *a, **k: subprocess.CompletedProcess("", 1, "", "boom"))

        assert server.rollback().success is False

    def test_failed_upload_leaves_the_server_as_it_was(self, server, tmp_path, monkeypatch):
        _seed(server.addons, "mod_a", "old")
        local = tmp_path / "local"
        modules = [_module(local, "mod_a", "y = 2\n"), _module(local, "mod_b", "z = 3\n")]
        monkeypatch.setattr(server, "pre_deploy_check", lambda: True)

        def upload(local_path, remote_path):
            if remote_path.endswith("mod_b"):
                return False
            (server.addons / "mod_a" / "f.txt").write_text("new")
            return True

        monkeypatch.setattr(server, "_upload_directory", upload)

        result = server.execute(modules)

        assert result.success is False
        assert result.message.startswith("Failed to upload module: mod_b")
        assert (server.addons / "mod_a" / "f.txt").read_text() == "old"
        assert not (server.addons / "mod_b").exists()

    def test_skip_backup_means_rollback_touches_nothing(self, server, tmp_path, monkeypatch):
        server.config["backup"] = {"enabled": False}
        monkeypatch.setattr(server, "pre_deploy_check", lambda: True)
        monkeypatch.setattr(server, "_upload_directory", lambda *a: False)
        _seed(server.addons, "mod_a", "old")

        result = server.execute([_module(tmp_path / "local", "mod_a")])

        assert result.success is False
        assert "No remote backup to restore" in result.message
        assert not any("cp -a" in c or "rm -rf" in c for c in server.commands)


class TestOdooShRollback:
    @pytest.fixture
    def deployer(self, tmp_path):
        return OdooSHDeployer("sh", {"odoo_sh": {"git_url": "git@x:y.git", "branch": "main"}}, tmp_path, deploy_config={})

    def test_without_a_pushed_commit_git_is_not_invoked(self, deployer, monkeypatch):
        monkeypatch.setattr(odoo_sh.subprocess, "run", lambda *a, **k: pytest.fail("git must not run"))

        result = deployer.rollback()

        assert result.success is True
        assert "not modified" in result.message

    def test_with_a_sha_that_commit_is_reverted_in_the_clone(self, deployer, monkeypatch):
        seen = []

        def run(cmd, **kwargs):
            seen.append((cmd, kwargs.get("cwd")))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(odoo_sh.subprocess, "run", run)
        deployer._pushed_sha = "abc123"

        assert deployer.rollback().success

        revert = [(c, cwd) for c, cwd in seen if c[:2] == ["git", "revert"]]
        assert revert[0][0] == ["git", "revert", "--no-edit", "abc123"]
        assert revert[0][1] is not None
        assert all(cwd is not None for c, cwd in seen if c[1] in ("revert", "push"))

    def test_an_empty_sha_counts_as_nothing_pushed(self, deployer, monkeypatch):
        monkeypatch.setattr(odoo_sh.subprocess, "run", lambda *a, **k: pytest.fail("git must not run"))
        deployer._pushed_sha = ""

        assert deployer.rollback().success is True

    def test_prepare_repository_does_not_change_the_cwd(self, deployer, tmp_path, monkeypatch):
        deployer.temp_repo = tmp_path / "clone"

        def run(cmd, **kwargs):
            if cmd[:2] == ["git", "clone"]:
                Path(cmd[-1]).mkdir(exist_ok=True)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(odoo_sh.subprocess, "run", run)
        before = os.getcwd()

        assert deployer._prepare_repository() is True
        assert os.getcwd() == before

    def test_pushed_sha_is_recorded_only_when_the_push_succeeds(self, tmp_path, monkeypatch):
        module = _module(tmp_path / "src", "mod_a")

        def build(push_rc):
            deployer = OdooSHDeployer("sh", {"odoo_sh": {"git_url": "u"}}, tmp_path, deploy_config={})
            deployer.temp_repo = tmp_path / f"repo{push_rc}"
            deployer.temp_repo.mkdir()
            monkeypatch.setattr(deployer, "_prepare_repository", lambda: True)

            def git(args, timeout=60):
                out = {"diff": "mod_a/f", "rev-parse": "deadbeef\n"}.get(args[0], "")
                rc = push_rc if args[0] == "push" else 0
                return subprocess.CompletedProcess(args, rc, out, "")

            monkeypatch.setattr(deployer, "_run_git_command", git)
            monkeypatch.setattr(deployer.packager, "prepare_modules", lambda m: tmp_path / "unused", raising=False)
            monkeypatch.setattr(deployer, "_copy_module_filtered", lambda s, d: d.mkdir(parents=True, exist_ok=True))
            monkeypatch.setattr(odoo_sh.shutil, "rmtree", lambda *a, **k: None)
            return deployer

        ok = build(0)
        ok.deploy_modules([module])
        bad = build(1)
        bad.deploy_modules([module])

        assert ok._pushed_sha == "deadbeef"
        assert bad._pushed_sha is None


class TestCli:
    def test_deploy_run_passes_the_whole_yaml_and_the_skip_overrides(self, tmp_path, monkeypatch):
        from rocketdoo.cli import main

        config = {
            "modules": {"base_path": "addons"},
            "backup": {"enabled": True, "keep_last": 3},
            "validations": {"check_manifest": True},
            "targets": {"prod": _vps_target()},
        }
        (tmp_path / ".rkd").mkdir()
        (tmp_path / ".rkd" / "deploy.yaml").write_text(yaml.safe_dump(config))
        mod = tmp_path / "addons" / "mod_a"
        mod.mkdir(parents=True)
        (mod / "__init__.py").write_text("")
        (mod / "__manifest__.py").write_text("{'name': 'A', 'version': '1.0', 'installable': True}")
        monkeypatch.chdir(tmp_path)
        seen = {}

        def init(self, target_name, target_config, project_path, deploy_config=None):
            seen["deploy_config"] = deploy_config
            seen["target"] = target_config

        def execute(self, modules):
            seen["backup_at_execute"] = seen["target"].get("backup")
            return DeploymentResult(success=True, message="ok")

        monkeypatch.setattr(vps.VPSDeployer, "__init__", init)
        monkeypatch.setattr(vps.VPSDeployer, "execute", execute)

        result = CliRunner().invoke(main, ["deploy", "run", "-t", "prod", "--yes", "--skip-backup"])

        assert result.exit_code == 0, result.output
        assert seen["deploy_config"]["backup"] == config["backup"]
        assert seen["deploy_config"]["validations"] == config["validations"]
        assert seen["backup_at_execute"] == {"enabled": False}


class TestConfigValidation:
    def _deployer(self, tmp_path, target=None, backup=None):
        target = target or _vps_target()
        if backup is not None:
            target["backup"] = backup
        return VPSDeployer("t", target, tmp_path)

    def test_relative_addons_path_is_rejected(self, tmp_path):
        target = _vps_target(docker={"addons_mount": "~/addons", "compose_path": "/opt/odoo", "container_name": "odoo"})

        errors = self._deployer(tmp_path, target).validate_config()

        assert any("must be absolute" in e for e in errors)

    def test_tilde_backup_path_is_rejected(self, tmp_path):
        errors = self._deployer(tmp_path, backup={"path": "~/bk"}).validate_config()

        assert any("backup.path" in e for e in errors)

    @pytest.mark.parametrize("keep", [0, -1])
    def test_keep_last_below_one_keeps_one(self, tmp_path, keep):
        deployer = self._deployer(tmp_path, backup={"keep_last": keep})

        assert not any("keep_last" in e for e in deployer.validate_config())
        assert deployer._backup_settings()[1] == 1

    @pytest.mark.parametrize("keep", ["many", True])
    def test_bad_keep_last_is_rejected(self, tmp_path, keep):
        errors = self._deployer(tmp_path, backup={"keep_last": keep}).validate_config()

        assert any("keep_last" in e for e in errors)

    def test_empty_keep_last_uses_the_default(self, tmp_path):
        deployer = self._deployer(tmp_path, backup={"keep_last": None})

        assert deployer._backup_settings()[1] == 3
        assert not any("keep_last" in e for e in deployer.validate_config())

    def test_disabled_backup_skips_backup_validation(self, tmp_path):
        errors = self._deployer(tmp_path, backup={"enabled": False, "keep_last": 0}).validate_config()

        assert not any("keep_last" in e for e in errors)

    def test_non_dict_section_is_treated_as_absent(self, tmp_path):
        deployer = _Deployer("t", {"backup": True}, tmp_path, deploy_config={"validations": ["x"]})

        assert deployer._section("backup") == {}
        assert deployer._section("validations") == {}


class TestRollbackIsReported:
    def test_failed_deploy_carries_the_rollback_outcome(self, tmp_path):
        deployer = _Deployer("t", {}, tmp_path, deploy_ok=False)

        result = deployer.execute([_module(tmp_path)])

        assert result.success is False
        assert result.details["rollback"] == {"success": True, "message": "x"}
        assert result.message.endswith("rollback: x")

    def test_no_backup_is_visible_in_the_message(self, server, tmp_path, monkeypatch):
        server.config["backup"] = {"enabled": False}
        monkeypatch.setattr(server, "pre_deploy_check", lambda: True)
        monkeypatch.setattr(server, "_upload_directory", lambda *a: False)

        result = server.execute([_module(tmp_path / "local", "mod_a")])

        assert "No remote backup to restore" in result.message
        assert result.details["rollback"]["success"] is False


@pytest.mark.parametrize(
    ("name", "excluded"),
    [(".env", True), ("prod.env", True), ("stage.env", True), ("prod.env.example", False), ("models.py", False)],
)
def test_env_files_never_reach_the_package(tmp_path, name, excluded):
    packager = ModulePackager(tmp_path)
    path = tmp_path / "my_module" / name
    path.parent.mkdir()
    path.write_text("SECRET=1")

    assert packager.should_exclude(path) is excluded


class _PostFails(_Deployer):
    def post_deploy_actions(self):
        return DeploymentResult(success=False, message="restart failed")


class _Raises(_Deployer):
    def pre_deploy_check(self):
        raise RuntimeError("boom https://u:tok@host/x.git")


class _Interrupted(_Deployer):
    def deploy_modules(self, modules):
        raise KeyboardInterrupt


class _InvalidConfig(_Deployer):
    def validate_config(self):
        return ["bad"]


def _history(root):
    from rocketdoo.core import history

    return history.read(root)


class TestExecuteRecordsHistory:
    MODULES = [{"name": "mod_a", "full_path": "/nonexistent"}]

    def _run(self, deployer):
        return deployer.execute(self.MODULES)

    def test_success(self, tmp_path):
        config = {"type": "vps", "connection": {"host": "h.example"}}
        result = self._run(_Deployer("prod", config, tmp_path))
        entry = _history(tmp_path)[0]
        assert result.success and result.message == "Deployment to prod completed"
        assert (entry["kind"], entry["target"], entry["outcome"]) == ("modules", "prod", "success")
        assert (entry["target_type"], entry["host"], entry["modules"]) == ("vps", "h.example", ["mod_a"])

    def test_one_line_per_run(self, tmp_path):
        deployer = _Deployer("prod", {}, tmp_path)
        self._run(deployer)
        self._run(deployer)
        assert len(_history(tmp_path)) == 2

    def test_invalid_config(self, tmp_path):
        result = self._run(_InvalidConfig("prod", {}, tmp_path))
        assert result.message == "Invalid configuration"
        assert _history(tmp_path)[0]["outcome"] == "failed"

    def test_module_validation_failure(self, tmp_path):
        result = self._run(_Deployer("prod", {}, tmp_path, deploy_config={"validations": {"check_manifest": True}}))
        assert result.message == "Module validation failed"
        assert _history(tmp_path)[0]["outcome"] == "failed"

    def test_precheck_failure(self, tmp_path):
        result = self._run(_Deployer("prod", {}, tmp_path, precheck=False))
        assert result.message == "Pre-deploy check failed"
        assert _history(tmp_path)[0]["outcome"] == "failed"

    def test_deploy_failure_records_the_rollback(self, tmp_path):
        result = self._run(_Deployer("prod", {}, tmp_path, deploy_ok=False))
        entry = _history(tmp_path)[0]
        assert result.message == "x; rollback: x"
        assert entry["outcome"] == "failed"
        assert entry["rollback"] == {"success": True, "message": "x"}

    def test_failed_post_deploy_is_partial(self, tmp_path):
        result = self._run(_PostFails("prod", {}, tmp_path))
        assert result.success
        assert result.details["post_deploy"] == {"success": False, "message": "restart failed"}
        assert _history(tmp_path)[0]["outcome"] == "partial"

    def test_exception_is_recorded_redacted_and_raised(self, tmp_path):
        with pytest.raises(RuntimeError):
            self._run(_Raises("prod", {}, tmp_path))
        entry = _history(tmp_path)[0]
        assert entry["outcome"] == "failed" and "tok" not in entry["message"]

    def test_keyboard_interrupt_is_cancelled(self, tmp_path):
        with pytest.raises(KeyboardInterrupt):
            self._run(_Interrupted("prod", {}, tmp_path))
        assert _history(tmp_path)[0]["outcome"] == "cancelled"

    def test_unwritable_rkd_dir_does_not_change_the_result(self, tmp_path):
        (tmp_path / ".rkd").write_text("file")
        assert self._run(_Deployer("prod", {}, tmp_path)).success


class TestDeployLog:
    def _log(self, tmp_path, **section):
        return _Deployer("prod", {}, tmp_path, deploy_config={"logging": section})

    def test_no_logging_section_writes_nothing(self, tmp_path):
        _Deployer("prod", {}, tmp_path).execute([])
        assert not (tmp_path / ".rkd" / "deploy.log").exists()

    def test_level_filters(self, tmp_path):
        deployer = self._log(tmp_path, file=".rkd/deploy.log", level="WARNING")
        deployer.log("quiet", "info")
        deployer.log("loud", "warning")
        deployer.log("bad", "error")
        text = (tmp_path / ".rkd" / "deploy.log").read_text()
        assert "quiet" not in text and "WARNING prod loud" in text and "ERROR prod bad" in text

    def test_success_enters_at_info(self, tmp_path):
        deployer = self._log(tmp_path, file=".rkd/deploy.log", level="INFO")
        deployer.log("done", "success")
        assert "SUCCESS prod done" in (tmp_path / ".rkd" / "deploy.log").read_text()

    def test_path_outside_the_project_is_not_written(self, tmp_path):
        project = tmp_path / "project"
        project.mkdir()
        deployer = self._log(project, file="../fuera.log")
        deployer.log("x", "error")
        assert not (tmp_path / "fuera.log").exists()

    def test_secrets_never_reach_the_files(self, tmp_path):
        deployer = self._log(tmp_path, file=".rkd/deploy.log")
        deployer.log("clone https://u:tok@host/x.git password=hunter2", "error")
        deployer.log("ok", "info")
        with pytest.raises(RuntimeError):
            _Raises("prod", {}, tmp_path).execute([])
        for name in ("deploy.log", "history.jsonl"):
            text = (tmp_path / ".rkd" / name).read_text()
            assert "tok@" not in text and "hunter2" not in text

    def test_unwritable_log_does_not_change_the_result(self, tmp_path):
        (tmp_path / ".rkd").write_text("file")
        deployer = self._log(tmp_path, file=".rkd/deploy.log")
        assert deployer.execute([]).success
