"""Per-request project resolution of the GUI (Stage 1): registry, discover and routes."""

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

fastapi_testclient = pytest.importorskip("fastapi.testclient")

from rocketdoo.core.models import InstanceConfig  # noqa: E402
from rocketdoo.gui.api.workspace import project_dir, resolve_project  # noqa: E402
from rocketdoo.gui.server import create_app  # noqa: E402
from tests.conftest import ProjectClient  # noqa: E402


def make_project(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "docker-compose.yaml").write_text("services: {}\n")
    (path / "Dockerfile").write_text("FROM odoo:18.0\n")
    return path


def state_with(*paths: Path):
    return SimpleNamespace(projects={str(p.resolve()) for p in paths})


class TestResolveProject:
    def test_empty_names_nothing(self):
        assert resolve_project(state_with(), "") is None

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
    def test_initial_dir_project_is_registered_and_initial(self, tmp_path):
        a = make_project(tmp_path / "a")
        app = create_app(initial_dir=a)
        assert app.state.initial_project == str(a.resolve())
        assert app.state.projects == {str(a.resolve())}

    def test_initial_dir_that_is_not_a_project_registers_nothing(self, project_dir):
        app = create_app(initial_dir=project_dir)
        assert app.state.initial_project == ""
        assert app.state.projects == set()

    def test_without_initial_dir_nothing_is_registered_even_inside_a_project(self, tmp_path, monkeypatch):
        monkeypatch.chdir(make_project(tmp_path / "a"))
        assert create_app().state.projects == set()


@pytest.fixture
def app(project_dir):
    return create_app(initial_dir=project_dir)


@pytest.fixture
def client(app, project_dir):
    return ProjectClient(app, project_dir)


class TestWorkspaceRegistration:
    def test_workspace_reports_the_initial_project_and_no_cwd_keys(self, tmp_path):
        a = make_project(tmp_path / "a")
        app = create_app(initial_dir=a)
        client = fastapi_testclient.TestClient(app, headers={"X-RKD-Token": app.state.rkd_token})
        body = client.get("/api/workspace").json()
        assert body["initial_project"] == str(a.resolve())
        assert set(body) == {"initial_project", "home", "default_scan"}

    def test_mkdir_registers_the_new_directory(self, client, app, tmp_path):
        response = client.post("/api/workspace/mkdir", json={"name": "fresh", "base_dir": str(tmp_path)})
        assert response.json()["ok"] is True
        assert str((tmp_path / "fresh").resolve()) in app.state.projects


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

    def test_the_initial_project_is_flagged_current(self, tmp_path, stub_summary):
        base = tmp_path / "ws"
        alpha = make_project(base / "alpha")
        app = create_app(initial_dir=alpha)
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
    """Project A is the initial one; project B is registered and must be the one that is used."""
    a = seeded_project(tmp_path / "a", "a-db")
    b = seeded_project(tmp_path / "b", "b-db")
    app = create_app(initial_dir=a)
    app.state.projects.add(str(b.resolve()))
    client = fastapi_testclient.TestClient(app, headers={"X-RKD-Token": app.state.rkd_token})
    return SimpleNamespace(a=a.resolve(), b=b.resolve(), client=client)


UNPACK_INFO = {
    "meta": {},
    "ssh_keys": [],
    "project": {"conflict": False, "suggested_name": "x"},
    "suggested_ports": {},
    "port_conflicts": {},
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
        assert two_projects.client.get("/api/modules", params={"project": str(two_projects.a)}).json()["modules"] == []

    def test_gitman_is_read_and_written_in_the_requested_project(self, two_projects):
        (two_projects.b / "gitman.yaml").write_text("location: ext\nsources:\n- name: b-src\n  repo: x\n  rev: main\n")
        params = {"project": str(two_projects.b)}
        assert two_projects.client.get("/api/gitman", params=params).json()["sources"][0]["name"] == "b-src"
        assert two_projects.client.get("/api/gitman", params={"project": str(two_projects.a)}).json()["exists"] is False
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
        assert client.get("/api/instances", params={"project": str(two_projects.a)}).json()["instances"] == []

    def test_deploy_config_targets_run_and_validate_use_the_requested_project(self, two_projects):
        client, params = two_projects.client, self.params(two_projects)
        rkd = two_projects.b / ".rkd"
        rkd.mkdir()
        (rkd / "deploy.yaml").write_text(
            "targets:\n  only_b:\n    type: vps\n    connection:\n      host: h\n      user: u\n      ssh_key: /nonexistent/key\n"
        )
        assert client.get("/api/deploy/config", params=params).json()["exists"] is True
        assert client.get("/api/deploy/config", params={"project": str(two_projects.a)}).json()["exists"] is False
        assert [t["name"] for t in client.get("/api/deploy/targets", params=params).json()["targets"]] == ["only_b"]
        run = client.post("/api/deploy/check", params=params, json={"target": "only_b"}).json()
        assert "SSH key not found" in run["error"]
        module = two_projects.b / "addons" / "m"
        module.mkdir(parents=True)
        (module / "__manifest__.py").write_text("{'name': 'M'}\n")
        assert client.post("/api/deploy/validate", params=params).json()["total"] == 1
        assert client.post("/api/deploy/validate", params={"project": str(two_projects.a)}).json()["total"] == 0

    def test_deploy_add_target_writes_in_the_requested_project(self, two_projects):
        body = {"target_name": "production", "host": "h", "user": "u", "ssh_key": "/k"}
        response = two_projects.client.post("/api/deploy/targets", params=self.params(two_projects), json=body)
        assert response.json()["ok"] is True
        assert (two_projects.b / ".rkd" / "deploy.yaml").exists()
        assert not (two_projects.a / ".rkd" / "deploy.yaml").exists()

    def test_pack_status_reads_the_requested_project(self, two_projects):
        (two_projects.b / "rkd-shared.json").write_text("{}")
        assert (
            two_projects.client.get("/api/pack/status", params=self.params(two_projects)).json()["shared_json_found"] is True
        )
        assert (
            two_projects.client.get("/api/pack/status", params={"project": str(two_projects.a)}).json()["shared_json_found"]
            is False
        )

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

    def test_down_with_volumes_runs_exactly_that_and_does_not_sync_the_addons_path(self, two_projects, monkeypatch):
        from rocketdoo.core.addons_path import CONTAINER_ADDONS_ROOT

        conf = two_projects.b / "config" / "odoo.conf"
        conf.parent.mkdir()
        conf.write_text(f"[options]\naddons_path = {CONTAINER_ADDONS_ROOT}\n")
        nested = two_projects.b / "addons" / "oca" / "mod"
        nested.mkdir(parents=True)
        (nested / "__manifest__.py").write_text("{'name': 'M'}\n")
        before = conf.read_text()
        seen = []
        monkeypatch.setattr("rocketdoo.gui.server._stream_process", _fake_stream(seen))
        with two_projects.client.websocket_connect(f"/ws/docker/down-volumes?project={two_projects.b}") as ws:
            assert _drain(ws) == ["\x00exit:0"]
        assert seen[0]["cmd"] == ["docker", "compose", "down", "-v"] and seen[0]["cwd"] == two_projects.b
        assert conf.read_text() == before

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


class TestSetupProfilesAndSafeInit:
    def test_profiles_lists_the_twelve_with_golden_and_the_release_matrix(self, client):
        data = client.get("/api/setup/profiles").json()
        assert len(data["profiles"]) == 12
        golden = {p["name"] for p in data["profiles"] if p["golden"]}
        assert golden == {"odoo15-ce", "odoo18-ce", "odoo19-ee", "odoo20-ce"}
        release = {r["odoo_version"]: r for r in data["releases"]}
        assert release["20.0"]["postgres_supported"][0] == "16"
        assert "15" not in release["20.0"]["postgres_supported"]
        assert [r["odoo_version"] for r in data["releases"]][0] == "15.0"

    def test_init_with_an_unsupported_pairing_writes_nothing(self, client, tmp_path):
        fresh = client.post("/api/workspace/mkdir", json={"name": "bad", "base_dir": str(tmp_path)}).json()["path"]
        body = {"project_name": "bad", "odoo_version": "20.0", "db_version": "13"}
        payload = client.post("/api/setup/init", params={"project": fresh}, json=body).json()
        assert payload["ok"] is False
        assert "16" in payload["error"]
        assert list(Path(fresh).iterdir()) == []

    def test_init_writes_a_gitignore_that_covers_the_secrets(self, client, tmp_path):
        from rocketdoo.core.gitignore_manager import missing_entries

        fresh = client.post("/api/workspace/mkdir", json={"name": "ok", "base_dir": str(tmp_path)}).json()["path"]
        payload = client.post("/api/setup/init", params={"project": fresh}, json={"project_name": "ok"}).json()
        assert payload["ok"] is True
        assert missing_entries(Path(fresh)) == []


class TestExtractEndpoint:
    def _shared_zip(self, tmp_path):
        import zipfile

        path = tmp_path / "shared env.zip"
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("rkd-shared.json", '{"rkd_shared": true, "odoo_port": 8069}')
            zf.writestr("docker-compose.yaml", "services: {}\n")
            zf.writestr("Dockerfile", "FROM odoo:18.0\n")
        return path

    def test_it_extracts_registers_and_serves_unpack_info(self, client, tmp_path):
        base = tmp_path / "base"
        base.mkdir()
        body = {"zip_path": str(self._shared_zip(tmp_path)), "base_dir": str(base)}
        payload = client.post("/api/workspace/extract", json=body).json()
        assert payload["ok"] is True
        assert payload["name"] == "shared-env"
        assert Path(payload["path"]) == base.resolve() / "shared-env"
        info = client.get("/api/pack/unpack-info", params={"project": payload["path"]})
        assert info.status_code == 200
        assert {"port_conflicts", "suggested_ports"} <= set(info.json())

    @pytest.mark.parametrize(
        "mutate",
        [
            lambda b, t: {**b, "zip_path": "relative.zip"},
            lambda b, t: {**b, "base_dir": "relative"},
            lambda b, t: {**b, "zip_path": str(t / "missing.zip")},
            lambda b, t: {**b, "name": "../escape"},
        ],
    )
    def test_bad_input_is_refused_and_creates_nothing(self, client, tmp_path, mutate):
        base = tmp_path / "base"
        base.mkdir()
        body = mutate({"zip_path": str(self._shared_zip(tmp_path)), "base_dir": str(base)}, tmp_path)
        assert client.post("/api/workspace/extract", json=body).json()["ok"] is False
        assert list(base.iterdir()) == []

    def test_an_existing_destination_is_refused(self, client, tmp_path):
        base = tmp_path / "base"
        (base / "shared-env").mkdir(parents=True)
        body = {"zip_path": str(self._shared_zip(tmp_path)), "base_dir": str(base)}
        assert client.post("/api/workspace/extract", json=body).json()["ok"] is False

    def test_a_malicious_zip_leaves_no_destination(self, client, tmp_path):
        import zipfile

        bad = tmp_path / "bad.zip"
        with zipfile.ZipFile(bad, "w") as zf:
            zf.writestr("rkd-shared.json", "{}")
            zf.writestr("../evil", "x")
        base = tmp_path / "base"
        base.mkdir()
        payload = client.post("/api/workspace/extract", json={"zip_path": str(bad), "base_dir": str(base)}).json()
        assert payload["ok"] is False
        assert list(base.iterdir()) == []


class TestDeployCheck:
    def _write(self, project, text):
        rkd = project / ".rkd"
        rkd.mkdir(exist_ok=True)
        (rkd / "deploy.yaml").write_text(text)

    def _check(self, two_projects, target):
        return two_projects.client.post(
            "/api/deploy/check", params={"project": str(two_projects.b)}, json={"target": target}
        ).json()

    def test_a_valid_target_is_accepted_without_connecting(self, two_projects, tmp_path):
        key = tmp_path / "key"
        key.write_text("private")
        self._write(
            two_projects.b,
            f"targets:\n  prod:\n    type: vps\n    deployment_type: docker\n    connection:\n      host: h\n      user: u\n"
            f"      ssh_key: {key}\n    docker:\n      container_name: odoo\n      compose_path: /opt/odoo\n"
            "      addons_mount: /mnt/extra-addons\n",
        )
        answer = self._check(two_projects, "prod")
        assert answer["ok"] is True and answer["dry_run"] is True and answer["errors"] == []

    def test_a_missing_key_is_reported(self, two_projects):
        self._write(
            two_projects.b,
            "targets:\n  prod:\n    type: vps\n    connection:\n      host: h\n      user: u\n      ssh_key: /nonexistent/key\n",
        )
        assert "SSH key not found" in self._check(two_projects, "prod")["error"]

    def test_a_broken_sibling_does_not_invalidate_the_requested_target(self, two_projects, tmp_path):
        key = tmp_path / "key"
        key.write_text("private")
        self._write(
            two_projects.b,
            f"targets:\n  good:\n    type: vps\n    deployment_type: docker\n    connection:\n      host: h\n      user: u\n"
            f"      ssh_key: {key}\n    docker:\n      container_name: odoo\n      compose_path: /opt/odoo\n"
            "      addons_mount: /mnt/extra-addons\n  broken:\n    type: vps\n    connection: {}\n",
        )
        assert self._check(two_projects, "good")["ok"] is True

    def test_an_unknown_target_is_refused(self, two_projects):
        self._write(two_projects.b, "targets:\n  prod:\n    type: vps\n")
        assert "not found" in self._check(two_projects, "nope")["error"]

    def test_a_target_without_a_credential_is_refused_before_any_prompt(self, two_projects):
        self._write(two_projects.b, "targets:\n  prod:\n    type: vps\n    connection:\n      host: h\n      user: u\n")
        assert "No usable credential" in self._check(two_projects, "prod")["error"]

    def test_an_odoo_sh_target_is_not_supported_from_the_gui(self, two_projects):
        self._write(two_projects.b, "targets:\n  prod:\n    type: odoo-sh\n")
        assert "not yet supported" in self._check(two_projects, "prod")["error"]

    def test_without_a_deploy_yaml_it_says_so(self, two_projects):
        assert "deploy.yaml not found" in self._check(two_projects, "prod")["error"]


@pytest.mark.parametrize("route", PROJECT_ROUTES, ids=lambda r: f"{r[0]} {r[1]}")
def test_a_request_without_a_project_is_a_404(two_projects, monkeypatch, route):
    method, url, body, target, value, extract = route
    seen = _stub(monkeypatch, target, value)
    response = _call(two_projects.client, method, url, body, "")
    assert response.status_code == 404
    assert seen == []


@pytest.mark.parametrize(
    "url",
    [
        "/ws/docker/up",
        "/ws/odoo/update?module=m&db=x",
        "/ws/instance/deploy?env=stage",
        "/ws/instance/import-db?env=stage&from_env=prod",
    ],
)
def test_a_websocket_without_a_project_is_refused(two_projects, monkeypatch, url):
    seen = []
    monkeypatch.setattr("rocketdoo.gui.server._stream_process", _fake_stream(seen))
    with two_projects.client.websocket_connect(url) as ws:
        assert _drain(ws) == ["[error] unknown project", "\x00exit:1"]
    assert seen == []


@pytest.mark.parametrize(
    ("method", "url"),
    [("post", "/api/workspace/navigate"), ("post", "/api/instances/deploy"), ("post", "/api/deploy/run")],
)
def test_the_retired_endpoints_are_gone(two_projects, method, url):
    response = getattr(two_projects.client, method)(f"{url}?project={two_projects.a}", json={})
    assert response.status_code in (404, 405)


def test_mkdir_requires_an_absolute_base_dir(two_projects):
    for base in ("", "relative/dir"):
        body = two_projects.client.post("/api/workspace/mkdir", json={"name": "x", "base_dir": base}).json()
        assert body["ok"] is False


def test_every_project_route_refuses_a_request_without_a_project(two_projects):
    exempt = {
        "/api/workspace",
        "/api/version",
        "/api/docker/logs/{container_name}",
        "/api/setup/ssh-keys",
        "/api/setup/profiles",
        "/api/setup/port/check",
        "/api/setup/port/suggest",
        "/api/help/commands",
    }
    checked = 0
    for path, operations in two_projects.client.app.openapi()["paths"].items():
        if not path.startswith("/api/") or path in exempt or path.startswith("/api/workspace/"):
            continue
        method = sorted(operations)[0]
        url = path.replace("{env}", "stage").replace("{name}", "x").replace("{action}", "start")
        response = getattr(two_projects.client, method)(
            f"{url}?project=", **({"json": {}} if method not in ("get", "delete") else {})
        )
        assert response.status_code == 404, f"{method} {path} answered {response.status_code}"
        checked += 1
    assert checked > 25


def test_the_project_websockets_refuse_without_a_project_including_deploy_run(two_projects, monkeypatch):
    seen = []
    monkeypatch.setattr("rocketdoo.gui.server._stream_process", _fake_stream(seen))
    with two_projects.client.websocket_connect("/ws/deploy/run?target=prod") as ws:
        assert _drain(ws) == ["[error] unknown project", "\x00exit:1"]
    assert seen == []


@pytest.mark.parametrize("url", ["/ws/docker/rebuild", "/ws/odoo/update?module=m&db=x"])
def test_docker_and_update_terminals_survive_the_browser_leaving(two_projects, monkeypatch, url):
    module = two_projects.b / "addons" / "m"
    module.mkdir(parents=True)
    (module / "__manifest__.py").write_text("{'name': 'M'}\n")
    seen = []
    monkeypatch.setattr("rocketdoo.gui.server._stream_process", _fake_stream(seen))
    with two_projects.client.websocket_connect(f"{url}{'&' if '?' in url else '?'}project={two_projects.b}") as ws:
        _drain(ws)
    assert seen and seen[0]["detach"] is True and seen[0]["timeout"] is None


class TestWorkspaceNames:
    @pytest.mark.parametrize("name", ["../../tmp/x", "a/b", "a\\b", "..", ".", "", "x\0y", "a/"])
    def test_mkdir_rejects_a_name_that_is_not_one_directory(self, client, tmp_path, name):
        base = tmp_path / "sub"
        base.mkdir()
        body = client.post("/api/workspace/mkdir", json={"name": name, "base_dir": str(base)}).json()
        assert body["ok"] is False
        assert list(base.iterdir()) == []
        assert list(tmp_path.iterdir()) != [] and not (tmp_path / "x").exists()

    def test_mkdir_does_not_expand_the_home_directory(self, client):
        body = client.post("/api/workspace/mkdir", json={"name": "x", "base_dir": "~/ws"}).json()
        assert body["ok"] is False

    def test_extract_answers_a_nul_instead_of_failing(self, client, tmp_path):
        base = {"zip_path": str(tmp_path / "e.zip"), "base_dir": str(tmp_path)}
        for body in ({**base, "name": "x\0y"}, {**base, "zip_path": "/a\0b.zip"}, {**base, "base_dir": "/a\0b"}):
            response = client.post("/api/workspace/extract", json=body)
            assert response.status_code == 200 and response.json()["ok"] is False

    def test_extract_does_not_register_a_directory_that_is_not_a_project(self, client, app, tmp_path):
        import zipfile

        zip_path = tmp_path / "env.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("rkd-shared.json", "{}")
        base = tmp_path / "base"
        base.mkdir()
        body = client.post("/api/workspace/extract", json={"zip_path": str(zip_path), "base_dir": str(base)}).json()
        assert body["ok"] is False
        assert str((base / "env").resolve()) not in app.state.projects


class TestDeployHistory:
    def write(self, root, *entries):
        import json

        from rocketdoo.core import history

        for entry in entries:
            history.append_line(root / history.HISTORY_FILE, json.dumps(entry) + "\n")

    def get(self, two_projects, project=None, **params):
        return two_projects.client.get("/api/deploy/history", params={"project": str(project or two_projects.b), **params})

    def test_entries_come_back_most_recent_first_from_the_requested_project(self, two_projects):
        self.write(two_projects.b, {"target": "prod", "kind": "modules"}, {"target": "stage", "kind": "instance"})
        self.write(two_projects.a, {"target": "only-a"})
        entries = self.get(two_projects).json()["entries"]
        assert [e["target"] for e in entries] == ["stage", "prod"]

    def test_limit_one_returns_the_latest_and_zero_returns_all(self, two_projects):
        self.write(two_projects.b, *({"target": f"t{i}"} for i in range(25)))
        assert len(self.get(two_projects).json()["entries"]) == 20
        assert [e["target"] for e in self.get(two_projects, limit=1).json()["entries"]] == ["t24"]
        assert len(self.get(two_projects, limit=0).json()["entries"]) == 25

    def test_target_filters(self, two_projects):
        self.write(two_projects.b, {"target": "prod"}, {"target": "stage"}, {"target": "prod"})
        assert len(self.get(two_projects, target="prod").json()["entries"]) == 2

    def test_no_file_is_an_empty_list(self, two_projects):
        assert self.get(two_projects).json() == {"entries": []}

    def test_an_unknown_project_is_a_404(self, two_projects):
        assert self.get(two_projects, project="/no/registrado").status_code == 404

    def test_a_negative_limit_is_a_422(self, two_projects):
        assert self.get(two_projects, limit=-1).status_code == 422


class TestInstanceCredentials:
    def test_a_validation_error_never_repeats_what_was_typed(self, two_projects):
        env = {"host": "h", "user": "u", "auth_method": "ssh_key", "password_ref": "s3cr3t-literal"}
        r = two_projects.client.post(
            "/api/instances/init", params={"project": str(two_projects.b)}, json={"environments": {"prod": env}}
        ).json()
        assert r["ok"] is False and "s3cr3t-literal" not in r["error"] and "password" in r["error"]

    def test_only_the_chosen_credential_is_accepted(self, two_projects):
        env = {"host": "h", "user": "u", "auth_method": "password", "password_ref": "${P}", "ssh_key": ""}
        r = two_projects.client.post(
            "/api/instances/init", params={"project": str(two_projects.b)}, json={"environments": {"prod": env}}
        ).json()
        assert r["ok"] is True


class TestInstanceListFields:
    def listed(self, two_projects):
        response = two_projects.client.get("/api/instances", params={"project": str(two_projects.b)})
        return response, response.json()["instances"]

    def write(self, root, vps, **extra):
        import yaml

        (root / ".rkd").mkdir(exist_ok=True)
        env = {"type": "docker", "vps": vps, "odoo_version": "18.0", "traefik_email": "a@b.c", **extra}
        (root / ".rkd" / "instance.yaml").write_text(yaml.safe_dump({"environments": {"prod": env}}))

    def test_the_form_fields_are_listed(self, two_projects):
        self.write(
            two_projects.b, {"host": "h", "ssh_key": "~/.ssh/k"}, use_gitman=True, gitman_config="g.yaml", pg_profile="medium"
        )
        _, items = self.listed(two_projects)
        item = items[0]
        assert item["auth_method"] == "ssh_key" and item["ssh_key"] == "~/.ssh/k"
        assert item["email"] == "a@b.c" and item["odoo_tag"] == "18.0" and item["db_name"] == "odoo_prod"
        assert item["pg_profile"] == "medium" and item["use_gitman"] is True and item["gitman_config"] == "g.yaml"
        assert item["password_ref"] == ""

    def test_no_literal_password_and_no_admin_passwd_is_ever_returned(self, two_projects):
        self.write(
            two_projects.b,
            {"host": "h", "auth_method": "password", "password": "literal-secret"},
            admin_passwd="master-secret",
        )
        response, items = self.listed(two_projects)
        assert "literal-secret" not in response.text and "master-secret" not in response.text
        assert items[0]["password_ref"] == "" and "admin_passwd" not in items[0]

    def test_an_environment_reference_is_returned_as_is(self, two_projects):
        self.write(two_projects.b, {"host": "h", "auth_method": "password", "password": "${X}"})
        assert self.listed(two_projects)[1][0]["password_ref"] == "${X}"


def write_env(root: Path, env: str = "stage", *, vps: dict | None = None, **fields) -> None:
    import yaml

    vps = vps or {"host": "h", "user": "u", "ssh_key": "~/.ssh/k"}
    (root / ".rkd").mkdir(exist_ok=True)
    (root / ".rkd" / "instance.yaml").write_text(
        yaml.safe_dump({"environments": {env: {"type": "docker", "vps": vps, "odoo_version": "18.0", **fields}}})
    )


class TestBuildTraefikCommand:
    def build(self, root, env="stage"):
        from rocketdoo.gui.api.instances import build_traefik_command

        return build_traefik_command(root, env)

    def test_the_argv_is_exact(self, tmp_path):
        import sys

        write_env(tmp_path, traefik_email="a@b.c")
        assert self.build(tmp_path) == (
            [sys.executable, "-c", "from rocketdoo.cli import main; main()", "instance", "traefik", "--env", "stage"],
            "",
        )

    @pytest.mark.parametrize("env", ["dev", "", "--env"])
    def test_an_invalid_environment_is_refused(self, tmp_path, env):
        write_env(tmp_path, traefik_email="a@b.c")
        cmd, error = self.build(tmp_path, env)
        assert cmd is None and error

    def test_an_environment_missing_from_the_file_is_refused(self, tmp_path):
        write_env(tmp_path, traefik_email="a@b.c")
        assert self.build(tmp_path, "prod")[0] is None

    def test_a_native_deploy_is_refused(self, tmp_path):
        write_env(tmp_path, type="native", traefik_email="a@b.c")
        cmd, error = self.build(tmp_path)
        assert cmd is None and "native" in error

    def test_a_missing_email_is_refused(self, tmp_path):
        cmd, error = (write_env(tmp_path), self.build(tmp_path))[1]
        assert cmd is None and "traefik_email" in error

    def test_a_password_variable_that_is_not_exported_is_refused(self, tmp_path, monkeypatch):
        monkeypatch.delenv("INSTANCE_STAGE_PASSWORD", raising=False)
        write_env(
            tmp_path,
            vps={"host": "h", "auth_method": "password", "password": "${INSTANCE_STAGE_PASSWORD}"},
            traefik_email="a@b.c",
        )
        cmd, error = self.build(tmp_path)
        assert cmd is None and "INSTANCE_STAGE_PASSWORD" in error

    def test_a_missing_instance_yaml_is_refused(self, tmp_path):
        assert self.build(tmp_path)[0] is None


class TestTraefikWebSocket:
    def test_it_streams_the_cli_in_the_requested_project(self, two_projects, monkeypatch):
        write_env(two_projects.b, traefik_email="a@b.c")
        seen = []
        monkeypatch.setattr("rocketdoo.gui.server._stream_process", _fake_stream(seen))
        with two_projects.client.websocket_connect(f"/ws/instance/traefik?project={two_projects.b}&env=stage") as ws:
            assert _drain(ws) == ["\x00exit:0"]
        assert seen[0]["cwd"] == two_projects.b
        assert seen[0]["cmd"][-4:] == ["instance", "traefik", "--env", "stage"]
        assert seen[0]["timeout"] is None and seen[0]["detach"] is True

    def test_a_refused_environment_launches_nothing(self, two_projects, monkeypatch):
        write_env(two_projects.b)
        seen = []
        monkeypatch.setattr("rocketdoo.gui.server._stream_process", _fake_stream(seen))
        with two_projects.client.websocket_connect(f"/ws/instance/traefik?project={two_projects.b}&env=stage") as ws:
            assert "traefik_email" in _drain(ws)[0]
        assert seen == []

    def test_it_shares_the_environment_lock_with_deploy(self, two_projects, monkeypatch):
        import threading
        import time

        write_env(two_projects.b, traefik_email="a@b.c")
        release = threading.Event()
        seen = []
        monkeypatch.setattr("rocketdoo.gui.server._stream_process", _fake_stream(seen, release))
        client, b = two_projects.client, two_projects.b
        with client.websocket_connect(f"/ws/instance/deploy?project={b}&env=stage") as first:
            time.sleep(0.1)
            with client.websocket_connect(f"/ws/instance/traefik?project={b}&env=stage") as second:
                assert second.receive_text() == "[error] an operation on stage is already running"
            release.set()
            _drain(first)


class TestUnpackOptions:
    def call(self, two_projects, monkeypatch, body=None):
        seen = []
        info = {
            "suggested_ports": {},
            "project": {"conflict": False, "suggested_name": "x"},
        }
        monkeypatch.setattr("rocketdoo.gui.api.pack_ops.core_unpack.inspect", lambda root: info)

        def fake(root, **kwargs):
            seen.append(kwargs)
            return {"started": True, "logs_tail": []}

        monkeypatch.setattr("rocketdoo.gui.api.pack_ops.core_unpack.unpack", fake)
        kwargs = {"json": body} if body is not None else {}
        response = two_projects.client.post("/api/pack/unpack", params={"project": str(two_projects.b)}, **kwargs)
        assert response.json()["ok"] is True
        return seen[0]

    def test_restore_and_build_reach_the_core(self, two_projects, monkeypatch):
        seen = self.call(two_projects, monkeypatch, {"restore": False, "build": True})
        assert seen["restore"] is False and seen["build"] is True

    def test_the_defaults_are_the_ones_of_before(self, two_projects, monkeypatch):
        seen = self.call(two_projects, monkeypatch)
        assert seen["restore"] is True and seen["build"] is False


class TestMailDatabaseChoice:
    def call(self, two_projects, monkeypatch, method, path, **params):
        seen = {}
        report = {"db": "x", "db_error": "", "db_archived": None}
        monkeypatch.setattr("rocketdoo.gui.api.mail.enable", lambda root, **kw: (seen.update(enable=(root, kw)), report)[1])
        monkeypatch.setattr("rocketdoo.gui.api.mail.disable", lambda root, **kw: (seen.update(disable=(root, kw)), report)[1])
        monkeypatch.setattr("rocketdoo.gui.api.mail.status", lambda root: {"enabled": True})
        monkeypatch.setattr(
            "rocketdoo.gui.api.mail.mail_server_report",
            lambda root, db=None: (seen.update(report=(root, db)), {"db": db, "mail_server": "active"})[1],
        )
        response = getattr(two_projects.client, method)(path, params={"project": str(two_projects.b), **params})
        return response.json(), seen

    def test_on_and_off_pass_the_database(self, two_projects, monkeypatch):
        _, seen = self.call(two_projects, monkeypatch, "post", "/api/mail/on", db="x")
        assert seen["enable"] == (two_projects.b, {"db": "x"})
        _, seen = self.call(two_projects, monkeypatch, "post", "/api/mail/off", db="x")
        assert seen["disable"] == (two_projects.b, {"db": "x"})

    def test_without_a_database_none_is_passed(self, two_projects, monkeypatch):
        _, seen = self.call(two_projects, monkeypatch, "post", "/api/mail/on")
        assert seen["enable"][1] == {"db": None}

    def test_status_merges_the_report_of_the_chosen_database(self, two_projects, monkeypatch):
        body, seen = self.call(two_projects, monkeypatch, "get", "/api/mail/status", db="x")
        assert seen["report"] == (two_projects.b, "x")
        assert body == {"enabled": True, "db": "x", "mail_server": "active"}


class TestCiEndpoints:
    @pytest.fixture
    def stub(self, monkeypatch):
        calls = []
        result = SimpleNamespace(returncode=0, stdout="", stderr="")

        def fake(argv, **kwargs):
            calls.append((argv, kwargs))
            if isinstance(result.returncode, Exception):
                raise result.returncode
            return result

        monkeypatch.setattr("rocketdoo.gui.api.ci.subprocess.run", fake)
        return SimpleNamespace(calls=calls, result=result)

    def post(self, two_projects, path, body=None, project=None):
        return two_projects.client.post(path, params={"project": str(project or two_projects.b)}, json=body or {})

    def test_init_runs_the_cli_in_the_requested_project(self, two_projects, stub):
        import subprocess

        body = self.post(two_projects, "/api/ci/init", {"install_trigger": "push", "force": True}).json()
        assert body["ok"] is True
        argv, kwargs = stub.calls[0]
        assert argv[3:] == ["ci", "init", "--install-trigger", "push", "--yes", "--force"]
        assert Path(kwargs["cwd"]) == two_projects.b
        assert kwargs["timeout"] == 120 and kwargs["stdin"] == subprocess.DEVNULL

    def test_init_without_force_leaves_the_flag_out(self, two_projects, stub):
        self.post(two_projects, "/api/ci/init")
        assert stub.calls[0][0][3:] == ["ci", "init", "--install-trigger", "pull_request", "--yes"]

    def test_an_invalid_trigger_runs_nothing(self, two_projects, stub):
        body = self.post(two_projects, "/api/ci/init", {"install_trigger": "--force"}).json()
        assert body["ok"] is False and "install_trigger" in body["error"]
        assert stub.calls == []

    def test_a_failing_command_is_reported_with_its_last_line(self, two_projects, stub):
        stub.result.returncode, stub.result.stdout, stub.result.stderr = 1, "first\n", "no project here\n"
        body = self.post(two_projects, "/api/ci/prepare").json()
        assert body["output"] == "first\nno project here" and body["error"] == "no project here"

    def test_a_failure_without_output_names_the_exit_code(self, two_projects, stub):
        stub.result.returncode = 3
        assert self.post(two_projects, "/api/ci/prepare").json()["error"] == "exit 3"

    def test_a_timeout_is_a_failure_not_an_exception(self, two_projects, stub):
        import subprocess

        stub.result.returncode = subprocess.TimeoutExpired("rkd", 120)
        body = self.post(two_projects, "/api/ci/prepare").json()
        assert body["ok"] is False and body["exit_code"] is None and "timed out" in body["error"]

    def test_status_splits_the_modules_and_reports_the_workflow(self, two_projects, stub):
        stub.result.stdout = "a,b\n"
        workflow = two_projects.b / ".github" / "workflows"
        workflow.mkdir(parents=True)
        (workflow / "rkd-ci.yml").write_text("on: push\n")
        body = two_projects.client.get("/api/ci", params={"project": str(two_projects.b)}).json()
        assert body == {"workflow_exists": True, "modules": ["a", "b"], "warning": "", "error": ""}
        assert stub.calls[0][0][3:] == ["ci", "modules"]

    def test_modules_come_from_stdout_and_stderr_is_a_warning(self, two_projects, stub):
        stub.result.stdout, stub.result.stderr = "a,b\n", "Error loading manifest for c\n"
        body = two_projects.client.get("/api/ci", params={"project": str(two_projects.b)}).json()
        assert body["modules"] == ["a", "b"] and body["warning"] == "Error loading manifest for c"

    def test_status_without_modules_or_workflow(self, two_projects, stub):
        body = two_projects.client.get("/api/ci", params={"project": str(two_projects.b)}).json()
        assert body == {"workflow_exists": False, "modules": [], "warning": "", "error": ""}

    def test_an_unknown_project_is_a_404_and_runs_nothing(self, two_projects, stub):
        assert self.post(two_projects, "/api/ci/prepare", project="/no/registrado").status_code == 404
        assert stub.calls == []

    def test_prepare_really_creates_what_the_build_needs(self, two_projects):
        from tests.test_ci_cli import _minimal_project

        _minimal_project(two_projects.b)
        body = self.post(two_projects, "/api/ci/prepare").json()
        assert body["ok"] is True, body
        assert (two_projects.b / "odoo_pg_pass").is_file()
        assert not (two_projects.a / "odoo_pg_pass").exists()
