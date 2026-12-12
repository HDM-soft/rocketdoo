from pathlib import Path

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from rocketdoo.core.compose import compose_ps_result
from rocketdoo.core.status import project_summary
from rocketdoo.gui.api.workspace import project_root

router = APIRouter()


@router.get("")
def get_project(root: Path = Depends(project_root)):
    """Returns project info and running container statuses."""
    try:
        from rocketdoo.core.project_info import get_project_info, project_exists

        exists = project_exists(root)
        if not exists:
            return {"exists": False}
        # `model_dump()` and not the model itself: the SPA reads these keys
        # by name, so what goes over the wire stays the flat object it has
        # always been, with `exists` added beside it (#204).
        return {**get_project_info(root).model_dump(), "exists": True}
    except Exception as e:
        return JSONResponse({"exists": False, "error": str(e)}, status_code=200)


@router.get("/containers")
def get_containers(root: Path = Depends(project_root)):
    """Returns docker ps output for the current project."""
    containers, error = compose_ps_result("--all", cwd=root)
    if error:
        return {"containers": containers, "error": error}
    return {"containers": containers}


@router.get("/summary")
def get_summary(root: Path = Depends(project_root)):
    try:
        return project_summary(root)
    except Exception as e:
        return {"error": str(e)}
