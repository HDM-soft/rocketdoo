"""Characterization tests for traefik_cli.py and gui/api/traefik_ops.py (#143 / T8, T9).

`rkd traefik on` has had zero tests: this pins the exact files it writes, the
exact ordered sequence of subprocess calls it issues, and the two guards a
refactor must not lose (refuses without a compose file, refuses when already
enabled). It also pins `off` and `status`, including the "not enabled" path.

`traefik_cli`, `core.traefik`, `core.compose` and `gui/api/traefik_ops.py` all
reach the exact same `subprocess` module object (imported plainly in each), so
a single `monkeypatch.setattr(subprocess, "run", ...)` intercepts
every `docker` invocation the whole flow makes, CLI or GUI, direct or through
`core.compose.run_compose`.

Section (c) used to document proposal.md's four CLI-vs-GUI divergences (D1-D4)
as `xfail(strict=True)`: `POST /api/traefik/on` never started Traefik (D1),
never restarted the project (D2), overwrote a hand-edited `traefik.yml` the
CLI would leave alone (D3), and never marked the project `enabled` in a way
`GET /api/traefik/status` recognized (D4, == CA8). CA7 compared the CLI's and
the GUI's captured `argv` sequences directly. #143 T9 routed both onto
`core.traefik.enable()`/`disable()`/`status()`, so the four divergences are
closed and these assertions pass without any marker.
"""

import stat
import subprocess
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from rocketdoo.core.traefik import render_override

fastapi_testclient = pytest.importorskip("fastapi.testclient")

from rocketdoo import traefik_cli  # noqa: E402
from rocketdoo.core import traefik as core_traefik  # noqa: E402
from rocketdoo.gui.server import create_app  # noqa: E402
from tests.conftest import ProjectClient  # noqa: E402
from tests.test_templates import assert_snapshot  # noqa: E402

# `_project_name()` falls back to `Path.cwd().name` without a `name:` key,
# which under `tmp_path` is a random per-run string that would make every
# snapshot and Traefik label unreproducible.
COMPOSE_YAML = "name: demo-project\nservices:\n  web:\n    image: odoo:17.0\n  db:\n    image: postgres:16\n"

# RF6.3 names both of them; a guard is easy to keep on one and lose on the other.
PRESERVED_FILES = ("traefik.yml", "docker-compose.yml")
HAND_EDITED = "# hand-edited by the user\nentryPoints: {}\n"


@pytest.fixture
def traefik_project(project_dir) -> Path:
    (project_dir / "docker-compose.yaml").write_text(COMPOSE_YAML)
    return project_dir


def _make_fake_run(recorded):
    """A `subprocess.run` double that records every call and answers the two
    inspection commands the flow depends on: no `traefik-public` network yet
    (so both CLI and GUI walk the create-network branch) and no `traefik`
    container running yet.
    """

    def fake_run(cmd, *args, **kwargs):
        recorded.append((tuple(cmd), kwargs.get("cwd")))
        if list(cmd[:3]) == ["docker", "network", "inspect"]:
            return subprocess.CompletedProcess(cmd, 1)
        if list(cmd[:2]) == ["docker", "ps"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 0)

    return fake_run


@pytest.fixture
def calls(monkeypatch):
    recorded = []
    monkeypatch.setattr(subprocess, "run", _make_fake_run(recorded))
    return recorded


def _resolved(cwd):
    return Path(cwd).resolve() if cwd is not None else None


def _normalize_tmp(text: str, project_root: Path) -> str:
    """Replace the absolute tmp_path root with a stable marker.

    `_save_config` stores `traefik_dir` as a resolved absolute path, which
    under `tmp_path` differs on every run and would never match a recorded
    snapshot.
    """
    return text.replace(str(project_root.resolve()), "<PROJECT_ROOT>")


def _gui_client():
    root = Path.cwd()
    return ProjectClient(create_app(initial_dir=root), root)


class TestTraefikOnGuards:
    def test_refuses_without_a_compose_file(self, calls, project_dir):
        result = CliRunner().invoke(traefik_cli.traefik_on, ["-m", "local", "-d", "demo.local"])

        assert result.exit_code == 0, result.output
        assert "No docker-compose.yaml found" in result.output
        assert calls == []
        assert not (project_dir / ".rkd").exists()

    def test_refuses_when_already_enabled(self, calls, traefik_project):
        override = traefik_project / "docker-compose.override.yml"
        override.write_text("services: {}\n")

        result = CliRunner().invoke(traefik_cli.traefik_on, ["-m", "local", "-d", "demo.local"])

        assert result.exit_code == 0, result.output
        assert "already enabled" in result.output
        assert calls == []
        assert override.read_text() == "services: {}\n"


class TestTraefikOnLocalMode:
    def test_generates_the_four_artifacts(self, calls, traefik_project):
        result = CliRunner().invoke(traefik_cli.traefik_on, ["-m", "local", "-d", "demo.local"])
        assert result.exit_code == 0, result.output

        assert_snapshot(
            "traefik_on_local__traefik_compose.txt",
            (traefik_project / "traefik" / "docker-compose.yml").read_text(),
        )
        assert_snapshot(
            "traefik_on_local__traefik_yml.txt",
            (traefik_project / "traefik" / "traefik.yml").read_text(),
        )
        assert_snapshot(
            "traefik_on_local__override.txt",
            (traefik_project / "docker-compose.override.yml").read_text(),
        )
        assert_snapshot(
            "traefik_on_local__config.txt",
            _normalize_tmp((traefik_project / ".rkd" / "traefik.yaml").read_text(), traefik_project),
        )

    def test_argv_sequence(self, calls, traefik_project):
        result = CliRunner().invoke(traefik_cli.traefik_on, ["-m", "local", "-d", "demo.local"])
        assert result.exit_code == 0, result.output

        traefik_dir = (traefik_project / "traefik").resolve()
        resolved = [(argv, _resolved(cwd)) for argv, cwd in calls]
        assert resolved == [
            (("docker", "network", "inspect", "traefik-public"), None),
            (("docker", "network", "create", "traefik-public"), None),
            (("docker", "compose", "up", "-d"), traefik_dir),
            (("docker", "compose", "up", "-d"), traefik_project.resolve()),
        ]

    @pytest.mark.parametrize("filename", PRESERVED_FILES)
    def test_does_not_overwrite_a_preexisting_file(self, calls, traefik_project, filename):
        """RF6.3: either file written by hand before the wizard runs (e.g.
        after a `traefik off`, which never touches traefik/) must survive.
        Both are covered: they carry different edits a user may have made.
        """
        traefik_dir = traefik_project / "traefik"
        traefik_dir.mkdir()
        (traefik_dir / filename).write_text(HAND_EDITED)

        result = CliRunner().invoke(traefik_cli.traefik_on, ["-m", "local", "-d", "demo.local"])

        assert result.exit_code == 0, result.output
        assert (traefik_dir / filename).read_text() == HAND_EDITED
        assert (traefik_project / "docker-compose.override.yml").exists()
        assert (traefik_project / ".rkd" / "traefik.yaml").exists()


class TestTraefikOnProductionMode:
    def test_generates_the_four_artifacts(self, calls, traefik_project, monkeypatch):
        monkeypatch.setattr(traefik_cli.Prompt, "ask", lambda *a, **k: "ops@example.com")

        result = CliRunner().invoke(traefik_cli.traefik_on, ["-m", "production", "-d", "prod.example.com"])
        assert result.exit_code == 0, result.output

        assert_snapshot(
            "traefik_on_production__traefik_compose.txt",
            (traefik_project / "traefik" / "docker-compose.yml").read_text(),
        )
        assert_snapshot(
            "traefik_on_production__traefik_yml.txt",
            (traefik_project / "traefik" / "traefik.yml").read_text(),
        )
        assert_snapshot(
            "traefik_on_production__override.txt",
            (traefik_project / "docker-compose.override.yml").read_text(),
        )
        assert_snapshot(
            "traefik_on_production__config.txt",
            _normalize_tmp((traefik_project / ".rkd" / "traefik.yaml").read_text(), traefik_project),
        )

    def test_argv_sequence(self, calls, traefik_project, monkeypatch):
        monkeypatch.setattr(traefik_cli.Prompt, "ask", lambda *a, **k: "ops@example.com")

        result = CliRunner().invoke(traefik_cli.traefik_on, ["-m", "production", "-d", "prod.example.com"])
        assert result.exit_code == 0, result.output

        traefik_dir = (traefik_project / "traefik").resolve()
        resolved = [(argv, _resolved(cwd)) for argv, cwd in calls]
        assert resolved == [
            (("docker", "network", "inspect", "traefik-public"), None),
            (("docker", "network", "create", "traefik-public"), None),
            (("docker", "compose", "up", "-d"), traefik_dir),
            (("docker", "compose", "up", "-d"), traefik_project.resolve()),
        ]

    def test_acme_json_is_created_with_mode_600(self, calls, traefik_project, monkeypatch):
        monkeypatch.setattr(traefik_cli.Prompt, "ask", lambda *a, **k: "ops@example.com")

        result = CliRunner().invoke(traefik_cli.traefik_on, ["-m", "production", "-d", "prod.example.com"])
        assert result.exit_code == 0, result.output

        acme = traefik_project / "traefik" / "certs" / "acme.json"
        assert acme.exists()
        assert stat.S_IMODE(acme.stat().st_mode) == 0o600


class TestTraefikStartFailureIsReportedNotRaised:
    """RF6.5: a `docker compose up -d` that fails to start Traefik is a step
    that failed while the operation continues (RF1.4), not an impossible
    operation: `enable()` must not raise, it reports `traefik_started: False`
    through the callback and still finishes the rest of the flow (override,
    config, project restart).
    """

    def test_does_not_raise_and_reports_the_failure(self, traefik_project, monkeypatch):
        traefik_dir = (traefik_project / "traefik").resolve()
        recorded = []

        def fake_run(cmd, *args, **kwargs):
            recorded.append((tuple(cmd), kwargs.get("cwd")))
            if list(cmd[:3]) == ["docker", "network", "inspect"]:
                return subprocess.CompletedProcess(cmd, 1)
            if list(cmd[:2]) == ["docker", "ps"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if tuple(cmd) == ("docker", "compose", "up", "-d") and Path(kwargs.get("cwd")).resolve() == traefik_dir:
                return subprocess.CompletedProcess(cmd, 1)
            return subprocess.CompletedProcess(cmd, 0)

        monkeypatch.setattr(subprocess, "run", fake_run)

        result = CliRunner().invoke(traefik_cli.traefik_on, ["-m", "local", "-d", "demo.local"])

        assert result.exit_code == 0, result.output
        assert "Could not start Traefik" in result.output
        assert (traefik_project / "docker-compose.override.yml").exists()
        assert (traefik_project / ".rkd" / "traefik.yaml").exists()
        # The flow must continue past the failed step: the project restart
        # (`docker compose up -d` at the project root, not traefik_dir) still
        # has to run. A version that raises instead of warning never reaches it.
        resolved = [(argv, _resolved(cwd)) for argv, cwd in recorded]
        assert (("docker", "compose", "up", "-d"), traefik_project.resolve()) in resolved, resolved


class TestTraefikOff:
    def test_removes_the_override_and_restarts_the_project(self, calls, traefik_project):
        (traefik_project / "docker-compose.override.yml").write_text("services: {}\n")

        result = CliRunner().invoke(traefik_cli.traefik_off, [])

        assert result.exit_code == 0, result.output
        assert not (traefik_project / "docker-compose.override.yml").exists()
        resolved = [(argv, _resolved(cwd)) for argv, cwd in calls]
        assert resolved == [(("docker", "compose", "up", "-d"), traefik_project.resolve())]

    def test_reports_not_enabled_and_touches_nothing(self, calls, traefik_project):
        result = CliRunner().invoke(traefik_cli.traefik_off, [])

        assert result.exit_code == 0, result.output
        assert "not enabled" in result.output.lower()
        assert calls == []


class TestTraefikStatus:
    def test_not_configured(self, calls, traefik_project):
        result = CliRunner().invoke(traefik_cli.traefik_status, [])

        assert result.exit_code == 0, result.output
        assert "Not configured" in result.output
        assert calls == [
            (("docker", "ps", "-q", "--filter", "name=traefik"), None),
            (("docker", "network", "inspect", "traefik-public"), None),
        ]

    def test_configured_after_on(self, calls, traefik_project):
        on_result = CliRunner().invoke(traefik_cli.traefik_on, ["-m", "local", "-d", "demo.local"])
        assert on_result.exit_code == 0, on_result.output
        calls.clear()

        result = CliRunner().invoke(traefik_cli.traefik_status, [])

        assert result.exit_code == 0, result.output
        assert "demo.local" in result.output
        assert "local" in result.output
        assert "Active" in result.output

    def test_tolerates_a_config_saved_by_the_pre_t9_gui(self, calls, traefik_project):
        """D-d: a project enabled from the GUI before #143 T9 has `enabled:
        true` and no `traefik_dir` key at all (the old `_save_config({"enabled":
        True, "mode": ..., "domain": ..., "email": ...})`). `status()` must
        read it without raising and fall back to `None` for `traefik_dir`.
        """
        (traefik_project / ".rkd").mkdir()
        (traefik_project / ".rkd" / "traefik.yaml").write_text("enabled: true\nmode: local\ndomain: old.local\nemail: ''\n")
        (traefik_project / "docker-compose.override.yml").write_text("services: {}\n")

        report = core_traefik.status(traefik_project)
        assert report["mode"] == "local"
        assert report["domain"] == "old.local"
        assert report["enabled"] is True
        assert report["traefik_dir"] is None

        result = CliRunner().invoke(traefik_cli.traefik_status, [])
        assert result.exit_code == 0, result.output
        assert "old.local" in result.output


class TestGuiOnDivergesFromCli:
    """proposal.md D1-D3, closed by #143 T9: `POST /api/traefik/on` used to
    reimplement the CLI's steps instead of calling into them, so it never
    started Traefik, never restarted the project, and overwrote files the CLI
    would leave alone. Now both routes go through `core.traefik.enable()`.
    """

    def test_d1_starts_traefik(self, calls, traefik_project):
        client = _gui_client()
        response = client.post("/api/traefik/on", json={"mode": "local", "domain": "demo.local"})
        assert response.json()["ok"] is True

        traefik_dir = (traefik_project / "traefik").resolve()
        resolved = [(argv, _resolved(cwd)) for argv, cwd in calls]
        assert (("docker", "compose", "up", "-d"), traefik_dir) in resolved, resolved

    def test_d2_restarts_the_project(self, calls, traefik_project):
        client = _gui_client()
        response = client.post("/api/traefik/on", json={"mode": "local", "domain": "demo.local"})
        assert response.json()["ok"] is True

        resolved = [(argv, _resolved(cwd)) for argv, cwd in calls]
        assert (("docker", "compose", "up", "-d"), traefik_project.resolve()) in resolved, resolved

    @pytest.mark.parametrize("filename", PRESERVED_FILES)
    def test_d3_preserves_a_hand_edited_file(self, calls, traefik_project, filename):
        traefik_dir = traefik_project / "traefik"
        traefik_dir.mkdir()
        (traefik_dir / filename).write_text(HAND_EDITED)

        client = _gui_client()
        response = client.post("/api/traefik/on", json={"mode": "local", "domain": "demo.local"})
        assert response.json()["ok"] is True

        assert (traefik_dir / filename).read_text() == HAND_EDITED


class TestGuiOnGuards:
    """The guards `enable()` enforces are the GUI's only ones: unlike the CLI,
    nothing runs before the request reaches core. The fifth CLI-vs-GUI
    divergence found while writing T8 was exactly this -- the endpoint used to
    overwrite the override of an already-configured project without a word.
    """

    def test_refuses_when_already_enabled(self, calls, traefik_project):
        (traefik_project / "docker-compose.override.yml").write_text("services: {}\n")

        client = _gui_client()
        body = client.post("/api/traefik/on", json={"mode": "local", "domain": "demo.local"}).json()

        assert body["ok"] is False
        assert "already enabled" in body["error"]
        assert (traefik_project / "docker-compose.override.yml").read_text() == "services: {}\n"
        assert calls == []

    def test_refuses_without_a_compose_file(self, calls, project_dir):
        client = ProjectClient(create_app(), project_dir, stub=False)
        response = client.post("/api/traefik/on", json={"mode": "local", "domain": "demo.local"})

        assert response.status_code == 404
        assert calls == []
        assert not (project_dir / ".rkd").exists()


class TestEnableHonoursProjectRoot:
    """RF1.1: `enable()` takes the project root as an argument, so a relative
    `traefik_dir` belongs to that project and not to wherever the calling
    process happens to be standing. `.resolve()` on its own would silently
    anchor it to the process cwd -- the assumption this module exists to drop.
    """

    def test_a_relative_traefik_dir_lands_inside_the_project(self, monkeypatch, tmp_path):
        project = tmp_path / "project"
        project.mkdir()
        (project / "docker-compose.yaml").write_text(COMPOSE_YAML)
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        monkeypatch.chdir(elsewhere)

        recorded = []
        monkeypatch.setattr(subprocess, "run", _make_fake_run(recorded))

        report = core_traefik.enable(project, mode="local", domain="demo.local")

        assert Path(report["traefik_dir"]) == (project / "traefik").resolve()
        assert (project / "traefik" / "traefik.yml").exists()
        assert not (elsewhere / "traefik").exists()


class TestGuiStatusDivergesFromCli:
    """proposal.md D4 / CA8, closed by #143 T9: the CLI's `.rkd/traefik.yaml`
    never carries an `enabled` key. `GET /api/traefik/status` used to read
    `cfg.get("enabled", False)` and always report the GUI's view as disabled;
    it now derives `enabled` from `core.traefik.status()`, like the CLI does.
    """

    def test_d4_reports_enabled_after_cli_on(self, calls, traefik_project):
        on_result = CliRunner().invoke(traefik_cli.traefik_on, ["-m", "local", "-d", "demo.local"])
        assert on_result.exit_code == 0, on_result.output

        client = _gui_client()
        body = client.get("/api/traefik/status").json()
        assert body["enabled"] is True


def _relative_cwd(cwd, root: Path):
    return None if cwd is None else Path(cwd).resolve().relative_to(root.resolve())


class TestGuiOnDoesNotClaimAProxyThatNeverStarted:
    """RF6.5 routes "Docker is not running" through `traefik_started` /
    `project_restarted` instead of an exception, precisely so the files still
    get written. An endpoint that answers a flat `{"ok": true}` turns that
    design into the lie RF5.b had to remove from the Mailpit endpoint: the
    SPA shows Traefik enabled while the proxy is not up.
    """

    def _gui_on_with_a_failing_start(self, monkeypatch, recorded):
        def fake_run(cmd, *args, **kwargs):
            recorded.append((tuple(cmd), kwargs.get("cwd")))
            if list(cmd[:3]) == ["docker", "network", "inspect"]:
                return subprocess.CompletedProcess(cmd, 1)
            if list(cmd[:3]) == ["docker", "compose", "up"]:
                return subprocess.CompletedProcess(cmd, 1)
            return subprocess.CompletedProcess(cmd, 0)

        monkeypatch.setattr(subprocess, "run", fake_run)
        return _gui_client().post("/api/traefik/on", json={"mode": "local", "domain": "demo.local"}).json()

    def test_a_proxy_that_will_not_start_is_not_reported_as_ok(self, traefik_project, monkeypatch):
        body = self._gui_on_with_a_failing_start(monkeypatch, [])

        assert body["ok"] is False
        assert body["traefik_started"] is False
        assert "error" in body

    def test_the_files_are_still_written(self, traefik_project, monkeypatch):
        """The operation is partial, not failed: the config has to survive so
        a re-run after starting Docker picks up where this left off.
        """
        self._gui_on_with_a_failing_start(monkeypatch, [])

        assert (traefik_project / "docker-compose.override.yml").exists()
        assert (traefik_project / ".rkd" / "traefik.yaml").exists()

    def test_a_refusal_carries_its_hint(self, traefik_project, calls):
        """RF1.4: the hint is the half that tells the user what to do."""
        (traefik_project / "docker-compose.override.yml").write_text("services: {}\n")

        body = _gui_client().post("/api/traefik/on", json={"mode": "local", "domain": "demo.local"}).json()

        assert body["ok"] is False
        assert "traefik off" in body["hint"]


class TestArgvParityAcrossCliAndGui:
    """CA7, closed by #143 T9: run the same `on` request through the CLI and
    through the GUI, against two independent project directories, and compare
    the captured `argv` sequences (cwd expressed relative to each project
    root, so the two different tmp_path roots do not themselves break the
    comparison). Both routes now issue the exact same sequence.
    """

    def test_ca7_cli_and_gui_issue_the_same_calls(self, monkeypatch, tmp_path):
        cli_dir = tmp_path / "cli-project"
        gui_dir = tmp_path / "gui-project"
        cli_dir.mkdir()
        gui_dir.mkdir()
        (cli_dir / "docker-compose.yaml").write_text(COMPOSE_YAML)
        (gui_dir / "docker-compose.yaml").write_text(COMPOSE_YAML)

        cli_calls = []
        monkeypatch.chdir(cli_dir)
        monkeypatch.setattr(subprocess, "run", _make_fake_run(cli_calls))
        cli_result = CliRunner().invoke(traefik_cli.traefik_on, ["-m", "local", "-d", "demo.local"])
        assert cli_result.exit_code == 0, cli_result.output

        gui_calls = []
        monkeypatch.chdir(gui_dir)
        monkeypatch.setattr(subprocess, "run", _make_fake_run(gui_calls))
        client = _gui_client()
        response = client.post("/api/traefik/on", json={"mode": "local", "domain": "demo.local"})
        assert response.json()["ok"] is True

        cli_normalized = [(argv, _relative_cwd(cwd, cli_dir)) for argv, cwd in cli_calls]
        gui_normalized = [(argv, _relative_cwd(cwd, gui_dir)) for argv, cwd in gui_calls]
        assert cli_normalized == gui_normalized


# ---------------------------------------------------------------------------
# (d) Every router names a service, in both generators (#342)
# ---------------------------------------------------------------------------


def _routers_and_services(doc: str) -> tuple[dict[str, str | None], set[str]]:
    """Parse a compose document into {router: service_or_None} and {service}.

    Through `yaml.safe_load` and not line by line: parsing text was how the
    first attempt at this fix passed its own tests over a compose that `docker
    compose` rejects. A label glued to the one before it starts with the
    previous label's key, so a text parser silently drops it and still reports
    a complete set of routers (#342).
    """
    routers: dict[str, str | None] = {}
    services: set[str] = set()
    for label in yaml.safe_load(doc)["services"]["web"]["labels"]:
        if not label.startswith("traefik.http."):
            continue
        kind, _, tail = label[len("traefik.http.") :].partition(".")
        name = tail.split(".", 1)[0]
        if kind == "routers":
            routers.setdefault(name, None)
            if ".service=" in tail:
                routers[name] = tail.split(".service=", 1)[1]
        elif kind == "services":
            services.add(name)
    return routers, services


INSTANCE = "instance/docker-compose.jinja"
LOCAL = "override (local)"
PRODUCTION = "override (production)"
SOURCES = (INSTANCE, LOCAL, PRODUCTION)


def _label_sources() -> dict[str, str]:
    """The compose documents rkd writes labels into, from both generators.

    INSTANCE_CONTEXT and `render` come from test_templates so this file cannot
    drift from the snapshots -- and so the instance template is rendered with
    the deployer's own Jinja options, which is what the VPS gets.
    """
    from tests.test_templates import INSTANCE_CONTEXT, render

    return {
        INSTANCE: render(INSTANCE, **INSTANCE_CONTEXT),
        LOCAL: render_override("demo", "demo.localhost", "local"),
        PRODUCTION: render_override("demo", "odoo.example.com", "production"),
    }


@pytest.mark.parametrize("source", SOURCES)
def test_every_router_declares_a_service(source):
    """Traefik's docker provider only infers a router's service when the
    container declares exactly one. These declare two -- Odoo on 8069 and
    longpolling on 8072 -- so a router without `.service` is dropped whole and
    the entrypoint answers 404 for that host. Measured against a real
    traefik:v2.11: three of rkd's six routers were being dropped, which is why
    `http://<domain>` returned 404 in every deploy with a domain and
    `rkd traefik on --mode local` never routed anything at all (#342).

    It holds for the HTTP redirect router too, which never reaches a backend:
    Traefik requires the router to be complete to load it, needed or not.
    """
    routers, services = _routers_and_services(_label_sources()[source])

    assert len(services) > 1, f"{source}: two services is the premise of this test"
    assert routers, f"{source}: no routers parsed"
    assert [name for name, svc in routers.items() if not svc] == []


@pytest.mark.parametrize("source", SOURCES)
def test_every_router_names_a_service_that_exists(source):
    """A `.service` pointing at a name nothing declares fails the same way as
    no `.service` at all, and a typo is invisible in review."""
    routers, services = _routers_and_services(_label_sources()[source])

    assert {svc for svc in routers.values() if svc} <= services


@pytest.mark.parametrize(
    "source,expected",
    [
        (LOCAL, {"demo": "demo-svc", "demo-lp": "demo-lp-svc"}),
        (
            PRODUCTION,
            {"demo-http": "demo-svc", "demo": "demo-svc", "demo-lp": "demo-lp-svc"},
        ),
        (
            INSTANCE,
            {
                "demo-stage-http": "demo-stage-svc",
                "demo-stage": "demo-stage-svc",
                "demo-stage-lp": "demo-stage-lp-svc",
            },
        ),
    ],
)
def test_each_router_points_at_the_right_service(source, expected):
    """Which service, not just that there is one: swapping the main router for
    the longpolling one passes every assertion above, and `UPDATE_SNAPSHOTS=1`
    would bless it in silence."""
    routers, _ = _routers_and_services(_label_sources()[source])

    assert routers == expected


def test_the_local_override_routes_both_ports():
    """The regression that stayed hidden longest: in `local` mode neither
    router declared a service, so the mode wrote its files, created the network,
    started Traefik, restarted the project, reported success -- and served 404."""
    routers, services = _routers_and_services(render_override("demo", "demo.localhost", "local"))

    assert routers == {"demo": "demo-svc", "demo-lp": "demo-lp-svc"}
    assert services == {"demo-svc", "demo-lp-svc"}


class TestDockerProbesAreBounded:
    @pytest.mark.parametrize(
        ("probe", "verb"),
        [
            (core_traefik.network_exists, "inspect"),
            (core_traefik.traefik_running, "ps"),
            (core_traefik._create_network, "create"),
        ],
    )
    def test_a_hung_daemon_reads_as_false(self, monkeypatch, probe, verb):
        seen = {}

        def fake_run(cmd, **kwargs):
            seen.update(kwargs)
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

        monkeypatch.setattr(subprocess, "run", fake_run)

        assert probe() is False
        assert seen["timeout"] == 15


class TestComposeUpHasNoTimeout:
    def _recorder(self, monkeypatch):
        seen = []

        def fake_run_compose(*args, **kwargs):
            seen.append((args, kwargs))
            return 0

        monkeypatch.setattr(core_traefik, "run_compose", fake_run_compose)
        monkeypatch.setattr(core_traefik, "network_exists", lambda: True)
        return seen

    def test_enable_runs_both_ups_without_a_timeout(self, monkeypatch, traefik_project):
        seen = self._recorder(monkeypatch)

        core_traefik.enable(traefik_project, mode="local", domain="demo.local")

        assert len(seen) == 2
        assert all(args == ("up", "-d") and "timeout" in kw and kw["timeout"] is None for args, kw in seen)

    def test_disable_runs_up_without_a_timeout(self, monkeypatch, traefik_project):
        seen = self._recorder(monkeypatch)
        (traefik_project / "docker-compose.override.yml").write_text("services: {}\n")

        assert core_traefik.disable(traefik_project) is True

        assert len(seen) == 1
        assert "timeout" in seen[0][1] and seen[0][1]["timeout"] is None


class TestNetworkCreationIsReported:
    def test_a_failed_creation_is_not_reported_as_created(self, monkeypatch, traefik_project):
        monkeypatch.setattr(core_traefik, "run_compose", lambda *a, **k: 0)
        monkeypatch.setattr(core_traefik, "network_exists", lambda: False)
        monkeypatch.setattr(core_traefik, "_create_network", lambda: False)
        messages = []

        report = core_traefik.enable(
            traefik_project,
            mode="local",
            domain="demo.local",
            on_progress=lambda message, level: messages.append((message, level)),
        )

        assert report["network_created"] is False
        assert ('Could not create network "traefik-public"', "warn") in messages


class TestLongpollingFollowsWorkers:
    @pytest.mark.parametrize(
        ("conf", "workers"),
        [
            (None, 0),
            ("[options]\n; workers = 4\n", 0),
            ("[options]\nworkers = 2\n", 2),
            ("[options]\nworkers = many\n", 0),
            ("not an ini file", 0),
        ],
    )
    def test_odoo_workers(self, tmp_path, conf, workers):
        if conf is not None:
            (tmp_path / "config").mkdir()
            (tmp_path / "config" / "odoo.conf").write_text(conf)

        assert core_traefik.odoo_workers(tmp_path) == workers

    @pytest.mark.parametrize(
        ("mode", "expected"),
        [("local", {"demo": "demo-svc"}), ("production", {"demo-http": "demo-svc", "demo": "demo-svc"})],
    )
    def test_without_longpolling_there_is_no_8072_route(self, mode, expected):
        rendered = render_override("demo", "demo.localhost", mode, longpolling=False)
        routers, services = _routers_and_services(rendered)

        assert routers == expected
        assert services == {"demo-svc"}
        assert "8072" not in rendered

    @pytest.mark.parametrize(("workers", "routed"), [(None, False), (2, True)])
    def test_enable_reads_workers_from_the_project(self, calls, traefik_project, workers, routed):
        if workers is not None:
            (traefik_project / "config").mkdir(exist_ok=True)
            (traefik_project / "config" / "odoo.conf").write_text(f"[options]\nworkers = {workers}\n")
        messages = []

        core_traefik.enable(
            traefik_project, mode="local", domain="demo.local", on_progress=lambda m, level="info": messages.append(m)
        )

        override = (traefik_project / "docker-compose.override.yml").read_text()
        assert ("8072" in override) is routed
        assert any("No workers" in m for m in messages) is not routed

    def test_a_dot_in_the_project_name_does_not_split_the_router(self):
        routers, services = _routers_and_services(render_override("mi.proyecto", "demo.localhost", "local"))

        assert routers == {"mi_proyecto": "mi_proyecto-svc", "mi_proyecto-lp": "mi_proyecto-lp-svc"}
        assert services == {"mi_proyecto-svc", "mi_proyecto-lp-svc"}

    def test_a_domain_containing_the_lp_name_keeps_the_main_router(self):
        rendered = render_override("app", "my.app-lp.local", "local", longpolling=False)
        routers, _ = _routers_and_services(rendered)

        assert routers == {"app": "app-svc"}
        assert "routers.app.rule=Host(`my.app-lp.local`)" in rendered

    def test_the_instance_deployer_uses_the_same_slug(self, tmp_path):
        from rocketdoo.core.instance import deployer_docker
        from tests.test_instance_seed import _docker_cfg

        project = tmp_path / "mi.proyecto"
        project.mkdir()
        deployer = deployer_docker.DockerInstanceDeployer("stage", _docker_cfg(), project)

        assert deployer.slug == core_traefik.router_slug(deployer.project_name)
        assert "." not in deployer.slug


class TestHostsGuide:
    @pytest.fixture
    def wsl(self, monkeypatch):
        def set_wsl(value):
            monkeypatch.setattr(core_traefik, "is_wsl", lambda: value)

        return set_wsl

    def test_a_project_without_config_gets_the_default_domain(self, tmp_path, wsl):
        wsl(False)
        guide = core_traefik.hosts_guide(tmp_path)
        assert guide["domain"] == "myproject.local"
        assert guide["line"] == "127.0.0.1  myproject.local"
        assert guide["linux"] == 'echo "127.0.0.1  myproject.local" | sudo tee -a /etc/hosts'

    def test_the_domain_comes_from_the_project_config(self, tmp_path, wsl):
        wsl(False)
        (tmp_path / ".rkd").mkdir()
        (tmp_path / ".rkd" / "traefik.yaml").write_text("domain: demo.local\n")
        assert core_traefik.hosts_guide(tmp_path)["domain"] == "demo.local"

    def test_outside_wsl_there_are_no_windows_steps(self, tmp_path, wsl):
        wsl(False)
        guide = core_traefik.hosts_guide(tmp_path)
        assert guide["wsl"] is False and guide["windows"] == "" and guide["windows_hosts"] == ""

    def test_under_wsl_the_windows_command_is_given(self, tmp_path, wsl):
        wsl(True)
        guide = core_traefik.hosts_guide(tmp_path)
        assert guide["wsl"] is True
        assert guide["windows_hosts"] == r"C:\Windows\System32\drivers\etc\hosts"
        assert guide["windows"] == (
            r"Add-Content -Path 'C:\Windows\System32\drivers\etc\hosts' -Value '127.0.0.1  myproject.local'"
        )

    def test_the_cli_guide_prints_what_the_guide_says(self, traefik_project, wsl):
        wsl(True)
        output = CliRunner().invoke(traefik_cli.traefik_guide, []).output
        guide = core_traefik.hosts_guide(traefik_project)
        assert "WSL2 environment detected" in output
        assert guide["linux"] in output and guide["windows_hosts"] in output

    def test_the_status_endpoint_carries_the_guide(self, traefik_project, wsl):
        wsl(False)
        client = ProjectClient(create_app(initial_dir=traefik_project), traefik_project)
        assert client.get("/api/traefik/status").json()["guide"] == core_traefik.hosts_guide(traefik_project)
