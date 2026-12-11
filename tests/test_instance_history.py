"""Instance deploys and imports are recorded in the deploy history (#141)."""

from pathlib import Path

import pytest

from rocketdoo.core import history
from rocketdoo.core.instance import deployer_docker, deployer_native
from tests.test_instance_import import KINDS, _deployer


def _entry(root):
    entries = history.read(root)
    assert len(entries) == 1
    return entries[0]


def _blocked():
    return [{"name": "vps connection", "level": "block", "ok": False, "detail": "x", "hint": ""}]


def _stub_preflight(monkeypatch, deployer, checks):
    def run():
        deployer.checks = checks
        return not [c for c in checks if c["level"] == "block" and not c["ok"]]

    monkeypatch.setattr(deployer, "_preflight", run)


@KINDS
class TestDeployHistory:
    def test_success(self, tmp_path, monkeypatch, kind):
        deployer = _deployer(tmp_path, kind, "prod")
        _stub_preflight(monkeypatch, deployer, [])
        monkeypatch.setattr(deployer, "_run", lambda dry_run: True)

        assert deployer.deploy()

        entry = _entry(tmp_path)
        assert (entry["kind"], entry["target"], entry["target_type"]) == ("instance", "prod", kind)
        assert entry["outcome"] == "success" and entry["host"] == "vps.example.com"
        assert "failed_step" not in entry

    def test_blocked_preflight(self, tmp_path, monkeypatch, kind):
        deployer = _deployer(tmp_path, kind, "prod")
        _stub_preflight(monkeypatch, deployer, _blocked())

        assert not deployer.deploy()

        entry = _entry(tmp_path)
        assert (entry["outcome"], entry["failed_step"]) == ("failed", "pre-flight")
        assert entry["blocking"] == ["vps connection"]
        assert "detail" not in str(entry["blocking"])

    def test_keyboard_interrupt_is_cancelled(self, tmp_path, monkeypatch, kind):
        deployer = _deployer(tmp_path, kind, "prod")
        _stub_preflight(monkeypatch, deployer, [])

        def run(dry_run):
            deployer.step = "build"
            raise KeyboardInterrupt

        monkeypatch.setattr(deployer, "_run", run)
        with pytest.raises(KeyboardInterrupt):
            deployer.deploy()

        entry = _entry(tmp_path)
        assert (entry["outcome"], entry["failed_step"]) == ("cancelled", "build")

    def test_dry_run_records_nothing(self, tmp_path, monkeypatch, kind):
        deployer = _deployer(tmp_path, kind, "prod")
        _stub_preflight(monkeypatch, deployer, [])
        monkeypatch.setattr(deployer, "_run", lambda dry_run: True)

        assert deployer.deploy(dry_run=True)

        assert not (tmp_path / ".rkd" / "history.jsonl").exists()


class TestFailedStep:
    def test_docker_names_the_step_that_failed(self, tmp_path, monkeypatch):
        deployer = _deployer(tmp_path, "docker", "prod")
        _stub_preflight(monkeypatch, deployer, [])
        monkeypatch.setattr(deployer, "_render_templates", lambda *a, **k: None)
        monkeypatch.setattr(deployer, "_prepare_remote", lambda: True)
        monkeypatch.setattr(deployer, "_transfer", lambda tmp: True)
        monkeypatch.setattr(deployer, "_build", lambda: False)

        assert not deployer.deploy()

        assert _entry(tmp_path)["failed_step"] == "build"

    def test_native_uses_the_step_label(self, tmp_path, monkeypatch):
        deployer = _deployer(tmp_path, "native", "prod")
        _stub_preflight(monkeypatch, deployer, [])
        monkeypatch.setattr(deployer, "_steps", lambda: [("one", lambda: True), ("two", lambda: False)])

        assert not deployer.deploy()

        assert _entry(tmp_path)["failed_step"] == "two"


@KINDS
class TestImportHistory:
    def _stub(self, monkeypatch, ok=True):
        for module in (deployer_docker, deployer_native):
            monkeypatch.setattr(module, "run_import", lambda **kw: (ok, []))

    def test_file_source_is_the_basename(self, tmp_path, monkeypatch, kind):
        self._stub(monkeypatch)
        deployer = _deployer(tmp_path, kind)

        assert deployer.import_database(file=Path("/home/u/dumps/prod.zip"))

        entry = _entry(tmp_path)
        assert (entry["kind"], entry["source"], entry["outcome"]) == ("import-db", "prod.zip", "success")
        assert "/home/u" not in str(entry)
        assert "failed_step" not in entry

    def test_env_source_and_failure(self, tmp_path, monkeypatch, kind):
        self._stub(monkeypatch, ok=False)
        deployer = _deployer(tmp_path, kind)

        assert not deployer.import_database(source_env="prod", source_cfg={})

        entry = _entry(tmp_path)
        assert (entry["source"], entry["outcome"], entry["blocking"]) == ("prod", "failed", [])

    def test_dry_run_records_nothing(self, tmp_path, monkeypatch, kind):
        self._stub(monkeypatch)

        assert _deployer(tmp_path, kind).import_database(source_env="prod", source_cfg={}, dry_run=True)

        assert not (tmp_path / ".rkd" / "history.jsonl").exists()


def test_a_failing_blocking_computation_does_not_replace_the_original_exception(tmp_path):
    from rocketdoo.core.instance.seeding import record_run

    class Broken:
        env, host, step, project_path = "prod", "h", "", tmp_path
        checks = [{}]

    def boom():
        raise RuntimeError("original")

    with pytest.raises(RuntimeError, match="original"):
        record_run(Broken(), "instance", "docker", boom)
    assert _entry(tmp_path)["blocking"] == []
