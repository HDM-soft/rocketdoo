"""Tests for the core/mailpit.py contract that test_mail_cli.py does not cover:
the public read functions added for the GUI (is_enabled/status) and the
callback equivalence required of every core/ action function (CA3).
"""

import pytest

from rocketdoo.core.mailpit import MailpitError, disable, enable, is_enabled, status
from rocketdoo.core.service import ServiceError


def _scaffolded_project(tmp_path):
    tmp_path.mkdir(exist_ok=True)
    compose = tmp_path / "docker-compose.yaml"
    # The shape templates/docker-compose.yaml.jinja actually emits: the block
    # commented out, with its two published ports. The old fixture wrote it
    # already uncommented and with no `ports:`, so `enable()` here always took
    # the already-enabled early return and the port assertions pinned
    # `None`/`None` as if that were the normal case (#234).
    compose.write_text(
        "  # rkd:mailpit\n"
        "  #mailpit:\n"
        "  #  image: axllent/mailpit:latest\n"
        "  #  container_name: demo-mailpit\n"
        "  #  ports:\n"
        '  #    - "1025:1025"\n'
        '  #    - "8025:8025"\n'
        "  # /rkd:mailpit\n"
    )
    conf_dir = tmp_path / "config"
    conf_dir.mkdir()
    (conf_dir / "odoo.conf").write_text("[options]\n; smtp_server = localhost\n; smtp_port = 25\n; smtp_ssl = False\n")
    return tmp_path


def _patch_externals(monkeypatch, db_names=("dev",)):
    import rocketdoo.core.mailpit as mailpit

    monkeypatch.setattr(mailpit, "run_compose", lambda *a, **k: 0)
    monkeypatch.setattr(mailpit, "container_running", lambda *a, **k: False)
    monkeypatch.setattr(mailpit, "databases_result", lambda *a, **k: (list(db_names), ""))
    monkeypatch.setattr(mailpit, "enable_mailpit_server", lambda *a, **k: "")
    monkeypatch.setattr(mailpit, "disable_mailpit_server", lambda *a, **k: (1, ""))
    # Without these the port choice reads the real host and these tests say
    # different things on different machines -- 8028 here, 8025 on a quiet one.
    monkeypatch.setattr(mailpit, "is_port_in_use", lambda port: False)
    monkeypatch.setattr(mailpit, "collect_declared_ports", lambda **_k: {})


class TestMailpitErrorIsAServiceError:
    def test_inherits_message_and_hint(self):
        exc = MailpitError("no compose", "run rkd init")
        assert isinstance(exc, ServiceError)
        assert str(exc) == "no compose"
        assert exc.hint == "run rkd init"


class TestCallbackEquivalence:
    """CA3: on_progress=None and a callback must produce the same report and files."""

    def test_enable_is_equivalent_with_and_without_a_callback(self, tmp_path, monkeypatch):
        _patch_externals(monkeypatch)
        silent_root = _scaffolded_project(tmp_path / "silent")
        loud_root = _scaffolded_project(tmp_path / "loud")

        messages = []
        silent_report = enable(silent_root)
        loud_report = enable(loud_root, on_progress=lambda message, level="info": messages.append((message, level)))

        assert silent_report == loud_report
        assert (silent_root / "docker-compose.yaml").read_text() == (loud_root / "docker-compose.yaml").read_text()
        assert (silent_root / "config" / "odoo.conf").read_text() == (loud_root / "config" / "odoo.conf").read_text()

    def test_disable_is_equivalent_with_and_without_a_callback(self, tmp_path, monkeypatch):
        _patch_externals(monkeypatch)
        silent_root = _scaffolded_project(tmp_path / "silent")
        loud_root = _scaffolded_project(tmp_path / "loud")
        enable(silent_root)
        enable(loud_root)

        silent_report = disable(silent_root)
        loud_report = disable(loud_root, on_progress=lambda message, level="info": None)

        assert silent_report == loud_report
        assert (silent_root / "docker-compose.yaml").read_text() == (loud_root / "docker-compose.yaml").read_text()


class TestIsEnabledAndStatus:
    def test_is_enabled_false_without_a_compose_file(self, tmp_path):
        assert is_enabled(tmp_path) is False

    def test_is_enabled_true_after_enable(self, tmp_path, monkeypatch):
        _patch_externals(monkeypatch)
        root = _scaffolded_project(tmp_path)
        enable(root)
        assert is_enabled(root) is True

    def test_status_reports_enabled_and_running(self, tmp_path, monkeypatch):
        _patch_externals(monkeypatch)
        root = _scaffolded_project(tmp_path)
        enable(root)
        # The ports the template publishes, read back from the file. They were
        # pinned as None while the fixture wrote a block with no `ports:`.
        assert status(root) == {"enabled": True, "running": False, "smtp_port": 1025, "web_port": 8025}


class TestTheDatabaseIsResolvedFromProjectRoot:
    """RF1.1 all the way down to psql.

    `enable(project_root=X)` toggles X's compose and runs compose with
    `cwd=X`, but the ir.mail_server write goes through core/odoo_db, which
    falls back to `Path.cwd()` when nobody hands it the project's compose
    data. Left unthreaded, `rkd mail off` on one project archives the record
    of whichever project the process happens to be standing in -- the exact
    bug RF4.5 removed from `_get_db_container_name`.
    """

    def _two_projects(self, tmp_path, monkeypatch):
        import rocketdoo.core.mailpit as mailpit

        target = _scaffolded_project(tmp_path / "target")
        (target / "docker-compose.yaml").write_text(
            "services:\n  db:\n    container_name: db-target\n# rkd:mailpit\n  mailpit:\n    image: x\n# /rkd:mailpit\n"
        )
        elsewhere = _scaffolded_project(tmp_path / "elsewhere")
        (elsewhere / "docker-compose.yaml").write_text("services:\n  db:\n    container_name: db-elsewhere\n")
        monkeypatch.chdir(elsewhere)

        seen = []
        _patch_externals(monkeypatch)
        monkeypatch.setattr(
            mailpit, "databases_result", lambda compose_data=None, *a: (seen.append(compose_data), (["dev"], ""))[1]
        )
        return mailpit, target, seen

    def _container_in(self, compose_data):
        return (compose_data or {}).get("services", {}).get("db", {}).get("container_name")

    def test_enable_reads_the_target_projects_compose(self, tmp_path, monkeypatch):
        mailpit, target, seen = self._two_projects(tmp_path, monkeypatch)

        mailpit.enable(target)

        assert self._container_in(seen[0]) == "db-target"

    def test_disable_reads_the_target_projects_compose(self, tmp_path, monkeypatch):
        mailpit, target, seen = self._two_projects(tmp_path, monkeypatch)
        mailpit.enable(target)
        seen.clear()

        mailpit.disable(target)

        assert self._container_in(seen[0]) == "db-target"


class TestComposeTimeouts:
    def _recorder(self, monkeypatch, restart_rc=0):
        import rocketdoo.core.mailpit as mailpit

        _patch_externals(monkeypatch)
        calls = []

        def fake_run_compose(*args, **kwargs):
            calls.append((args, kwargs))
            return restart_rc if args[0] == "restart" else 0

        monkeypatch.setattr(mailpit, "run_compose", fake_run_compose)
        monkeypatch.setattr(mailpit, "container_running", lambda *a, **k: True)
        return calls

    def test_up_has_no_timeout_and_the_rest_keep_the_default(self, tmp_path, monkeypatch):
        calls = self._recorder(monkeypatch)
        project = _scaffolded_project(tmp_path)

        enable(project)
        disable(project)

        for args, kwargs in calls:
            if args[0] == "up":
                assert "timeout" in kwargs and kwargs["timeout"] is None
            else:
                assert args[0] in ("restart", "stop", "rm")
                assert "timeout" not in kwargs

    def test_a_timed_out_restart_is_not_reported_as_restarted(self, tmp_path, monkeypatch):
        self._recorder(monkeypatch, restart_rc=124)
        project = _scaffolded_project(tmp_path)

        assert enable(project)["restarted"] is False
        assert disable(project)["restarted"] is False

    def test_a_successful_restart_is_reported(self, tmp_path, monkeypatch):
        self._recorder(monkeypatch)
        project = _scaffolded_project(tmp_path)

        assert enable(project)["restarted"] is True


class TestMailServerReport:
    ROW = {"id": 1, "name": "Mailpit (rkd)", "sequence": 1, "smtp_host": "mailpit", "active": True}

    def report(self, monkeypatch, tmp_path, *, databases=(["dev"], ""), servers=None, db=None):
        import rocketdoo.core.mailpit as mailpit

        monkeypatch.setattr(mailpit, "databases_result", lambda *a, **k: databases)
        seen = []

        def fake(target, compose_data=None):
            seen.append((target, compose_data))
            return servers if servers is not None else ([], "")

        monkeypatch.setattr(mailpit, "mail_servers", fake)
        return mailpit.mail_server_report(tmp_path, db), seen

    def test_no_database_is_an_error_not_an_exception(self, monkeypatch, tmp_path):
        report, seen = self.report(monkeypatch, tmp_path, databases=([], "no database container configured"))
        assert report["db"] is None and report["db_error"] == "no database container configured"
        assert report["mail_server"] is None and seen == []

    def test_two_databases_without_one_chosen_asks_for_it(self, monkeypatch, tmp_path):
        report, _ = self.report(monkeypatch, tmp_path, databases=(["a", "b"], ""))
        assert "re-run with --db" in report["db_error"] and report["db"] is None

    def test_an_unknown_database_is_an_error(self, monkeypatch, tmp_path):
        report, _ = self.report(monkeypatch, tmp_path, databases=(["a", "b"], ""), db="c")
        assert "'c' not found" in report["db_error"]

    def test_the_chosen_database_is_the_one_queried(self, monkeypatch, tmp_path):
        report, seen = self.report(monkeypatch, tmp_path, databases=(["a", "b"], ""), db="b", servers=([self.ROW], ""))
        assert report["db"] == "b" and seen[0][0] == "b"

    @pytest.mark.parametrize(
        ("rows", "expected"),
        [
            ([{**ROW, "active": True}], "active"),
            ([{**ROW, "active": False}], "archived"),
            ([], "missing"),
        ],
    )
    def test_the_state_of_the_rocketdoo_row(self, monkeypatch, tmp_path, rows, expected):
        report, _ = self.report(monkeypatch, tmp_path, servers=(rows, ""))
        assert report["mail_server"] == expected and report["db_error"] == ""

    def test_an_active_server_that_may_win_on_sequence_is_outranking(self, monkeypatch, tmp_path):
        other = {"id": 2, "name": "Prod", "sequence": 1, "smtp_host": "smtp.x", "active": True}
        report, _ = self.report(monkeypatch, tmp_path, servers=([self.ROW, other], ""))
        assert report["outranking"] == ["Prod"] and report["other_servers"] == [{"name": "Prod", "sequence": 1}]

    def test_a_server_with_a_higher_sequence_is_only_listed(self, monkeypatch, tmp_path):
        other = {"id": 2, "name": "Prod", "sequence": 10, "smtp_host": "smtp.x", "active": True}
        report, _ = self.report(monkeypatch, tmp_path, servers=([self.ROW, other], ""))
        assert report["outranking"] == [] and report["other_servers"] == [{"name": "Prod", "sequence": 10}]

    def test_an_inactive_server_is_ignored(self, monkeypatch, tmp_path):
        other = {"id": 2, "name": "Prod", "sequence": 1, "smtp_host": "smtp.x", "active": False}
        report, _ = self.report(monkeypatch, tmp_path, servers=([self.ROW, other], ""))
        assert report["other_servers"] == [] and report["outranking"] == []

    def test_a_failed_query_keeps_the_database_and_reports_why(self, monkeypatch, tmp_path):
        report, _ = self.report(monkeypatch, tmp_path, servers=([], "permission denied"))
        assert report["db"] == "dev" and report["db_error"] == "permission denied" and report["mail_server"] is None
