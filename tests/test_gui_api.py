"""Smoke tests for the GUI's REST API.

The broken endpoints fixed in #136 imported their implementation lazily and
turned the resulting ImportError into an HTTP 200 ``{"ok": false}``. Importing
the module was not enough to catch that — the handler had to actually run.

These tests call every endpoint against an empty directory. They assert the
handlers execute and answer coherently, not that Docker does anything: an
endpoint reporting "no compose file" is a pass, one blowing up or reporting a
missing helper is not.
"""

import ast
import asyncio
import os
import re
import socket
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

fastapi_testclient = pytest.importorskip("fastapi.testclient")

from starlette.websockets import WebSocketDisconnect  # noqa: E402

from rocketdoo.gui.server import create_app  # noqa: E402

ROCKETDOO_ROOT = Path(__file__).resolve().parent.parent / "rocketdoo"


def _called_name(func_node):
    if isinstance(func_node, ast.Attribute):
        return func_node.attr
    if isinstance(func_node, ast.Name):
        return func_node.id
    return None


@pytest.fixture
def client(project_dir):
    """A TestClient whose working directory is an empty project dir.

    Sends the app's own session token by default: these tests exercise the
    endpoints, not the token gate itself (that is #142's T11).
    """
    app = create_app()
    return fastapi_testclient.TestClient(app, headers={"X-RKD-Token": app.state.rkd_token})


GET_ENDPOINTS = [
    "/api/project",
    "/api/project/containers",
    "/api/modules",
    "/api/mail/status",
    "/api/traefik/status",
    "/api/instances",
    "/api/workspace",
    "/api/gitman",
    "/api/odoo/databases",
]

# Endpoints that only inspect or tear down state, safe to call on an empty dir.
POST_ENDPOINTS = [
    "/api/mail/off",
    "/api/traefik/off",
]


@pytest.mark.parametrize("path", GET_ENDPOINTS)
def test_get_endpoint_responds(client, path):
    response = client.get(path)
    assert response.status_code == 200
    assert isinstance(response.json(), dict)


@pytest.mark.parametrize("path", POST_ENDPOINTS)
def test_post_endpoint_executes_its_handler(client, path):
    """A handler that cannot run reports a missing name; that is the failure."""
    response = client.post(path)
    assert response.status_code == 200

    body = response.json()
    error = str(body.get("error", ""))
    for symptom in ("cannot import name", "is not defined", "has no attribute"):
        assert symptom not in error, f"{path} did not execute: {error}"


def test_index_is_served(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "html" in response.headers["content-type"]


class TestProjectEndpoints:
    def test_reports_no_project_in_an_empty_dir(self, client):
        assert client.get("/api/project").json()["exists"] is False

    def test_containers_returns_a_list(self, client):
        assert client.get("/api/project/containers").json()["containers"] == []

    def test_modules_are_empty_without_addons(self, client):
        assert client.get("/api/modules").json()["modules"] == []

    def test_modules_finds_a_scaffolded_addon(self, client, project_dir):
        mod = project_dir / "addons" / "demo_module"
        mod.mkdir(parents=True)
        (mod / "__manifest__.py").write_text("{'name': 'Demo', 'version': '16.0.1.0.0'}\n")
        names = [m["name"] for m in client.get("/api/modules").json()["modules"]]
        assert "demo_module" in names


class TestServiceStatusEndpoints:
    def test_mail_status_reports_disabled(self, client):
        body = client.get("/api/mail/status").json()
        assert body["enabled"] is False

    def test_traefik_status_reports_disabled(self, client):
        assert client.get("/api/traefik/status").json()["enabled"] is False

    def test_instances_are_empty_without_config(self, client):
        assert client.get("/api/instances").json()["instances"] == []


class TestOdooEndpoints:
    def test_databases_reports_the_reason_without_a_container(self, client):
        body = client.get("/api/odoo/databases").json()
        assert body["databases"] == []
        assert body["error"]

    def test_unknown_database_is_rejected_before_querying_it(self, client, monkeypatch):
        def _must_not_run(db):
            raise AssertionError("module_states must not run for an unknown database")

        monkeypatch.setattr("rocketdoo.gui.api.odoo.module_states", _must_not_run)

        body = client.get("/api/odoo/module-states?db=nope").json()
        assert body["states"] == {}
        assert body["error"] == "unknown database"


class TestBuildUpdateCommand:
    """`build_update_command` is the only barrier between the browser and the
    Odoo CLI: it must reject by list membership, never by regex or escaping.
    """

    def _allow_only(self, monkeypatch, *databases):
        monkeypatch.setattr("rocketdoo.gui.api.odoo.list_databases", lambda *a, **k: list(databases))

    def test_the_argv_matches_ca8_exactly(self, project_dir, addons_tree, monkeypatch):
        from rocketdoo.gui.api.odoo import build_update_command

        self._allow_only(monkeypatch, "dev")

        cmd, error = build_update_command(project_dir, "sale_extension", "dev")

        assert error == ""
        assert cmd == [
            "docker",
            "compose",
            "exec",
            "-T",
            "web",
            "odoo",
            "-d",
            "dev",
            "-u",
            "sale_extension",
            "--stop-after-init",
            "--log-level=info",
        ]

    def test_a_flag_disguised_as_a_module_is_rejected(self, project_dir, addons_tree, monkeypatch):
        """Rejected because it is a flag, not merely because it does not exist.

        The directory is created on purpose: without it the membership check
        rejects the name for the wrong reason and the test cannot fail.
        """
        from rocketdoo.gui.api.odoo import build_update_command

        evil = addons_tree / "--load-language=es"
        evil.mkdir()
        (evil / "__manifest__.py").write_text("{'name': 'Evil'}\n")
        self._allow_only(monkeypatch, "dev")

        cmd, error = build_update_command(project_dir, "--load-language=es", "dev")

        assert cmd is None
        assert error

    def test_a_flag_disguised_as_a_database_is_rejected(self, project_dir, addons_tree, monkeypatch):
        from rocketdoo.gui.api.odoo import build_update_command

        monkeypatch.setattr("rocketdoo.gui.api.odoo.list_databases", lambda *a, **k: ["--load-language=es"])

        cmd, error = build_update_command(project_dir, "sale_extension", "--load-language=es")

        assert cmd is None
        assert error

    def test_a_module_outside_addons_is_rejected(self, project_dir, addons_tree, monkeypatch):
        from rocketdoo.gui.api.odoo import build_update_command

        self._allow_only(monkeypatch, "dev")

        cmd, error = build_update_command(project_dir, "not_a_real_module", "dev")

        assert cmd is None
        assert error

    def test_a_database_outside_the_list_is_rejected(self, project_dir, addons_tree, monkeypatch):
        from rocketdoo.gui.api.odoo import build_update_command

        self._allow_only(monkeypatch, "dev")

        cmd, error = build_update_command(project_dir, "sale_extension", "unknown")

        assert cmd is None
        assert error


class TestStreamProcess:
    """`_stream_process` is the single implementation shared by every
    websocket route that runs a CLI command and streams its output.
    """

    class _FakeWebSocket:
        def __init__(self):
            self.sent = []
            self.closed = False

        async def send_text(self, text):
            self.sent.append(text)

        async def close(self):
            self.closed = True

    def test_streams_output_and_reports_a_clean_exit(self):
        from rocketdoo.gui.server import _stream_process

        ws = self._FakeWebSocket()
        asyncio.run(_stream_process(ws, [sys.executable, "-c", "print('hi')"]))

        assert ws.sent == ["hi", "\x00exit:0"]
        assert ws.closed is True

    def test_reports_a_non_zero_exit_code(self):
        from rocketdoo.gui.server import _stream_process

        ws = self._FakeWebSocket()
        asyncio.run(_stream_process(ws, [sys.executable, "-c", "raise SystemExit(3)"]))

        assert ws.sent[-1] == "\x00exit:3"


class TestDockerUpEndpoint:
    """`POST /api/docker/up` (RF2) must sync addons_path before docker runs."""

    def _write_conf(self, project_dir):
        config_dir = project_dir / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        conf = config_dir / "odoo.conf"
        conf.write_text("[options]\naddons_path = /usr/lib/python3/dist-packages/odoo/extra-addons\n")
        return conf

    def test_addons_path_is_synced_before_docker_compose_runs(self, client, project_dir, monkeypatch):
        from rocketdoo.core.addons_path import CONTAINER_ADDONS_ROOT

        mod = project_dir / "addons" / "oca" / "mod"
        mod.mkdir(parents=True)
        (mod / "__manifest__.py").write_text("{'name': 'x', 'installable': True}\n")
        conf = self._write_conf(project_dir)

        conf_seen_by_docker = {}

        class _FakeCompletedProcess:
            returncode = 0
            stdout = ""
            stderr = ""

        def fake_run(cmd, *args, **kwargs):
            conf_seen_by_docker["addons_path"] = conf.read_text()
            return _FakeCompletedProcess()

        monkeypatch.setattr("rocketdoo.gui.api.docker_ops.subprocess.run", fake_run)

        response = client.post("/api/docker/up")

        assert response.status_code == 200
        assert f"{CONTAINER_ADDONS_ROOT}/oca" in conf_seen_by_docker["addons_path"]


class TestDockerUpHasNoTimeout:
    def test_up_is_not_capped(self, client, project_dir, monkeypatch):
        seen = {}

        def fake_result(*args, **kwargs):
            seen.update(kwargs)
            return {"ok": True, "stdout": "", "stderr": ""}

        monkeypatch.setattr("rocketdoo.gui.api.docker_ops.run_compose_result", fake_result)

        assert client.post("/api/docker/up").status_code == 200
        assert "timeout" in seen and seen["timeout"] is None


class TestDockerOpsEndpoints:
    """T7 characterization: pins, for each of the 8 POST endpoints in
    gui/api/docker_ops.py, the exact argv and timeout handed to
    subprocess.run today, and the JSON shape returned on success and on each
    of the three failure branches of `_run` (D5). Written and run green
    against the pre-refactor code, so a regression in the move onto
    core.compose.run_compose_result shows up here first.
    """

    ENDPOINTS = [
        ("/api/docker/up", None, ["docker", "compose", "up", "-d"], None),
        ("/api/docker/down", None, ["docker", "compose", "down"], 60),
        ("/api/docker/restart", None, ["docker", "compose", "restart"], 60),
        ("/api/docker/stop", None, ["docker", "compose", "stop"], 60),
        (
            "/api/docker/service/start",
            {"service": "web"},
            ["docker", "compose", "start", "web"],
            60,
        ),
        (
            "/api/docker/service/stop",
            {"service": "web"},
            ["docker", "compose", "stop", "web"],
            60,
        ),
        (
            "/api/docker/service/restart",
            {"service": "web"},
            ["docker", "compose", "restart", "web"],
            60,
        ),
    ]

    def _post(self, client, path, body):
        return client.post(path, json=body) if body is not None else client.post(path)

    @pytest.mark.parametrize("path, body, expected_argv, expected_timeout", ENDPOINTS)
    def test_argv_timeout_and_success_shape(
        self, client, project_dir, monkeypatch, path, body, expected_argv, expected_timeout
    ):
        seen = {}

        def fake_run(cmd, *args, **kwargs):
            seen["argv"] = list(cmd)
            seen["timeout"] = kwargs.get("timeout")
            return subprocess.CompletedProcess(cmd, 0, " out \n", " err \n")

        monkeypatch.setattr("rocketdoo.gui.api.docker_ops.subprocess.run", fake_run)

        response = self._post(client, path, body)

        assert response.status_code == 200
        assert seen["argv"] == expected_argv
        assert seen["timeout"] == expected_timeout
        assert response.json() == {"ok": True, "stdout": "out", "stderr": "err"}

    @pytest.mark.parametrize("path, body, expected_argv, expected_timeout", ENDPOINTS)
    @pytest.mark.parametrize(
        "raised, expected_stderr",
        [
            (FileNotFoundError("docker"), "docker not found"),
            (subprocess.TimeoutExpired(cmd="docker", timeout=1), "command timed out"),
            (RuntimeError("boom"), "boom"),
        ],
    )
    def test_error_branches_report_failure(
        self, client, project_dir, monkeypatch, path, body, expected_argv, expected_timeout, raised, expected_stderr
    ):
        def fake_run(cmd, *args, **kwargs):
            raise raised

        monkeypatch.setattr("rocketdoo.gui.api.docker_ops.subprocess.run", fake_run)

        response = self._post(client, path, body)

        assert response.status_code == 200
        assert response.json() == {"ok": False, "stdout": "", "stderr": expected_stderr}


def _project_with_nested_addon(project_dir):
    mod = project_dir / "addons" / "oca" / "mod"
    mod.mkdir(parents=True)
    (mod / "__manifest__.py").write_text("{'name': 'x', 'installable': True}\n")
    config_dir = project_dir / "config"
    config_dir.mkdir()
    conf = config_dir / "odoo.conf"
    conf.write_text("[options]\naddons_path = /usr/lib/python3/dist-packages/odoo/extra-addons\n")
    return conf


class TestDockerActionWebSocket:
    """Regression coverage for `/ws/docker/{action}` after extracting
    `_stream_process` (CA13): an unknown action must still error out without
    ever touching `_stream_process`.
    """

    def test_an_unknown_action_reports_error_and_exit(self, client):
        with client.websocket_connect("/ws/docker/nope") as ws:
            assert ws.receive_text() == "[error] Unknown action: nope"
            assert ws.receive_text() == "\x00exit:1"

    @staticmethod
    def _spawned(monkeypatch):
        calls = []

        class _Empty:
            async def readline(self):
                return b""

        class _Proc:
            stdout = _Empty()
            returncode = 0

            async def wait(self):
                return 0

        async def _fake(*args, **kwargs):
            calls.append((list(args), (Path.cwd() / "config" / "odoo.conf").read_text()))
            return _Proc()

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake)
        return calls

    def test_rebuild_runs_up_with_build(self, client, project_dir, monkeypatch):
        _project_with_nested_addon(project_dir)
        calls = self._spawned(monkeypatch)

        with client.websocket_connect("/ws/docker/rebuild") as ws:
            while not ws.receive_text().startswith("\x00exit:"):
                pass

        assert [argv for argv, _ in calls] == [["docker", "compose", "up", "-d", "--build"]]

    @pytest.mark.parametrize("action", ["up", "restart", "rebuild"])
    def test_actions_that_start_odoo_sync_addons_path_before_launching(self, client, project_dir, monkeypatch, action):
        from rocketdoo.core.addons_path import CONTAINER_ADDONS_ROOT

        _project_with_nested_addon(project_dir)
        calls = self._spawned(monkeypatch)

        with client.websocket_connect(f"/ws/docker/{action}") as ws:
            assert ws.receive_text() == f"[rkd] addons_path updated: +{CONTAINER_ADDONS_ROOT}/oca"
            assert ws.receive_text().startswith("\x00exit:")

        assert f"{CONTAINER_ADDONS_ROOT}/oca" in calls[0][1]

    @pytest.mark.parametrize("action", ["build", "down"])
    def test_actions_that_do_not_start_odoo_leave_the_conf_alone(self, client, project_dir, monkeypatch, action):
        _project_with_nested_addon(project_dir)
        conf = project_dir / "config" / "odoo.conf"
        before = conf.read_text()
        self._spawned(monkeypatch)

        with client.websocket_connect(f"/ws/docker/{action}") as ws:
            assert ws.receive_text().startswith("\x00exit:")

        assert conf.read_text() == before

    @pytest.mark.parametrize("make_unreadable", ["latin1", "mode000"])
    @pytest.mark.parametrize("action", ["up", "rebuild"])
    def test_an_unreadable_conf_warns_and_still_launches(self, client, project_dir, monkeypatch, action, make_unreadable):
        conf = _project_with_nested_addon(project_dir)
        if make_unreadable == "latin1":
            conf.write_bytes("[options]\n; configuraci\xf3n\naddons_path = /x\n".encode("latin-1"))
        else:
            if os.geteuid() == 0:
                pytest.skip("root reads mode 000 files")
            conf.chmod(0)
        launched = []

        class _Empty:
            async def readline(self):
                return b""

        class _Proc:
            stdout = _Empty()
            returncode = 0

            async def wait(self):
                return 0

        async def _fake(*args, **kwargs):
            launched.append(list(args))
            return _Proc()

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake)

        try:
            with client.websocket_connect(f"/ws/docker/{action}") as ws:
                assert ws.receive_text().startswith("[rkd] could not update addons_path: ")
                assert ws.receive_text().startswith("\x00exit:")
        finally:
            conf.chmod(0o644)

        assert len(launched) == 1

    def test_compose_runs_in_the_directory_the_sync_used(self, client, project_dir, monkeypatch):
        _project_with_nested_addon(project_dir)
        seen = []

        class _Empty:
            async def readline(self):
                return b""

        class _Proc:
            stdout = _Empty()
            returncode = 0

            async def wait(self):
                return 0

        async def _fake(*args, **kwargs):
            seen.append(kwargs.get("cwd"))
            return _Proc()

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake)

        with client.websocket_connect("/ws/docker/up") as ws:
            while not ws.receive_text().startswith("\x00exit:"):
                pass

        assert seen == [Path.cwd()]

    @pytest.mark.parametrize(
        ("gui_action", "cli_args"),
        [
            ("up", ["up"]),
            ("restart", ["restart"]),
            ("rebuild", ["build", "--rebuild"]),
            ("build", ["build"]),
            ("down", ["down"]),
            ("stop", ["stop"]),
        ],
    )
    def test_the_gui_syncs_for_exactly_the_commands_the_cli_does(self, client, project_dir, monkeypatch, gui_action, cli_args):
        from rocketdoo import docker_cli

        conf = _project_with_nested_addon(project_dir)
        before = conf.read_text()
        self._spawned(monkeypatch)
        with client.websocket_connect(f"/ws/docker/{gui_action}") as ws:
            while not ws.receive_text().startswith("\x00exit:"):
                pass
        gui_synced = conf.read_text() != before

        conf.write_text(before)
        monkeypatch.setattr(docker_cli, "ensure_docker_installed", lambda: None)
        monkeypatch.setattr(docker_cli, "run_compose", lambda *a, **k: 0)
        monkeypatch.setattr(docker_cli.subprocess, "run", lambda cmd, *a, **k: subprocess.CompletedProcess(cmd, 0))
        CliRunner().invoke(docker_cli.docker, cli_args) if cli_args[0] != "build" else CliRunner().invoke(
            docker_cli.build, cli_args[1:]
        )
        cli_synced = conf.read_text() != before

        assert gui_synced == cli_synced


class TestOdooUpdateWebSocket:
    """`/ws/odoo/update` validates before it ever spawns a process (CA9)."""

    def test_invalid_arguments_report_an_error_and_exit(self, client, project_dir):
        with client.websocket_connect("/ws/odoo/update?module=x&db=y") as ws:
            assert ws.receive_text().startswith("[error] ")
            assert ws.receive_text() == "\x00exit:1"

    def test_invalid_arguments_never_spawn_a_process(self, client, project_dir, monkeypatch):
        async def _must_not_run(*args, **kwargs):
            raise AssertionError("build_update_command rejected this; nothing should run")

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _must_not_run)

        with client.websocket_connect("/ws/odoo/update?module=x&db=y") as ws:
            assert ws.receive_text().startswith("[error] ")
            assert ws.receive_text() == "\x00exit:1"

    def test_addons_path_notice_is_sent_before_build_update_command_runs(self, client, project_dir):
        """RF2: addons_path is synced even when module/db turn out invalid."""
        from rocketdoo.core.addons_path import CONTAINER_ADDONS_ROOT

        _project_with_nested_addon(project_dir)

        with client.websocket_connect("/ws/odoo/update?module=x&db=y") as ws:
            assert ws.receive_text() == f"[rkd] addons_path updated: +{CONTAINER_ADDONS_ROOT}/oca"
            assert ws.receive_text().startswith("[error] ")
            assert ws.receive_text() == "\x00exit:1"


class TestThePackEndpointReportsWhatWasLeftOut:
    def test_skipped_links_are_news_not_an_error(self, client, project_dir, monkeypatch):
        """The SPA renders a non-empty stderr as a red error toast, and a pack
        that left a link out succeeded (#246)."""
        from rocketdoo.gui.api import pack_ops

        report = {
            "zip": str(project_dir / "demo.zip"),
            "secrets_found_in_zip": False,
            "secrets_suspicious": [],
            "symlinks_skipped": ["addons/enlace.txt"],
        }
        monkeypatch.setattr(pack_ops.core_pack, "pack", lambda *a, **k: report)

        body = client.post("/api/pack/pack", json={"include_db": False}).json()

        assert body["ok"] is True
        assert "addons/enlace.txt" in body["stdout"]
        assert body["stderr"] == ""

    def test_a_secret_inside_the_zip_is_still_an_error(self, client, project_dir, monkeypatch):
        from rocketdoo.gui.api import pack_ops

        report = {
            "zip": str(project_dir / "demo.zip"),
            "secrets_found_in_zip": True,
            "secrets_suspicious": [".rkd/secrets/instance_prod.env"],
            "symlinks_skipped": [],
        }
        monkeypatch.setattr(pack_ops.core_pack, "pack", lambda *a, **k: report)

        body = client.post("/api/pack/pack", json={"include_db": False}).json()

        assert ".rkd/secrets/instance_prod.env" in body["stderr"]

    def test_a_file_that_reads_like_a_key_is_news_not_an_error(self, client, project_dir, monkeypatch):
        """Not the red toast: rkd did not write it and some are supposed to
        be there -- Odoo's l10n_ar_edi ships a test key, so an Enterprise
        project would see one on every pack and stop reading them (#253)."""
        from rocketdoo.gui.api import pack_ops

        report = {
            "zip": str(project_dir / "demo.zip"),
            "secrets_found_in_zip": False,
            "secrets_suspicious": [],
            "private_keys_in_zip": ["addons/mi_modulo/notas.txt"],
            "symlinks_skipped": [],
        }
        monkeypatch.setattr(pack_ops.core_pack, "pack", lambda *a, **k: report)

        body = client.post("/api/pack/pack", json={"include_db": False}).json()

        assert "addons/mi_modulo/notas.txt" in body["stdout"]
        assert body["stderr"] == ""

    def test_the_key_notice_comes_first_in_the_log(self, client, project_dir, monkeypatch):
        """The SPA renders this log in a short box that does not scroll
        itself, and a pack with an empty `stderr` closes with a green toast.
        Appended last, the one finding that needs a human is below the fold
        under every progress line."""
        from rocketdoo.gui.api import pack_ops

        report = {
            "zip": str(project_dir / "demo.zip"),
            "secrets_found_in_zip": False,
            "secrets_suspicious": [],
            "private_keys_in_zip": ["addons/mi_modulo/notas.txt"],
            "secrets_excluded": [".env"],
            "symlinks_skipped": ["addons/enlace.txt"],
        }
        monkeypatch.setattr(pack_ops.core_pack, "pack", lambda *a, **k: report)

        body = client.post("/api/pack/pack", json={"include_db": False}).json()

        assert body["stdout"].startswith("These files in the ZIP read like a private key:")

    def test_a_long_list_of_exclusions_is_cut_short(self, client, project_dir, monkeypatch):
        """A `*.env` directory contributes every file under it."""
        from rocketdoo.gui.api import pack_ops

        report = {
            "zip": str(project_dir / "demo.zip"),
            "secrets_found_in_zip": False,
            "secrets_suspicious": [],
            "secrets_excluded": [f".env/archivo_{i}.py" for i in range(pack_ops.core_pack.LISTED_AT_MOST + 3)],
            "symlinks_skipped": [],
        }
        monkeypatch.setattr(pack_ops.core_pack, "pack", lambda *a, **k: report)

        body = client.post("/api/pack/pack", json={"include_db": False}).json()

        assert "... and 3 more" in body["stdout"]
        assert ".env/archivo_9.py" in body["stdout"]
        assert ".env/archivo_10.py" not in body["stdout"]

    def test_the_secrets_kept_out_are_named(self, client, project_dir, monkeypatch):
        """`*.env` joined the exclusion in #253 and the receiver has to write
        their own; the sender can only tell them which file it was if the
        panel says so. The CLI names them, the GUI reported nothing."""
        from rocketdoo.gui.api import pack_ops

        report = {
            "zip": str(project_dir / "demo.zip"),
            "secrets_found_in_zip": False,
            "secrets_suspicious": [],
            "secrets_excluded": [".env", ".rkd/secrets/instance_prod.env"],
            "symlinks_skipped": [],
        }
        monkeypatch.setattr(pack_ops.core_pack, "pack", lambda *a, **k: report)

        body = client.post("/api/pack/pack", json={"include_db": False}).json()

        assert ".env" in body["stdout"]
        assert body["stderr"] == ""


class TestTheGitmanEditorSurvivesTheUsersYaml:
    """`gitman.yaml` is written by hand and `yaml.safe_load` is YAML 1.1:
    `rev: 16.0` -- the way an Odoo branch gets written -- comes back a float,
    an empty `repo:` None. Handed over raw, the card named a branch called
    `16`, the edit form died on `.trim()` of a Number, and the save endpoint
    rejected the object the read endpoint had just produced (#263).
    """

    TRICKY = "sources:\n  - name: oca\n    repo: https://github.com/OCA/web\n    rev: 16.0\n  - name: roto\n    repo:\n"

    def test_the_values_arrive_as_text(self, client, project_dir):
        (project_dir / "gitman.yaml").write_text(self.TRICKY)

        sources = client.get("/api/gitman").json()["sources"]

        assert sources[0]["rev"] == "16.0"
        assert sources[1]["repo"] == ""
        assert all(isinstance(value, str) for source in sources for value in source.values())

    def test_what_the_read_returns_the_save_accepts(self, client, project_dir):
        """Round trip with nothing edited: this is what made the editor
        unusable rather than merely wrong."""
        (project_dir / "gitman.yaml").write_text(self.TRICKY)
        sources = client.get("/api/gitman").json()["sources"]

        saved = client.post("/api/gitman", json={"sources": sources})

        assert saved.status_code == 200, saved.text
        assert saved.json().get("ok") is True


class TestSavingGitmanSyncsTheProject:
    ODOO = "/usr/lib/python3/dist-packages/odoo"

    def _save(self, client, *names):
        sources = [{"name": n, "repo": f"https://github.com/OCA/{n}.git", "rev": "18.0"} for n in names]
        return client.post("/api/gitman", json={"sources": sources}).json()

    def _addons_path(self, project_dir):
        from rocketdoo.core.odoo_conf import read_addons_path

        return read_addons_path(project_dir / "config" / "odoo.conf")

    def _project(self, project_dir):
        (project_dir / "config").mkdir()
        (project_dir / "config" / "odoo.conf").write_text(f"[options]\naddons_path = {self.ODOO}/addons\n")

    def test_a_saved_source_reaches_the_addons_path_and_a_removed_one_leaves(self, client, project_dir):
        self._project(project_dir)

        body = self._save(client, "web", "sale")
        assert f"{self.ODOO}/external_addons/web" in self._addons_path(project_dir)
        assert body["action"] == "updated"
        assert f"+{self.ODOO}/external_addons/web" in body["changes"]

        self._save(client, "sale")
        paths = self._addons_path(project_dir)
        assert f"{self.ODOO}/external_addons/web" not in paths
        assert f"{self.ODOO}/external_addons/sale" in paths

    def test_the_users_location_survives_a_save(self, client, project_dir):
        self._project(project_dir)
        (project_dir / "gitman.yaml").write_text("location: oca_addons\nsources: []\n")

        self._save(client, "web")

        assert f"{self.ODOO}/oca_addons/web" in self._addons_path(project_dir)
        assert "location: oca_addons" in (project_dir / "gitman.yaml").read_text()

    def test_an_explicit_location_is_written(self, client, project_dir):
        self._project(project_dir)
        client.post("/api/gitman", json={"sources": [], "location": "oca_addons"})

        assert "location: oca_addons" in (project_dir / "gitman.yaml").read_text()

    def test_the_response_reports_the_dockerfile(self, client, project_dir):
        self._project(project_dir)
        (project_dir / "Dockerfile").write_text(f"#COPY ./gitman.yaml {self.ODOO}/\n#RUN gitman install -r {self.ODOO}/\n")

        assert self._save(client, "web")["dockerfile"] == "patched"

    def test_a_missing_conf_and_dockerfile_do_not_fail_the_save(self, client, project_dir):
        body = self._save(client, "web")

        assert body["ok"] is True
        assert body["action"] == "missing"
        assert body["dockerfile"] == "manual"
        assert len(body["dockerfile_missing"]) == 2


class TestTheGuiDoesNotWriteCredentialsOutsideAProject:
    """The CLI wizards need a `cd` too far to land outside a project; the GUI
    gets there with a button -- /api/workspace/navigate accepts any directory
    and the Deploy view has no "is this a project" gate (#246).
    """

    def test_instances_init_refuses(self, client, project_dir):
        payload = {"environments": {"stage": {"host": "vps.example.com"}}}

        body = client.post("/api/instances/init", json=payload).json()

        assert body["ok"] is False
        assert "No Rocketdoo project" in body["error"]
        assert not (project_dir / ".rkd").exists(), "a generated admin_passwd was left outside a project"

    def test_deploy_init_refuses(self, client, project_dir):
        payload = {
            "targets": {
                "production": {
                    "type": "vps",
                    "connection": {"host": "h", "user": "u", "ssh_key": "~/.ssh/id_rsa"},
                }
            }
        }

        body = client.post("/api/deploy/init", json=payload).json()

        assert body["ok"] is False
        assert "No Rocketdoo project" in body["error"]
        assert not (project_dir / ".rkd").exists()


class TestInstancesRoundTrip:
    """The GUI must be able to save a config its own reader and the deployers accept.

    Before #138 this round trip was broken in both directions: the GUI wrote
    the connection flat while the deployers read it nested (`KeyError: 'vps'`),
    and the listing endpoint did not descend into `environments`, so it showed
    a phantom instance literally named "environments".
    """

    @pytest.fixture(autouse=True)
    def _inside_a_project(self, project_dir):
        """What this endpoint writes are credentials, and it generates an
        admin_passwd when the form brings none, so it refuses outside a
        project root (#246)."""
        (project_dir / "Dockerfile").write_text("FROM odoo:18.0\n")
        (project_dir / "docker-compose.yaml").write_text("services: {}\n")

    PAYLOAD = {
        "environments": {
            "stage": {
                "type": "docker",
                "host": "vps.example.com",
                "user": "ubuntu",
                "ssh_key": "~/.ssh/id_ed25519",
                "odoo_version": "17.0",
                "domain": "stage.example.com",
                "email": "ops@example.com",
            }
        }
    }

    def test_saving_reports_success(self, client):
        assert client.post("/api/instances/init", json=self.PAYLOAD).json()["ok"] is True

    def test_the_saved_file_is_in_the_canonical_nested_shape(self, client, project_dir):
        import yaml

        client.post("/api/instances/init", json=self.PAYLOAD)
        saved = yaml.safe_load((project_dir / ".rkd" / "instance.yaml").read_text())
        stage = saved["environments"]["stage"]
        assert stage["vps"]["host"] == "vps.example.com"
        assert "host" not in stage

    def test_the_gui_can_read_back_what_it_saved(self, client):
        client.post("/api/instances/init", json=self.PAYLOAD)
        instances = client.get("/api/instances").json()["instances"]
        assert [i["env"] for i in instances] == ["stage"]
        assert instances[0]["host"] == "vps.example.com"

    def test_no_phantom_environments_entry(self, client):
        client.post("/api/instances/init", json=self.PAYLOAD)
        names = [i["env"] for i in client.get("/api/instances").json()["instances"]]
        assert "environments" not in names

    def test_the_gui_field_names_are_translated(self, client, project_dir):
        import yaml

        client.post("/api/instances/init", json=self.PAYLOAD)
        stage = yaml.safe_load((project_dir / ".rkd" / "instance.yaml").read_text())["environments"]["stage"]
        assert stage["traefik_email"] == "ops@example.com"

    def test_an_admin_password_is_always_written(self, client, project_dir):
        """The GUI form does not ask for one; odoo.conf still needs it."""
        import yaml

        client.post("/api/instances/init", json=self.PAYLOAD)
        stage = yaml.safe_load((project_dir / ".rkd" / "instance.yaml").read_text())["environments"]["stage"]
        assert stage["admin_passwd"]

    def test_the_deployer_accepts_the_saved_config(self, client, project_dir):
        """The end of the round trip: this used to raise KeyError: 'vps'."""
        from rocketdoo.core.instance.config_manager import InstanceConfigManager
        from rocketdoo.core.instance.deployer_docker import DockerInstanceDeployer

        client.post("/api/instances/init", json=self.PAYLOAD)
        env_cfg = InstanceConfigManager(project_dir).get_env("stage")
        deployer = DockerInstanceDeployer("stage", env_cfg, project_dir)
        assert deployer.host == "vps.example.com"

    def test_an_incomplete_environment_is_reported_not_silently_saved(self, client):
        response = client.post(
            "/api/instances/init",
            json={"environments": {"stage": {"type": "docker", "host": ""}}},
        )
        body = response.json()
        assert body["ok"] is True
        assert "vps.host" in body["incomplete"]["stage"]


class TestInstancesPatch:
    """PATCH changes the fields sent and nothing else (#310)."""

    FULL = {
        "type": "docker",
        "host": "vps.example.com",
        "port": 2222,
        "user": "deploy",
        "ssh_key": "~/.ssh/id_ed25519",
        "odoo_version": "18.0",
        "odoo_tag": "18.0-custom",
        "domain": "stage.example.com",
        "email": "ops@example.com",
        "db_user": "odoo_custom",
        "db_name": "client_db",
        "db_version": "15",
        "admin_passwd": "master-secret",
        "use_enterprise": True,
        "use_gitman": True,
        "gitman_config": "repos.yaml",
        "pg_profile": "medium",
        "proxy_mode": True,
        "remote_path": "/opt/client-stage",
    }

    @pytest.fixture(autouse=True)
    def _configured(self, client, project_dir):
        (project_dir / "Dockerfile").write_text("FROM odoo:18.0\n")
        (project_dir / "docker-compose.yaml").write_text("services: {}\n")
        body = {"environments": {"stage": self.FULL, "prod": {**self.FULL, "domain": "prod.example.com"}}}
        assert client.post("/api/instances/init", json=body).json()["ok"] is True
        path = project_dir / ".rkd" / "instance.yaml"
        data = yaml.safe_load(path.read_text())
        data["environments"]["stage"]["resources"]["workers"] = 3
        path.write_text(yaml.safe_dump(data))
        self.path = path

    def _saved(self):
        return yaml.safe_load(self.path.read_text())["environments"]

    def test_changes_only_what_is_sent(self, client):
        before = self._saved()

        body = client.patch("/api/instances/stage", json={"domain": "new.example.com"}).json()

        assert body["ok"] is True
        assert body["changed"] == ["domain"]
        after = self._saved()
        assert after["stage"]["domain"] == "new.example.com"
        after["stage"]["domain"] = before["stage"]["domain"]
        assert after == before

    def test_a_connection_field_lands_inside_vps(self, client):
        client.patch("/api/instances/stage", json={"host": "other.example.com", "port": 22})

        vps = self._saved()["stage"]["vps"]
        assert (vps["host"], vps["port"], vps["user"]) == ("other.example.com", 22, "deploy")

    def test_the_form_names_are_translated(self, client):
        client.patch("/api/instances/stage", json={"email": "new@example.com"})

        assert self._saved()["stage"]["traefik_email"] == "new@example.com"

    def test_switching_to_password_auth(self, client):
        body = client.patch(
            "/api/instances/stage",
            json={"auth_method": "password", "ssh_key": "", "password_ref": "${INSTANCE_STAGE_PASSWORD}"},
        ).json()

        assert body["ok"] is True
        vps = self._saved()["stage"]["vps"]
        assert (vps["auth_method"], vps["ssh_key"], vps["password"]) == ("password", "", "${INSTANCE_STAGE_PASSWORD}")

    def test_the_response_carries_no_values(self, client):
        body = client.patch("/api/instances/stage", json={"admin_passwd": "new-master"}).json()

        assert body["ok"] is True
        assert "new-master" not in str(body)
        assert self._saved()["stage"]["admin_passwd"] == "new-master"

    @pytest.mark.parametrize(
        ("env", "payload", "error"),
        [
            ("qa", {"domain": "x.example.com"}, "not configured"),
            ("stage", {}, "Nothing to change"),
            ("stage", {"remote_path": "/opt/a b"}, "remote_path"),
            ("stage", {"pg_profile": "huge"}, "pg_profile"),
            ("stage", {"password_ref": "secret"}, "ssh_key"),
            ("stage", {"domain": None}, "null is not a value"),
            ("stage", {"db_user": "bad name;x"}, "PostgreSQL identifier"),
        ],
    )
    def test_a_rejected_patch_writes_nothing(self, client, env, payload, error):
        before = self.path.read_text()

        body = client.patch(f"/api/instances/{env}", json=payload).json()

        assert body["ok"] is False
        assert error in body["error"]
        assert self.path.read_text() == before

    def test_an_unknown_field_is_refused(self, client):
        before = self.path.read_text()

        response = client.patch("/api/instances/stage", json={"domian": "x.example.com"})

        assert response.status_code == 422
        assert self.path.read_text() == before

    def test_explicit_derived_values_are_kept(self, client):
        client.patch("/api/instances/stage", json={"odoo_version": "19.0", "db_user": "odoo_new", "type": "native"})

        stage = self._saved()["stage"]
        assert (stage["odoo_tag"], stage["db_name"], stage["remote_path"]) == (
            "18.0-custom",
            "client_db",
            "/opt/client-stage",
        )

    def test_derived_values_follow_their_source(self, client):
        assert client.post("/api/instances/init", json={"environments": {"qa": {"host": "h"}}}).json()["ok"] is True

        body = client.patch("/api/instances/qa", json={"odoo_version": "19.0", "db_user": "odoo_new", "type": "native"})

        qa = self._saved()["qa"]
        assert (qa["odoo_tag"], qa["remote_path"]) == ("19.0", "/opt/odoo/extra-addons")
        assert {"odoo_tag", "remote_path"} <= set(body.json()["changed"])

    def test_the_database_name_does_not_follow_the_role(self, client):
        """db_name names the data: a new role must not point Odoo at another database."""
        assert client.post("/api/instances/init", json={"environments": {"qa": {"host": "h"}}}).json()["ok"] is True

        client.patch("/api/instances/qa", json={"db_user": "odoo_new"})

        qa = self._saved()["qa"]
        assert (qa["db_user"], qa["db_name"]) == ("odoo_new", "odoo_qa")

    def test_refuses_outside_a_project(self, client, project_dir):
        (project_dir / "Dockerfile").unlink()
        (project_dir / "docker-compose.yaml").unlink()
        before = self.path.read_text()

        body = client.patch("/api/instances/stage", json={"domain": "x.example.com"}).json()

        assert body["ok"] is False
        assert "No Rocketdoo project" in body["error"]
        assert self.path.read_text() == before


class TestCORSPolicy:
    """The GUI API must only be callable from the page it serves.

    These endpoints drive Docker and browse the filesystem. Binding to
    127.0.0.1 is no protection on its own: the request comes from the user's
    own browser, so any site they visit while `rkd gui` runs is already on
    localhost as far as the server is concerned. With allow_origins=["*"] and
    allow_credentials=True, Starlette echoes the caller's Origin back and the
    browser lets that site read the response.
    """

    EVIL = "https://malicious.example"

    def test_a_foreign_origin_cannot_read_responses(self, client):
        response = client.get("/api/workspace", headers={"Origin": self.EVIL})
        allowed = response.headers.get("access-control-allow-origin")
        assert allowed != self.EVIL
        assert allowed != "*"

    def test_a_foreign_origin_preflight_is_rejected(self, client):
        response = client.options(
            "/api/docker/down",
            headers={
                "Origin": self.EVIL,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )
        assert response.status_code >= 400

    @pytest.mark.parametrize("origin", ["http://localhost:8070", "http://127.0.0.1:8070"])
    def test_the_gui_own_origins_are_allowed(self, client, origin):
        response = client.get("/api/workspace", headers={"Origin": origin})
        assert response.headers.get("access-control-allow-origin") == origin

    def test_the_wildcard_is_never_used(self, client):
        """allow_origins=["*"] is what made this exploitable."""
        response = client.get("/api/workspace", headers={"Origin": "http://localhost:8070"})
        assert response.headers.get("access-control-allow-origin") != "*"

    def test_the_spa_is_still_served(self, client):
        """Same-origin requests need no CORS; the page itself must still load."""
        assert client.get("/").status_code == 200


class TestLocalOrigins:
    def test_defaults_to_both_loopback_names(self):
        from rocketdoo.gui.server import local_origins

        assert local_origins() == ["http://localhost:8070", "http://127.0.0.1:8070"]

    def test_follows_a_custom_port(self):
        """`rkd gui --port 9090` must allow the port the user actually opens."""
        from rocketdoo.gui.server import local_origins

        assert local_origins(port=9090) == ["http://localhost:9090", "http://127.0.0.1:9090"]

    def test_an_explicit_external_host_is_added(self):
        from rocketdoo.gui.server import local_origins

        assert "http://192.168.1.10:8070" in local_origins("192.168.1.10", 8070)

    @pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "0.0.0.0", "::1"])
    def test_loopback_hosts_add_nothing_extra(self, host):
        from rocketdoo.gui.server import local_origins

        assert len(local_origins(host)) == 2

    def test_no_origin_is_a_wildcard(self):
        from rocketdoo.gui.server import local_origins

        assert "*" not in local_origins("192.168.1.10", 9090)


def test_the_app_honours_the_port_it_was_created_with():
    """`rkd gui --port N` passes N through, so CORS matches the real URL."""
    from rocketdoo.gui.server import create_app

    app = create_app(port=9090)
    client = fastapi_testclient.TestClient(app, headers={"X-RKD-Token": app.state.rkd_token})
    response = client.get("/api/workspace", headers={"Origin": "http://localhost:9090"})
    assert response.headers.get("access-control-allow-origin") == "http://localhost:9090"


class TestVersionIsNotHardcoded:
    """The sidebar showed v3.0.0 long after the package had moved on.

    It was written by hand in four places (the SPA title, the logo badge, the
    sidebar footer and the FastAPI app), so every release silently drifted.
    """

    def test_the_endpoint_reports_the_installed_version(self, client):
        import rocketdoo

        assert client.get("/api/version").json()["version"] == rocketdoo.__version__

    def test_the_app_reports_the_installed_version(self):
        import rocketdoo
        from rocketdoo.gui.server import create_app

        assert create_app().version == rocketdoo.__version__

    def test_the_spa_does_not_hardcode_a_version_number(self):
        """Guards against someone pasting a literal back in."""
        import re

        from rocketdoo.gui.server import STATIC_DIR

        html = (STATIC_DIR / "index.html").read_text()
        literals = re.findall(r"v\d+\.\d+\.\d+", html)
        assert not literals, f"hardcoded versions in the SPA: {literals}"

    def test_the_cli_banner_does_not_hardcode_a_version(self):
        import re
        from pathlib import Path

        import rocketdoo

        source = (Path(rocketdoo.__path__[0]) / "gui_cli.py").read_text()
        assert not re.findall(r"v\d+\.\d+\.\d+", source)


class TestSpaIsRevalidated:
    """The SPA is one file with a fixed name, so a stored copy survives upgrades.

    Reported after updating to 3.2.1: the sidebar still showed v3.0.0, the
    literal removed in #172. The server was serving the right HTML — the browser
    was not asking for it.
    """

    def test_the_index_is_served_with_no_cache(self, client):
        assert client.get("/").headers.get("cache-control") == "no-cache"

    def test_the_spa_fallback_route_too(self, client):
        """Deep links land on the fallback, not on /."""
        response = client.get("/dashboard")
        assert response.status_code == 200
        assert response.headers.get("cache-control") == "no-cache"

    def test_the_served_html_carries_no_version_literal(self, client):
        import re

        assert not re.findall(r"v\d+\.\d+\.\d+", client.get("/").text)


class TestHealthReportsTheRealVersion:
    """#172 covered the SPA and the CLI banner but missed this one."""

    def test_health_matches_the_package(self, client):
        import rocketdoo

        assert client.get("/health").json()["version"] == rocketdoo.__version__

    def test_no_version_literal_in_the_server_module(self):
        import re
        from pathlib import Path

        import rocketdoo

        source = (Path(rocketdoo.__path__[0]) / "gui" / "server.py").read_text()
        assert not re.findall(r'"\d+\.\d+\.\d+"', source)


class TestSessionToken:
    """The token gate itself (#142's T11): T8-T10 only made `client` send it.

    `no_token_client` deliberately carries no default header, so each test
    controls exactly what credential (if any) travels with the request.
    """

    @pytest.fixture
    def app(self, project_dir):
        return create_app()

    @pytest.fixture
    def no_token_client(self, app):
        return fastapi_testclient.TestClient(app)

    def test_rest_without_token_is_rejected(self, no_token_client):
        assert no_token_client.get("/api/project").status_code == 401

    def test_rest_with_an_invalid_token_is_rejected(self, no_token_client):
        response = no_token_client.get("/api/project", headers={"X-RKD-Token": "not-the-token"})
        assert response.status_code == 401

    def test_rest_with_the_valid_header_token_is_accepted(self, app, no_token_client):
        headers = {"X-RKD-Token": app.state.rkd_token}
        assert no_token_client.get("/api/project", headers=headers).status_code == 200

    def test_rest_with_the_valid_query_token_is_accepted(self, app, no_token_client):
        response = no_token_client.get(f"/api/project?token={app.state.rkd_token}")
        assert response.status_code == 200

    def test_post_endpoints_are_gated_too(self, no_token_client):
        assert no_token_client.post("/api/mail/off").status_code == 401

    @pytest.mark.parametrize("path", ["/", "/health", "/some/spa/route"])
    def test_public_paths_need_no_token(self, no_token_client, path):
        assert no_token_client.get(path).status_code == 200

    @pytest.mark.parametrize(
        "ws_path",
        [
            "/ws/docker/bogus",
            "/ws/logs/some-container",
            "/ws/odoo/update?module=m&db=d",
            "/ws/instance/deploy?env=stage",
            "/ws/deploy/run?target=x",
        ],
    )
    def test_every_websocket_route_rejects_a_missing_token(self, no_token_client, ws_path):
        """Rejected in the middleware, before the handler runs — no Docker involved."""
        with pytest.raises(WebSocketDisconnect):
            with no_token_client.websocket_connect(ws_path):
                pass

    def test_websocket_rejects_an_invalid_token(self, no_token_client):
        with pytest.raises(WebSocketDisconnect):
            with no_token_client.websocket_connect("/ws/docker/bogus?token=not-the-token"):
                pass

    def test_websocket_connects_with_the_valid_token(self, app, no_token_client):
        url = f"/ws/docker/bogus?token={app.state.rkd_token}"
        with no_token_client.websocket_connect(url) as websocket:
            assert websocket.receive_text() == "[error] Unknown action: bogus"

    def test_two_apps_never_share_a_token(self, project_dir):
        assert create_app().state.rkd_token != create_app().state.rkd_token

    def test_the_generated_token_is_not_a_short_guess(self, app):
        assert len(app.state.rkd_token) >= 32


class TestTokenMiddlewareEdges:
    """Ways the middleware could answer without a token, found in review."""

    @pytest.fixture
    def untokened(self, project_dir):
        """A client that sends no token, unlike the module-wide `client`."""
        from rocketdoo.gui.server import create_app

        return fastapi_testclient.TestClient(create_app())

    def _probe(self, app, path, headers=None, query=b"", root_path=""):
        """Drive the app over raw ASGI: httpx rejects non-ASCII headers itself."""
        import asyncio

        scope = {
            "type": "http",
            "method": "GET",
            "path": path,
            "raw_path": path.encode(),
            "query_string": query,
            "headers": headers or [],
            "root_path": root_path,
            "app": app,
            "scheme": "http",
            "server": ("test", 80),
            "client": ("c", 1),
            "http_version": "1.1",
        }
        seen = {}

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            if message["type"] == "http.response.start":
                seen["status"] = message["status"]

        asyncio.run(app(scope, receive, send))
        return seen.get("status")

    def test_a_non_ascii_token_is_rejected_not_a_crash(self):
        """compare_digest raises TypeError on non-ASCII, and the value is attacker-controlled."""
        from rocketdoo.gui.server import create_app

        app = create_app()
        status = self._probe(app, "/api/project", [(b"x-rkd-token", "tokén".encode("latin-1"))])

        assert status == 401, "a crafted header must answer 401, not 500"

    def test_a_non_ascii_token_in_the_query_is_rejected(self):
        from rocketdoo.gui.server import create_app

        app = create_app()
        status = self._probe(app, "/api/project", query="token=tokén".encode("latin-1"))

        assert status == 401

    def test_a_mounted_app_still_requires_the_token(self):
        """The router strips root_path before matching; the guard must too.

        Reading scope["path"] instead made every route answer unauthenticated
        once the app was mounted under a prefix — failing open, silently.
        """
        from rocketdoo.gui.server import create_app

        app = create_app()
        status = self._probe(app, "/prefix/api/project", root_path="/prefix")

        assert status == 401

    def test_the_route_inventory_is_not_public(self, untokened):
        """openapi_url defaulted outside /api and served all 47 paths."""
        response = untokened.get("/openapi.json")

        assert "text/html" in response.headers.get("content-type", "")
        assert "/api/instances/deploy" not in response.text

    def test_the_schema_under_api_needs_the_token(self, untokened, client):
        assert untokened.get("/api/openapi.json").status_code == 401
        assert client.get("/api/openapi.json").status_code == 200


class TestNoTracebackOverHTTP:
    """A traceback must stay on the server (#191).

    `/api/setup/init` used to return `traceback.format_exc()` in the response
    body, handing whoever held the token the absolute paths of the developer's
    filesystem and the package layout. The traceback is now logged where the
    developer already is: the terminal running `rkd gui`.
    """

    def test_a_failing_setup_does_not_return_the_traceback(self, client, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        body = {
            "project_name": "demo",
            "odoo_version": "18.0",
            "db_version": "16",
            "admin_passwd": "x",
            "odoo_port": 8069,
            "vsc_port": 8888,
            "use_private_repos": True,
            "ssh_key_name": "no_such_key_anywhere",
        }
        payload = client.post("/api/setup/init", json=body).json()

        assert payload["ok"] is False
        assert "Traceback" not in payload.get("detail", "")
        assert "rocketdoo/gui/api" not in payload.get("detail", "")

    def test_no_gui_module_sends_a_traceback_to_the_client(self):
        """Structural guard: a new endpoint reintroducing this fails here.

        `logger.exception()` already records the traceback, so no module under
        `gui/` needs `format_exc` at all; banning the name outright is both
        simpler and stricter than trying to tell apart where its result goes.
        """
        gui_root = ROCKETDOO_ROOT / "gui"
        offenders = []
        for path in sorted(gui_root.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and _called_name(node.func) == "format_exc":
                    offenders.append(f"{path.relative_to(ROCKETDOO_ROOT.parent)}:{node.lineno}")

        assert not offenders, "traceback.format_exc() under gui/:\n" + "\n".join(offenders)


class TestGuiRefusesABusyPort:
    """#209: `rkd gui` used to announce success before it knew it could serve.

    Every run mints a fresh token, and the panel hands it over as the way in.
    But uvicorn only binds at the very end, so a second session on a busy port
    printed a full success panel with a brand new token and buried the bind
    error underneath it. The user copies the newest URL -- the obvious move --
    reaches the server that is actually listening, and gets a 401 for a token
    that server never issued. It reads as "the token is not recognised", which
    is exactly how it was reported.
    """

    def _busy_port(self):
        holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        holder.bind(("127.0.0.1", 0))
        holder.listen(1)
        return holder, holder.getsockname()[1]

    def test_it_exits_non_zero_instead_of_serving(self, project_dir):
        from rocketdoo.cli import main

        holder, port = self._busy_port()
        try:
            result = CliRunner().invoke(main, ["gui", "--port", str(port)])
        finally:
            holder.close()

        assert result.exit_code == 1, result.output
        assert "already in use" in " ".join(result.output.split())

    def test_no_token_is_handed_out_for_a_server_that_will_not_come_up(self, project_dir):
        """The heart of #209: a token on screen is a promise the command cannot
        keep here, and the user has no way to tell it apart from a good one.
        """
        from rocketdoo.cli import main

        holder, port = self._busy_port()
        try:
            result = CliRunner().invoke(main, ["gui", "--port", str(port)])
        finally:
            holder.close()

        assert "token=" not in result.output

    def test_it_says_which_url_actually_works(self, project_dir):
        """Pointing at the other session's URL is the fix for the common case:
        two `rkd gui` on one port, not a port owned by something else.
        """
        from rocketdoo.cli import main

        holder, port = self._busy_port()
        try:
            result = CliRunner().invoke(main, ["gui", "--port", str(port)])
        finally:
            holder.close()

        flat = " ".join(result.output.split())
        assert "rkd gui" in flat
        assert "--port" in flat


class TestUnpackProjectName:
    """The GUI has no terminal, so it auto-accepts the suggested project name
    the same way it accepts the suggested ports.
    """

    def _info(self, suggested):
        return {
            "meta": {},
            "ssh_keys": [],
            "suggested_ports": {"odoo_port": 8069, "vsc_port": 8888},
            "project": {"name": "demo", "suggested_name": suggested, "conflict": True, "reason": "", "renamable": True},
        }

    def test_unpack_passes_the_suggested_name(self, client, monkeypatch):
        from rocketdoo.gui.api import pack_ops

        seen = {}
        monkeypatch.setattr(pack_ops.core_unpack, "inspect", lambda root: self._info("demo-2"))

        def fake_unpack(root, **kwargs):
            seen.update(kwargs)
            return {"started": True, "logs_tail": []}

        monkeypatch.setattr(pack_ops.core_unpack, "unpack", fake_unpack)

        assert client.post("/api/pack/unpack", json={}).json()["ok"] is True
        assert seen["project_name"] == "demo-2"

    def test_unpack_info_exposes_the_project(self, client, monkeypatch):
        from rocketdoo.gui.api import pack_ops

        info = self._info("demo-2")
        monkeypatch.setattr(pack_ops.core_unpack, "inspect", lambda root: info)

        assert client.get("/api/pack/unpack-info").json()["project"] == info["project"]


def test_instances_init_adds_an_environment_without_dropping_the_others(client, project_dir):
    import yaml

    (project_dir / "Dockerfile").write_text("FROM odoo:19.0\n")
    (project_dir / "docker-compose.yaml").write_text("services: {}\n")
    env = {"host": "h", "auth_method": "password", "password_ref": "${P}", "domain": "d.example.com"}

    assert client.post("/api/instances/init", json={"environments": {"prod": env}}).json()["ok"]
    assert client.post("/api/instances/init", json={"environments": {"stage": env}}).json()["ok"]

    saved = yaml.safe_load((project_dir / ".rkd" / "instance.yaml").read_text())
    assert set(saved["environments"]) == {"stage", "prod"}


class TestInstanceDeployEndpoint:
    """POST /api/instances/deploy built InstanceConfigManager() with no
    project_path and failed with TypeError on every call (#279)."""

    @pytest.fixture(autouse=True)
    def _configured_project(self, project_dir):
        (project_dir / ".rkd").mkdir()
        (project_dir / ".rkd" / "instance.yaml").write_text(
            "environments:\n  stage:\n    type: docker\n    vps:\n      host: vps.example.com\n"
        )

    @pytest.fixture
    def fake_deployer(self, monkeypatch):
        from rocketdoo.core.instance import deployer_docker

        seen = {}

        class Fake:
            def __init__(self, env, env_config, project_path):
                seen["project_path"] = project_path
                self.checks = []

            def deploy(self, dry_run=False):
                seen["dry_run"] = dry_run
                return True

        monkeypatch.setattr(deployer_docker, "DockerInstanceDeployer", Fake)
        return seen

    def test_dry_run_reaches_the_deployer_with_the_project_path(self, client, project_dir, fake_deployer):
        body = client.post("/api/instances/deploy", json={"env": "stage", "dry_run": True}).json()

        assert body["ok"] is True
        assert body["dry_run"] is True
        assert body["env"] == "stage"
        assert fake_deployer["project_path"] == project_dir
        assert fake_deployer["dry_run"] is True

    def test_failed_preflight_travels_in_the_response(self, client, monkeypatch):
        from rocketdoo.core.instance import deployer_docker

        class Blocked:
            def __init__(self, env, env_config, project_path):
                self.checks = [
                    {"name": "ssh", "level": "block", "ok": False, "detail": "unreachable", "hint": ""},
                ]

            def deploy(self, dry_run=False):
                return False

        monkeypatch.setattr(deployer_docker, "DockerInstanceDeployer", Blocked)
        body = client.post("/api/instances/deploy", json={"env": "stage"}).json()

        assert body["ok"] is False
        assert body["checks"][0]["name"] == "ssh"
        assert "ssh: unreachable" in body["error"]

    def test_unknown_environment(self, client, fake_deployer):
        body = client.post("/api/instances/deploy", json={"env": "prod"}).json()

        assert body["ok"] is False
        assert "is not configured in instance.yaml" in body["error"]
        assert "project_path" not in fake_deployer

    def _password_environment(self, project_dir, password):
        (project_dir / ".rkd" / "instance.yaml").write_text(
            "environments:\n  stage:\n    type: docker\n    vps:\n      host: vps.example.com\n"
            f"      auth_method: password\n      password: '{password}'\n"
        )

    @pytest.mark.parametrize("password", ["${INSTANCE_STAGE_PASSWORD}", ""])
    def test_a_missing_password_answers_without_prompting(self, client, project_dir, fake_deployer, monkeypatch, password):
        from rocketdoo.core.instance import ssh_utils

        monkeypatch.delenv("INSTANCE_STAGE_PASSWORD", raising=False)
        monkeypatch.setattr(ssh_utils, "getpass", lambda *a, **k: pytest.fail("getpass must not run"), raising=False)
        self._password_environment(project_dir, password)

        body = client.post("/api/instances/deploy", json={"env": "stage"}).json()

        assert body["ok"] is False
        assert body["env"] == "stage"
        assert "project_path" not in fake_deployer
        if password:
            assert "INSTANCE_STAGE_PASSWORD" in body["error"]

    def test_an_exported_password_reaches_the_deployer(self, client, project_dir, fake_deployer, monkeypatch):
        monkeypatch.setenv("INSTANCE_STAGE_PASSWORD", "secret")
        self._password_environment(project_dir, "${INSTANCE_STAGE_PASSWORD}")

        body = client.post("/api/instances/deploy", json={"env": "stage"}).json()

        assert body["ok"] is True
        assert fake_deployer["project_path"] == project_dir


class TestDiscoverDepth:
    @pytest.mark.parametrize(("depth", "status"), [(7, 422), (-1, 422), (6, 200), (0, 200)])
    def test_max_depth_is_bounded(self, client, tmp_path, depth, status):
        response = client.post("/api/workspace/discover", json={"base_dir": str(tmp_path), "max_depth": depth})

        assert response.status_code == status
        if status == 200:
            assert response.json()["base_dir"] == str(tmp_path)


class TestStaticAssets:
    """The SPA's own assets are served by the app, not fetched from a CDN (#296).

    The catch-all route answers `index.html` for every path it sees, so without
    a route of their own these come back as HTML with a `text/html` content
    type and the browser refuses to execute them. That failure is silent: the
    page loads and draws nothing.
    """

    @pytest.fixture
    def app(self, project_dir):
        return create_app()

    @pytest.fixture
    def client(self, app):
        return fastapi_testclient.TestClient(app)

    def test_the_vue_runtime_is_served_as_javascript(self, client):
        response = client.get("/static/vue.global.prod.js")

        assert response.status_code == 200
        assert "javascript" in response.headers["content-type"]

    def test_every_script_the_page_asks_for_is_served(self, client):
        page = client.get("/").text

        for src in re.findall(r'<script[^>]*\bsrc="([^"]+)"', page):
            response = client.get(src)
            assert response.status_code == 200, src
            assert "javascript" in response.headers["content-type"], src

    def test_an_unknown_static_path_is_not_answered_with_the_page(self, client):
        assert client.get("/static/no-such-asset.js").status_code == 404

    def test_a_nested_static_path_is_a_404(self, client):
        assert client.get("/static/a/b.js").status_code == 404

    def test_an_unregistered_api_path_is_a_json_404(self, client, app):
        response = client.get("/api/nope", headers={"X-RKD-Token": app.state.rkd_token})

        assert response.status_code == 404
        assert response.json() == {"error": "Not found"}

    @pytest.mark.parametrize("path", ["/", "/dashboard", "/static/vue.global.prod.js"])
    def test_a_matching_etag_answers_304_and_another_answers_200(self, client, path):
        etag = client.get(path).headers["etag"]

        assert client.get(path, headers={"If-None-Match": etag}).status_code == 304
        assert client.get(path, headers={"If-None-Match": '"other"'}).status_code == 200
        assert client.get(path, headers={"If-None-Match": "*"}).status_code == 200

    def test_the_page_is_served_with_the_threadpool_exhausted(self, app):
        import anyio
        import anyio.to_thread
        import httpx

        async def main():
            limiter = anyio.to_thread.current_default_thread_limiter()
            limiter.total_tokens = 1
            holder = object()
            await limiter.acquire_on_behalf_of(holder)
            try:
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
                    with anyio.fail_after(5):
                        statuses = [
                            (await http.get(path)).status_code
                            for path in ("/", "/dashboard", "/static/vue.global.prod.js", "/health")
                        ]
            finally:
                limiter.release_on_behalf_of(holder)
            return statuses

        assert anyio.run(main) == [200, 200, 200, 200]


class TestInstanceSeedDatabase:
    @pytest.fixture(autouse=True)
    def _inside_a_project(self, project_dir):
        (project_dir / "Dockerfile").write_text("FROM odoo:18.0\n")
        (project_dir / "docker-compose.yaml").write_text("services: {}\n")

    def _env(self, **extra):
        return {"type": "docker", "host": "vps.example.com", "domain": "stage.example.com", **extra}

    def test_init_saves_and_listing_returns_it(self, client):
        payload = {"environments": {"stage": self._env(seed_database="dev")}}
        assert client.post("/api/instances/init", json=payload).json()["ok"] is True
        assert client.get("/api/instances").json()["instances"][0]["seed_database"] == "dev"

    def test_an_unusable_remote_path_is_rejected_and_nothing_is_saved(self, client, project_dir):
        body = client.post(
            "/api/instances/init", json={"environments": {"stage": self._env(remote_path="/opt/mi odoo")}}
        ).json()

        assert body["ok"] is False
        assert "remote_path" in body["error"]
        assert not (project_dir / ".rkd" / "instance.yaml").exists()

    def test_an_environment_without_the_field_still_works(self, client):
        client.post("/api/instances/init", json={"environments": {"stage": self._env()}})
        assert client.get("/api/instances").json()["instances"][0]["seed_database"] == ""

    def test_seed_endpoint_changes_only_that_field(self, client, monkeypatch):
        from rocketdoo.core import odoo_db

        monkeypatch.setattr(odoo_db, "list_databases", lambda *a, **k: ["dev"])
        client.post("/api/instances/init", json={"environments": {"stage": self._env()}})
        body = client.post("/api/instances/seed", json={"env": "stage", "seed_database": "dev"}).json()
        assert body["ok"] is True
        listed = client.get("/api/instances").json()["instances"][0]
        assert listed["seed_database"] == "dev"
        assert listed["host"] == "vps.example.com"
        client.post("/api/instances/seed", json={"env": "stage", "seed_database": ""})
        assert client.get("/api/instances").json()["instances"][0]["seed_database"] == ""

    def test_seed_endpoint_rejects_an_unknown_database(self, client, monkeypatch):
        from rocketdoo.core import odoo_db

        monkeypatch.setattr(odoo_db, "list_databases", lambda *a, **k: ["dev"])
        client.post("/api/instances/init", json={"environments": {"stage": self._env()}})
        body = client.post("/api/instances/seed", json={"env": "stage", "seed_database": "nope"}).json()
        assert body["ok"] is False

    def test_seed_endpoint_rejects_an_unknown_environment(self, client):
        client.post("/api/instances/init", json={"environments": {"stage": self._env()}})
        assert client.post("/api/instances/seed", json={"env": "prod"}).json()["ok"] is False

    def test_seed_warnings_travel_in_the_deploy_response(self, client, monkeypatch):
        from rocketdoo.core.instance import deployer_docker

        warning = {"name": "seed restore", "level": "warn", "ok": False, "detail": "pg_restore exited 1", "hint": ""}

        class Seeding:
            def __init__(self, env, env_config, project_path):
                self.checks = [warning]

            def deploy(self, dry_run=False):
                return True

        monkeypatch.setattr(deployer_docker, "DockerInstanceDeployer", Seeding)
        client.post("/api/instances/init", json={"environments": {"stage": self._env(seed_database="dev")}})
        assert client.post("/api/instances/deploy", json={"env": "stage"}).json()["checks"] == [warning]


class TestNoHandlerReadsTheProcessCwd:
    """Every per-project handler works on the project the request names.

    The few allowed readers are the transitional cwd fallback of the project
    resolver and the workspace endpoints that report or change the process
    directory; Stage 2 removes them together with `navigate`.
    """

    ALLOWED = {
        ("workspace.py", "resolve_project"),
        ("workspace.py", "get_workspace"),
        ("workspace.py", "mkdir_project"),
        ("workspace.py", "navigate"),
        ("workspace.py", "discover_projects"),
    }
    CWD_CALLS = {("Path", "cwd"), ("os", "getcwd"), ("os", "chdir")}

    @classmethod
    def _offenders(cls, path: Path) -> list[str]:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        found = []
        for function in (n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
            for call in (n for n in ast.walk(function) if isinstance(n, ast.Call)):
                func = call.func
                if (
                    isinstance(func, ast.Attribute)
                    and isinstance(func.value, ast.Name)
                    and (func.value.id, func.attr) in cls.CWD_CALLS
                    and (path.name, function.name) not in cls.ALLOWED
                ):
                    found.append(f"{path.name}:{call.lineno} {function.name}")
        return found

    def test_no_handler_reads_the_process_cwd_outside_the_allowed_ones(self):
        api = Path(__file__).resolve().parents[1] / "rocketdoo" / "gui" / "api"
        offenders = sorted(name for f in sorted(api.rglob("*.py")) for name in self._offenders(f))
        assert offenders == [], f"read the process cwd instead of the project the request names: {offenders}"

    def test_the_guard_sees_a_violation(self, tmp_path):
        sample = tmp_path / "sample.py"
        sample.write_text("from pathlib import Path\n\ndef handler():\n    return Path.cwd()\n")
        assert self._offenders(sample) == ["sample.py:4 handler"]


class TestNoHandlerBlocksTheEventLoop:
    """FastAPI runs a `def` handler in the threadpool and an `async def` one on
    the event loop. A handler declared `async def` that does blocking work —
    subprocess, SSH, a filesystem walk — freezes the loop for its whole
    duration: no other request advances, **including the log WebSockets** the
    GUI depends on (#287).

    Every handler under gui/api/ does blocking work and none of them awaits
    anything, so the rule is simple: there are no `async def` handlers there.
    `server.py` is excluded — its WebSocket handlers await for real.
    """

    @staticmethod
    def _async_defs(path: Path) -> list[str]:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        return [
            f"{path.name}:{node.lineno} {node.name}"
            for node in ast.walk(tree)
            if isinstance(node, ast.AsyncFunctionDef)
            and not any(isinstance(n, (ast.Await, ast.AsyncFor, ast.AsyncWith)) for n in ast.walk(node))
        ]

    def test_no_async_handler_without_await(self):
        # rglob, so a gui/api/<subpackage>/ added later is covered too.
        api = Path(__file__).resolve().parents[1] / "rocketdoo" / "gui" / "api"
        offenders = sorted(name for f in sorted(api.rglob("*.py")) for name in self._async_defs(f))

        assert offenders == [], (
            f"declared async def but awaits nothing, so it blocks the event loop while it runs: {offenders}. Drop the `async`."
        )

    def test_the_websocket_handlers_are_still_async(self):
        """The guard above must not push someone into making these sync.

        A sync WebSocket handler does not work at all. Dropping only the
        `async` is already a SyntaxError while the awaits are there, so what
        this covers is the non-trivial version -- dropping the awaits and the
        `async` together -- plus the inventory: adding or removing a WebSocket
        handler has to be deliberate. It names them by decorator rather than
        asserting that *something* in the file awaits, which the token
        middleware and a module-level helper satisfy on their own.
        """
        server = Path(__file__).resolve().parents[1] / "rocketdoo" / "gui" / "server.py"
        tree = ast.parse(server.read_text(encoding="utf-8"), filename=str(server))
        handlers = {
            node.name: node
            for node in ast.walk(tree)
            if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef))
            and any(_called_name(d.func) == "websocket" for d in node.decorator_list if isinstance(d, ast.Call))
        }

        assert set(handlers) == {"ws_docker_action", "ws_odoo_update", "ws_logs", "ws_instance_action", "ws_deploy_action"}
        sync = sorted(name for name, node in handlers.items() if not isinstance(node, ast.AsyncFunctionDef))
        assert sync == [], f"a sync WebSocket handler does not work: {sync}"


class TestTheDeployRunEndpoint:
    """`POST /api/deploy/run` never worked and nobody noticed (#322).

    It called `config_manager.load_config()`, a method that does not exist, and
    the module's broad `except` turned the AttributeError into a 200 with
    `{"ok": false}` — the same shape #279 found in the instance deploy. Behind
    that first failure sat two more: `ModuleScanner(base_path=...)` (the
    parameter is `addons_path`) and passing module *names* where
    `prepare_modules()` takes dicts.

    And it called `deploy_modules()` direct, skipping what `execute()` does
    before it: validate the configuration, check connectivity, and roll back.
    """

    @staticmethod
    def _target(ssh_key: str, **overrides) -> dict:
        target = {
            "type": "vps",
            "enabled": True,
            "connection": {"host": "1.2.3.4", "port": 22, "user": "root", "ssh_key": ssh_key},
            "deployment_type": "docker",
            "docker": {"container_name": "odoo", "compose_path": "/opt/odoo", "addons_mount": "/mnt/extra-addons"},
        }
        target.update(overrides)
        return target

    @pytest.fixture
    def project(self, tmp_path, monkeypatch):
        """A project whose ssh_key path is inside tmp_path, so the outcome does
        not depend on what happens to exist in the real ~/.ssh/."""
        import yaml

        (tmp_path / "Dockerfile").write_text("FROM odoo:18.0\n")
        (tmp_path / "docker-compose.yaml").write_text("services: {}\n")
        (tmp_path / ".rkd").mkdir()
        self.key = tmp_path / "deploy_key"
        (tmp_path / ".rkd" / "deploy.yaml").write_text(
            yaml.safe_dump({"modules": {"base_path": "addons"}, "targets": {"prod": self._target(str(self.key))}})
        )
        mod = tmp_path / "addons" / "mi_modulo"
        mod.mkdir(parents=True)
        (mod / "__init__.py").write_text("")
        (mod / "__manifest__.py").write_text(
            "{'name': 'Mi Modulo', 'version': '1.0', 'installable': True, 'depends': ['base']}"
        )
        monkeypatch.chdir(tmp_path)
        return tmp_path

    @pytest.fixture
    def no_ssh(self, monkeypatch):
        """execute() reaches pre_deploy_check() once the config validates, and
        that is a real ssh with a 300 s timeout. Tests that are not about
        connectivity stop there."""
        from rocketdoo.core.deploy import vps

        monkeypatch.setattr(vps.VPSDeployer, "pre_deploy_check", lambda self: False)
        return monkeypatch

    @staticmethod
    def _run(**body):
        from rocketdoo.gui.api.deploy_ops import DeployRunRequest, deploy_run

        return deploy_run(DeployRunRequest(target=body.pop("target", "prod"), **body), Path.cwd())

    def test_it_runs_at_all(self, project):
        # The regression that matters: any answer other than the AttributeError
        # the endpoint used to hand back for every single call.
        self.key.write_text("private")

        answer = self._run(dry_run=True)

        assert "has no attribute" not in str(answer.get("error", ""))
        assert answer == {
            "ok": True,
            "dry_run": True,
            "errors": [],
            "message": "deploy.yaml is valid for this target (connectivity not checked).",
        }

    def test_every_failure_carries_the_key_the_spa_reads(self, project, no_ssh):
        """index.html reads `r.error`, not `r.message`.

        Every failure coming out of execute() answered with `message` only, so
        the panel printed a literal `✗ undefined` and the toast fell back to
        the generic one. This is the shape the SPA depends on, pinned.
        """
        self.key.write_text("private")
        answers = [
            self._run(target="nope", dry_run=True),
            self._run(dry_run=False, modules=["no_existe"]),
            self._run(dry_run=False),
        ]

        for answer in answers:
            assert answer["ok"] is False
            assert answer.get("error"), f"no `error` key for the SPA to render: {answer}"

    def test_the_dry_run_sees_a_missing_key(self, project):
        # Without this, creating a target from the GUI (which defaults ssh_key
        # to "") gave a green dry run and then a failed deploy.
        answer = self._run(dry_run=True)

        assert answer["ok"] is False
        assert "SSH key not found" in answer["errors"][0]
        assert str(self.key) in answer["errors"][0]

    def test_the_dry_run_judges_only_the_target_asked_for(self, project):
        # A broken sibling is not a reason to refuse a target that is fine.
        import yaml

        config = yaml.safe_load((project / ".rkd" / "deploy.yaml").read_text())
        config["targets"]["broken"] = {"type": "vps", "connection": {"user": "root"}}
        (project / ".rkd" / "deploy.yaml").write_text(yaml.safe_dump(config))
        self.key.write_text("private")

        assert self._run(dry_run=True)["ok"] is True
        assert self._run(target="broken", dry_run=True)["ok"] is False

    def test_it_goes_through_execute(self, project, monkeypatch):
        from rocketdoo.core.deploy import vps
        from rocketdoo.core.deploy.base import DeploymentResult

        self.key.write_text("private")
        calls = {}

        def _execute(self, modules):
            calls["modules"] = modules
            return DeploymentResult(success=True, message="ok")

        monkeypatch.setattr(vps.VPSDeployer, "execute", _execute)
        monkeypatch.setattr(
            vps.VPSDeployer,
            "deploy_modules",
            lambda self, modules: pytest.fail("deploy_modules called directly: execute() is the entry point"),
        )

        answer = self._run(dry_run=False)

        assert answer["ok"] is True
        # dicts, not names: prepare_modules() reads the path out of each one.
        assert [m["name"] for m in calls["modules"]] == ["mi_modulo"]
        assert all(isinstance(m, dict) for m in calls["modules"])

    def test_the_answer_carries_the_deployers_own_chronology(self, project, no_ssh):
        """execute() says which step failed, never why. Without the logs the
        GUI user gets a verdict and no diagnosis, since the server's stdout is
        not theirs to read."""
        self.key.write_text("private")

        answer = self._run(dry_run=False)

        assert answer["logs"], "the deployer's log is the only diagnosis the GUI can show"
        assert any("Validating" in entry["message"] for entry in answer["logs"])
        assert answer["message"] == "Pre-deploy check failed"

    def test_a_bad_configuration_is_rejected_like_the_cli_does(self, project):
        # The key file does not exist, so execute() stops at validate_config()
        # with the same message `rkd deploy run` gives.
        answer = self._run(dry_run=False)

        assert answer["ok"] is False
        assert answer["message"] == "Invalid configuration"

    def test_an_unknown_module_is_named(self, project, no_ssh):
        self.key.write_text("private")

        answer = self._run(dry_run=False, modules=["no_existe"])

        assert answer["ok"] is False
        assert "no_existe" in answer["error"]

    def test_no_installable_modules_is_said_plainly(self, project, no_ssh):
        self.key.write_text("private")
        (project / "addons" / "mi_modulo" / "__manifest__.py").write_text("{'name': 'x', 'installable': False}")

        answer = self._run(dry_run=False)

        assert answer["ok"] is False
        assert "No installable modules" in answer["error"]

    def test_a_dry_run_never_builds_the_deployer(self, project, monkeypatch):
        """VPSDeployer's constructor calls getpass() with password auth and no
        exported variable, which from the GUI prompts on the *server's*
        terminal and persists what is typed. A simulation must not do that."""
        from rocketdoo.core.deploy import vps

        self.key.write_text("private")
        monkeypatch.setattr(
            vps.VPSDeployer,
            "__init__",
            lambda *a, **k: pytest.fail("a dry run must not construct the deployer"),
        )

        assert self._run(dry_run=True)["ok"] is True

    def test_password_auth_without_the_variable_is_refused_before_prompting(self, project, monkeypatch):
        """Otherwise the constructor calls getpass() on the server's terminal:
        the thread blocks on /dev/tty for good, the SPA's fetch has no timeout,
        and whatever someone types gets persisted under .rkd/secrets/."""
        import yaml

        from rocketdoo.core.deploy import vps

        config = yaml.safe_load((project / ".rkd" / "deploy.yaml").read_text())
        config["targets"]["prod"]["connection"] = {
            "host": "1.2.3.4",
            "port": 22,
            "user": "root",
            "password": "${NOT_EXPORTED_ANYWHERE}",
        }
        (project / ".rkd" / "deploy.yaml").write_text(yaml.safe_dump(config))
        monkeypatch.delenv("NOT_EXPORTED_ANYWHERE", raising=False)
        monkeypatch.setattr(vps, "getpass", lambda *a: pytest.fail("the GUI has no terminal to ask on"))

        answer = self._run(dry_run=False)

        assert answer["ok"] is False
        assert "NOT_EXPORTED_ANYWHERE" in answer["error"]

    def test_skip_backup_reaches_the_deployer(self, project, monkeypatch):
        # The SPA sends these two flags and the handler used to ignore them.
        from rocketdoo.core.deploy import vps
        from rocketdoo.core.deploy.base import DeploymentResult

        self.key.write_text("private")
        seen = {}
        original = vps.VPSDeployer.__init__

        def _init(self, target_name, config, project_path, **kwargs):
            seen["backup"] = config.get("backup")
            seen["validations"] = config.get("validations")
            seen["deploy_config"] = kwargs.get("deploy_config")
            original(self, target_name, config, project_path, **kwargs)

        monkeypatch.setattr(vps.VPSDeployer, "__init__", _init)
        monkeypatch.setattr(vps.VPSDeployer, "execute", lambda self, m: DeploymentResult(success=True, message="ok"))

        self._run(dry_run=False, skip_backup=True, skip_validation=True)

        assert seen["backup"] == {"enabled": False}
        assert seen["validations"] == {}

    def test_the_whole_yaml_reaches_the_deployer(self, project, monkeypatch):
        import yaml

        from rocketdoo.core.deploy import vps
        from rocketdoo.core.deploy.base import DeploymentResult

        self.key.write_text("private")
        yaml_config = yaml.safe_load((project / ".rkd" / "deploy.yaml").read_text())
        seen = {}
        original = vps.VPSDeployer.__init__

        def _init(self, target_name, config, project_path, **kwargs):
            seen["deploy_config"] = kwargs.get("deploy_config")
            original(self, target_name, config, project_path, **kwargs)

        monkeypatch.setattr(vps.VPSDeployer, "__init__", _init)
        monkeypatch.setattr(vps.VPSDeployer, "execute", lambda self, m: DeploymentResult(success=True, message="ok"))

        self._run(dry_run=False)

        assert seen["deploy_config"] == yaml_config

    def test_an_unknown_target_is_named(self, project):
        answer = self._run(target="nope", dry_run=True)

        assert answer["ok"] is False
        assert "nope" in answer["error"]

    def test_a_non_vps_target_says_so(self, project):
        import yaml

        config = yaml.safe_load((project / ".rkd" / "deploy.yaml").read_text())
        config["targets"]["sh"] = {"type": "odoo-sh", "odoo_sh": {"project_id": "x", "branch": "main"}}
        (project / ".rkd" / "deploy.yaml").write_text(yaml.safe_dump(config))

        answer = self._run(target="sh", dry_run=True)

        assert answer["ok"] is False
        assert "odoo-sh" in answer["error"]

    def test_a_missing_deploy_yaml_says_so(self, project):
        (project / ".rkd" / "deploy.yaml").unlink()

        answer = self._run(dry_run=True)

        assert answer["ok"] is False
        assert "deploy init" in answer["error"]


class TestTheDeployValidateEndpoint:
    """`POST /api/deploy/validate` had the exact same bug, twenty lines below
    the one #322 was about, and no test at all (#322 review).

    `ModuleScanner(base_path=...)` raised a TypeError on every single call, and
    the broad `except` turned it into a 200 the SPA renders as a red
    "Validation errors" card with an empty list -- for every project, including
    one with no errors.
    """

    @pytest.fixture
    def addons(self, tmp_path, monkeypatch):
        mod = tmp_path / "addons" / "sano"
        mod.mkdir(parents=True)
        (mod / "__init__.py").write_text("")
        # name, version, depends and data: the four fields OdooModule.validate() wants.
        (mod / "__manifest__.py").write_text("{'name': 'Sano', 'version': '1.0', 'depends': ['base'], 'data': []}")
        monkeypatch.chdir(tmp_path)
        return tmp_path

    @staticmethod
    def _validate():
        from rocketdoo.gui.api.deploy_ops import deploy_validate

        return deploy_validate(Path.cwd())

    def test_a_healthy_project_comes_back_clean(self, addons):
        answer = self._validate()

        assert "unexpected keyword argument" not in str(answer.get("error", ""))
        assert answer == {"ok": True, "errors": {}, "total": 1}

    def test_a_broken_manifest_is_named(self, addons):
        broken = addons / "addons" / "roto"
        broken.mkdir()
        (broken / "__init__.py").write_text("")
        (broken / "__manifest__.py").write_text("{'version': '1.0'}")

        answer = self._validate()

        assert answer["ok"] is False
        assert "roto" in answer["errors"]

    def test_no_addons_directory_is_not_an_error_shape(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)

        answer = self._validate()

        assert answer["total"] == 0
        assert "unexpected keyword argument" not in str(answer.get("error", ""))


def _instances(root, prod_vps=None):
    vps = {"host": "h", "user": "u", "port": 22, "auth_method": "ssh_key", "ssh_key": "~/.ssh/k"}
    environments = {
        "stage": {"type": "docker", "vps": vps, "odoo_version": "18.0"},
        "prod": {"type": "docker", "vps": prod_vps or vps, "odoo_version": "18.0"},
    }
    (root / ".rkd").mkdir(exist_ok=True)
    (root / ".rkd" / "instance.yaml").write_text(yaml.safe_dump({"environments": environments}))


class TestBuildImportCommand:
    @pytest.fixture(autouse=True)
    def _yaml(self, project_dir):
        _instances(project_dir)
        self.root = project_dir

    def _build(self, env="stage", from_env="prod", file="", dry_run=False):
        from rocketdoo.gui.api.instances import build_import_command

        return build_import_command(self.root, env, from_env, file, dry_run)

    def test_from_env(self):
        cmd, error = self._build()
        assert error == ""
        assert cmd[0] == sys.executable and cmd[-1] == "--yes"
        assert cmd[cmd.index("--from-env") + 1] == "prod" and "--dry-run" not in cmd
        assert cmd[cmd.index("--env") + 1] == "stage"

    def test_file_and_dry_run(self):
        dump = self.root / "b.dump"
        dump.write_bytes(b"PGDMP")
        cmd, error = self._build(from_env="", file=str(dump), dry_run=True)
        assert error == ""
        assert cmd[cmd.index("--file") + 1] == str(dump) and "--dry-run" in cmd and "--from-env" not in cmd

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"env": "qa"},
            {"from_env": "qa"},
            {"from_env": "stage"},
            {"from_env": ""},
            {"from_env": "", "file": "relative.sql"},
            {"from_env": "", "file": "/does/not/exist.sql"},
        ],
    )
    def test_rejections(self, kwargs, monkeypatch):
        (self.root / "relative.sql").write_text("SELECT 1;")
        monkeypatch.chdir(self.root)
        cmd, error = self._build(**kwargs)
        assert cmd is None and error

    def test_only_stage_and_prod_are_accepted_even_if_the_yaml_declares_others(self):
        data = yaml.safe_load((self.root / ".rkd" / "instance.yaml").read_text())
        data["environments"]["qa"] = data["environments"]["stage"]
        (self.root / ".rkd" / "instance.yaml").write_text(yaml.safe_dump(data))
        assert self._build(env="qa", from_env="prod")[0] is None
        assert self._build(env="stage", from_env="qa")[0] is None

    @pytest.mark.parametrize(
        "raw, expected",
        [
            (r'"C:\Users\me\Downloads\prod 1.zip"', "/mnt/c/Users/me/Downloads/prod 1.zip"),
            ("D:/backups/db.dump", "/mnt/d/backups/db.dump"),
            ("  /home/me/db.sql  ", "/home/me/db.sql"),
            ("relative.sql", "relative.sql"),
        ],
    )
    def test_local_path(self, raw, expected):
        from rocketdoo.gui.api.instances import local_path

        assert local_path(raw) == expected

    def test_a_windows_path_reaches_the_cli_as_its_wsl_path(self, monkeypatch):
        from rocketdoo.gui.api import instances

        dump = self.root / "b.dump"
        dump.write_bytes(b"PGDMP")
        monkeypatch.setattr(instances, "local_path", lambda raw: str(dump) if raw == r"C:\b.dump" else raw)
        cmd, error = self._build(from_env="", file=r"C:\b.dump")
        assert error == "" and cmd[cmd.index("--file") + 1] == str(dump)

    def test_a_missing_file_names_the_path_it_looked_for(self):
        cmd, error = self._build(from_env="", file=r"C:\nope\db.zip")
        assert cmd is None and "/mnt/c/nope/db.zip" in error

    def test_two_sources_are_rejected(self):
        dump = self.root / "b.sql"
        dump.write_text("x")
        assert self._build(file=str(dump))[0] is None

    def test_a_missing_instance_yaml(self, tmp_path_factory):
        from rocketdoo.gui.api.instances import build_import_command

        empty = tmp_path_factory.mktemp("empty")
        assert build_import_command(empty, "stage", "prod", "", False)[0] is None

    def test_a_password_variable_that_is_not_exported_names_the_variable(self, monkeypatch):
        monkeypatch.delenv("INSTANCE_PROD_PASSWORD", raising=False)
        _instances(self.root, {"host": "h", "user": "u", "auth_method": "password", "password": "${INSTANCE_PROD_PASSWORD}"})
        cmd, error = self._build(env="prod", from_env="stage")
        assert cmd is None and "INSTANCE_PROD_PASSWORD" in error and "rkd gui" in error
        monkeypatch.setenv("INSTANCE_PROD_PASSWORD", "x")
        assert self._build(env="prod", from_env="stage")[0] is not None

    def test_the_source_password_is_checked_too(self, monkeypatch):
        monkeypatch.delenv("INSTANCE_PROD_PASSWORD", raising=False)
        _instances(self.root, {"host": "h", "user": "u", "auth_method": "password", "password": "${INSTANCE_PROD_PASSWORD}"})
        assert "INSTANCE_PROD_PASSWORD" in self._build(env="stage", from_env="prod")[1]


class _Out:
    def __init__(self, chunks):
        self.chunks = list(chunks)

    async def readline(self):
        return self.chunks.pop(0) if self.chunks else b""

    async def read(self, n):
        return self.chunks.pop(0) if self.chunks else b""


class _Proc:
    def __init__(self, chunks=()):
        self.stdout = _Out(chunks)
        self.returncode = None
        self.killed = False

    async def wait(self):
        self.returncode = 0
        return 0

    def kill(self):
        self.killed = True


class TestImportWebSocket:
    def test_it_launches_detached_without_stdin(self, client, project_dir, monkeypatch):
        _instances(project_dir)
        seen = {}

        async def fake(*args, **kwargs):
            seen.update(kwargs)
            return _Proc()

        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake)

        with client.websocket_connect("/ws/instance/import-db?env=stage&from_env=prod") as ws:
            while not ws.receive_text().startswith("\x00exit:"):
                pass

        assert seen["start_new_session"] is True and seen["stdin"] == asyncio.subprocess.DEVNULL

    def test_a_failed_validation_does_not_launch(self, client, project_dir, monkeypatch):
        _instances(project_dir)

        async def fake(*args, **kwargs):
            raise AssertionError("launched")

        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake)

        with client.websocket_connect("/ws/instance/import-db?env=stage&from_env=stage") as ws:
            assert ws.receive_text().startswith("[error]")
            assert ws.receive_text() == "\x00exit:1"


class TestOneImportPerEnvironment:
    def test_a_second_import_into_the_same_environment_is_refused_until_the_first_ends(self, client, project_dir, monkeypatch):
        import threading
        import time

        _instances(project_dir)
        release = threading.Event()
        launched = []

        class _Hanging(_Proc):
            async def readline(self):
                for _ in range(300):
                    if release.is_set():
                        break
                    await asyncio.sleep(0.01)
                return b""

        async def fake(*args, **kwargs):
            proc = _Proc()
            proc.stdout = _Out([])
            proc.stdout.readline = _Hanging().readline
            launched.append(args)
            return proc

        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake)
        url = "/ws/instance/import-db?env=stage&from_env=prod"

        with client.websocket_connect(url) as first:
            time.sleep(0.1)
            with client.websocket_connect(url) as second:
                assert second.receive_text() == "[error] an operation on stage is already running"
                assert second.receive_text() == "\x00exit:1"
            assert len(launched) == 1
            with client.websocket_connect("/ws/instance/import-db?env=prod&from_env=stage") as other:
                time.sleep(0.1)
                assert len(launched) == 2
                release.set()
                while not other.receive_text().startswith("\x00exit:"):
                    pass
            while not first.receive_text().startswith("\x00exit:"):
                pass

        for _ in range(40):
            with client.websocket_connect(url) as again:
                if not again.receive_text().startswith("[error]"):
                    break
            time.sleep(0.05)
        assert len(launched) == 3


class _Socket:
    async def send_text(self, text):
        raise WebSocketDisconnect()

    async def close(self):
        pass


class TestStreamProcessDetach:
    def _run(self, monkeypatch, detach):
        from rocketdoo.gui.server import _stream_process

        proc = _Proc([b"one\n", b"two\n", b"three\n"])

        async def fake(*args, **kwargs):
            return proc

        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake)
        asyncio.run(_stream_process(_Socket(), ["x"], timeout=None, detach=detach))
        return proc

    def test_a_detached_process_is_drained_not_killed(self, monkeypatch):
        proc = self._run(monkeypatch, detach=True)
        assert proc.killed is False and proc.stdout.chunks == [] and proc.returncode == 0

    def test_without_detach_it_is_still_killed(self, monkeypatch):
        assert self._run(monkeypatch, detach=False).killed is True
