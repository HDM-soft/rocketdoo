import re
import sys
from pathlib import Path

import yaml
from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, ValidationError

from rocketdoo.core.instance.config_manager import InstanceConfigManager
from rocketdoo.core.models import InstanceConfig
from rocketdoo.core.ssh_manager import env_ref_name, resolve_env_ref
from rocketdoo.gui.api.workspace import project_root

router = APIRouter()


def _load_instances(root: Path) -> InstanceConfig:
    """Read .rkd/instance.yaml, whichever shape it was written in.

    Returns an empty config when the file is missing or unreadable: the GUI
    renders "no instances configured" rather than an error page.
    """
    cfg = root / ".rkd" / "instance.yaml"
    if not cfg.exists():
        return InstanceConfig()
    try:
        return InstanceConfig.model_validate(yaml.safe_load(cfg.read_text()) or {})
    except Exception:
        return InstanceConfig()


_ENVIRONMENTS = ("stage", "prod")
_WINDOWS_PATH = re.compile(r"^([A-Za-z]):[\\/](.*)$")


def local_path(raw: str) -> str:
    """The path as this host sees it: `C:\\x\\y.zip` is `/mnt/c/x/y.zip` under WSL.

    Strips the quotes Windows adds with "Copy as path".
    """
    path = raw.strip().strip('"').strip()
    match = _WINDOWS_PATH.match(path)
    if not match:
        return path
    return f"/mnt/{match.group(1).lower()}/" + match.group(2).replace("\\", "/")


def _password_error(env: str, vps: dict) -> str:
    """Why this environment would make the CLI prompt for a password, or `` if it would not.

    The import runs without a terminal, so a prompt would hang or fail: the
    variable has to be exported before `rkd gui` starts.
    """
    if vps.get("auth_method", "ssh_key") != "password":
        return ""
    password = vps.get("password", "")
    name = env_ref_name(password)
    if name and not resolve_env_ref(password):
        return f"{env}: the environment variable {name} is not set; export it before starting rkd gui"
    if not password:
        return f"{env}: password authentication without a password; set it in instance.yaml"
    return ""


CLI_COMMAND = [sys.executable, "-c", "from rocketdoo.cli import main; main()"]


def _environment(root: Path, env: str) -> tuple[dict | None, str]:
    """The environment from `instance.yaml` the CLI can run against without a terminal."""
    try:
        environments = InstanceConfigManager(root).load().get("environments", {})
    except Exception:
        return None, "instance.yaml not found or unreadable"
    if env not in _ENVIRONMENTS or env not in environments:
        return None, f"unknown environment: {env}"
    error = _password_error(env, environments[env].get("vps") or {})
    if error:
        return None, error
    return environments[env], ""


def build_health_command(root: Path, env: str) -> tuple[list[str] | None, str]:
    """Build the argv that runs `rkd instance health` for the GUI."""
    _, error = _environment(root, env)
    if error:
        return None, error
    return [*CLI_COMMAND, "instance", "health", "--env", env], ""


def build_logs_command(root: Path, env: str, service: str) -> tuple[list[str] | None, str]:
    """Build the argv that runs `rkd instance logs` for the GUI, without following."""
    _, error = _environment(root, env)
    if error:
        return None, error
    if service not in ("odoo", "db"):
        return None, f"unknown service: {service}"
    return [*CLI_COMMAND, "instance", "logs", "--env", env, "--service", service, "--tail", "200"], ""


def build_backup_command(root: Path, env: str) -> tuple[list[str] | None, str]:
    """Build the argv that runs `rkd instance backup create` for the GUI."""
    _, error = _environment(root, env)
    if error:
        return None, error
    return [*CLI_COMMAND, "instance", "backup", "create", "--env", env], ""


def build_deploy_command(root: Path, env: str, dry_run: bool) -> tuple[list[str] | None, str]:
    """Build the argv that runs `rkd instance deploy` for the GUI.

    The environment is validated by membership against the real
    `instance.yaml`, and a password that would make the CLI prompt is refused
    here: the process runs without a terminal.
    """
    try:
        environments = InstanceConfigManager(root).load().get("environments", {})
    except Exception:
        return None, "instance.yaml not found or unreadable"
    if env not in _ENVIRONMENTS or env not in environments:
        return None, f"unknown environment: {env}"
    error = _password_error(env, environments[env].get("vps") or {})
    if error:
        return None, error
    return [*CLI_COMMAND, "instance", "deploy", "--env", env, *(["--dry-run"] if dry_run else []), "--yes"], ""


def build_traefik_command(root: Path, env: str) -> tuple[list[str] | None, str]:
    """Build the argv that runs `rkd instance traefik` for the GUI.

    Refused here what the CLI would refuse or prompt for: a native deploy has
    no proxy, the command needs the environment's `traefik_email` (the GUI
    passes no `--email`), and a password that is not exported would make it ask.
    """
    try:
        environments = InstanceConfigManager(root).load().get("environments", {})
    except Exception:
        return None, "instance.yaml not found or unreadable"
    if env not in _ENVIRONMENTS or env not in environments:
        return None, f"unknown environment: {env}"
    config = environments[env]
    if config.get("type") == "native":
        return None, f"{env} is a native deploy: it has no reverse proxy (#211)"
    if not config.get("traefik_email"):
        return None, f"{env} has no traefik_email; set it in the environment form"
    error = _password_error(env, config.get("vps") or {})
    if error:
        return None, error
    return [*CLI_COMMAND, "instance", "traefik", "--env", env], ""


def build_import_command(
    root: Path, env: str, from_env: str, file: str, dry_run: bool, backup: bool = False
) -> tuple[list[str] | None, str]:
    """Build the argv that runs `rkd instance import-db` for the GUI.

    Validated by membership against the real `instance.yaml`, never by regex:
    this is the barrier between the browser and a command that replaces a
    database. The file must be an absolute path to an existing file.
    """
    try:
        environments = InstanceConfigManager(root).load().get("environments", {})
    except Exception:
        return None, "instance.yaml not found or unreadable"
    if env not in _ENVIRONMENTS or env not in environments:
        return None, f"unknown environment: {env}"
    if bool(from_env) == bool(file):
        return None, "one of from_env or file is required, and not both"
    if from_env:
        if from_env not in _ENVIRONMENTS or from_env not in environments:
            return None, f"unknown environment: {from_env}"
        if from_env == env:
            return None, "the source must be a different environment than the destination"
    else:
        file = local_path(file)
        if not Path(file).is_absolute() or not Path(file).is_file():
            return None, f"file must be the absolute path of an existing file: {file}"
    for name in (env, from_env):
        error = name and _password_error(name, environments[name].get("vps") or {})
        if error:
            return None, error
    source = ["--from-env", from_env] if from_env else ["--file", file]
    return [
        *CLI_COMMAND,
        "instance",
        "import-db",
        "--env",
        env,
        *source,
        *(["--backup"] if backup else []),
        *(["--dry-run"] if dry_run else []),
        "--yes",
    ], ""


@router.get("")
def list_instances(root: Path = Depends(project_root)):
    config = _load_instances(root)
    return {
        "instances": [
            {
                "env": name,
                "type": env.type,
                "host": env.vps.host,
                "domain": env.domain,
                "odoo_version": env.odoo_version,
                "remote_path": env.remote_path,
                "user": env.vps.user,
                "port": env.vps.port,
                "seed_database": env.seed_database,
                "auth_method": env.vps.auth_method,
                "ssh_key": env.vps.ssh_key,
                "password_ref": env.vps.password if env_ref_name(env.vps.password) else "",
                "email": env.traefik_email,
                "odoo_tag": env.odoo_tag,
                "db_user": env.db_user,
                "db_name": env.db_name,
                "db_version": env.db_version,
                "pg_profile": env.pg_profile,
                "use_enterprise": env.use_enterprise,
                "use_gitman": env.use_gitman,
                "gitman_config": env.gitman_config,
                "proxy_mode": env.proxy_mode,
                "deployable": env.is_deployable,
                "missing": env.missing_fields(),
            }
            for name, env in config.environments.items()
        ]
    }


class EnvConfig(BaseModel):
    """The GUI form. Field names match what the form has always posted.

    InstanceEnvironment accepts this flat shape and normalises it, so the file
    on disk ends up in the same nested form the CLI wizard writes.
    """

    type: str = "docker"
    host: str = ""
    port: int = 22
    user: str = "ubuntu"
    auth_method: str = "ssh_key"
    ssh_key: str = ""
    password_ref: str = ""
    odoo_version: str = "17.0"
    odoo_tag: str = ""
    domain: str = ""
    email: str = ""
    # Empty, like the model: InstanceConfig derives it from the
    # environment name, and a form that posts nothing must not overwrite
    # what the file already says (#248).
    db_user: str = ""
    db_name: str = ""
    db_version: str = "16"
    admin_passwd: str = ""
    use_enterprise: bool = False
    use_gitman: bool = False
    gitman_config: str = ""
    pg_profile: str = "small"
    proxy_mode: bool = False
    remote_path: str = ""
    seed_database: str = ""


class InstanceInitRequest(BaseModel):
    environments: dict[str, EnvConfig]


@router.post("/init")
def init_instances(body: InstanceInitRequest, root: Path = Depends(project_root)):
    """Save instance configuration (.rkd/instance.yaml) from GUI form data."""
    try:
        from rocketdoo.core.instance.config_manager import (
            REMOTE_PATH_HINT,
            InstanceConfigManager,
            invalid_remote_path,
            merge_environments,
        )
        from rocketdoo.core.instance.secrets_store import random_password

        manager = InstanceConfigManager(root)
        existing = manager.load() if manager.exists() else {}
        known = existing.get("environments", {})

        raw = {}
        for env, cfg in body.environments.items():
            values = cfg.model_dump()
            # The wizard always sets one; without it the rendered odoo.conf
            # would ship an empty admin_passwd.
            if not values.get("admin_passwd"):
                values["admin_passwd"] = random_password()
            # This form has no resources field and the GET does not return one,
            # so letting it decide would silently wipe a tuned environment --
            # the very failure #332 closes, reachable with one click on Save.
            # Carry over what is on disk instead (#310's problem, one field at
            # a time).
            if "resources" in known.get(env, {}):
                values["resources"] = known[env]["resources"]
            raw[env] = values

        config = InstanceConfig.model_validate({"environments": raw})
        bad = {name: env.remote_path for name, env in config.environments.items() if invalid_remote_path(env.remote_path)}
        if bad:
            return {"ok": False, "error": f"remote_path not usable: {bad}. {REMOTE_PATH_HINT}"}
        manager.save(merge_environments(existing, config.to_yaml_dict()["environments"]))
        return {
            "ok": True,
            "environments": list(config.environments),
            "incomplete": {name: env.missing_fields() for name, env in config.environments.items() if not env.is_deployable},
        }
    except Exception as e:
        return {"ok": False, "error": _error_text(e)}


def _error_text(error: Exception) -> str:
    """The reason for a failure; a validation error never repeats the submitted values."""
    if isinstance(error, ValidationError):
        return "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in error.errors())
    return str(error)


class EnvPatch(BaseModel):
    """The fields of EnvConfig, all optional: what is not sent is left as it is."""

    model_config = ConfigDict(extra="forbid")

    type: str | None = None
    host: str | None = None
    port: int | None = None
    user: str | None = None
    auth_method: str | None = None
    ssh_key: str | None = None
    password_ref: str | None = None
    odoo_version: str | None = None
    odoo_tag: str | None = None
    domain: str | None = None
    email: str | None = None
    db_user: str | None = None
    db_name: str | None = None
    db_version: str | None = None
    admin_passwd: str | None = None
    use_enterprise: bool | None = None
    use_gitman: bool | None = None
    gitman_config: str | None = None
    pg_profile: str | None = None
    proxy_mode: bool | None = None
    remote_path: str | None = None
    seed_database: str | None = None


_PATCH_ALIASES = {"password_ref": "password", "email": "traefik_email"}
_VPS_FIELDS = {"host", "port", "user", "auth_method", "ssh_key", "password"}
# A field the model derives from another one, mapped to its source. db_name is
# left out: equal to db_user it reads the same chosen or derived, and following
# a new db_user would point Odoo at another database.
_DERIVED = {"odoo_tag": "odoo_version", "remote_path": "type"}


def _derived_value(env: str, values: dict, field: str):
    """What the model fills `field` with when it is left empty."""
    return InstanceConfig.model_validate({"environments": {env: {**values, field: ""}}}).to_yaml_dict()["environments"][env][
        field
    ]


@router.patch("/{env}")
def patch_instance(env: str, body: EnvPatch, root: Path = Depends(project_root)):
    """Change the fields sent for one environment and leave every other one as it is (#310)."""
    from rocketdoo.core.instance.config_manager import (
        REMOTE_PATH_HINT,
        invalid_identifiers,
        invalid_remote_path,
        merge_environments,
    )

    try:
        changes = {_PATCH_ALIASES.get(k, k): v for k, v in body.model_dump(exclude_unset=True).items()}
        if not changes:
            return {"ok": False, "error": "Nothing to change."}
        nulls = sorted(k for k, v in changes.items() if v is None)
        if nulls:
            return {"ok": False, "error": f"null is not a value for {nulls}: send a value or leave the field out."}
        manager = InstanceConfigManager(root)
        existing = manager.load() if manager.exists() else {}
        if env not in existing.get("environments", {}):
            return {"ok": False, "error": f"Environment '{env}' is not configured in instance.yaml."}

        current = existing["environments"][env]
        # A derived value that still follows its source follows it to the new one:
        # changing odoo_version alone must not leave odoo_tag building the old image.
        stale = [
            field
            for field, source in _DERIVED.items()
            if source in changes and field not in changes and current[field] == _derived_value(env, current, field)
        ]
        for field in stale:
            current[field] = ""
        for key, value in changes.items():
            (current["vps"] if key in _VPS_FIELDS else current)[key] = value

        config = InstanceConfig.model_validate({"environments": {env: current}})
        updated = config.environments[env]
        bad_names = invalid_identifiers(updated.db_user, updated.db_name)
        if bad_names:
            return {"ok": False, "error": f"Not a valid PostgreSQL identifier: {bad_names}."}
        if invalid_remote_path(updated.remote_path):
            return {"ok": False, "error": f"remote_path not usable: {updated.remote_path!r}. {REMOTE_PATH_HINT}"}
        manager.save(merge_environments(existing, config.to_yaml_dict()["environments"]))
        return {"ok": True, "env": env, "changed": sorted({*changes, *stale}), "incomplete": updated.missing_fields()}
    except Exception as e:
        return {"ok": False, "error": _error_text(e)}


class SeedRequest(BaseModel):
    env: str
    seed_database: str = ""


@router.post("/seed")
def set_seed_database(body: SeedRequest, root: Path = Depends(project_root)):
    """Change only the local database an environment is seeded from."""
    from rocketdoo.core.instance.config_manager import InstanceConfigManager
    from rocketdoo.core.odoo_db import list_databases
    from rocketdoo.core.project_info import read_docker_compose

    try:
        manager = InstanceConfigManager(root)
        if not manager.exists():
            return {"ok": False, "error": "No instance.yaml found. Run rkd instance init first."}
        config = manager.load()
        if body.env not in config["environments"]:
            return {"ok": False, "error": f"Environment '{body.env}' is not configured in instance.yaml."}
        if body.seed_database and body.seed_database not in list_databases(read_docker_compose(root) or {}):
            return {"ok": False, "error": f"Unknown local database '{body.seed_database}'."}
        config["environments"][body.env]["seed_database"] = body.seed_database
        manager.save(config)
        return {"ok": True, "env": body.env, "seed_database": body.seed_database}
    except Exception as e:
        return {"ok": False, "error": _error_text(e)}
