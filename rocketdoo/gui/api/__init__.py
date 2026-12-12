from fastapi import APIRouter

from .ci import router as ci_router
from .deploy_ops import router as deploy_router
from .docker_ops import router as docker_router
from .gitman import router as gitman_router
from .help import router as help_router
from .instances import router as instances_router
from .mail import router as mail_router
from .modules import router as modules_router
from .odoo import router as odoo_router
from .pack_ops import router as pack_router
from .project import router as project_router
from .setup import router as setup_router
from .traefik_ops import router as traefik_router
from .workspace import router as workspace_router

router = APIRouter()
router.include_router(workspace_router, prefix="/workspace", tags=["workspace"])
router.include_router(project_router, prefix="/project", tags=["project"])
router.include_router(docker_router, prefix="/docker", tags=["docker"])
router.include_router(modules_router, prefix="/modules", tags=["modules"])
router.include_router(odoo_router, prefix="/odoo", tags=["odoo"])
router.include_router(gitman_router, prefix="/gitman", tags=["gitman"])
router.include_router(mail_router, prefix="/mail", tags=["mail"])
router.include_router(traefik_router, prefix="/traefik", tags=["traefik"])
router.include_router(instances_router, prefix="/instances", tags=["instances"])
router.include_router(setup_router, prefix="/setup", tags=["setup"])
router.include_router(deploy_router, prefix="/deploy", tags=["deploy"])
router.include_router(pack_router, prefix="/pack", tags=["pack"])
router.include_router(ci_router, prefix="/ci", tags=["ci"])
router.include_router(help_router, prefix="/help", tags=["help"])
