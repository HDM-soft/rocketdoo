import subprocess
from pathlib import Path

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from rocketdoo.core.addons_path import ensure_addons_path
from rocketdoo.core.compose import run_compose_result
from rocketdoo.gui.api.workspace import project_root

router = APIRouter()


@router.post("/up")
def docker_up(root: Path = Depends(project_root)):
    ensure_addons_path(root)
    return run_compose_result("up", "-d", cwd=root, timeout=None)


@router.post("/down")
def docker_down(root: Path = Depends(project_root)):
    return run_compose_result("down", cwd=root)


@router.post("/restart")
def docker_restart(root: Path = Depends(project_root)):
    return run_compose_result("restart", cwd=root)


@router.post("/stop")
def docker_stop(root: Path = Depends(project_root)):
    return run_compose_result("stop", cwd=root)


class ServiceAction(BaseModel):
    service: str


@router.post("/service/start")
def service_start(body: ServiceAction, root: Path = Depends(project_root)):
    return run_compose_result("start", body.service, cwd=root)


@router.post("/service/stop")
def service_stop(body: ServiceAction, root: Path = Depends(project_root)):
    return run_compose_result("stop", body.service, cwd=root)


@router.post("/service/restart")
def service_restart(body: ServiceAction, root: Path = Depends(project_root)):
    return run_compose_result("restart", body.service, cwd=root)


@router.get("/logs/{container_name}")
def get_logs(container_name: str, tail: int = 200):
    """Returns last N lines of logs for a container (non-streaming)."""
    result = subprocess.run(
        ["docker", "logs", "--tail", str(tail), container_name],
        capture_output=True,
        text=True,
        timeout=15,
    )
    lines = (result.stdout + result.stderr).splitlines()
    return {"lines": lines}
