"""Per-request project resolution of the GUI (Stage 1): registry, discover and routes."""

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

fastapi_testclient = pytest.importorskip("fastapi.testclient")

from rocketdoo.core.models import InstanceConfig  # noqa: E402
from rocketdoo.gui.api.workspace import project_dir, resolve_project  # noqa: E402
from rocketdoo.gui.server import create_app  # noqa: E402


def make_project(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "docker-compose.yaml").write_text("services: {}\n")
    (path / "Dockerfile").write_text("FROM odoo:18.0\n")
    return path


def state_with(*paths: Path):
    return SimpleNamespace(projects={str(p.resolve()) for p in paths})


class TestResolveProject:
    def test_empty_falls_back_to_the_cwd(self, project_dir):
        assert resolve_project(state_with(), "") == Path.cwd()

    def test_registered_project_is_accepted(self, tmp_path):
        a = make_project(tmp_path / "a")
        assert resolve_project(state_with(a), str(a)) == a.resolve()

    def test_trailing_slash_is_accepted(self, tmp_path):
        a = make_project(tmp_path / "a")
        assert resolve_project(state_with(a), f"{a}/") == a.resolve()

    @pytest.mark.parametrize("raw", ["a", "./a", "~/a"])
    def test_relative_is_refused(self, tmp_path, monkeypatch, raw):
        a = make_project(tmp_path / "a")
        monkeypatch.chdir(tmp_path)
        assert resolve_project(state_with(a), raw) is None

    def test_missing_path_is_refused(self, tmp_path):
        a = make_project(tmp_path / "a")
        assert resolve_project(state_with(a), str(tmp_path / "gone")) is None

    def test_unregistered_project_is_refused(self, tmp_path):
        a = make_project(tmp_path / "a")
        assert resolve_project(state_with(), str(a)) is None

    def test_registered_path_that_stopped_being_a_project_is_refused(self, tmp_path):
        a = make_project(tmp_path / "a")
        (a / "Dockerfile").unlink()
        assert resolve_project(state_with(a), str(a)) is None

    def test_dotdot_escaping_the_registry_is_refused(self, tmp_path):
        a = make_project(tmp_path / "a")
        make_project(tmp_path / "b")
        assert resolve_project(state_with(a), f"{a}/../b") is None

    def test_dotdot_resolving_to_a_registered_project_is_accepted(self, tmp_path):
        a = make_project(tmp_path / "a")
        make_project(tmp_path / "b")
        assert resolve_project(state_with(a), f"{tmp_path}/b/../a") == a.resolve()

    def test_symlink_outside_the_registry_is_refused(self, tmp_path):
        a = make_project(tmp_path / "a")
        b = make_project(tmp_path / "b")
        link = tmp_path / "link"
        os.symlink(b, link)
        assert resolve_project(state_with(a), str(link)) is None

    def test_symlink_to_a_registered_project_is_accepted(self, tmp_path):
        a = make_project(tmp_path / "a")
        link = tmp_path / "link"
        os.symlink(a, link)
        assert resolve_project(state_with(a), str(link)) == a.resolve()

    def test_project_dir_accepts_a_registered_empty_directory(self, tmp_path):
        empty = tmp_path / "new"
        empty.mkdir()
        state = state_with(empty)
        assert resolve_project(state, str(empty)) is None
        assert resolve_project(state, str(empty), require_project=False) == empty.resolve()

    def test_dependencies_answer_404_for_unknown_projects(self, tmp_path):
        from fastapi import HTTPException

        conn = SimpleNamespace(app=SimpleNamespace(state=state_with()))
        with pytest.raises(HTTPException) as exc:
            project_dir(conn, str(tmp_path))
        assert exc.value.status_code == 404
        assert exc.value.detail == "unknown project"


class TestCreateApp:
    def test_cwd_project_is_registered_and_initial(self, tmp_path, monkeypatch):
        a = make_project(tmp_path / "a")
        monkeypatch.chdir(a)
        app = create_app()
        assert app.state.initial_project == str(a.resolve())
        assert app.state.projects == {str(a.resolve())}

    def test_cwd_that_is_not_a_project_registers_nothing(self, project_dir):
        app = create_app()
        assert app.state.initial_project == ""
        assert app.state.projects == set()


@pytest.fixture
def app(project_dir):
    return create_app()


@pytest.fixture
def client(app):
    return fastapi_testclient.TestClient(app, headers={"X-RKD-Token": app.state.rkd_token})


class TestWorkspaceRegistration:
    def test_workspace_reports_the_initial_project(self, tmp_path, monkeypatch):
        a = make_project(tmp_path / "a")
        monkeypatch.chdir(a)
        app = create_app()
        client = fastapi_testclient.TestClient(app, headers={"X-RKD-Token": app.state.rkd_token})
        assert client.get("/api/workspace").json()["initial_project"] == str(a.resolve())

    def test_mkdir_registers_the_new_directory(self, client, app, tmp_path):
        response = client.post("/api/workspace/mkdir", json={"name": "fresh", "base_dir": str(tmp_path)})
        assert response.json()["ok"] is True
        assert str((tmp_path / "fresh").resolve()) in app.state.projects

    def test_navigate_registers_the_directory(self, client, app, tmp_path):
        target = make_project(tmp_path / "t")
        assert client.post("/api/workspace/navigate", json={"path": str(target)}).json()["ok"] is True
        assert str(target.resolve()) in app.state.projects


class TestDiscover:
    @pytest.fixture
    def tree(self, tmp_path):
        base = tmp_path / "ws"
        make_project(base / "alpha")
        make_project(base / "nested" / "beta")
        return base

    @pytest.fixture
    def stub_summary(self, monkeypatch):
        def fake(path, timeout=6):
            return {"name": "n", "containers": 2, "running": 1, "odoo_up": True, "docker_error": ""}

        monkeypatch.setattr("rocketdoo.gui.api.workspace.project_summary", fake)

    def discover(self, client, base):
        return client.post("/api/workspace/discover", json={"base_dir": str(base), "max_depth": 3}).json()

    def test_old_and_new_keys_are_present(self, client, tree, stub_summary):
        body = self.discover(client, tree)
        assert body["total"] == 2
        assert {"base_dir", "total", "projects"} <= set(body)
        alpha = next(p for p in body["projects"] if p["name"] == "alpha")
        assert {"path", "name", "containers", "running", "is_current", "summary_error", "odoo_up", "docker_error"} <= set(
            alpha
        )
        assert alpha["containers"] == 2
        assert alpha["summary_error"] == ""
        assert alpha["is_current"] is False

    def test_discovered_projects_are_registered(self, client, app, tree, stub_summary):
        self.discover(client, tree)
        assert str((tree / "alpha").resolve()) in app.state.projects
        assert str((tree / "nested" / "beta").resolve()) in app.state.projects

    def test_the_initial_project_is_flagged_current(self, tmp_path, monkeypatch, stub_summary):
        base = tmp_path / "ws"
        alpha = make_project(base / "alpha")
        monkeypatch.chdir(alpha)
        app = create_app()
        client = fastapi_testclient.TestClient(app, headers={"X-RKD-Token": app.state.rkd_token})
        flags = {p["name"]: p["is_current"] for p in self.discover(client, base)["projects"]}
        assert flags == {"alpha": True}

    def test_a_summary_that_overruns_the_deadline_times_out_without_losing_the_project(self, client, app, tree, monkeypatch):
        import threading
        import time

        release = threading.Event()

        def slow(path, timeout=6):
            release.wait(5)
            return {}

        monkeypatch.setattr("rocketdoo.gui.api.workspace.project_summary", slow)
        monkeypatch.setattr("rocketdoo.gui.api.workspace._DISCOVER_DEADLINE", 0.2)
        started = time.monotonic()
        body = self.discover(client, tree)
        release.set()
        assert time.monotonic() - started < 1.5
        assert [p["summary_error"] for p in body["projects"]] == ["timed out", "timed out"]
        assert all(p["containers"] == 0 and p["running"] == 0 for p in body["projects"])
        assert str((tree / "alpha").resolve()) in app.state.projects

    def test_a_failing_summary_is_reported_and_the_rest_is_intact(self, client, tree, monkeypatch):
        def fake(path, timeout=6):
            if path.name == "alpha":
                raise RuntimeError("boom")
            return {"containers": 3, "running": 3}

        monkeypatch.setattr("rocketdoo.gui.api.workspace.project_summary", fake)
        projects = {p["name"]: p for p in self.discover(client, tree)["projects"]}
        assert projects["alpha"]["summary_error"] == "boom"
        assert projects["alpha"]["containers"] == 0
        assert projects["beta"]["summary_error"] == ""
        assert projects["beta"]["containers"] == 3


class TestSummaryEndpoint:
    def test_a_registered_project_is_summarized(self, client, app, tmp_path, monkeypatch):
        a = make_project(tmp_path / "a")
        app.state.projects.add(str(a.resolve()))
        seen = {}

        def fake(root, timeout=6):
            seen["root"] = root
            return {"name": "a"}

        monkeypatch.setattr("rocketdoo.gui.api.project.project_summary", fake)
        assert client.get("/api/project/summary", params={"project": str(a)}).json() == {"name": "a"}
        assert seen["root"] == a.resolve()

    def test_an_unknown_project_is_a_404(self, client, tmp_path):
        a = make_project(tmp_path / "a")
        response = client.get("/api/project/summary", params={"project": str(a)})
        assert response.status_code == 404
        assert response.json() == {"detail": "unknown project"}


def seeded_project(path: Path, db_container: str) -> Path:
    make_project(path)
    (path / "docker-compose.yaml").write_text(f"services:\n  db:\n    container_name: {db_container}\n")
    return path


@pytest.fixture
def two_projects(tmp_path, monkeypatch):
    """The process cwd is project A; project B is registered and must be the one that is used."""
    a = seeded_project(tmp_path / "a", "a-db")
    b = seeded_project(tmp_path / "b", "b-db")
    monkeypatch.chdir(a)
    app = create_app()
    app.state.projects.add(str(b.resolve()))
    client = fastapi_testclient.TestClient(app, headers={"X-RKD-Token": app.state.rkd_token})
    return SimpleNamespace(a=a.resolve(), b=b.resolve(), client=client)


UNPACK_INFO = {
    "meta": {},
    "ssh_keys": [],
    "project": {"conflict": False, "suggested_name": "x"},
    "suggested_ports": {},
}
PACK_REPORT = {"secrets_found_in_zip": False, "symlinks_skipped": []}


def _cwd(args, kwargs):
    return Path(kwargs["cwd"])


def _first(args, kwargs):
    return Path(args[0])


def _compose_db(args, kwargs):
    compose = args[-1] if isinstance(args[-1], dict) else kwargs["compose_data"]
    return compose["services"]["db"]["container_name"]


PROJECT_ROUTES = [
    ("get", "/api/project/containers", None, "rocketdoo.gui.api.project.compose_ps_result", ([], ""), _cwd),
    ("post", "/api/docker/up", None, "rocketdoo.gui.api.docker_ops.run_compose_result", {"ok": True}, _cwd),
    ("post", "/api/docker/down", None, "rocketdoo.gui.api.docker_ops.run_compose_result", {"ok": True}, _cwd),
    ("post", "/api/docker/restart", None, "rocketdoo.gui.api.docker_ops.run_compose_result", {"ok": True}, _cwd),
    ("post", "/api/docker/stop", None, "rocketdoo.gui.api.docker_ops.run_compose_result", {"ok": True}, _cwd),
    (
        "post",
        "/api/docker/service/start",
        {"service": "web"},
        "rocketdoo.gui.api.docker_ops.run_compose_result",
        {"ok": True},
        _cwd,
    ),
    (
        "post",
        "/api/docker/service/stop",
        {"service": "web"},
        "rocketdoo.gui.api.docker_ops.run_compose_result",
        {"ok": True},
        _cwd,
    ),
    (
        "post",
        "/api/docker/service/restart",
        {"service": "web"},
        "rocketdoo.gui.api.docker_ops.run_compose_result",
        {"ok": True},
        _cwd,
    ),
    ("get", "/api/odoo/databases", None, "rocketdoo.gui.api.odoo.databases_result", ([], ""), _compose_db),
    ("get", "/api/odoo/module-states?db=x", None, "rocketdoo.gui.api.odoo.module_states", ({}, ""), _compose_db),
    ("get", "/api/mail/status", None, "rocketdoo.gui.api.mail.status", {}, _first),
    ("post", "/api/mail/on", None, "rocketdoo.gui.api.mail.enable", {"db_error": ""}, _first),
    ("post", "/api/mail/off", None, "rocketdoo.gui.api.mail.disable", {"db_error": ""}, _first),
    (
        "get",
        "/api/traefik/status",
        None,
        "rocketdoo.gui.api.traefik_ops.core_traefik.status",
        {"enabled": False, "mode": "", "domain": "", "override_exists": False},
        _first,
    ),
    (
        "post",
        "/api/traefik/on",
        {},
        "rocketdoo.gui.api.traefik_ops.core_traefik.enable",
        {"traefik_started": True, "project_restarted": True},
        _first,
    ),
    ("post", "/api/traefik/off", None, "rocketdoo.gui.api.traefik_ops.core_traefik.disable", True, _first),
    ("get", "/api/instances", None, "rocketdoo.gui.api.instances._load_instances", InstanceConfig(), _first),
    ("get", "/api/pack/unpack-info", None, "rocketdoo.gui.api.pack_ops.core_unpack.inspect", UNPACK_INFO, _first),
    ("post", "/api/pack/pack", {"include_db": False}, "rocketdoo.gui.api.pack_ops.core_pack.pack", PACK_REPORT, _first),
]


def _stub(monkeypatch, target: str, value):
    seen = []

    def fake(*args, **kwargs):
        seen.append((args, kwargs))
        return value

    monkeypatch.setattr(target, fake)
    return seen


def _call(client, method, url, body, project):
    separator = "&" if "?" in url else "?"
    return getattr(client, method)(f"{url}{separator}project={project}", **({"json": body} if body is not None else {}))


@pytest.fixture(autouse=True)
def _module_states_database(monkeypatch):
    monkeypatch.setattr("rocketdoo.gui.api.odoo.list_databases", lambda *a, **k: ["x"])


@pytest.mark.parametrize("route", PROJECT_ROUTES, ids=lambda r: f"{r[0]} {r[1]}")
class TestRoutesUseTheRequestedProject:
    def test_the_requested_project_is_the_one_used(self, two_projects, monkeypatch, route):
        method, url, body, target, value, extract = route
        seen = _stub(monkeypatch, target, value)
        response = _call(two_projects.client, method, url, body, two_projects.b)
        assert response.status_code == 200
        assert seen, "the core function was not reached"
        used = extract(*seen[0])
        assert used in (two_projects.b, "b-db")

    def test_an_unregistered_project_is_a_404_and_runs_nothing(self, two_projects, monkeypatch, route):
        method, url, body, target, value, extract = route
        seen = _stub(monkeypatch, target, value)
        response = _call(two_projects.client, method, url, body, "/no/registrado")
        assert response.status_code == 404
        assert response.json() == {"detail": "unknown project"}
        assert seen == []


class TestRoutesWithRealData:
    def test_project_info_is_read_from_the_requested_project(self, two_projects, monkeypatch):
        from rocketdoo.core.models.project import ProjectConfig

        seen = _stub(monkeypatch, "rocketdoo.core.project_info.get_project_info", ProjectConfig())
        body = two_projects.client.get("/api/project", params={"project": str(two_projects.b)}).json()
        assert body["exists"] is True
        assert Path(seen[0][0][0]) == two_projects.b

    def test_modules_are_scanned_under_the_requested_project(self, two_projects):
        module = two_projects.b / "addons" / "only_in_b"
        module.mkdir(parents=True)
        (module / "__manifest__.py").write_text("{'name': 'B'}\n")
        names = [
            m["name"]
            for m in two_projects.client.get("/api/modules", params={"project": str(two_projects.b)}).json()["modules"]
        ]
        assert names == ["only_in_b"]
        assert two_projects.client.get("/api/modules").json()["modules"] == []

    def test_gitman_is_read_and_written_in_the_requested_project(self, two_projects):
        (two_projects.b / "gitman.yaml").write_text("location: ext\nsources:\n- name: b-src\n  repo: x\n  rev: main\n")
        params = {"project": str(two_projects.b)}
        assert two_projects.client.get("/api/gitman", params=params).json()["sources"][0]["name"] == "b-src"
        assert two_projects.client.get("/api/gitman").json()["exists"] is False
        saved = two_projects.client.post("/api/gitman", params=params, json={"sources": []}).json()
        assert saved["ok"] is True
        assert not (two_projects.a / "gitman.yaml").exists()

    def test_the_update_command_is_built_for_the_requested_project(self, two_projects, monkeypatch):
        from rocketdoo.gui.api.odoo import _known_modules

        module = two_projects.b / "addons" / "only_in_b"
        module.mkdir(parents=True)
        (module / "__manifest__.py").write_text("{'name': 'B'}\n")
        assert _known_modules(two_projects.b) == {"only_in_b"}
        assert _known_modules(two_projects.a) == set()


class TestPublishAndSetupRoutes:
    @pytest.fixture
    def b(self, two_projects):
        return two_projects.b

    def params(self, two_projects):
        return {"project": str(two_projects.b)}

    def test_instance_config_is_written_and_patched_in_the_requested_project(self, two_projects):
        client, params = two_projects.client, self.params(two_projects)
        body = {"environments": {"prod": {"host": "h", "user": "u", "domain": "a.example.com"}}}
        assert client.post("/api/instances/init", params=params, json=body).json()["ok"] is True
        assert (two_projects.b / ".rkd" / "instance.yaml").exists()
        assert not (two_projects.a / ".rkd" / "instance.yaml").exists()
        assert client.patch("/api/instances/prod", params=params, json={"domain": "b.example.com"}).json()["ok"] is True
        assert "b.example.com" in (two_projects.b / ".rkd" / "instance.yaml").read_text()
        assert client.post("/api/instances/seed", params=params, json={"env": "prod"}).json()["ok"] is True
        assert [i["domain"] for i in client.get("/api/instances", params=params).json()["instances"]] == ["b.example.com"]
        assert client.get("/api/instances").json()["instances"] == []

    def test_instance_deploy_builds_the_deployer_for_the_requested_project(self, two_projects, monkeypatch):
        client, params = two_projects.client, self.params(two_projects)
        body = {"environments": {"prod": {"host": "h", "user": "u"}}}
        client.post("/api/instances/init", params=params, json=body)
        seen = []

        class FakeDeployer:
            checks = []

            def __init__(self, env, cfg, project_path):
                seen.append(Path(project_path))

            def deploy(self, dry_run=False):
                return True

        monkeypatch.setattr("rocketdoo.core.instance.deployer_docker.DockerInstanceDeployer", FakeDeployer)
        assert client.post("/api/instances/deploy", params=params, json={"env": "prod", "dry_run": True}).json()["ok"] is True
        assert seen == [two_projects.b]

    def test_deploy_config_targets_run_and_validate_use_the_requested_project(self, two_projects):
        client, params = two_projects.client, self.params(two_projects)
        rkd = two_projects.b / ".rkd"
        rkd.mkdir()
        (rkd / "deploy.yaml").write_text(
            "targets:\n  only_b:\n    type: vps\n    connection:\n      host: h\n      user: u\n      ssh_key: /nonexistent/key\n"
        )
        assert client.get("/api/deploy/config", params=params).json()["exists"] is True
        assert client.get("/api/deploy/config").json()["exists"] is False
        assert [t["name"] for t in client.get("/api/deploy/targets", params=params).json()["targets"]] == ["only_b"]
        run = client.post("/api/deploy/run", params=params, json={"target": "only_b", "dry_run": True}).json()
        assert "SSH key not found" in run["error"]
        module = two_projects.b / "addons" / "m"
        module.mkdir(parents=True)
        (module / "__manifest__.py").write_text("{'name': 'M'}\n")
        assert client.post("/api/deploy/validate", params=params).json()["total"] == 1
        assert client.post("/api/deploy/validate").json()["total"] == 0

    def test_deploy_init_writes_in_the_requested_project(self, two_projects):
        body = {"host": "h", "user": "u", "ssh_key": "/k"}
        response = two_projects.client.post("/api/deploy/init", params=self.params(two_projects), json=body)
        assert response.json()["ok"] is True
        assert (two_projects.b / ".rkd" / "deploy.yaml").exists()
        assert not (two_projects.a / ".rkd" / "deploy.yaml").exists()

    def test_pack_status_reads_the_requested_project(self, two_projects):
        (two_projects.b / "rkd-shared.json").write_text("{}")
        assert (
            two_projects.client.get("/api/pack/status", params=self.params(two_projects)).json()["shared_json_found"] is True
        )
        assert two_projects.client.get("/api/pack/status").json()["shared_json_found"] is False

    def test_unpack_runs_in_the_requested_project(self, two_projects, monkeypatch):
        monkeypatch.setattr("rocketdoo.gui.api.pack_ops.core_unpack.inspect", lambda root: UNPACK_INFO)
        seen = _stub(monkeypatch, "rocketdoo.gui.api.pack_ops.core_unpack.unpack", {"started": True})
        assert two_projects.client.post("/api/pack/unpack", params=self.params(two_projects)).json()["ok"] is True
        assert Path(seen[0][0][0]) == two_projects.b

    def test_setup_writes_into_a_registered_empty_directory_and_not_the_cwd(self, two_projects, tmp_path):
        client = two_projects.client
        fresh = client.post("/api/workspace/mkdir", json={"name": "fresh", "base_dir": str(tmp_path)}).json()["path"]
        params = {"project": fresh}
        assert client.post("/api/setup/scaffold", params=params, json={}).json()["ok"] is True
        assert (Path(fresh) / "Dockerfile.jinja").exists()
        assert not (two_projects.a / "Dockerfile.jinja").exists()
        assert client.post("/api/setup/init", params=params, json={"project_name": "fresh"}).json()["ok"] is True
        assert (Path(fresh) / "docker-compose.yaml").exists()
        assert not (two_projects.a / "config").exists()

    def test_setup_refuses_a_directory_that_is_not_registered(self, two_projects, tmp_path):
        stranger = tmp_path / "stranger"
        stranger.mkdir()
        for path, body in (("/api/setup/scaffold", {}), ("/api/setup/init", {"project_name": "x"})):
            response = two_projects.client.post(path, params={"project": str(stranger)}, json=body)
            assert response.status_code == 404
        assert list(stranger.iterdir()) == []


def _fake_stream(seen, release=None):
    import asyncio

    async def fake(websocket, cmd, timeout=600.0, cwd=None, detach=False):
        seen.append({"cmd": cmd, "cwd": Path(cwd), "timeout": timeout, "detach": detach})
        for _ in range(500):
            if release is None or release.is_set():
                break
            await asyncio.sleep(0.01)
        await websocket.send_text("\x00exit:0")
        await websocket.close()

    return fake


def _drain(ws):
    lines = []
    while True:
        line = ws.receive_text()
        lines.append(line)
        if line.startswith("\x00exit:"):
            return lines


def write_instances(root: Path, *envs: str, password: str = "") -> None:
    vps = {"host": "h", "user": "u", "port": 22, "auth_method": "ssh_key", "ssh_key": "~/.ssh/k"}
    if password:
        vps = {"host": "h", "user": "u", "port": 22, "auth_method": "password", "password": password}
    import yaml

    (root / ".rkd").mkdir(exist_ok=True)
    (root / ".rkd" / "instance.yaml").write_text(
        yaml.safe_dump({"environments": {env: {"type": "docker", "vps": vps, "odoo_version": "18.0"} for env in envs}})
    )


class TestDockerWebSocket:
    def test_the_action_runs_in_the_requested_project_and_syncs_its_addons_path(self, two_projects, monkeypatch):
        from rocketdoo.core.addons_path import CONTAINER_ADDONS_ROOT

        conf = two_projects.b / "config" / "odoo.conf"
        conf.parent.mkdir()
        conf.write_text(f"[options]\naddons_path = {CONTAINER_ADDONS_ROOT}\n")
        nested = two_projects.b / "addons" / "oca" / "mod"
        nested.mkdir(parents=True)
        (nested / "__manifest__.py").write_text("{'name': 'M'}\n")
        seen = []
        monkeypatch.setattr("rocketdoo.gui.server._stream_process", _fake_stream(seen))

        with two_projects.client.websocket_connect(f"/ws/docker/up?project={two_projects.b}") as ws:
            lines = _drain(ws)

        assert seen[0]["cwd"] == two_projects.b
        assert any(line.startswith("[rkd] addons_path updated") for line in lines)
        assert f"{CONTAINER_ADDONS_ROOT}/oca" in conf.read_text()

    def test_an_unknown_project_is_refused_without_launching(self, two_projects, monkeypatch):
        seen = []
        monkeypatch.setattr("rocketdoo.gui.server._stream_process", _fake_stream(seen))
        with two_projects.client.websocket_connect("/ws/docker/up?project=/no/registrado") as ws:
            assert _drain(ws) == ["[error] unknown project", "\x00exit:1"]
        assert seen == []

    def test_an_unknown_action_is_refused(self, two_projects):
        with two_projects.client.websocket_connect(f"/ws/docker/nope?project={two_projects.b}") as ws:
            assert _drain(ws) == ["[error] Unknown action: nope", "\x00exit:1"]

    def test_odoo_update_refuses_an_unknown_project(self, two_projects, monkeypatch):
        seen = []
        monkeypatch.setattr("rocketdoo.gui.server._stream_process", _fake_stream(seen))
        with two_projects.client.websocket_connect("/ws/odoo/update?module=m&db=d&project=/no/registrado") as ws:
            assert _drain(ws) == ["[error] unknown project", "\x00exit:1"]
        assert seen == []

    def test_odoo_update_runs_in_the_requested_project(self, two_projects, monkeypatch):
        seen = []
        monkeypatch.setattr("rocketdoo.gui.server._stream_process", _fake_stream(seen))
        module = two_projects.b / "addons" / "m"
        module.mkdir(parents=True)
        (module / "__manifest__.py").write_text("{'name': 'M'}\n")
        with two_projects.client.websocket_connect(f"/ws/odoo/update?module=m&db=x&project={two_projects.b}") as ws:
            _drain(ws)
        assert seen[0]["cwd"] == two_projects.b
        assert seen[0]["cmd"][-6:-2] == ["-d", "x", "-u", "m"]


class TestBuildDeployCommand:
    @pytest.fixture
    def root(self, tmp_path):
        write_instances(tmp_path, "stage", "prod")
        return tmp_path

    def build(self, root, env="stage", dry_run=False):
        from rocketdoo.gui.api.instances import build_deploy_command

        return build_deploy_command(root, env, dry_run)

    def test_the_argv_is_exact(self, root):
        import sys

        cmd, error = self.build(root)
        assert error == ""
        assert cmd == [
            sys.executable,
            "-c",
            "from rocketdoo.cli import main; main()",
            "instance",
            "deploy",
            "--env",
            "stage",
            "--yes",
        ]

    def test_dry_run_adds_the_flag_before_yes(self, root):
        cmd, _ = self.build(root, dry_run=True)
        assert cmd[-4:] == ["--env", "stage", "--dry-run", "--yes"]

    @pytest.mark.parametrize("env", ["dev", "", "--env", "stage; rm"])
    def test_an_invalid_environment_is_rejected(self, root, env):
        cmd, error = self.build(root, env=env)
        assert cmd is None and error

    def test_an_environment_missing_from_the_file_is_rejected(self, tmp_path):
        write_instances(tmp_path, "stage")
        assert self.build(tmp_path, env="prod")[0] is None

    def test_a_missing_instance_yaml_is_rejected(self, tmp_path):
        assert self.build(tmp_path)[0] is None

    def test_a_password_variable_that_is_not_exported_is_refused(self, tmp_path, monkeypatch):
        monkeypatch.delenv("INSTANCE_STAGE_PASSWORD", raising=False)
        write_instances(tmp_path, "stage", password="${INSTANCE_STAGE_PASSWORD}")
        cmd, error = self.build(tmp_path)
        assert cmd is None and "INSTANCE_STAGE_PASSWORD" in error
        monkeypatch.setenv("INSTANCE_STAGE_PASSWORD", "x")
        assert self.build(tmp_path)[0] is not None


class TestInstanceWebSocket:
    def test_deploy_streams_the_cli_in_the_requested_project(self, two_projects, monkeypatch):
        write_instances(two_projects.b, "stage")
        seen = []
        monkeypatch.setattr("rocketdoo.gui.server._stream_process", _fake_stream(seen))
        url = f"/ws/instance/deploy?project={two_projects.b}&env=stage&dry_run=true"
        with two_projects.client.websocket_connect(url) as ws:
            assert _drain(ws) == ["\x00exit:0"]
        assert seen[0]["cwd"] == two_projects.b
        assert seen[0]["cmd"][-4:] == ["--env", "stage", "--dry-run", "--yes"]
        assert seen[0]["timeout"] is None and seen[0]["detach"] is True

    def test_an_unknown_project_is_refused(self, two_projects, monkeypatch):
        seen = []
        monkeypatch.setattr("rocketdoo.gui.server._stream_process", _fake_stream(seen))
        with two_projects.client.websocket_connect("/ws/instance/deploy?env=stage&project=/no/registrado") as ws:
            assert _drain(ws) == ["[error] unknown project", "\x00exit:1"]
        assert seen == []

    def test_an_invalid_environment_is_refused_without_launching(self, two_projects, monkeypatch):
        write_instances(two_projects.b, "stage")
        seen = []
        monkeypatch.setattr("rocketdoo.gui.server._stream_process", _fake_stream(seen))
        with two_projects.client.websocket_connect(f"/ws/instance/deploy?project={two_projects.b}&env=prod") as ws:
            assert _drain(ws)[0].startswith("[error]")
        assert seen == []

    def test_an_unknown_action_is_refused(self, two_projects):
        with two_projects.client.websocket_connect(f"/ws/instance/nope?project={two_projects.b}") as ws:
            assert _drain(ws) == ["[error] Unknown action: nope", "\x00exit:1"]

    def test_the_lock_is_per_project_and_environment_and_shared_by_import_and_deploy(self, two_projects, monkeypatch):
        import threading
        import time

        write_instances(two_projects.a, "stage", "prod")
        write_instances(two_projects.b, "stage", "prod")
        app_projects = two_projects.client.app.state.projects
        app_projects.add(str(two_projects.a))
        release = threading.Event()
        seen = []
        monkeypatch.setattr("rocketdoo.gui.server._stream_process", _fake_stream(seen, release))
        a, b = two_projects.a, two_projects.b
        client = two_projects.client

        with client.websocket_connect(f"/ws/instance/import-db?project={a}&env=stage&from_env=prod") as first:
            time.sleep(0.1)
            with client.websocket_connect(f"/ws/instance/deploy?project={a}&env=stage") as same:
                assert same.receive_text() == "[error] an operation on stage is already running"
            with client.websocket_connect(f"/ws/instance/deploy?project={b}&env=stage") as other_project:
                time.sleep(0.1)
                assert len(seen) == 2
                release.set()
                _drain(other_project)
            _drain(first)


def write_deploy(root: Path, *, extra: dict | None = None, connection: dict | None = None) -> None:
    import yaml

    target = {"type": "vps", "connection": connection or {"host": "h", "user": "u", "ssh_key": "~/.ssh/k"}, **(extra or {})}
    (root / ".rkd").mkdir(exist_ok=True)
    (root / ".rkd" / "deploy.yaml").write_text(
        yaml.safe_dump({"modules": {"base_path": "addons"}, "targets": {"prod": target}})
    )


def add_module(root: Path, name: str, installable: bool = True) -> None:
    module = root / "addons" / name
    module.mkdir(parents=True, exist_ok=True)
    (module / "__init__.py").write_text("")
    (module / "__manifest__.py").write_text(f"{{'name': 'M', 'version': '1.0', 'installable': {installable}}}")


class TestBuildDeployRunCommand:
    @pytest.fixture
    def root(self, tmp_path):
        write_deploy(tmp_path)
        add_module(tmp_path, "mod_a")
        add_module(tmp_path, "mod_b")
        add_module(tmp_path, "not_installable", installable=False)
        return tmp_path

    def build(self, root, target="prod", modules="", skip_backup=False, skip_validation=False):
        from rocketdoo.gui.api.deploy_ops import build_deploy_run_command

        return build_deploy_run_command(root, target, modules, skip_backup, skip_validation)

    def test_without_modules_the_argv_has_no_dash_m(self, root):
        import sys

        cmd, error = self.build(root)
        assert error == ""
        assert cmd == [sys.executable, "-c", "from rocketdoo.cli import main; main()", "deploy", "run", "-t", "prod", "-y"]

    def test_the_whole_argv(self, root):
        cmd, _ = self.build(root, modules="mod_a,mod_b", skip_backup=True, skip_validation=True)
        assert cmd[3:] == [
            "deploy",
            "run",
            "-t",
            "prod",
            "-m",
            "mod_a",
            "-m",
            "mod_b",
            "--skip-backup",
            "--skip-validation",
            "-y",
        ]

    def test_empty_segments_are_ignored(self, root):
        cmd, _ = self.build(root, modules=",mod_a,")
        assert cmd[-3:] == ["-m", "mod_a", "-y"]

    def test_an_unknown_target_is_rejected(self, root):
        assert self.build(root, target="nope")[0] is None

    def test_a_missing_deploy_yaml_is_rejected(self, tmp_path):
        assert self.build(tmp_path)[0] is None

    def test_an_odoo_sh_target_is_rejected(self, tmp_path):
        write_deploy(tmp_path, extra={"type": "odoo-sh"})
        cmd, error = self.build(tmp_path)
        assert cmd is None and "odoo-sh" in error

    def test_a_disabled_target_is_rejected(self, tmp_path):
        write_deploy(tmp_path, extra={"enabled": False})
        cmd, error = self.build(tmp_path)
        assert cmd is None and "disabled" in error

    def test_a_target_without_a_credential_is_rejected(self, tmp_path, monkeypatch):
        monkeypatch.delenv("VPS_PASSWORD", raising=False)
        write_deploy(tmp_path, connection={"host": "h", "user": "u", "password": "${VPS_PASSWORD}"})
        cmd, error = self.build(tmp_path)
        assert cmd is None and "VPS_PASSWORD" in error

    @pytest.mark.parametrize("modules", ["ghost", "mod_a,ghost", "not_installable"])
    def test_an_unknown_or_not_installable_module_is_rejected(self, root, modules):
        cmd, error = self.build(root, modules=modules)
        assert cmd is None and "unknown modules" in error

    def test_a_module_that_looks_like_a_flag_is_rejected_even_if_it_exists(self, root):
        add_module(root, "--force")
        cmd, error = self.build(root, modules="--force")
        assert cmd is None and "--force" in error


class TestDeployWebSocket:
    @pytest.fixture
    def prepared(self, two_projects):
        write_deploy(two_projects.b)
        add_module(two_projects.b, "mod_a")
        return two_projects

    def test_run_streams_the_cli_in_the_requested_project(self, prepared, monkeypatch):
        seen = []
        monkeypatch.setattr("rocketdoo.gui.server._stream_process", _fake_stream(seen))
        url = f"/ws/deploy/run?project={prepared.b}&target=prod&modules=mod_a&skip_backup=true"
        with prepared.client.websocket_connect(url) as ws:
            assert _drain(ws) == ["\x00exit:0"]
        assert seen[0]["cwd"] == prepared.b
        assert seen[0]["cmd"][-5:] == ["-t", "prod", "-m", "mod_a", "--skip-backup", "-y"][-5:]
        assert seen[0]["timeout"] is None and seen[0]["detach"] is True

    def test_validation_errors_do_not_launch(self, prepared, monkeypatch):
        seen = []
        monkeypatch.setattr("rocketdoo.gui.server._stream_process", _fake_stream(seen))
        with prepared.client.websocket_connect(f"/ws/deploy/run?project={prepared.b}&target=nope") as ws:
            lines = _drain(ws)
        assert lines[0].startswith("[error] unknown target") and lines[-1] == "\x00exit:1"
        assert seen == []

    def test_an_unknown_project_and_an_unknown_action_are_refused(self, prepared):
        with prepared.client.websocket_connect("/ws/deploy/run?project=/no/registrado&target=prod") as ws:
            assert _drain(ws) == ["[error] unknown project", "\x00exit:1"]
        with prepared.client.websocket_connect(f"/ws/deploy/dry?project={prepared.b}&target=prod") as ws:
            assert _drain(ws) == ["[error] Unknown action: dry", "\x00exit:1"]

    def test_a_second_run_against_the_same_target_is_refused_while_the_first_runs(self, prepared, monkeypatch):
        import threading
        import time

        release = threading.Event()
        seen = []
        monkeypatch.setattr("rocketdoo.gui.server._stream_process", _fake_stream(seen, release))
        url = f"/ws/deploy/run?project={prepared.b}&target=prod"
        with prepared.client.websocket_connect(url) as first:
            time.sleep(0.1)
            with prepared.client.websocket_connect(url) as second:
                assert second.receive_text() == "[error] an operation on prod is already running"
            assert len(seen) == 1
            release.set()
            _drain(first)


class TestReviewFixes:
    def test_a_nul_byte_is_refused_by_the_resolver(self, tmp_path):
        a = make_project(tmp_path / "a")
        assert resolve_project(state_with(a), f"{a}\x00") is None

    def test_a_nul_byte_is_a_404_over_rest_and_refused_over_ws(self, two_projects, monkeypatch):
        response = two_projects.client.get("/api/project/summary", params={"project": f"{two_projects.b}\x00"})
        assert response.status_code == 404
        seen = []
        monkeypatch.setattr("rocketdoo.gui.server._stream_process", _fake_stream(seen))
        with two_projects.client.websocket_connect(f"/ws/docker/up?project={two_projects.b}%00") as ws:
            assert _drain(ws) == ["[error] unknown project", "\x00exit:1"]
        assert seen == []

    def test_an_unreadable_compose_in_b_never_reaches_the_container_of_a(self, two_projects, monkeypatch):
        (two_projects.b / "docker-compose.yaml").write_text("services: [unclosed\n")
        seen = []

        def fake(*args, **kwargs):
            seen.append(args)
            return [], ""

        monkeypatch.setattr("rocketdoo.core.odoo_db.list_databases", fake)
        write_instances(two_projects.b, "stage")
        params = {"project": str(two_projects.b)}
        two_projects.client.post("/api/instances/seed", params=params, json={"env": "stage", "seed_database": "x"})
        assert seen == [({},)]

    def test_discover_marks_the_navigated_project_as_current(self, tmp_path, monkeypatch):
        base = tmp_path / "ws"
        a = make_project(base / "a")
        b = make_project(base / "b")
        monkeypatch.chdir(a)
        app = create_app()
        client = fastapi_testclient.TestClient(app, headers={"X-RKD-Token": app.state.rkd_token})
        monkeypatch.setattr("rocketdoo.gui.api.workspace.project_summary", lambda path, timeout=6: {})
        assert client.post("/api/workspace/navigate", json={"path": str(b)}).json()["ok"] is True
        projects = client.post("/api/workspace/discover", json={"base_dir": str(base)}).json()["projects"]
        assert {p["name"]: p["is_current"] for p in projects} == {"a": False, "b": True}

    def test_a_failing_summary_answers_in_the_body(self, two_projects, monkeypatch):
        def boom(root, timeout=6):
            raise RuntimeError("boom")

        monkeypatch.setattr("rocketdoo.gui.api.project.project_summary", boom)
        response = two_projects.client.get("/api/project/summary", params={"project": str(two_projects.b)})
        assert response.status_code == 200
        assert response.json() == {"error": "boom"}

    def test_a_target_without_a_type_is_rejected_by_the_deploy_builder(self, tmp_path):
        import yaml

        from rocketdoo.gui.api.deploy_ops import build_deploy_run_command

        (tmp_path / ".rkd").mkdir()
        target = {"connection": {"host": "h", "user": "u", "ssh_key": "k"}}
        (tmp_path / ".rkd" / "deploy.yaml").write_text(yaml.safe_dump({"targets": {"prod": target}}))
        cmd, error = build_deploy_run_command(tmp_path, "prod", "", False, False)
        assert cmd is None and "not supported" in error

    def test_ctrl_c_at_the_password_prompt_exits_130(self, tmp_path, monkeypatch):
        from click.testing import CliRunner

        from rocketdoo.cli import main
        from rocketdoo.core.deploy import vps

        write_deploy(tmp_path)
        add_module(tmp_path, "mod_a")
        monkeypatch.chdir(tmp_path)

        def interrupted(self, *a, **k):
            raise KeyboardInterrupt

        monkeypatch.setattr(vps.VPSDeployer, "__init__", interrupted)
        assert CliRunner().invoke(main, ["deploy", "run", "-t", "prod", "-y"]).exit_code == 130
