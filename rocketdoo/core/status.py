"""Declared versus actual state of a project: compose services and deployments (#141)."""

from pathlib import Path

import pydantic
import yaml

from rocketdoo.core import history
from rocketdoo.core.compose import compose_ps_result, docker_available, is_running
from rocketdoo.core.deploy.config_manager import DeployConfigManager
from rocketdoo.core.instance.config_manager import InstanceConfigManager
from rocketdoo.core.project_info import read_docker_compose

_UNREADABLE = (FileNotFoundError, ValueError, OSError, yaml.YAMLError, pydantic.ValidationError)


def _names(load, key: str) -> list[str]:
    try:
        data = load()
    except _UNREADABLE:
        return []
    section = data.get(key) if isinstance(data, dict) else None
    return list(section) if isinstance(section, dict) else []


def service_states(project_root) -> list[dict]:
    """`[{name, running}]` for each service the compose declares; `[]` when it cannot be compared."""
    compose = read_docker_compose(project_root)
    services = compose.get("services") if isinstance(compose, dict) else None
    if not isinstance(services, dict) or not services or not docker_available():
        return []
    containers, error = compose_ps_result(cwd=Path(project_root))
    if error:
        return []
    running = {c.get("Service") for c in containers if is_running(c)}
    return [{"name": name, "running": name in running} for name in services]


def project_status(project_root) -> dict:
    """`{services, deployments}`; deployments is `[]` when neither deploy.yaml nor instance.yaml is readable."""
    root = Path(project_root)
    targets = _names(DeployConfigManager(root).load, "targets")
    environments = _names(InstanceConfigManager(root).load, "environments")
    deployments = history.status_rows(root, targets=targets, environments=environments)
    return {"services": service_states(root), "deployments": deployments}
