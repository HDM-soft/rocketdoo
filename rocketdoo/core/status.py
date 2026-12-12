"""Declared versus actual state of a project: compose services and deployments (#141)."""

from pathlib import Path

import pydantic
import yaml

from rocketdoo.core import history, mailpit, traefik
from rocketdoo.core.compose import compose_ps_result, docker_available, is_running
from rocketdoo.core.deploy.config_manager import DeployConfigManager
from rocketdoo.core.instance.config_manager import InstanceConfigManager
from rocketdoo.core.project_info import get_project_info, read_docker_compose

_UNREADABLE = (FileNotFoundError, ValueError, OSError, yaml.YAMLError, pydantic.ValidationError)


def _names(load, key: str) -> list[str]:
    try:
        data = load()
    except _UNREADABLE:
        return []
    section = data.get(key) if isinstance(data, dict) else None
    return list(section) if isinstance(section, dict) else []


def _declared_services(project_root) -> dict:
    compose = read_docker_compose(project_root)
    services = compose.get("services") if isinstance(compose, dict) else None
    return services if isinstance(services, dict) else {}


def _service_rows(services: dict, containers: list[dict]) -> list[dict]:
    running = {c.get("Service") for c in containers if is_running(c)}
    return [{"name": name, "running": name in running} for name in services]


def service_states(project_root) -> list[dict]:
    """`[{name, running}]` for each service the compose declares; `[]` when it cannot be compared."""
    services = _declared_services(project_root)
    if not services or not docker_available():
        return []
    containers, error = compose_ps_result(cwd=Path(project_root))
    if error:
        return []
    return _service_rows(services, containers)


def project_status(project_root) -> dict:
    """`{services, deployments}`; deployments is `[]` when neither deploy.yaml nor instance.yaml is readable."""
    root = Path(project_root)
    return {"services": service_states(root), "deployments": _deployments(root)}


def _deployments(root: Path) -> list[dict]:
    targets = _names(DeployConfigManager(root).load, "targets")
    environments = _names(InstanceConfigManager(root).load, "environments")
    return history.status_rows(root, targets=targets, environments=environments)


def project_summary(project_root, timeout: int = 6) -> dict:
    """Everything a project card shows, from one `compose ps` call and the files on disk.

    Fields are picked one by one from the project info so nothing sensitive
    (master password, SSH key) can reach a caller that serializes the result.
    """
    root = Path(project_root)
    info = get_project_info(root)
    services = _declared_services(root)
    containers: list[dict] = []
    if docker_available():
        containers, docker_error = compose_ps_result("--all", cwd=root, timeout=timeout)
    else:
        docker_error = "docker not available"
    last = history.read(root, limit=1)
    return {
        "name": info.project_name,
        "odoo_version": info.odoo_version,
        "odoo_edition": info.odoo_edition,
        "db_version": info.db_version,
        "odoo_port": info.odoo_port,
        "odoo_container": info.odoo_container,
        "containers": len(containers),
        "running": sum(1 for c in containers if is_running(c)),
        "odoo_up": any(c.get("Service") == "web" and is_running(c) for c in containers),
        "services": _service_rows(services, containers) if services and not docker_error else [],
        "docker_error": docker_error,
        "deployments": _deployments(root),
        "last_deployment": last[0] if last else None,
        "has_instances": (root / ".rkd" / "instance.yaml").exists(),
        "has_deploy": (root / ".rkd" / "deploy.yaml").exists(),
        "mailpit": mailpit.is_enabled(root),
        "traefik": traefik.override_exists(root),
    }
