"""`health.py`: the read-only probe and the log commands of a deployed instance (#404)."""

import re
import subprocess

import pytest

from rocketdoo.core.instance import health, preflight

DOCKER = {"env": "prod", "type": "docker", "db_user": "odoo_prod", "db_name": "odoo_prod", "dir": "/opt/odoo-prod/prod"}
NATIVE = {**DOCKER, "type": "native", "dir": ""}
GIB = 1024 * 1024
GOOD = {"reachable": "yes", "web": "yes", "db": "yes", "login": "yes", "base": "1", "disk": f"{50 * GIB}:{100 * GIB}"}


def _by_name(checks):
    return {c["name"]: c for c in checks}


@pytest.mark.parametrize(("ep", "domain"), [(DOCKER, "erp.example.com"), (DOCKER, ""), (NATIVE, "erp.example.com")])
def test_the_script_is_braced_valid_and_only_reads(ep, domain):
    script = health.health_script(ep, domain)

    assert script.startswith("{\n") and script.endswith("exit 0\n}\n")
    subprocess.run(["bash", "-n"], input=script, text=True, check=True)
    for forbidden in (" up", " run ", " stop", "restart"):
        assert not re.search(rf"(compose|systemctl){forbidden}", script)
    for line in script.splitlines():
        for command in re.findall(r"docker compose .*?(?=docker compose|$)", line):
            assert "</dev/null" in command
    assert ("https=" in script or "for scheme in http https" in script) == (ep["type"] == "docker" and bool(domain))


def _execute(tmp_path, ep, stubs):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in stubs.items():
        (bin_dir / name).write_text(f"#!/bin/sh\n{body}\n")
        (bin_dir / name).chmod(0o755)
    result = subprocess.run(
        ["bash", "-s"],
        input=health.health_script(ep, ""),
        text=True,
        capture_output=True,
        env={"PATH": f"{bin_dir}:/usr/bin:/bin"},
        check=True,
    )
    return {"reachable": "yes", **preflight._parse(result.stdout)}


def test_a_healthy_docker_instance_run_against_fake_binaries(tmp_path):
    compose = tmp_path / "prod"
    compose.mkdir()
    remote = _execute(
        tmp_path,
        {**DOCKER, "dir": str(compose)},
        {
            "docker": 'case "$*" in\n  info*) echo /;;\n  *" ps "*) echo abc123;;\n  *psql*) echo 1;;\nesac',
            "df": "echo header; echo '/dev/x 100000000 1 90000000 1% /'",
        },
    )

    assert remote["disk"] == "90000000:100000000"
    assert health.summary(health.evaluate(DOCKER, "", remote)) == "ok"


def test_a_stopped_native_instance_run_against_fake_binaries(tmp_path):
    remote = _execute(tmp_path, NATIVE, {"systemctl": "exit 3", "curl": "exit 7", "sudo": "exit 1"})

    checks = _by_name(health.evaluate(NATIVE, "", remote))

    assert [checks[n]["ok"] for n in ("services", "http", "database")] == [False, False, False]
    assert health.summary(list(checks.values())) == "problems"


def test_an_unreachable_vps_stops_at_the_connection():
    checks = health.evaluate(DOCKER, "", {"reachable": "no", "kind": "timeout", "error": "no answer"})

    assert [c["name"] for c in checks] == ["vps connection"]
    assert health.summary(checks) == "unreachable"


@pytest.mark.parametrize(
    ("disk", "ok"),
    [
        (f"{9 * GIB}:{100 * GIB}", False),
        (f"{10 * GIB}:{100 * GIB}", True),
        (f"{19 * GIB // 10}:{10 * GIB}", False),
        (f"{2 * GIB}:{10 * GIB}", True),
        ("", False),
    ],
)
def test_the_disk_thresholds_only_warn(disk, ok):
    check = _by_name(health.evaluate(DOCKER, "", {**GOOD, "disk": disk}))["disk space"]

    assert (check["level"], check["ok"]) == ("warn", ok)


def test_the_public_url_is_checked_only_for_docker_with_a_domain():
    remote = {**GOOD, "http": "301:0", "https": "000:35"}

    assert not _by_name(health.evaluate(DOCKER, "erp.example.com", remote))["public url"]["ok"]
    assert "public url" not in _by_name(health.evaluate(NATIVE, "erp.example.com", remote))
    assert "public url" not in _by_name(health.evaluate(DOCKER, "", remote))


@pytest.mark.parametrize(
    ("ep", "remote_path"),
    [
        ({**DOCKER, "db_name": "bad-name"}, "/opt/odoo-prod"),
        ({**DOCKER, "db_user": "a b"}, "/opt/odoo-prod"),
        (DOCKER, "/opt/x; rm -rf /"),
        (DOCKER, "relative"),
    ],
)
def test_unsafe_names_or_paths_open_no_session(monkeypatch, ep, remote_path):
    monkeypatch.setattr(preflight.subprocess, "run", lambda *a, **k: pytest.fail("connected"))

    checks = health.run({}, {}, ep, remote_path=remote_path, domain="")

    assert preflight.blocking(checks)


@pytest.mark.parametrize(
    ("ep", "service", "follow", "expected"),
    [
        (DOCKER, "odoo", False, "cd /opt/odoo-prod/prod && docker compose logs --tail 5 web"),
        (DOCKER, "odoo", True, "cd /opt/odoo-prod/prod && docker compose logs --tail 5 -f web"),
        (DOCKER, "db", False, "cd /opt/odoo-prod/prod && docker compose logs --tail 5 db"),
        (DOCKER, "db", True, "cd /opt/odoo-prod/prod && docker compose logs --tail 5 -f db"),
        (NATIVE, "odoo", False, "sudo -n tail -n 5 /var/log/odoo/odoo-server.log"),
        (NATIVE, "odoo", True, "sudo -n tail -n 5 -F /var/log/odoo/odoo-server.log"),
        (NATIVE, "db", False, 'sudo -n tail -n 5 "$log"'),
        (NATIVE, "db", True, 'sudo -n tail -n 5 -F "$log"'),
    ],
)
def test_logs_command(ep, service, follow, expected):
    command = health.logs_command(ep, service, 5, follow)

    assert command.endswith(expected)
    subprocess.run(["bash", "-n"], input=command, text=True, check=True)


def test_logs_command_quotes_the_directory():
    command = health.logs_command({**DOCKER, "dir": "/a b;c"}, "odoo", 5, False)

    assert command.startswith("cd '/a b;c' && ")


def test_an_unmeasured_disk_does_not_ask_to_free_space():
    check = health._disk_check("")

    assert not check["ok"]
    assert "Free some space" not in check["hint"]
    assert "Docker root" in check["hint"]
