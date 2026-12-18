"""`rkd deploy init` adds to deploy.yaml and `rkd deploy remove` drops a target without touching the rest."""

import pytest
import yaml
from click.testing import CliRunner

from rocketdoo.cli import main
from rocketdoo.core.deploy.config_manager import DeployConfigManager

VPS = {"type": "vps", "deployment_type": "docker", "connection": {"host": "h", "user": "u", "port": 22}}


def _project(tmp_path, monkeypatch, targets=None):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "Dockerfile").write_text("")
    (tmp_path / "docker-compose.yaml").write_text("")
    if targets:
        manager = DeployConfigManager(tmp_path)
        config = manager.get_default_config()
        config["targets"] = targets
        manager.save(config)


def _targets(tmp_path):
    return yaml.safe_load((tmp_path / ".rkd" / "deploy.yaml").read_text())["targets"]


def _invoke(*args, **kwargs):
    return CliRunner().invoke(main, ["deploy", *args], **kwargs)


class TestInit:
    def test_adds_without_asking_to_overwrite(self, tmp_path, monkeypatch):
        _project(tmp_path, monkeypatch, {"production": VPS})
        monkeypatch.setattr(DeployConfigManager, "_configure_target", lambda self, existing=None: ("stage", VPS, False))

        result = _invoke("init", input="\n\n\nn\n\n\n\n\n\n")

        assert result.exit_code == 0, result.output
        assert "overwrite" not in result.output.lower()
        assert "production" in result.output
        assert set(_targets(tmp_path)) == {"production", "stage"}

    def test_outside_a_project_exits_1(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        assert _invoke("init").exit_code == 1

    def test_unreadable_deploy_yaml_exits_1(self, tmp_path, monkeypatch):
        _project(tmp_path, monkeypatch)
        (tmp_path / ".rkd").mkdir()
        (tmp_path / ".rkd" / "deploy.yaml").write_text("a: [unclosed")
        result = _invoke("init")
        assert result.exit_code == 1
        assert result.exception is None or isinstance(result.exception, SystemExit)


class TestRemove:
    @pytest.fixture
    def project(self, tmp_path, monkeypatch):
        _project(tmp_path, monkeypatch, {"prod": VPS, "stage": VPS})
        secrets = tmp_path / ".rkd" / "secrets"
        secrets.mkdir()
        (secrets / "vps_stage.env").write_text("x")
        return tmp_path

    def test_removes_target_and_secret(self, project):
        result = _invoke("remove", "-t", "stage", "-y")
        assert result.exit_code == 0, result.output
        assert set(_targets(project)) == {"prod"}
        assert not (project / ".rkd" / "secrets" / "vps_stage.env").exists()

    def test_declining_exits_1_and_keeps_file(self, project):
        result = _invoke("remove", "-t", "stage", input="n\n")
        assert result.exit_code == 1
        assert set(_targets(project)) == {"prod", "stage"}

    def test_unknown_target_exits_1(self, project):
        assert _invoke("remove", "-t", "ghost", "-y").exit_code == 1

    def test_only_target_exits_1(self, tmp_path, monkeypatch):
        _project(tmp_path, monkeypatch, {"prod": VPS})
        assert _invoke("remove", "-t", "prod", "-y").exit_code == 1
        assert set(_targets(tmp_path)) == {"prod"}

    def test_without_deploy_yaml_exits_1(self, tmp_path, monkeypatch):
        _project(tmp_path, monkeypatch)
        assert _invoke("remove", "-t", "prod", "-y").exit_code == 1

    def test_outside_a_project_exits_1(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        assert _invoke("remove", "-t", "prod", "-y").exit_code == 1
