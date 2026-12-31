"""project_summary: what a project card shows, from one compose call and the files on disk."""

import json

import pytest

from rocketdoo.core import status
from rocketdoo.init_project import init_from_profile
from rocketdoo.scaffold import scaffold_project

RUNNING = {"Service": "web", "State": "running"}
STOPPED = {"Service": "db", "State": "exited"}


@pytest.fixture
def project(project_dir):
    scaffold_project()
    init_from_profile("odoo18-ce", project_name="demo-project")
    return project_dir


@pytest.fixture
def compose(monkeypatch):
    calls = []
    result = {"value": ([], "")}

    def fake(*args, **kw):
        calls.append((args, kw))
        return result["value"]

    monkeypatch.setattr(status, "compose_ps_result", fake)
    monkeypatch.setattr(status, "docker_available", lambda: True)
    fake.calls = calls
    fake.result = result
    return fake


def test_docker_down_reports_the_reason_and_zero_containers(project, compose):
    compose.result["value"] = ([], "daemon down")
    summary = status.project_summary(project)
    assert summary["docker_error"] == "daemon down"
    assert summary["containers"] == 0
    assert summary["services"] == []
    assert summary["name"] == "demo-project"
    assert summary["odoo_version"]


def test_docker_missing_does_not_call_compose(project, compose, monkeypatch):
    monkeypatch.setattr(status, "docker_available", lambda: False)
    summary = status.project_summary(project)
    assert summary["docker_error"] == "docker not available"
    assert compose.calls == []


def test_mixed_containers(project, compose):
    compose.result["value"] = ([RUNNING, STOPPED], "")
    summary = status.project_summary(project)
    assert summary["containers"] == 2
    assert summary["running"] == 1
    assert summary["odoo_up"] is True
    assert summary["docker_error"] == ""
    assert {"name": "web", "running": True} in summary["services"]
    assert {"name": "db", "running": False} in summary["services"]


def test_odoo_down_when_web_is_not_running(project, compose):
    compose.result["value"] = ([{"Service": "db", "State": "running"}], "")
    assert status.project_summary(project)["odoo_up"] is False


def test_single_compose_call_with_all_and_timeout(project, compose):
    status.project_summary(project, timeout=3)
    assert len(compose.calls) == 1
    args, kw = compose.calls[0]
    assert args == ("--all",)
    assert kw["timeout"] == 3
    assert kw["cwd"] == project


def test_last_deployment_and_configured_flags(project, compose):
    summary = status.project_summary(project)
    assert summary["last_deployment"] is None
    assert summary["has_instances"] is False
    assert summary["has_deploy"] is False
    (project / ".rkd").mkdir()
    (project / ".rkd" / "history.jsonl").write_text(
        json.dumps({"kind": "modules", "target": "prod", "outcome": "success"}) + "\n"
    )
    (project / ".rkd" / "instance.yaml").write_text("")
    (project / ".rkd" / "deploy.yaml").write_text("")
    summary = status.project_summary(project)
    assert summary["last_deployment"]["target"] == "prod"
    assert summary["has_instances"] is True
    assert summary["has_deploy"] is True


def test_a_later_backup_is_not_the_last_deployment(project, compose):
    (project / ".rkd").mkdir()
    lines = [
        {"kind": "instance", "target": "prod", "outcome": "success"},
        {"kind": "backup", "target": "prod", "outcome": "failed"},
    ]
    (project / ".rkd" / "history.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines))

    assert status.project_summary(project)["last_deployment"]["kind"] == "instance"


def test_mailpit_and_traefik_flags(project, compose):
    summary = status.project_summary(project)
    assert summary["mailpit"] is False
    assert summary["traefik"] is False
    (project / "docker-compose.override.yml").write_text("services: {}\n")
    assert status.project_summary(project)["traefik"] is True


def test_nothing_sensitive_leaves_the_summary(project, compose):
    summary = status.project_summary(project)
    assert "admin_passwd" not in summary
    assert "ssh_key" not in summary
