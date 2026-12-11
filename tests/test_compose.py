"""Unit tests for core/compose.py.

These helpers were duplicated across `rkd mail`, `rkd traefik` and three GUI
endpoints before #137. Now that one implementation serves all of them, its
edge cases — no docker, no compose file, unparseable output — matter more.
"""

import subprocess

import pytest

from rocketdoo.core import compose


class TestComposePath:
    def test_finds_docker_compose_yaml(self, project_dir):
        (project_dir / "docker-compose.yaml").write_text("services: {}\n")
        assert compose.compose_path() == project_dir / "docker-compose.yaml"

    @pytest.mark.parametrize("name", compose.COMPOSE_NAMES)
    def test_recognises_every_supported_name(self, project_dir, name):
        (project_dir / name).write_text("services: {}\n")
        assert compose.compose_path() == project_dir / name

    def test_prefers_docker_compose_yaml_over_the_alternatives(self, project_dir):
        for name in compose.COMPOSE_NAMES:
            (project_dir / name).write_text("services: {}\n")
        assert compose.compose_path().name == "docker-compose.yaml"

    def test_returns_none_without_a_compose_file(self, project_dir):
        assert compose.compose_path() is None

    def test_accepts_an_explicit_base(self, tmp_path):
        (tmp_path / "compose.yml").write_text("services: {}\n")
        assert compose.compose_path(tmp_path) == tmp_path / "compose.yml"


class TestIsRunning:
    @pytest.mark.parametrize(
        "entry",
        [
            {"State": "running"},
            {"State": "Running"},
            {"Status": "Up 3 minutes"},
            {"State": "", "Status": "Up (healthy)"},
        ],
    )
    def test_running_states(self, entry):
        assert compose.is_running(entry) is True

    @pytest.mark.parametrize(
        "entry",
        [
            {"State": "exited"},
            {"Status": "Exited (0) 2 minutes ago"},
            {"State": "created"},
            {},
        ],
    )
    def test_not_running_states(self, entry):
        assert compose.is_running(entry) is False


class TestComposePs:
    @staticmethod
    def _result(stdout="", returncode=0, stderr=""):
        return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)

    def _patch(self, monkeypatch, result):
        def _run(*a, **kw):
            if isinstance(result, Exception):
                raise result
            return result

        monkeypatch.setattr(compose.subprocess, "run", _run)

    def test_parses_newline_delimited_objects(self, monkeypatch):
        self._patch(monkeypatch, self._result('{"Name":"web"}\n{"Name":"db"}\n'))
        assert [c["Name"] for c in compose.compose_ps()] == ["web", "db"]

    def test_parses_a_json_array(self, monkeypatch):
        """Some Compose versions emit an array rather than NDJSON."""
        self._patch(monkeypatch, self._result('[{"Name":"web"},{"Name":"db"}]'))
        assert [c["Name"] for c in compose.compose_ps()] == ["web", "db"]

    def test_skips_unparseable_lines(self, monkeypatch):
        self._patch(monkeypatch, self._result('{"Name":"web"}\nnot json\n{"Name":"db"}\n'))
        assert len(compose.compose_ps()) == 2

    def test_empty_output_yields_no_containers(self, monkeypatch):
        self._patch(monkeypatch, self._result(""))
        assert compose.compose_ps() == []

    def test_failure_yields_no_containers(self, monkeypatch):
        self._patch(monkeypatch, self._result("", returncode=1, stderr="no configuration file"))
        assert compose.compose_ps() == []

    def test_missing_docker_yields_no_containers(self, monkeypatch):
        self._patch(monkeypatch, FileNotFoundError("docker"))
        assert compose.compose_ps() == []

    def test_timeout_yields_no_containers(self, monkeypatch):
        self._patch(monkeypatch, subprocess.TimeoutExpired(cmd="docker", timeout=1))
        assert compose.compose_ps() == []


class TestComposePsResult:
    """The variant that reports *why* it came back empty, for the GUI."""

    def _patch(self, monkeypatch, result):
        def _run(*a, **kw):
            if isinstance(result, Exception):
                raise result
            return result

        monkeypatch.setattr(compose.subprocess, "run", _run)

    def test_success_reports_no_error(self, monkeypatch):
        self._patch(
            monkeypatch,
            subprocess.CompletedProcess([], 0, '{"Name":"web"}\n', ""),
        )
        containers, error = compose.compose_ps_result()
        assert len(containers) == 1
        assert error == ""

    def test_reports_the_compose_error(self, monkeypatch):
        self._patch(
            monkeypatch,
            subprocess.CompletedProcess([], 1, "", "no configuration file provided"),
        )
        containers, error = compose.compose_ps_result()
        assert containers == []
        assert "no configuration file" in error

    def test_reports_a_missing_docker_binary(self, monkeypatch):
        self._patch(monkeypatch, FileNotFoundError("docker"))
        assert compose.compose_ps_result() == ([], "docker not found")


class TestComposeLs:
    """`compose ls` is the host-wide inventory #205 uses to find taken project names."""

    def _patch(self, monkeypatch, result):
        def _run(*a, **kw):
            if isinstance(result, Exception):
                raise result
            return result

        monkeypatch.setattr(compose.subprocess, "run", _run)

    def test_array_and_ndjson_give_the_same_list(self, monkeypatch):
        """Compose has shipped both shapes; parsing only one silently hides
        every project on hosts running the other.
        """
        self._patch(monkeypatch, subprocess.CompletedProcess([], 0, '[{"Name":"a"},{"Name":"b"}]', ""))
        from_array = compose.compose_ls("--all")
        self._patch(monkeypatch, subprocess.CompletedProcess([], 0, '{"Name":"a"}\n{"Name":"b"}\n', ""))
        from_ndjson = compose.compose_ls("--all")

        assert from_array == from_ndjson == ([{"Name": "a"}, {"Name": "b"}], "")

    def test_missing_docker_reports_why(self, monkeypatch):
        self._patch(monkeypatch, FileNotFoundError("docker"))
        assert compose.compose_ls() == ([], "docker not found")

    def test_a_failing_command_reports_its_stderr(self, monkeypatch):
        """An empty list with no reason would read as "no projects"."""
        self._patch(monkeypatch, subprocess.CompletedProcess([], 1, "", "daemon down"))
        assert compose.compose_ls() == ([], "daemon down")

    def test_entries_that_are_not_objects_are_dropped(self, monkeypatch):
        self._patch(monkeypatch, subprocess.CompletedProcess([], 0, '["x", {"Name":"a"}, 3]', ""))
        assert compose.compose_ls() == ([{"Name": "a"}], "")


class TestRunCompose:
    def test_returns_the_exit_code(self, monkeypatch):
        monkeypatch.setattr(compose.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess([], 7))
        assert compose.run_compose("up", "-d") == 7

    def test_passes_the_arguments_through(self, monkeypatch):
        seen = {}

        def _run(cmd, **kw):
            seen["cmd"] = cmd
            return subprocess.CompletedProcess([], 0)

        monkeypatch.setattr(compose.subprocess, "run", _run)
        compose.run_compose("restart", "web")
        assert seen["cmd"] == ["docker", "compose", "restart", "web"]

    def test_a_plain_call_returns_a_non_zero_exit_instead_of_raising(self, monkeypatch):
        """The six commands that never opt into check must keep reporting a
        failed compose run as an exit code, not as a traceback.
        """
        monkeypatch.setattr(compose.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 3))
        assert compose.run_compose("down") == 3

    def test_check_true_raises_on_a_non_zero_exit(self, monkeypatch):
        def _run(cmd, **kw):
            if kw.get("check"):
                raise subprocess.CalledProcessError(1, cmd)
            return subprocess.CompletedProcess(cmd, 1)

        monkeypatch.setattr(compose.subprocess, "run", _run)
        with pytest.raises(subprocess.CalledProcessError):
            compose.run_compose("up", "-d", "--build", check=True)

    def test_the_default_timeout_is_sixty_seconds(self, monkeypatch):
        seen = {}

        def _run(cmd, **kw):
            seen.update(kw)
            return subprocess.CompletedProcess(cmd, 0)

        monkeypatch.setattr(compose.subprocess, "run", _run)
        compose.run_compose("restart")
        assert seen["timeout"] == 60

    def test_timeout_none_reaches_subprocess(self, monkeypatch):
        seen = {}

        def _run(cmd, **kw):
            seen.update(kw)
            return subprocess.CompletedProcess(cmd, 0)

        monkeypatch.setattr(compose.subprocess, "run", _run)
        compose.run_compose("up", "-d", timeout=None)
        assert "timeout" in seen and seen["timeout"] is None

    def test_a_timeout_returns_124_and_logs_a_warning(self, monkeypatch, caplog):
        def _run(cmd, **kw):
            raise subprocess.TimeoutExpired(cmd, 60)

        monkeypatch.setattr(compose.subprocess, "run", _run)
        with caplog.at_level("WARNING", logger=compose.__name__):
            assert compose.run_compose("up", "-d") == compose.TIMEOUT_EXIT == 124
        assert any(r.levelname == "WARNING" and "docker compose up" in r.getMessage() for r in caplog.records)

    def test_a_timeout_with_check_raises_called_process_error(self, monkeypatch):
        def _run(cmd, **kw):
            raise subprocess.TimeoutExpired(cmd, 60)

        monkeypatch.setattr(compose.subprocess, "run", _run)
        with pytest.raises(subprocess.CalledProcessError) as exc:
            compose.run_compose("up", check=True)
        assert exc.value.returncode == 124


class TestRunComposeResult:
    def _patch(self, monkeypatch, result):
        def _run(*a, **kw):
            if isinstance(result, Exception):
                raise result
            return result

        monkeypatch.setattr(compose.subprocess, "run", _run)

    def test_success_reports_ok_and_stripped_output(self, monkeypatch):
        self._patch(monkeypatch, subprocess.CompletedProcess([], 0, " out \n", " err \n"))
        assert compose.run_compose_result("up", "-d") == {"ok": True, "stdout": "out", "stderr": "err"}

    def test_a_non_zero_exit_is_not_ok(self, monkeypatch):
        self._patch(monkeypatch, subprocess.CompletedProcess([], 1, "", "boom"))
        result = compose.run_compose_result("up", "-d")
        assert result["ok"] is False
        assert result["stderr"] == "boom"

    def test_missing_docker_reports_the_known_message(self, monkeypatch):
        self._patch(monkeypatch, FileNotFoundError("docker"))
        assert compose.run_compose_result() == {"ok": False, "stdout": "", "stderr": "docker not found"}

    def test_timeout_reports_the_known_message(self, monkeypatch):
        self._patch(monkeypatch, subprocess.TimeoutExpired(cmd="docker", timeout=1))
        assert compose.run_compose_result() == {"ok": False, "stdout": "", "stderr": "command timed out"}

    def test_a_generic_failure_reports_its_message(self, monkeypatch):
        self._patch(monkeypatch, RuntimeError("boom"))
        assert compose.run_compose_result() == {"ok": False, "stdout": "", "stderr": "boom"}

    def test_passes_the_arguments_and_timeout_through(self, monkeypatch):
        seen = {}

        def _run(cmd, **kw):
            seen["cmd"] = cmd
            seen["timeout"] = kw.get("timeout")
            return subprocess.CompletedProcess([], 0, "", "")

        monkeypatch.setattr(compose.subprocess, "run", _run)
        compose.run_compose_result("build", timeout=300)
        assert seen["cmd"] == ["docker", "compose", "build"]
        assert seen["timeout"] == 300


class TestDockerAvailable:
    def test_true_when_the_binary_is_on_path(self, monkeypatch):
        monkeypatch.setattr(compose.shutil, "which", lambda name: "/usr/bin/docker")
        assert compose.docker_available() is True

    def test_false_when_it_is_not(self, monkeypatch):
        monkeypatch.setattr(compose.shutil, "which", lambda name: None)
        assert compose.docker_available() is False


class TestContainerRunning:
    def test_true_when_the_service_is_up(self, monkeypatch):
        monkeypatch.setattr(compose, "compose_ps", lambda *a, **kw: [{"State": "running"}])
        assert compose.container_running("mailpit") is True

    def test_false_when_the_service_is_stopped(self, monkeypatch):
        monkeypatch.setattr(compose, "compose_ps", lambda *a, **kw: [{"State": "exited"}])
        assert compose.container_running("mailpit") is False

    def test_false_when_the_service_is_absent(self, monkeypatch):
        monkeypatch.setattr(compose, "compose_ps", lambda *a, **kw: [])
        assert compose.container_running("mailpit") is False
