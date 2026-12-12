"""`rkd deploy run` exits with the real outcome, so a wrapper (the GUI terminal) can report it."""

import yaml
from click.testing import CliRunner

from rocketdoo.cli import main
from rocketdoo.core.deploy import vps
from rocketdoo.core.models import DeploymentResult


def _project(tmp_path, monkeypatch, *, targets=None, with_module=True, with_config=True):
    monkeypatch.chdir(tmp_path)
    if with_config:
        targets = targets if targets is not None else {"prod": {"type": "vps", "connection": {"host": "h", "user": "u"}}}
        (tmp_path / ".rkd").mkdir()
        (tmp_path / ".rkd" / "deploy.yaml").write_text(
            yaml.safe_dump({"modules": {"base_path": "addons"}, "targets": targets})
        )
    if with_module:
        mod = tmp_path / "addons" / "mod_a"
        mod.mkdir(parents=True)
        (mod / "__init__.py").write_text("")
        (mod / "__manifest__.py").write_text("{'name': 'A', 'version': '1.0', 'installable': True}")


def _stub_deployer(monkeypatch, execute):
    monkeypatch.setattr(vps.VPSDeployer, "__init__", lambda self, *a, **k: None)
    monkeypatch.setattr(vps.VPSDeployer, "execute", execute)


def _run(*args):
    return CliRunner().invoke(main, ["deploy", "run", *args])


def test_deploy_cli_exits_1_without_deploy_yaml(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch, with_config=False)
    assert _run("-t", "prod", "--yes").exit_code == 1


def test_deploy_cli_exits_1_for_an_unknown_target(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch)
    assert _run("-t", "nope", "--yes").exit_code == 1


def test_deploy_cli_exits_1_without_modules(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch, with_module=False)
    assert _run("-t", "prod", "--yes").exit_code == 1


def test_deploy_cli_exits_1_for_a_missing_module(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch)
    assert _run("-t", "prod", "-m", "ghost", "--yes").exit_code == 1


def test_deploy_cli_exits_1_when_the_confirmation_is_declined(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch)
    _stub_deployer(monkeypatch, lambda self, modules: DeploymentResult(success=True, message="ok"))
    assert CliRunner().invoke(main, ["deploy", "run", "-t", "prod"], input="n\n").exit_code == 1


def test_deploy_cli_exits_1_when_a_disabled_target_is_declined(tmp_path, monkeypatch):
    targets = {"prod": {"type": "vps", "enabled": False, "connection": {"host": "h", "user": "u"}}}
    _project(tmp_path, monkeypatch, targets=targets)
    assert CliRunner().invoke(main, ["deploy", "run", "-t", "prod", "--yes"], input="n\n").exit_code == 1


def test_deploy_cli_exits_1_for_an_unknown_target_type(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch, targets={"prod": {"type": "ftp"}})
    assert _run("-t", "prod", "--yes").exit_code == 1


def test_deploy_cli_exits_1_when_the_deploy_fails(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch)
    _stub_deployer(monkeypatch, lambda self, modules: DeploymentResult(success=False, message="boom"))
    assert _run("-t", "prod", "--yes").exit_code == 1


def test_deploy_cli_exits_1_when_the_deploy_raises(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch)

    def boom(self, modules):
        raise RuntimeError("boom")

    _stub_deployer(monkeypatch, boom)
    assert _run("-t", "prod", "--yes").exit_code == 1


def test_deploy_cli_exits_130_on_ctrl_c(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch)

    def interrupted(self, modules):
        raise KeyboardInterrupt

    _stub_deployer(monkeypatch, interrupted)
    assert _run("-t", "prod", "--yes").exit_code == 130


def test_deploy_cli_exits_0_on_success(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch)
    _stub_deployer(monkeypatch, lambda self, modules: DeploymentResult(success=True, message="ok"))
    assert _run("-t", "prod", "--yes").exit_code == 0


def test_deploy_cli_exits_0_on_a_dry_run(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch)
    _stub_deployer(monkeypatch, lambda self, modules: (_ for _ in ()).throw(AssertionError("must not execute")))
    assert _run("-t", "prod", "--dry-run").exit_code == 0
