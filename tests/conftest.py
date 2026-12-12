"""Shared fixtures for the Rocketdoo test suite."""

import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PACKAGE_ROOT = REPO_ROOT / "rocketdoo"
TEMPLATES = PACKAGE_ROOT / "templates"


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        return (
            subprocess.run(
                ["docker", "info"],
                capture_output=True,
                timeout=15,
            ).returncode
            == 0
        )
    except (OSError, subprocess.SubprocessError):
        return False


@pytest.fixture(autouse=True)
def _no_git_head(request, monkeypatch):
    if not request.module.__name__.endswith("test_history"):
        monkeypatch.setattr("rocketdoo.core.history.git_head", lambda root: "")


@pytest.fixture(scope="session")
def docker_available() -> bool:
    return _docker_available()


@pytest.fixture
def requires_docker(docker_available):
    if not docker_available:
        pytest.skip("Docker daemon not available")


@pytest.fixture
def project_dir(tmp_path, monkeypatch) -> Path:
    """An empty directory that is also the process CWD.

    Most of Rocketdoo reads Path.cwd() directly, so tests that exercise those
    code paths need the working directory moved, not just a path argument.
    """
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def addons_tree(tmp_path) -> Path:
    """A small addons/ tree covering the cases the scanner must tell apart."""
    addons = tmp_path / "addons"

    def module(name, *, installable=True, version="16.0.1.0.0", depends=("base",), extra=""):
        mod = addons / name
        mod.mkdir(parents=True)
        (mod / "__init__.py").write_text("")
        manifest = (
            "{\n"
            f"    'name': '{name.replace('_', ' ').title()}',\n"
            f"    'version': '{version}',\n"
            f"    'installable': {installable},\n"
            f"    'depends': {list(depends)!r},\n"
            f"{extra}"
            "}\n"
        )
        (mod / "__manifest__.py").write_text(manifest)
        return mod

    module("sale_extension")
    module("stock_custom", depends=("base", "stock"))
    module("legacy_module", installable=False)

    # Not modules: no manifest at all, and a manifest nested under tests/
    plain = addons / "not_a_module"
    plain.mkdir(parents=True)
    (plain / "__init__.py").write_text("")

    excluded = addons / "sale_extension" / "tests"
    excluded.mkdir(parents=True)
    (excluded / "__manifest__.py").write_text("{'name': 'should be skipped'}\n")

    return addons


GREEN_REMOTE = {
    "reachable": "yes",
    "whoami": "deploy",
    "cpus": "4",
    "mem_kb": str(16 * 1024 * 1024),
    "path_writable": "yes",
    "free_kb": str(100 * 1024 * 1024),
    "sudo": "yes",
    "git": "yes",
    "docker_ok": "yes",
    "compose": "2.29.0",
    "traefik_attached": "yes",
    "traefik_running": "yes",
    "systemd": "yes",
    "repo_ok": ["git@github.com:odoo/enterprise.git"],
    "repo_fail": [],
}


@pytest.fixture
def green_preflight(monkeypatch):
    """A VPS that passes every pre-flight check, so deployer tests that
    capture subprocess.run see only the deploy's own commands."""
    from rocketdoo.core.instance import preflight

    monkeypatch.setattr(preflight, "remote_facts", lambda *args, **kwargs: dict(GREEN_REMOTE))
    monkeypatch.setattr(preflight, "_agent_has_keys", lambda: True)
    # A Docker build runs `--ssh default`, which aborts without an agent
    # socket, so the blocking check is part of what "green" means here.
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/rkd-test-agent.sock")


class ProjectClient:
    """A TestClient bound to one project directory.

    The GUI refuses a request that names no registered project, so every call
    carries `?project=<dir>` unless the test passes its own. A directory that
    is not a project yet gets the two files that make it one, unless `stub=False`.
    """

    def __init__(self, app, root: Path, stub: bool = True):
        from fastapi.testclient import TestClient

        self.app = app
        self.root = Path(root)
        self.stub = stub
        self._client = TestClient(app, headers={"X-RKD-Token": app.state.rkd_token})
        app.state.projects.add(str(self.root.resolve()))

    def _prepare(self, url: str) -> str:
        if "project=" in url:
            return url
        if self.stub:
            for name, content in (("Dockerfile", "FROM odoo:18.0\n"), ("docker-compose.yaml", "services: {}\n")):
                if not (self.root / name).exists():
                    (self.root / name).write_text(content)
        from urllib.parse import quote

        return f"{url}{'&' if '?' in url else '?'}project={quote(str(self.root.resolve()), safe='')}"

    def request(self, method, url, **kwargs):
        return self._client.request(method, self._prepare(url), **kwargs)

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)

    def patch(self, url, **kwargs):
        return self.request("PATCH", url, **kwargs)

    def put(self, url, **kwargs):
        return self.request("PUT", url, **kwargs)

    def delete(self, url, **kwargs):
        return self.request("DELETE", url, **kwargs)

    def websocket_connect(self, url, *args, **kwargs):
        return self._client.websocket_connect(self._prepare(url), *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._client, name)


@pytest.fixture
def bare_client(project_dir):
    """Same as a project client, but the directory is registered and left empty."""
    from rocketdoo.gui.server import create_app

    app = create_app()
    return ProjectClient(app, project_dir, stub=False)
