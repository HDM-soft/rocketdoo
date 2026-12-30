"""What a deploy needs from this machine and from the VPS, asked before it starts.

`local_facts()` and `remote_facts()` only gather; `evaluate()` turns the facts
into checks. A check at level "block" means the deploy cannot work; one at
"warn" means it can, with a caveat the operator should hear.
"""

import os
import re
import shlex
import subprocess
from pathlib import Path

import yaml

from rocketdoo.core.gitman_config import gitman_has_scripts, gitman_repos
from rocketdoo.core.models.instance import uses_legacy_shape
from rocketdoo.core.odoo_db import database_bytes, databases_result, filestore_bytes, pg_major_version
from rocketdoo.core.project_info import read_docker_compose
from rocketdoo.core.ssh_manager import resolve_key_path

from .config_manager import (
    DEBIAN_PG_SHARED_BUFFERS,
    DEFAULT_GITMAN_FILE,
    PG_PROFILES,
    REMOTE_PATH_HINT,
    InstanceConfigManager,
    invalid_identifiers,
    invalid_remote_path,
    major_version,
    resources_for,
)
from .enterprise import REPO as ENTERPRISE_REPO
from .ssh_utils import build_ssh_cmd

Check = dict

_REMOTE_TIMEOUT = 90
# `du` over a large filestore is the slow part of the session before a backup or an import.
_MEASURE_TIMEOUT = 600
_MIN_FREE_KB = 5 * 1024 * 1024
_MIB = 1024 * 1024
_GIT_PROBE_SECONDS = 30
INSTALL_SCRIPT = "install_dependencies.sh"
_TRAEFIK_NETWORK = "traefik-public"
_SENTINEL = "done"
_MIN_ADMIN_PASSWORD_LENGTH = 8
_WEAK_ADMIN_PASSWORDS = frozenset({"admin", "password", "odoo", "12345678", "changeme", "admin123", "admin1234"})


def _agent_has_keys() -> bool:
    try:
        return subprocess.run(["ssh-add", "-l"], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _remote_path(cfg: dict) -> str:
    return cfg.get("remote_path", "/")


def gitman_file(cfg: dict) -> str:
    return cfg.get("gitman_config") or DEFAULT_GITMAN_FILE


def local_facts(project_root: Path, cfg: dict, *, env: str) -> dict:
    root = Path(project_root)
    vps = cfg.get("vps", {})
    use_gitman = bool(cfg.get("use_gitman"))
    key = vps.get("ssh_key", "~/.ssh/id_rsa") if vps.get("auth_method", "ssh_key") == "ssh_key" else None
    facts = {
        "enterprise_dir": (root / "enterprise").is_dir(),
        "gitman_file": (root / gitman_file(cfg)).is_file(),
        "gitman_urls": list(dict.fromkeys(gitman_repos(root / gitman_file(cfg)))) if use_gitman else [],
        "gitman_scripts": use_gitman and gitman_has_scripts(root / gitman_file(cfg)),
        "install_script": (root / INSTALL_SCRIPT).is_file(),
        "agent_has_keys": _agent_has_keys(),
        "ssh_auth_sock": bool(os.environ.get("SSH_AUTH_SOCK")),
        "build_needs_ssh": build_needs_ssh(root, cfg),
        "key_file": None if key is None else os.path.exists(resolve_key_path(key)),
        "invalid_identifiers": invalid_identifiers(cfg.get("db_user", ""), cfg.get("db_name", "")),
        "invalid_remote_path": cfg.get("remote_path", "") if invalid_remote_path(cfg.get("remote_path", "")) else "",
        "native_host_clash": _sibling_native_hosts(root, env, cfg),
        "weak_admin_password": env == "prod" and _weak_password(str(cfg.get("admin_passwd") or "")),
        "legacy_config": _legacy_config(root),
    }
    if cfg.get("seed_database"):
        facts.update(_seed_facts(root, cfg["seed_database"]))
    return facts


def _sibling_native_hosts(root: Path, env: str, cfg: dict) -> list[str]:
    """Other native environments of this project that deploy to the same server.

    The native path has no per-environment paths: `/opt/odoo/extra-addons` (the
    default `remote_path`, with no environment in it, unlike Docker's
    `/opt/odoo-{env}`), `/etc/odoo/odoo.conf`, the single `odoo` unit,
    `/opt/odoo/enterprise`, `/opt/odoo/gitman` and port 8069 are shared. A
    second native deploy to the same server rewrites the first one's conf,
    points its service at another database and rsyncs `--delete` over its
    addons, and reports success doing it (#319).

    The file is read through InstanceConfigManager, the same loader the deploy
    uses, and not with a bare safe_load: that normalises `vps: ` with no value
    (which the deploy accepts and a raw read turns into an AttributeError), the
    bare environment map with no `environments:` wrapper, and the flat
    connection fields the GUI used to write. Reading those by hand meant the
    check never fired on two of the three shapes that exist on disk.

    Server identity is (host, SSH port): the same hostname on two ports is a
    port-forward to two different machines, which NAT makes ordinary. The
    reverse — one machine reached through two ports — goes undetected, and that
    is the right way to be wrong: a false positive here blocks a deploy that
    works.
    """
    if cfg.get("type") != "native":
        return []
    host = str(cfg.get("vps", {}).get("host", "")).strip().lower()
    if not host:
        return []
    target = (host, _int(cfg.get("vps", {}).get("port", 22)))
    try:
        others = InstanceConfigManager(root).load().get("environments", {})
    except (OSError, ValueError, yaml.YAMLError):
        # The deploy loads this same file through this same loader, so it
        # already failed on anything that lands here.
        return []
    clashing = [
        str(name)
        for name, other in others.items()
        if name != env
        and other.get("type") == "native"
        and (str(other.get("vps", {}).get("host", "")).strip().lower(), _int(other.get("vps", {}).get("port", 22))) == target
    ]
    return sorted(clashing)


def _weak_password(value: str) -> bool:
    return bool(value) and (len(value) < _MIN_ADMIN_PASSWORD_LENGTH or value.lower() in _WEAK_ADMIN_PASSWORDS)


def _legacy_config(root: Path) -> bool:
    try:
        return uses_legacy_shape(yaml.safe_load(InstanceConfigManager(root).config_path.read_text()))
    except (OSError, ValueError, yaml.YAMLError):
        return False


def _seed_facts(root: Path, database: str) -> dict:
    compose = read_docker_compose(root) or {}
    databases, reason = databases_result(compose)
    exists = database in databases
    try:
        odoo_container = compose["services"]["web"]["container_name"]
    except (KeyError, TypeError):
        odoo_container = ""
    # The dump is smaller than the database, so this over-asks a little for
    # disk, which is the safe side of a warning.
    size = (database_bytes(database, compose) + filestore_bytes(odoo_container, database)) if exists else 0
    return {
        "seed_exists": exists,
        "seed_error": reason,
        "seed_bytes": size,
        "local_pg_major": pg_major_version(compose) if exists else 0,
    }


def build_needs_ssh(project_root: Path, cfg: dict) -> bool:
    """Whether the Docker build has to forward an agent.

    Derived by exclusion: a scp-style `github.com:org/repo` carries no user and
    no scheme, so matching the SSH forms would miss it and strip a flag the
    build needs. A false positive only keeps today's behaviour.
    """
    if not cfg.get("use_gitman"):
        return False
    repos = gitman_repos(Path(project_root) / gitman_file(cfg))
    return any(not url.startswith(("http://", "https://")) for url in repos)


def _enterprise_urls(cfg: dict) -> list[str]:
    if cfg.get("use_enterprise") and cfg.get("enterprise_source", "rsync") == "clone":
        return [ENTERPRISE_REPO]
    return []


def _remote_script(cfg: dict, repos: list[str]) -> str:
    lines = [
        "{",
        "echo whoami=$(whoami)",
        "echo uid=$(id -u)",
        "echo mem_kb=$(awk '/^MemTotal:/ {print $2}' /proc/meminfo)",
        f"p={shlex.quote(_remote_path(cfg))}",
        'while [ ! -e "$p" ] && [ "$p" != / ]; do p=$(dirname "$p"); done',
        'echo path_writable=$([ -w "$p" ] && echo yes || echo no)',
        "echo free_kb=$(df -Pk \"$p\" | awk 'NR==2 {print $4}')",
        "echo sudo=$(sudo -n true >/dev/null 2>&1 && echo yes || echo no)",
        "echo git=$(command -v git >/dev/null 2>&1 && echo yes || echo no)",
    ]
    if cfg.get("type", "docker") == "docker":
        lines += [
            "echo docker_ok=$(docker info >/dev/null 2>&1 && echo yes || echo no)",
            "echo compose=$(docker compose version --short 2>/dev/null </dev/null)",
            "echo traefik_running=$(docker ps 2>/dev/null | grep -qi traefik && echo yes || echo no)",
            f"echo traefik_attached=$(docker ps --filter network={_TRAEFIK_NETWORK} 2>/dev/null"
            " | grep -qi traefik && echo yes || echo no)",
        ]
    if cfg.get("seed_database") and cfg.get("type", "docker") != "docker":
        lines.append("echo pg_major=$(ls /usr/lib/postgresql 2>/dev/null | sort -n | tail -1)")
    for url in repos:
        quoted = shlex.quote(url)
        lines.append(
            "(GIT_TERMINAL_PROMPT=0 GIT_SSH_COMMAND='ssh -o BatchMode=yes -o StrictHostKeyChecking=no'"
            f" timeout {_GIT_PROBE_SECONDS} git ls-remote --exit-code {quoted} HEAD >/dev/null 2>&1"
            f" && echo repo_ok={quoted} || echo repo_fail={quoted}) &"
        )
    if repos:
        lines.append("wait")
    lines += [f"echo {_SENTINEL}=yes", "exit 0", "}"]
    return "\n".join(lines) + "\n"


def _parse(output: str) -> dict:
    facts: dict = {"repo_ok": [], "repo_fail": []}
    for line in output.splitlines():
        key, sep, value = line.partition("=")
        if not sep:
            continue
        if key in ("repo_ok", "repo_fail"):
            facts[key].append(value.strip())
        else:
            facts[key] = value.strip()
    return facts


def _unreachable(kind: str, error: str) -> dict:
    return {"reachable": "no", "kind": kind, "error": error}


def _probe(auth: dict, vps: dict, script: str, timeout: float = _REMOTE_TIMEOUT, *, agent_forward: bool = True) -> dict:
    cmd, env = build_ssh_cmd(auth, vps.get("port", 22), vps["user"], vps["host"], "bash -s", agent_forward=agent_forward)
    try:
        result = subprocess.run(cmd, input=script, capture_output=True, text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return _unreachable("timeout", f"no answer after {timeout}s")
    except (subprocess.SubprocessError, OSError) as error:
        return _unreachable("transport", str(error))
    if result.returncode != 0:
        return _unreachable("transport", (result.stderr or "").strip() or f"ssh exited {result.returncode}")
    facts = _parse(result.stdout)
    if facts.get(_SENTINEL) != "yes":
        return _unreachable("truncated", "the VPS answered but the probe ended before it finished")
    return {**facts, "reachable": "yes"}


def remote_facts(auth: dict, cfg: dict, *, extra_repos: list[str] = ()) -> dict:
    repos = [*_enterprise_urls(cfg), *extra_repos]
    timeout = _REMOTE_TIMEOUT + (_GIT_PROBE_SECONDS if repos else 0)
    return _probe(auth, cfg["vps"], _remote_script(cfg, repos), timeout)


def _check(name: str, level: str, ok: bool, detail: str, hint: str = "") -> Check:
    return {"name": name, "level": level, "ok": ok, "detail": detail, "hint": "" if ok else hint}


def _mib(size: str) -> float:
    match = re.fullmatch(r"(\d+)\s*([KMG])B", size.upper())
    if not match:
        return 0
    return int(match.group(1)) * {"K": 1 / 1024, "M": 1, "G": 1024}[match.group(2)]


def _int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _memory_check(cfg: dict, remote: dict, env: str) -> Check:
    """Warn when the soft limits of every Odoo process plus PostgreSQL's buffers exceed physical RAM.

    The sum is a conservative threshold, not a ceiling: Odoo recycles a
    worker past its soft limit and only kills it at the hard one.
    """
    # The environment's effective values, not rkd's constants: once resources
    # can be configured, adding up the constants would check a conf nobody
    # deploys (#332).
    tuning = resources_for(env, cfg)
    workers = tuning["workers"]
    soft = tuning["limit_memory_soft"] // _MIB
    if cfg.get("type", "docker") == "docker":
        buffers = _mib(PG_PROFILES.get(cfg.get("pg_profile"), PG_PROFILES["small"])["shared_buffers"])
    else:
        buffers = _mib(DEBIAN_PG_SHARED_BUFFERS)
    processes = workers + tuning["max_cron_threads"] + 2
    needed = processes * soft + buffers
    have = _int(remote.get("mem_kb")) // 1024
    return _check(
        "memory",
        "warn",
        have >= needed,
        f"the VPS has {have} MiB of RAM; {processes} Odoo processes (master, {workers} workers, "
        f"{tuning['max_cron_threads']} cron, gevent) at {soft} MiB soft limit plus {buffers:.0f} MiB of PostgreSQL "
        f"shared_buffers come to {needed:.0f} MiB",
        "Lower workers or limit_memory_soft under this environment's `resources` in .rkd/instance.yaml, "
        "deploy this one as stage (fewer workers, lower limits by default), or use a VPS with more RAM. "
        "Swap does not count: this reads physical RAM.",
    )


def _postgresql_version_check(
    source: int | None,
    target: int | None,
    where: str,
    *,
    origin: str = "local",
    remedy: str = "or choose no seed database.",
) -> Check:
    """Block a dump from a newer PostgreSQL than the one that must restore it.

    Blocking rather than a warning because it cannot work: pg_restore refuses
    an archive written by a newer major, and finding that out after the
    transfer costs the whole upload. The other direction restores fine.
    """
    if not source or not target:
        unknown = f"the {origin} server" if not source else where
        return _check("postgresql version", "block", True, f"version of {unknown} unknown: not compared")
    ok = source <= target
    return _check(
        "postgresql version",
        "block",
        ok,
        f"{origin} PostgreSQL {source} restores into {where} ({target})"
        if ok
        else f"the {origin} dump comes from PostgreSQL {source} and {where} runs {target}",
        f"A dump from a newer PostgreSQL does not restore into an older one. Raise the server to {source} or "
        f"later (db_version on a Docker deploy), {remedy}",
    )


def _remote_checks(cfg: dict, remote: dict, env: str, local: dict) -> list[Check]:
    docker = cfg.get("type", "docker") == "docker"
    path = _remote_path(cfg)
    user = remote.get("whoami")
    sudo = remote.get("sudo") == "yes"
    checks = []
    if docker:
        ok = remote.get("docker_ok") == "yes" and bool(remote.get("compose"))
        checks.append(
            _check(
                "docker",
                "block",
                ok,
                f"Docker and Compose {remote.get('compose')} usable by {user}"
                if ok
                else f"Docker or Compose not usable by {user}",
                "Install Docker with the compose plugin and add the SSH user to the docker group "
                "(sudo usermod -aG docker $USER), then log in again.",
            )
        )
        writable = remote.get("path_writable") == "yes"
        checks.append(
            _check(
                "remote path",
                "block",
                writable or sudo,
                f"{path} is writable by {user}"
                if writable
                else f"{path} needs sudo, and sudo -n is {'available' if sudo else 'not available'}",
                "Give the SSH user passwordless sudo, or set a remote_path it owns (for example /home/<user>/odoo).",
            )
        )
    else:
        root = remote.get("uid") == "0"
        checks.append(
            _check(
                "sudo",
                "block",
                root or sudo,
                f"{user} is root" if root else f"sudo -n {'is' if sudo else 'is not'} available to {user}",
                "A native deploy runs apt and systemctl through sudo with no terminal: "
                "give the SSH user passwordless sudo (NOPASSWD) or connect as root.",
            )
        )
    if _enterprise_urls(cfg):
        git = remote.get("git") == "yes"
        cloned = ENTERPRISE_REPO in remote.get("repo_ok", [])
        checks.append(
            _check(
                "enterprise repository",
                "block",
                git and cloned,
                "odoo/enterprise is readable from the VPS"
                if git and cloned
                else ("git is not installed on the VPS" if not git else "git ls-remote odoo/enterprise failed"),
                "Install git on the VPS and load a key with access to odoo/enterprise in the local SSH agent "
                "(ssh-add -l), or use enterprise_source: rsync.",
            )
        )
    gitman_urls = local.get("gitman_urls", [])
    if gitman_urls:
        failed = [url for url in gitman_urls if url not in remote.get("repo_ok", [])]
        if remote.get("git") != "yes":
            checks.append(
                _check(
                    "gitman repositories",
                    "warn",
                    False,
                    "git is not installed on the VPS host, so the repositories were not probed",
                    (
                        "The build clones them inside the image with its own git, so this does not stop the "
                        "deploy; install git on the host to have them checked first."
                        if cfg.get("type", "docker") == "docker"
                        else "The deploy installs git before cloning them, so this does not stop it; "
                        "on a later deploy they are checked first."
                    ),
                )
            )
        else:
            checks.append(
                _check(
                    "gitman repositories",
                    "block",
                    not failed,
                    "every gitman repository is readable from the VPS"
                    if not failed
                    else f"git ls-remote failed: {', '.join(failed)}",
                    "Load a key with access to those repositories in the local SSH agent (ssh-add -l): "
                    "the clone uses your forwarded key.",
                )
            )
    checks.append(_memory_check(cfg, remote, env))
    free = _int(remote.get("free_kb"))
    seed_kb = _int(local.get("seed_bytes")) // 1024
    # Twice: the transferred files and the restored copy exist side by side.
    needed_kb = _MIN_FREE_KB + 2 * seed_kb
    seed_note = f" plus twice the {seed_kb // (1024 * 1024)} GiB to seed" if seed_kb else ""
    checks.append(
        _check(
            "disk space",
            "warn",
            free >= needed_kb,
            f"{free // (1024 * 1024)} GiB free on the VPS ({needed_kb // (1024 * 1024)} GiB recommended: 5 GiB{seed_note})",
            "An Odoo image, its database and Enterprise take several GiB: free some space on the VPS.",
        )
    )
    if cfg.get("seed_database") and not docker:
        checks.append(
            _postgresql_version_check(
                _int(local.get("local_pg_major")), major_version(remote.get("pg_major")), "the VPS cluster"
            )
        )
    if docker and cfg.get("domain"):
        running = remote.get("traefik_running") == "yes"
        attached = remote.get("traefik_attached") == "yes"
        if not running:
            detail = "no Traefik container found on the VPS"
        elif not attached:
            detail = f"a Traefik runs on the VPS but is not attached to the {_TRAEFIK_NETWORK} network"
        else:
            detail = "Traefik is running on the VPS"
        checks.append(
            _check(
                "traefik",
                "warn",
                running and attached,
                detail,
                f"Without Traefik on {_TRAEFIK_NETWORK}, {cfg['domain']} will not answer. "
                f"Run: rkd instance traefik --env {env}",
            )
        )
    return checks


_PROXY_ERROR_CODES = {"404", "502", "503", "504"}


def public_url_lines(domain: str) -> list[str]:
    """Shell lines that print `http=<code>:<curl exit>` and the same for https."""
    return [
        "for scheme in http https; do",
        f"  code=$(curl -s -o /dev/null -w '%{{http_code}}' --max-time 10 \"$scheme://\"{shlex.quote(domain)})",
        '  echo "$scheme=$code:$?"',
        "done",
    ]


def public_url_check(domain: str, output: str, *, env: str) -> Check:
    """
    Classify what the VPS saw when it requested the public URL of the deploy.

    `output` holds `http=<code>:<curl exit>` and `https=<code>:<curl exit>`.
    Two requests because one cannot tell apart "nothing listens" from
    "Traefik routes but the certificate is not there yet": a 3xx on plain
    HTTP proves the router matched before Let's Encrypt has issued anything,
    while curl exits 60/35 on https for the same reason.
    """
    seen = {}
    for line in output.splitlines():
        scheme, _, value = line.partition("=")
        code, _, rc = value.partition(":")
        if scheme in ("http", "https"):
            seen[scheme] = (code.strip(), rc.strip())
    http_code, _ = seen.get("http", ("000", ""))
    https_code, https_rc = seen.get("https", ("000", ""))
    fix = f"Run: rkd instance traefik --env {env}"

    if https_rc == "0" and https_code not in _PROXY_ERROR_CODES and https_code != "000":
        return _check("public url", "warn", True, f"https://{domain} answers ({https_code})")
    if https_code in _PROXY_ERROR_CODES or http_code in _PROXY_ERROR_CODES:
        return _check(
            "public url",
            "warn",
            False,
            f"Traefik answers {https_code if https_code in _PROXY_ERROR_CODES else http_code} but does not reach Odoo",
            f"The labels or the {_TRAEFIK_NETWORK} network do not match this Traefik: check its entrypoints "
            f"and certificate resolver names, or {fix.lower()}",
        )
    if http_code.startswith("3"):
        return _check(
            "public url",
            "warn",
            False,
            f"Traefik routes {domain} but the certificate is not available yet",
            "Let's Encrypt can take a few minutes, and needs DNS pointing at this VPS and ports 80 and 443 open.",
        )
    return _check(
        "public url",
        "warn",
        False,
        f"nothing answers for {domain} on the VPS",
        f"No proxy is routing this domain. {fix}",
    )


_CONNECTION_HINTS = {
    "timeout": "The VPS did not answer in time: check that it is up and that its SSH port is open "
    "(firewall, security group). This is a network problem, not necessarily your configuration.",
    "truncated": "The connection dropped while the VPS was answering: run the command again.",
}
_CONNECTION_DEFAULT_HINT = "ssh failed: check host, port, user and key (or password) in .rkd/instance.yaml."


def _gitman_checks(cfg: dict, local: dict) -> list[Check]:
    docker = cfg.get("type", "docker") == "docker"
    name = gitman_file(cfg)
    found = bool(local.get("gitman_file"))
    checks = [
        _check(
            "gitman file",
            "block",
            found,
            f"{name} found in the project" if found else f"{name} is missing from the project",
            ("The Dockerfile copies it into the image" if docker else "The deploy copies it to the VPS")
            + ": create it (rkd init writes gitman.yaml) or fix gitman_config in .rkd/instance.yaml.",
        )
    ]
    if found:
        script = bool(local.get("install_script"))
        needed = bool(local.get("gitman_scripts"))
        checks.append(
            _check(
                "gitman dependency script",
                "block" if needed else "warn",
                script,
                f"{INSTALL_SCRIPT} found in the project"
                if script
                else (
                    f"{INSTALL_SCRIPT} is missing and the gitman file declares scripts that run it"
                    if needed
                    else f"{INSTALL_SCRIPT} is missing from the project"
                ),
                (
                    "A failed script aborts gitman install (the build passes --force only for stage), and the "
                    "Python dependencies of the cloned repositories are not installed either way. "
                    if docker
                    else "A failing script aborts nothing on a native deploy, but the Python dependencies of "
                    "the cloned repositories are not installed. "
                )
                + f"Restore {INSTALL_SCRIPT} in the project root.",
            )
        )
    return checks


def _seed_checks(cfg: dict, local: dict) -> list[Check]:
    name = cfg["seed_database"]
    found = bool(local.get("seed_exists"))
    reason = local.get("seed_error")
    checks = [
        _check(
            "seed database",
            "block",
            found,
            f"local database '{name}' found"
            if found
            else f"local database '{name}' not found" + (f" ({reason})" if reason else ""),
            "It was listed when the environment was configured. Start the project (rkd up -d) or choose another "
            "with rkd instance init: continuing would deploy an empty database and report success.",
        )
    ]
    if found and cfg.get("type", "docker") == "docker":
        checks.append(
            _postgresql_version_check(
                _int(local.get("local_pg_major")), major_version(cfg.get("db_version")), f"db_version {cfg.get('db_version')}"
            )
        )
    return checks


def target_checks(names: list[str], paths: list[str]) -> list[Check]:
    """Database names and remote paths that are safe to interpolate in a remote command."""
    invalid = invalid_identifiers(*names)
    return [
        _check(
            "database identifiers",
            "block",
            not invalid,
            "db_user and db_name are valid" if not invalid else f"not a valid PostgreSQL identifier: {', '.join(invalid)}",
            "Up to 63 letters, digits and underscores, not starting with a digit.",
        ),
        _remote_path_check([path for path in paths if path and invalid_remote_path(path)]),
    ]


def connection_check(remote: dict) -> Check:
    reachable = remote.get("reachable") == "yes"
    return _check(
        "vps connection",
        "block",
        reachable,
        "the VPS answers" if reachable else f"{remote.get('error', 'no details')}",
        _CONNECTION_HINTS.get(remote.get("kind"), _CONNECTION_DEFAULT_HINT),
    )


def _local_checks(cfg: dict, local: dict) -> list[Check]:
    checks = target_checks(local.get("invalid_identifiers", []), [local.get("invalid_remote_path", "")])
    clash = local.get("native_host_clash", [])
    if cfg.get("type") == "native":
        checks.append(
            _check(
                "native host",
                "block",
                not clash,
                "no other native environment targets this host"
                if not clash
                else f"{', '.join(clash)} already deploys natively to this host",
                "A native deploy owns /etc/odoo/odoo.conf, the odoo systemd unit, /opt/odoo/extra-addons "
                "(rsynced with --delete), /opt/odoo/enterprise, /opt/odoo/gitman and port 8069 — none of them "
                "per environment. Deploying this one would overwrite the other's configuration, point its "
                "service at another database and delete its addons. Use a separate host, or type docker, "
                "which isolates each environment under /opt/odoo-{env}. If the other environment is not deployed "
                "there any more, remove it from .rkd/instance.yaml.",
            )
        )
    if local.get("key_file") is not None:
        checks.append(
            _check(
                "ssh key file",
                "warn",
                bool(local["key_file"]),
                "the SSH key file exists" if local["key_file"] else "the SSH key file does not exist",
                "ssh will fall back to the agent and the default keys. Check ssh_key in .rkd/instance.yaml.",
            )
        )
    if cfg.get("use_enterprise") and cfg.get("enterprise_source", "rsync") == "rsync":
        found = bool(local.get("enterprise_dir"))
        checks.append(
            _check(
                "enterprise directory",
                "block",
                found,
                "enterprise/ found in the project" if found else "enterprise/ is missing from the project",
                "Copy odoo/enterprise into enterprise/ or set enterprise_source: clone.",
            )
        )
    if cfg.get("use_gitman"):
        checks += _gitman_checks(cfg, local)
    if cfg.get("seed_database"):
        checks += _seed_checks(cfg, local)
    if local.get("weak_admin_password"):
        checks.append(
            _check(
                "admin password",
                "warn",
                False,
                "admin_passwd of this production environment is weak",
                "Empty admin_passwd in .rkd/instance.yaml so rkd generates one, or set a strong one.",
            )
        )
    if local.get("legacy_config"):
        checks.append(
            _check(
                "config format",
                "warn",
                False,
                ".rkd/instance.yaml uses the old shape, which rkd 4.0 will not read",
                "Reconfigure one environment with rkd instance init, or change a field from the GUI: either rewrites "
                "the whole file. Saving without changes writes nothing.",
            )
        )
    # Only when the build will actually pass `--ssh default`: that flag is what
    # aborts without a socket, and it is now conditional on the same predicate.
    if cfg.get("type", "docker") == "docker" and local.get("build_needs_ssh"):
        sock = bool(local.get("ssh_auth_sock"))
        checks.append(
            _check(
                "ssh agent socket",
                "block",
                sock,
                "SSH_AUTH_SOCK is set" if sock else "SSH_AUTH_SOCK is not set",
                "docker compose build --ssh needs an agent socket. An agent with no keys loaded is enough: "
                "run eval $(ssh-agent) in this shell.",
            )
        )
    if _enterprise_urls(cfg):
        agent = bool(local.get("agent_has_keys"))
        checks.append(
            _check(
                "ssh agent",
                "warn",
                agent,
                "the SSH agent holds keys" if agent else "the SSH agent holds no keys",
                "The VPS clones odoo/enterprise with your forwarded key: run ssh-add and check ssh-add -l.",
            )
        )
    return checks


def evaluate(cfg: dict, local: dict, remote: dict | None = None, *, env: str = "stage") -> list[Check]:
    """Every check; with no `remote`, only the ones that need no connection."""
    checks = _local_checks(cfg, local)
    if remote is None:
        return checks
    checks.append(connection_check(remote))
    if checks[-1]["ok"]:
        checks += _remote_checks(cfg, remote, env, local)
    return checks


def blocking(checks: list[Check]) -> list[Check]:
    return [c for c in checks if c["level"] == "block" and not c["ok"]]


def run(project_root: Path, auth: dict, cfg: dict, *, env: str) -> list[Check]:
    """Local checks first: a failure already known does not wait for a 90 s SSH session."""
    local = local_facts(project_root, cfg, env=env)
    checks = evaluate(cfg, local, env=env)
    if blocking(checks):
        return checks
    return evaluate(cfg, local, remote_facts(auth, cfg, extra_repos=local["gitman_urls"]), env=env)


def _gib(kb: int) -> str:
    return f"{kb / (1024 * 1024):.1f} GiB"


def _remote_path_check(paths: list[str]) -> Check:
    bad = [path for path in paths if path]
    return _check(
        "remote path syntax",
        "block",
        not bad,
        "remote_path is usable in a remote command" if not bad else f"remote_path not usable: {', '.join(map(repr, bad))}",
        REMOTE_PATH_HINT,
    )


def _import_local_checks(dest: dict, source: dict | None, file_facts: dict | None) -> list[Check]:
    names = [dest["db_user"], dest["db_name"], *([source["db_name"]] if source else [])]
    checks = target_checks(names, [end["dir"] for end in (dest, source) if end])
    if source:
        same_host = dest["host"] == source["host"]
        checks.append(
            _check(
                "same host",
                "block",
                same_host,
                f"{dest['env']} and {source['env']} are on the same server"
                if same_host
                else f"{source['env']} is on {source['host'][0]}:{source['host'][1]} and {dest['env']} on {dest['host'][0]}:{dest['host'][1]}",
                "This version imports from an environment on the same server. Download a dump from the source "
                "and use --file instead.",
            )
        )
        if same_host:
            both_native = dest["type"] == "native" and source["type"] == "native"
            checks.append(
                _check(
                    "native pair",
                    "block",
                    not both_native,
                    "the two environments do not share one Odoo service"
                    if not both_native
                    else "both environments are native on the same server and share one Odoo service",
                    "Native environments on one host share /etc/odoo and the odoo service (#319): stopping odoo "
                    "to restore would stop both. Use --file with a dump of the source instead.",
                )
            )
    wanted = major_version(dest["odoo_version"])
    found = major_version(source["odoo_version"] if source else (file_facts or {}).get("odoo_version"))
    if not wanted or not found:
        checks.append(_check("odoo version", "block", True, "Odoo series unknown on one side: not compared"))
    else:
        checks.append(
            _check(
                "odoo version",
                "block",
                wanted == found,
                f"both are Odoo {wanted}"
                if wanted == found
                else f"the source is Odoo {found} and {dest['env']} runs {wanted}",
                "A database only runs on the Odoo series that made it. Upgrade it first, or set odoo_version to match.",
            )
        )
    if file_facts is not None:
        error = file_facts.get("error", "")
        checks.append(
            _check(
                "import file",
                "block",
                not error,
                "the file is a usable database dump" if not error else error,
                "Use a zip from the Odoo database manager (with dump.sql), a pg_dump custom dump or a .sql file.",
            )
        )
    return checks


def _backup_check(dest: dict, remote: dict) -> Check:
    # A count always answers, so an empty value is a query that failed.
    count = remote.get("dest_db_count", "")
    queried = bool(remote.get("dest_pg_num")) and count in ("0", "1")
    exists = count == "1"
    name = dest["db_name"]
    if not queried:
        detail = "PostgreSQL could not be queried, so the current database cannot be backed up"
    elif not exists:
        detail = f"{name} does not exist yet: nothing to back up"
    else:
        detail = f"{name} will be backed up before it is replaced"
    return _check(
        "backup",
        "block" if not queried or exists else "warn",
        queried and exists,
        detail,
        "Check that the database service of the destination is up, or run without --backup."
        if not queried
        else "The import goes on without a backup.",
    )


def _import_disk_check(remote: dict, size_kb: int, note: str = "", dest_kb: int | None = None) -> Check:
    """`dest_kb` is the size of the database a backup has to hold as well; `None` without a backup."""
    keys = ("free_tmp_kb", "free_data_kb", *(() if dest_kb is None else ("free_home_kb",)))
    free = [_int(remote[key]) for key in keys if str(remote.get(key, "")).strip().isdigit()]
    needed = _MIN_FREE_KB + 2 * size_kb + (dest_kb or 0)
    backup_note = "" if dest_kb is None else f" plus {_gib(dest_kb)} to back up"
    hint = "Free some space on the VPS: the files and the restored copy exist side by side."
    if not free:
        unmeasured = "Check `df` and, on a Docker host, the Docker root directory on the VPS."
        return _check("disk space", "block", False, "free space on the VPS could not be measured", unmeasured)
    return _check(
        "disk space",
        "block",
        min(free) >= needed,
        f"{_gib(min(free))} free, {_gib(needed)} needed (5 GiB plus twice the {_gib(size_kb)} to import{backup_note}){note}",
        hint,
    )


def import_checks(
    dest: dict, source: dict | None, file_facts: dict | None, remote: dict | None = None, *, backup: bool = False
) -> list[Check]:
    """The checks of `rkd instance import-db`, all blocking; remote ones only with `remote`."""
    checks = _import_local_checks(dest, source, file_facts)
    if remote is None:
        return checks
    checks.append(connection_check(remote))
    if not checks[-1]["ok"]:
        return checks
    ready = remote.get("dest_ready") == "yes"
    checks.append(
        _check(
            "destination",
            "block",
            ready,
            f"{dest['env']} is deployed and running"
            if ready
            else f"{dest['env']} is not deployed or its database is not running",
            f"Run rkd instance deploy --env {dest['env']} first: the db service or the Odoo service must exist and run. "
            "This command starts nothing.",
        )
    )
    if source:
        exists = remote.get("source_exists") == "1"
        checks.append(
            _check(
                "source database",
                "block",
                exists,
                f"{source['db_name']} exists on this server"
                if exists
                else f"{source['db_name']} was not found on this server",
                f"Is {source['env']} deployed and running on this host?",
            )
        )
        checks.append(
            _postgresql_version_check(
                _int(remote.get("source_pg_num")) // 10000,
                _int(remote.get("dest_pg_num")) // 10000,
                dest["env"],
                origin=source["env"],
                remedy=f"or import a dump made with a PostgreSQL no newer than {dest['env']}'s.",
            )
        )
        size_kb = _int(remote.get("source_db_bytes")) // 1024 + _int(remote.get("source_filestore_kb"))
        note = ""
        if not str(remote.get("source_filestore_kb", "")).strip():
            note = f"; filestore of {source['env']} not measured: its web container is not running"
    else:
        size_kb = _int((file_facts or {}).get("bytes")) // 1024
        note = ""
        if (file_facts or {}).get("format") == "custom":
            note = "; a compressed dump is measured by its file size and the restored database may take several times that"
    dest_kb = None
    if backup:
        checks.append(_backup_check(dest, remote))
        dest_kb = _int(remote.get("dest_db_bytes")) // 1024 + _int(remote.get("dest_filestore_kb"))
    checks.append(_import_disk_check(remote, size_kb, note, dest_kb))
    return checks


def import_run(
    auth: dict,
    vps: dict,
    *,
    dest: dict,
    source: dict | None,
    file_facts: dict | None,
    script: str,
    backup: bool = False,
) -> list[Check]:
    """Local checks first: a failure already known does not wait for an SSH session."""
    local = import_checks(dest, source, file_facts)
    if blocking(local):
        return local
    remote = _probe(auth, vps, script, _MEASURE_TIMEOUT, agent_forward=False)
    return import_checks(dest, source, file_facts, remote, backup=backup)
