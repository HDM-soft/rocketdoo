import subprocess
from pathlib import Path

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from rocketdoo.core.ci import DEFAULT_INSTALL_TRIGGER, INSTALL_TRIGGERS, WORKFLOW_RELATIVE_PATH
from rocketdoo.gui.api.instances import CLI_COMMAND
from rocketdoo.gui.api.workspace import project_root

router = APIRouter()

_TIMEOUT = 120


def run_cli(root: Path, *args: str, timeout: int = _TIMEOUT) -> dict:
    """Run `rkd <args>` in the project and report how it went.

    `rkd ci` reads the current directory everywhere, so the GUI runs it as the
    CLI does, with `cwd` set to the project and no terminal to ask anything on.
    """
    try:
        result = subprocess.run(
            [*CLI_COMMAND, *args],
            cwd=root,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "exit_code": None, "output": "", "error": f"timed out after {timeout} s"}
    output = (result.stdout + result.stderr).strip()
    report = {
        "ok": result.returncode == 0,
        "exit_code": result.returncode,
        "output": output,
        "stdout": result.stdout.strip(),
        "stderr": result.stderr.strip(),
    }
    if result.returncode != 0:
        report["error"] = output.splitlines()[-1] if output else f"exit {result.returncode}"
    return report


@router.get("")
def ci_status(root: Path = Depends(project_root)):
    listed = run_cli(root, "ci", "modules")
    return {
        "workflow_exists": (root / WORKFLOW_RELATIVE_PATH).is_file(),
        "modules": listed["stdout"].split(",") if listed["ok"] and listed["stdout"] else [],
        "warning": listed["stderr"] if listed["ok"] else "",
        "error": listed.get("error", ""),
    }


class CiInitRequest(BaseModel):
    install_trigger: str = DEFAULT_INSTALL_TRIGGER
    force: bool = False


@router.post("/init")
def ci_init(body: CiInitRequest, root: Path = Depends(project_root)):
    if body.install_trigger not in INSTALL_TRIGGERS:
        return {"ok": False, "error": f"install_trigger must be one of: {', '.join(INSTALL_TRIGGERS)}"}
    args = ["ci", "init", "--install-trigger", body.install_trigger, "--yes"]
    return run_cli(root, *args, *(["--force"] if body.force else []))


@router.post("/prepare")
def ci_prepare(root: Path = Depends(project_root)):
    return run_cli(root, "ci", "prepare")
