"""`InstanceDeployer`: the SSH plumbing and step runner shared by both deployers (#404)."""

import subprocess

import pytest

from rocketdoo.core import history
from rocketdoo.core.instance import base
from tests.test_instance_import import KINDS, _deployer

DOCKER_STEPS = ["render", "prepare remote", "transfer", "build", "database", "start", "verify"]
STEP_METHODS = {
    "render": "_render",
    "prepare remote": "_prepare_remote",
    "transfer": "_transfer",
    "build": "_build",
    "database": "_ensure_database",
    "start": "_start",
    "verify": "_verify_odoo_answers",
}


@pytest.fixture
def ssh_calls(monkeypatch):
    calls = []

    def run(args, **kwargs):
        calls.append((list(args), kwargs))
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(base.subprocess, "run", run)
    return calls


@KINDS
class TestSsh:
    def test_the_default_timeout_depends_on_the_type_and_an_explicit_one_wins(self, tmp_path, ssh_calls, kind):
        deployer = _deployer(tmp_path, kind)

        assert deployer._ssh("true")
        assert deployer._ssh("true", timeout=7)

        assert [kwargs["timeout"] for _, kwargs in ssh_calls] == [600 if kind == "docker" else 300, 7]

    def test_options_are_keyword_only(self, tmp_path, kind):
        with pytest.raises(TypeError):
            _deployer(tmp_path, kind)._ssh("true", True)

    def test_a_timeout_is_a_failure_not_a_traceback(self, tmp_path, monkeypatch, kind):
        def run(args, **kwargs):
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])

        monkeypatch.setattr(base.subprocess, "run", run)

        assert _deployer(tmp_path, kind)._ssh("true") is False


def _stub_docker(monkeypatch, tmp_path, failing=""):
    deployer = _deployer(tmp_path, "docker", "prod")
    monkeypatch.setattr(deployer, "_preflight", lambda: True)
    for name, method in STEP_METHODS.items():
        monkeypatch.setattr(deployer, method, lambda *a, _ok=name != failing, **k: _ok)
    monkeypatch.setattr(deployer, "_probe_public_url", lambda: None)
    return deployer


class TestDockerSteps:
    def test_the_step_list_is_the_deploy(self, tmp_path):
        assert [name for name, _ in _deployer(tmp_path, "docker")._steps()] == DOCKER_STEPS

    def test_the_output_numbers_every_step_and_marks_it_done(self, tmp_path, monkeypatch):
        deployer = _stub_docker(monkeypatch, tmp_path)

        with base.console.capture() as captured:
            assert deployer.deploy()

        out = captured.get()
        assert [f"Step {n}/7" in out for n in range(1, 8)] == [True] * 7
        assert out.count("✓") == 7
        for done in ("Configuration files rendered", "Image built", "Database ready", "Odoo answers"):
            assert done in out

    @pytest.mark.parametrize("failing", DOCKER_STEPS)
    def test_the_history_names_the_step_that_failed(self, tmp_path, monkeypatch, failing):
        deployer = _stub_docker(monkeypatch, tmp_path, failing)

        with base.console.capture() as captured:
            assert not deployer.deploy()

        (entry,) = history.read(tmp_path)
        assert entry["failed_step"] == failing
        assert ("Odoo did not answer after the deploy" in captured.get()) == (failing == "verify")

    def test_a_dry_run_only_renders_and_lists_the_rest(self, tmp_path, monkeypatch):
        deployer = _deployer(tmp_path, "docker")
        rendered = []
        monkeypatch.setattr(deployer, "_preflight", lambda: True)
        monkeypatch.setattr(deployer, "_render_templates", lambda tmp, dry_run=False: rendered.append(dry_run))
        for name, method in STEP_METHODS.items():
            if name != "render":
                monkeypatch.setattr(deployer, method, lambda *a: pytest.fail("a dry run ran a step"))

        with base.console.capture() as captured:
            assert deployer.deploy(dry_run=True)

        out = captured.get()
        assert rendered == [True]
        assert "Steps a real run would execute:" in out
        listed = out.split("Steps a real run would execute:")[1]
        assert [f"Step {n}/7" in listed for n in range(1, 8)] == [False] + [True] * 6
