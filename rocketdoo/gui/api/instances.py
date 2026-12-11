import re
import sys
from pathlib import Path

import yaml
from fastapi import APIRouter
from pydantic import BaseModel

from rocketdoo.core.instance.config_manager import InstanceConfigManager
from rocketdoo.core.models import InstanceConfig
from rocketdoo.core.ssh_manager import env_ref_name, resolve_env_ref

router = APIRouter()


def _load_instances() -> InstanceConfig:
    """Read .rkd/instance.yaml, whichever shape it was written in.

    Returns an empty config when the file is missing or unreadable: the GUI
    renders "no instances configured" rather than an error page.
    """
    cfg = Path(".rkd") / "instance.yaml"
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


def build_import_command(root: Path, env: str, from_env: str, file: str, dry_run: bool) -> tuple[list[str] | None, str]:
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
        sys.executable,
        "-c",
        "from rocketdoo.cli import main; main()",
        "instance",
        "import-db",
        "--env",
        env,
        *source,
        *(["--dry-run"] if dry_run else []),
        "--yes",
    ], ""


@router.get("")
def list_instances():
    config = _load_instances()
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
def init_instances(body: InstanceInitRequest):
    """Save instance configuration (.rkd/instance.yaml) from GUI form data."""
    try:
        from rocketdoo.core.instance.config_manager import (
            REMOTE_PATH_HINT,
            InstanceConfigManager,
            invalid_remote_path,
            merge_environments,
        )
        from rocketdoo.core.instance.secrets_store import random_password
        from rocketdoo.core.project_info import project_exists

        # Same guard as `rkd instance init` (#246), and this endpoint writes
        # more than a config: without an admin_passwd in the form it
        # generates one, so an empty directory ended up holding a credential
        # that no .gitignore covers.
        if not project_exists(Path.cwd()):
            return {"ok": False, "error": f"No Rocketdoo project in {Path.cwd()}. Open a project first."}

        manager = InstanceConfigManager(Path.cwd())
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
        return {"ok": False, "error": str(e)}


class SeedRequest(BaseModel):
    env: str
    seed_database: str = ""


@router.post("/seed")
def set_seed_database(body: SeedRequest):
    """Change only the local database an environment is seeded from."""
    from rocketdoo.core.instance.config_manager import InstanceConfigManager
    from rocketdoo.core.odoo_db import list_databases
    from rocketdoo.core.project_info import read_docker_compose

    try:
        # One read: list_databases() reads the cwd too, and a navigate() between
        # the two validated the database against one project and saved it in
        # another's instance.yaml (#287).
        root = Path.cwd()
        manager = InstanceConfigManager(root)
        if not manager.exists():
            return {"ok": False, "error": "No instance.yaml found. Run rkd instance init first."}
        config = manager.load()
        if body.env not in config["environments"]:
            return {"ok": False, "error": f"Environment '{body.env}' is not configured in instance.yaml."}
        if body.seed_database and body.seed_database not in list_databases(read_docker_compose(root)):
            return {"ok": False, "error": f"Unknown local database '{body.seed_database}'."}
        config["environments"][body.env]["seed_database"] = body.seed_database
        manager.save(config)
        return {"ok": True, "env": body.env, "seed_database": body.seed_database}
    except Exception as e:
        return {"ok": False, "error": str(e)}


class DeployRequest(BaseModel):
    env: str
    dry_run: bool = False


@router.post("/deploy")
def deploy_instance(body: DeployRequest):
    result = {"ok": False, "dry_run": body.dry_run, "env": body.env}
    try:
        from rocketdoo.core.instance.config_manager import InstanceConfigManager

        project_path = Path.cwd()
        manager = InstanceConfigManager(project_path)
        if not manager.exists():
            return {**result, "error": "No instance.yaml found. Run rkd instance init first."}
        env_cfg = manager.get_env(body.env)
        if not env_cfg:
            return {**result, "error": f"Environment '{body.env}' is not configured in instance.yaml."}
        error = _password_error(body.env, env_cfg.get("vps") or {})
        if error:
            return {**result, "error": error}
        if env_cfg.get("type", "docker") == "docker":
            from rocketdoo.core.instance.deployer_docker import DockerInstanceDeployer

            deployer = DockerInstanceDeployer(body.env, env_cfg, project_path)
        else:
            from rocketdoo.core.instance.deployer_native import NativeInstanceDeployer

            deployer = NativeInstanceDeployer(body.env, env_cfg, project_path)
        ok = deployer.deploy(dry_run=body.dry_run)
        blocking = [c for c in deployer.checks if c["level"] == "block" and not c["ok"]]
        result.update(ok=ok, checks=deployer.checks)
        if not ok and blocking:
            result["error"] = "; ".join(f"{c['name']}: {c['detail']}" for c in blocking)
        return result
    except Exception as e:
        return {**result, "error": str(e)}
