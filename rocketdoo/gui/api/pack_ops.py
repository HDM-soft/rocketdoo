"""
GUI API — Pack / Unpack environment.
"""

from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from rocketdoo.core import pack as core_pack
from rocketdoo.core import unpack as core_unpack
from rocketdoo.gui.api.workspace import project_root

router = APIRouter()


@router.get("/status")
def pack_status(root: Path = Depends(project_root)):
    """Check pack/unpack prerequisites in the project."""
    shared_json = root / "rkd-shared.json"
    compose_exists = (root / "docker-compose.yaml").exists() or (root / "docker-compose.yml").exists()
    return {
        "project_exists": compose_exists,
        "shared_json_found": shared_json.exists(),
    }


@router.get("/unpack-info")
def unpack_info(root: Path = Depends(project_root)):
    """Return metadata from rkd-shared.json and available SSH keys for the
    unpack wizard, via core.unpack.inspect() (#143 T13) instead of reading
    rkd-shared.json a second time with its own parsing.
    """
    info = core_unpack.inspect(root)
    return {
        "meta": info["meta"],
        "ssh_keys": info["ssh_keys"],
        "project": info["project"],
        "port_conflicts": info["port_conflicts"],
        "suggested_ports": info["suggested_ports"],
        # Plain existence, like /status reports it: the SPA gates the unpack
        # button on that endpoint's flag, and two answers to the same
        # question under the same key is a trap. `meta` already comes back
        # empty when the file is there but unusable.
        "shared_json_found": (root / "rkd-shared.json").exists(),
    }


def _with_hint(exc) -> str:
    """The message plus the half that says how to fix it.

    ServiceError splits the two (RF1.4) so the caller can present both; this
    endpoint reports through a single `stderr` string, so they travel joined
    rather than the hint being dropped.
    """
    return f"{exc} {exc.hint}".strip() if exc.hint else str(exc)


class PackRequest(BaseModel):
    include_db: bool = True
    output_path: Optional[str] = None
    db_name: Optional[str] = None
    # Same default as the CLI: a ZIP silently missing the backup the user
    # asked for is worse than an error saying the container is down.
    allow_missing_db: bool = False


class UnpackRequest(BaseModel):
    ssh_key: Optional[str] = None
    use_ssh: bool = False
    restore: bool = True
    build: bool = False


@router.post("/pack")
def pack(body: PackRequest, root: Path = Depends(project_root)):
    """Pack the current environment into a ZIP file.

    Calls core.pack.pack() directly instead of shelling out to `rkd pack`
    (#143 T11): a plain `def` here runs in FastAPI's threadpool, so a slow
    pg_dump no longer blocks the whole GUI event loop the way the previous
    `async def` shelling out to a child process did.
    """
    messages: list[str] = []

    def _collect(message: str, level: str = "info") -> None:
        messages.append(message)

    try:
        report = core_pack.pack(
            root,
            include_db=body.include_db,
            db_name=body.db_name,
            output=body.output_path,
            allow_missing_db=body.allow_missing_db,
            on_progress=_collect,
        )
    except core_pack.PackError as exc:
        return {"ok": False, "stdout": "\n".join(messages), "stderr": _with_hint(exc)}

    # The pack succeeded, so `ok` stays True, but the names of the files the
    # scanner flagged have to reach the user: the complaint behind #245 was a
    # panel reporting success while a secret rode inside the archive, and
    # discarding the report here reproduced it in the GUI.
    notices = []
    if report["secrets_found_in_zip"]:
        flagged = "\n".join(f"  - {name}" for name in report["secrets_suspicious"])
        notices.append(f"Files rkd treats as secrets were found inside the ZIP:\n{flagged}\nReview it before sharing.")
    # Through stdout, which the SPA shows as the operation's log: `stderr` on
    # a successful pack is rendered as a red error toast, and a link left out
    # is something to know, not a failure. The secrets warning above is a
    # failure of expectations and does belong there.
    if report["symlinks_skipped"]:
        left_out = "\n".join(f"  - {name}" for name in report["symlinks_skipped"])
        messages.append(f"Symbolic links are not packaged, so these were left out:\n{left_out}")

    # Same channel, same reasoning. A file that merely reads like a private
    # key is not a failure -- Odoo's own l10n_ar_edi ships one in its tests,
    # so a red toast on every pack of an Enterprise project would train the
    # user to dismiss the one that matters (#253).
    if report.get("private_keys_in_zip"):
        like_keys = "\n".join(f"  - {name}" for name in report["private_keys_in_zip"])
        # At the top of the log, not appended to it. The SPA renders this in
        # a 280px box that does not scroll itself, and a pack with no entry
        # in `stderr` closes with a green toast: last in the list is below
        # the fold, under every progress line. The quiet channel is the one
        # carrying the finding that matters -- the red one is rkd checking
        # itself and should never fire at all.
        messages.insert(
            0,
            f"These files in the ZIP read like a private key:\n{like_keys}\n"
            "rkd did not write them; check the ones that are yours.",
        )

    # What was kept out reaches the user too: `*.env` joined the exclusion in
    # #253 and the receiver has to write their own, which they can only do if
    # the sender knows which file it was. The CLI names them in its panel.
    if report.get("secrets_excluded"):
        messages.append(_kept_out_summary(report["secrets_excluded"]))

    return {"ok": True, "stdout": "\n".join(messages), "stderr": "\n\n".join(notices)}


def _kept_out_summary(excluded: list[str]) -> str:
    """The files kept out, listed but not at any length.

    A directory whose name matches a secret pattern contributes every file
    under it, and `python -m venv .env` leaves a couple of hundred of them
    under a name that matches `*.env`. The full list stays in the report,
    where a caller that wants it can read it.
    """
    shown = "\n".join(f"  - {name}" for name in excluded[: core_pack.LISTED_AT_MOST])
    rest = len(excluded) - core_pack.LISTED_AT_MOST
    more = f"\n  - ... and {rest} more" if rest > 0 else ""
    return f"Secrets rkd kept out of the ZIP:\n{shown}{more}"


@router.post("/unpack")
def unpack(body: UnpackRequest = UnpackRequest(), root: Path = Depends(project_root)):
    """Unpack a previously packed environment in the current directory.

    Calls core.unpack.unpack() directly instead of shelling out to `rkd
    unpack` (#143 T13), for the same reason `pack` above does: a `def` here
    runs in FastAPI's threadpool, so a restore that takes minutes never
    blocks the event loop. Port and project-name conflicts are auto-accepted -- the same
    behaviour `--yes` gives the CLI -- since there is no terminal here to ask.
    """
    info = core_unpack.inspect(root)
    messages: list[str] = []

    def _collect(message: str, level: str = "info") -> None:
        messages.append(message)

    try:
        report = core_unpack.unpack(
            root,
            ports=info["suggested_ports"],
            # Only when there is a conflict, like the CLI. Without one the
            # suggestion IS the current name, and passing it put every unpack
            # through the name validation -- so a compose whose `name:` the
            # validator rejects stopped restoring at all.
            project_name=(info["project"]["suggested_name"] if info["project"]["conflict"] else None),
            ssh_key=body.ssh_key if body.use_ssh else None,
            restore=body.restore,
            build=body.build,
            on_progress=_collect,
        )
    except core_unpack.UnpackError as exc:
        return {"ok": False, "stdout": "\n".join(messages), "stderr": _with_hint(exc)}

    stderr = "" if report["started"] else "\n".join(report["logs_tail"])
    return {"ok": report["started"], "stdout": "\n".join(messages), "stderr": stderr}
