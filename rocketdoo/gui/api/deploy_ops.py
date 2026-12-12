"""
GUI API — Module deployment (rkd deploy group).
"""

from pathlib import Path

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ValidationError

from rocketdoo.core.models import DeployConfig
from rocketdoo.core.ssh_manager import env_ref_name, resolve_env_ref
from rocketdoo.gui.api.instances import CLI_COMMAND
from rocketdoo.gui.api.workspace import project_root

router = APIRouter()


def _deploy_yaml_path(root: Path) -> Path:
    return root / ".rkd" / "deploy.yaml"


@router.get("/config")
def get_deploy_config(root: Path = Depends(project_root)):
    """Read and return deploy.yaml content."""
    import yaml

    p = _deploy_yaml_path(root)
    if not p.exists():
        return {"exists": False, "config": None}
    try:
        return {"exists": True, "config": yaml.safe_load(p.read_text())}
    except Exception as e:
        return {"exists": True, "config": None, "error": str(e)}


@router.get("/targets")
def get_targets(root: Path = Depends(project_root)):
    """Return list of configured deploy targets."""
    import yaml

    p = _deploy_yaml_path(root)
    if not p.exists():
        return {"targets": []}
    try:
        data = yaml.safe_load(p.read_text()) or {}
        targets_cfg = data.get("targets", {})
        targets = [
            {
                "name": name,
                "type": cfg.get("type", "vps"),
                "host": cfg.get("connection", {}).get("host", ""),
            }
            for name, cfg in targets_cfg.items()
            if isinstance(cfg, dict)
        ]
        return {"targets": targets}
    except Exception as e:
        return {"targets": [], "error": str(e)}


class DeployInitRequest(BaseModel):
    target_name: str = "production"
    target_type: str = "vps"
    host: str = ""
    user: str = "ubuntu"
    ssh_port: int = 22
    ssh_key: str = ""
    deployment_type: str = "docker"
    force: bool = False


@router.post("/init")
def deploy_init(body: DeployInitRequest, root: Path = Depends(project_root)):
    """Create or overwrite .rkd/deploy.yaml with the provided target config."""
    import yaml

    from rocketdoo.core.project_info import project_exists

    # Same guard as `rkd deploy init` (#246). Here it matters more: the CLI
    # needs a `cd` too far, while the GUI reaches any directory through
    # /api/workspace/navigate and this endpoint is a button.
    if not project_exists(root):
        return {"ok": False, "error": f"No Rocketdoo project in {root}. Open a project before configuring a deploy."}

    p = _deploy_yaml_path(root)
    if p.exists() and not body.force:
        return {"ok": False, "error": "deploy.yaml already exists. Use force=true to overwrite."}
    try:
        config = {
            "modules": {
                "auto_detect": True,
                "base_path": "addons",
                "exclude_patterns": ["__pycache__", "*.pyc", ".git"],
            },
            "targets": {
                body.target_name: {
                    "type": body.target_type,
                    "connection": {
                        "host": body.host,
                        "user": body.user,
                        "port": body.ssh_port,
                        "ssh_key": body.ssh_key,
                    },
                    "deployment_type": body.deployment_type,
                }
            },
            "backup": {"enabled": True, "keep_last": 3, "path": ".rkd/deploy_backups"},
            "validations": {"check_manifest": True, "check_python_syntax": True},
            "logging": {"level": "INFO", "file": ".rkd/deploy.log", "console": True},
        }
        # Validate before writing: an unusable deploy.yaml saved here would
        # only surface later, at deploy time.
        parsed = DeployConfig.model_validate(config)
        errors = parsed.validation_errors()
        if errors:
            return {"ok": False, "error": "; ".join(errors)}

        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(yaml.dump(config, default_flow_style=False, sort_keys=False, allow_unicode=True))
        return {"ok": True}
    except ValidationError as e:
        return {"ok": False, "error": "; ".join(f"{'.'.join(str(x) for x in err['loc'])}: {err['msg']}" for err in e.errors())}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _failed(reason: str) -> dict:
    """A failure the SPA can render: it reads `error`, not `message`."""
    return {"ok": False, "error": reason, "message": reason}


def _credential_error(target: str, target_config: dict) -> str:
    """Why this target would make the deployer prompt for a credential, or `` if it would not.

    Checked before building the deployer, and not after: VPSDeployer's
    constructor calls getpass() when auth_method is password and the variable
    is not exported, which from here prompts on the *server's* terminal -- the
    thread blocks on /dev/tty for good, the SPA's fetch has no timeout, and
    whatever someone types gets persisted under .rkd/secrets/.
    """
    connection = target_config.get("connection", {})
    if connection.get("ssh_key") or resolve_env_ref(connection.get("password", "")):
        return ""
    variable = env_ref_name(connection.get("password", "")) or "VPS_PASSWORD"
    return (
        f"No usable credential for '{target}': export {variable} before deploying "
        "from the GUI, or configure an ssh_key. There is no terminal here to ask on."
    )


def build_deploy_run_command(
    root: Path, target: str, modules: str, skip_backup: bool, skip_validation: bool
) -> tuple[list[str] | None, str]:
    """Build the argv that runs `rkd deploy run` for the GUI.

    Everything the browser sends is validated by membership against the
    project's own `deploy.yaml` and module scan, never by regex: the target
    must exist, be a VPS and be enabled, and each module must be an
    installable one (which also keeps a directory named like a flag out).
    """
    from rocketdoo.core.deploy.config_manager import DeployConfigManager
    from rocketdoo.core.module_scanner import ModuleScanner

    manager = DeployConfigManager(root)
    try:
        config = manager.load() if manager.config_exists() else None
    except Exception:
        config = None
    if not config:
        return None, "deploy.yaml not found or unreadable"
    target_config = (config.get("targets") or {}).get(target)
    if not isinstance(target_config, dict):
        return None, f"unknown target: {target}"
    if target_config.get("type") != "vps":
        return None, f"target type '{target_config.get('type')}' is not supported via the GUI"
    if target_config.get("enabled", True) is False:
        return None, f"target '{target}' is disabled"
    error = _credential_error(target, target_config)
    if error:
        return None, error
    names = [m for m in modules.split(",") if m]
    if names:
        modules_config = config.get("modules") or {}
        scanner = ModuleScanner(
            root / modules_config.get("base_path", "addons"), exclude_patterns=modules_config.get("exclude_patterns")
        )
        installable = {m.name for m in scanner.get_installable_modules()}
        unknown = sorted(n for n in names if n.startswith("-") or n not in installable)
        if unknown:
            return None, f"unknown modules: {', '.join(unknown)}"
    return [
        *CLI_COMMAND,
        "deploy",
        "run",
        "-t",
        target,
        *(arg for name in names for arg in ("-m", name)),
        *(["--skip-backup"] if skip_backup else []),
        *(["--skip-validation"] if skip_validation else []),
        "-y",
    ], ""


class DeployRunRequest(BaseModel):
    target: str
    modules: list[str] = []
    dry_run: bool = False
    skip_backup: bool = False
    skip_validation: bool = False


@router.post("/run")
def deploy_run(body: DeployRunRequest, root: Path = Depends(project_root)):
    """Execute a module deployment to the given target.

    Goes through BaseDeployer.execute(), the same entry point the CLI uses, and
    not straight to deploy_modules(): execute() validates the configuration,
    runs the pre-deploy connectivity check and rolls back on failure. Calling
    deploy_modules() direct meant a deploy.yaml without a credential deployed
    from here and was rejected by the CLI (#322).
    """
    try:
        from rocketdoo.core.deploy.config_manager import DeployConfigManager
        from rocketdoo.core.models import DeployTarget
        from rocketdoo.core.module_scanner import ModuleScanner
        from rocketdoo.core.ssh_manager import resolve_key_path

        project_path = root
        config_manager = DeployConfigManager(project_path)

        if not config_manager.config_exists():
            return _failed("deploy.yaml not found. Run deploy init first.")

        config = config_manager.load()
        target_config = config.get("targets", {}).get(body.target)
        if not target_config:
            return _failed(f"Target '{body.target}' not found in deploy.yaml.")

        target_type = target_config.get("type", "vps")
        if target_type != "vps":
            return _failed(f"Target type '{target_type}' not yet supported via GUI.")

        error = _credential_error(body.target, target_config)
        if error:
            return _failed(error)
        connection = target_config.get("connection", {})

        if body.dry_run:
            # Only this target, not the whole file: a broken sibling is not a
            # reason to refuse a target that is fine. And the schema is all this
            # checks -- `validate_config()` also wants sshpass and the docker
            # section, and it needs the deployer, which is what we are avoiding.
            errors = DeployTarget.model_validate(target_config).validation_errors(body.target)
            key = connection.get("ssh_key", "")
            if key and not Path(resolve_key_path(key)).exists():
                errors.append(f"Target '{body.target}': SSH key not found: {resolve_key_path(key)}")
            return {
                "ok": not errors,
                "dry_run": True,
                "errors": errors,
                "message": (
                    "deploy.yaml is valid for this target (connectivity not checked)."
                    if not errors
                    else "Configuration has errors."
                ),
                **({} if not errors else {"error": "; ".join(errors)}),
            }

        from rocketdoo.core.deploy.vps import VPSDeployer

        modules_config = config.get("modules", {})
        scanner = ModuleScanner(
            project_path / modules_config.get("base_path", "addons"),
            exclude_patterns=modules_config.get("exclude_patterns"),
        )
        installable = scanner.get_installable_modules()
        if body.modules:
            selected = [m for m in installable if m.name in body.modules]
            missing = sorted(set(body.modules) - {m.name for m in selected})
            if missing:
                return _failed(f"Modules not found: {', '.join(missing)}")
        else:
            selected = installable
        if not selected:
            return _failed("No installable modules found to deploy.")

        # The same two overrides the CLI writes, in the same place: without
        # them the flags the SPA sends are a promise the endpoint does not keep.
        if body.skip_backup:
            target_config["backup"] = {"enabled": False}
        if body.skip_validation:
            target_config["validations"] = {}

        # to_dict(), not the names: prepare_modules() takes dicts and reads the
        # path out of each one.
        deployer = VPSDeployer(body.target, target_config, project_path, deploy_config=config)
        result = deployer.execute([m.to_dict() for m in selected])
        ok = bool(getattr(result, "success", False))
        message = getattr(result, "message", "")
        return {
            "ok": ok,
            "message": message,
            "modules": [m.name for m in selected],
            # execute() says which step failed, never why. The deployer keeps
            # the whole chronology, and without it the GUI user gets a verdict
            # with no diagnosis -- the server's stdout is not theirs to read.
            "logs": deployer.logs,
            **({} if ok else {"error": message or "Deployment failed."}),
        }
    except Exception as e:
        return _failed(str(e))


@router.post("/validate")
def deploy_validate(root: Path = Depends(project_root)):
    """Validate all Odoo modules (manifest + Python syntax)."""
    try:
        from rocketdoo.core.module_scanner import ModuleScanner

        # Positional, like every other call site: the parameter is addons_path.
        scanner = ModuleScanner(root / "addons")
        modules = scanner.scan()
        errors = {}
        for m in modules:
            e = m.validate()
            if e:
                errors[m.name] = e
        return {"ok": len(errors) == 0, "errors": errors, "total": len(modules)}
    except Exception as e:
        return {"ok": False, "error": str(e)}
