from pathlib import Path

from fastapi import APIRouter, Depends

from rocketdoo.core.mailpit import disable, enable, mail_server_report, status
from rocketdoo.gui.api.workspace import project_root

router = APIRouter()


def _reported(report: dict) -> dict:
    """Turn an enable()/disable() report into the endpoint's JSON response.

    `ok` used to be unconditional (RF5.b, #143): a `db_error` meant the
    compose/conf toggle happened but the ir.mail_server write did not, and
    the endpoint still answered `{"ok": true}`. The report is now returned in
    full, and `ok` reflects whether the write actually succeeded; `error`
    carries the reason, the same field the SPA already renders on failure.
    """
    result = {"ok": not report["db_error"], **report}
    if report["db_error"]:
        result["error"] = report["db_error"]
    return result


@router.get("/status")
def mail_status(db: str = "", root: Path = Depends(project_root)):
    return {**status(root), **mail_server_report(root, db or None)}


@router.post("/on")
def mail_on(db: str = "", root: Path = Depends(project_root)):
    try:
        report = enable(root, db=db or None)
    except Exception as e:
        return {"ok": False, "error": str(e)}
    return _reported(report)


@router.post("/off")
def mail_off(db: str = "", root: Path = Depends(project_root)):
    try:
        report = disable(root, db=db or None)
    except Exception as e:
        return {"ok": False, "error": str(e)}
    return _reported(report)
