"""Health and logs of a deployed instance.

Pure, like `db_seed.py`: the scripts only read, and nothing here prints.
"""

import shlex

from . import preflight
from .db_import import data_dir, psql

_GIB_KB = 1024 * 1024
_MIN_FREE_KB = 2 * _GIB_KB
_MIN_FREE_PERCENT = 10
_LOGIN_URL = "http://127.0.0.1:8069/web/login"
_ODOO_LOG = "/var/log/odoo/odoo-server.log"
_PG_LOGS = "/var/log/postgresql/postgresql-*-main.log"
_BASE_INSTALLED = "SELECT 1 FROM ir_module_module WHERE name = 'base' AND state = 'installed'"

Check = preflight.Check


def health_script(ep: dict, domain: str) -> str:
    curl = f"curl -sf --max-time 10 -o /dev/null {_LOGIN_URL}"
    if ep["type"] == "docker":
        cd = f"cd {shlex.quote(ep['dir'])} &&"
        web, db = (
            f"$({cd} docker compose ps --status running -q {service} </dev/null | grep -q . && echo yes || echo no)"
            for service in ("web", "db")
        )
        login = f"$({cd} docker compose exec -T web {curl} </dev/null && echo yes || echo no)"
    else:
        web, db = (f"$(systemctl is-active --quiet {unit} && echo yes || echo no)" for unit in ("odoo", "postgresql"))
        login = f"$({curl} && echo yes || echo no)"
    lines = [
        "{",
        f"echo web={web}",
        f"echo db={db}",
        f"echo login={login}",
        f"echo base={psql(ep, _BASE_INSTALLED, ep['db_name'])}",
        f"echo disk=$(df -Pk {data_dir(ep)} | awk 'NR==2 {{print $4\":\"$2}}')",
    ]
    if ep["type"] == "docker" and domain:
        lines += preflight.public_url_lines(domain)
    lines += ["echo done=yes", "exit 0", "}"]
    return "\n".join(lines) + "\n"


def _disk_check(value: str) -> Check:
    free, _, total = value.partition(":")
    hint = "Free some space on the VPS: PostgreSQL stops writing when the disk is full."
    if not (free.isdigit() and total.isdigit() and int(total)):
        unmeasured = "Check `df` and, on a Docker host, the Docker root directory on the VPS."
        return preflight._check("disk space", "warn", False, "free space on the VPS could not be measured", unmeasured)
    percent = int(free) * 100 / int(total)
    return preflight._check(
        "disk space",
        "warn",
        percent >= _MIN_FREE_PERCENT and int(free) >= _MIN_FREE_KB,
        f"{int(free) / _GIB_KB:.1f} GiB free ({percent:.0f}%)",
        hint,
    )


def evaluate(ep: dict, domain: str, remote: dict) -> list[Check]:
    checks = [preflight.connection_check(remote)]
    if not checks[0]["ok"]:
        return checks
    env = ep["env"]
    down = [name for name, key in (("web", "web"), ("database", "db")) if remote.get(key) != "yes"]
    login = remote.get("login") == "yes"
    base = remote.get("base") == "1"
    logs = f"rkd instance logs --env {env}"
    checks += [
        preflight._check(
            "services",
            "block",
            not down,
            "Odoo and PostgreSQL are running" if not down else f"not running: {', '.join(down)}",
            f"See why with {logs}, or deploy again.",
        ),
        preflight._check(
            "http", "block", login, "/web/login answers" if login else "/web/login does not answer", f"Run {logs}."
        ),
        preflight._check(
            "database",
            "block",
            base,
            f"{ep['db_name']} is initialised" if base else f"{ep['db_name']} is missing or has no base module",
            f"Run rkd instance deploy --env {env} to create it.",
        ),
        _disk_check(remote.get("disk", "")),
    ]
    if ep["type"] == "docker" and domain:
        output = "".join(f"{scheme}={remote.get(scheme, '')}\n" for scheme in ("http", "https"))
        checks.append(preflight.public_url_check(domain, output, env=env))
    return checks


def run(auth: dict, vps: dict, ep: dict, *, remote_path: str, domain: str) -> list[Check]:
    """One read-only SSH session, opened only if names and path are safe to send."""
    checks = preflight.target_checks([ep["db_user"], ep["db_name"]], [remote_path])
    if preflight.blocking(checks):
        return checks
    return evaluate(ep, domain, preflight._probe(auth, vps, health_script(ep, domain), agent_forward=False))


def summary(checks: list[Check]) -> str:
    failed = [c["name"] for c in preflight.blocking(checks)]
    if "vps connection" in failed:
        return "unreachable"
    return "problems" if failed else "ok"


def logs_command(ep: dict, service: str, tail: int, follow: bool) -> str:
    tail = int(tail)
    if ep["type"] == "docker":
        name = "web" if service == "odoo" else "db"
        return f"cd {shlex.quote(ep['dir'])} && docker compose logs --tail {tail}{' -f' if follow else ''} {name}"
    command = f"sudo -n tail -n {tail}{' -F' if follow else ''}"
    if service == "odoo":
        return f"{command} {_ODOO_LOG}"
    return (
        f"log=$(ls -t {_PG_LOGS} 2>/dev/null | head -n 1); "
        f'if [ -z "$log" ]; then echo "no PostgreSQL log found" >&2; exit 1; fi; {command} "$log"'
    )
