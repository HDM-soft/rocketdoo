import asyncio
import hashlib
import mimetypes
import secrets
from email.utils import formatdate
from pathlib import Path

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, QueryParams
from starlette.routing import get_route_path

from rocketdoo import __version__
from rocketdoo.core.project_info import project_exists
from rocketdoo.gui.api.deploy_ops import build_deploy_run_command
from rocketdoo.gui.api.instances import (
    build_backup_command,
    build_deploy_command,
    build_health_command,
    build_import_command,
    build_logs_command,
    build_traefik_command,
)
from rocketdoo.gui.api.workspace import resolve_project

STATIC_DIR = Path(__file__).parent / "static"

DEFAULT_PORT = 8070
_SPA_HEADERS = {"Cache-Control": "no-cache"}
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1", "0.0.0.0")


async def _stream_process(
    websocket: WebSocket,
    cmd: list[str],
    timeout: float | None = 600.0,
    cwd: Path | None = None,
    detach: bool = False,
) -> None:
    """Stream a subprocess's combined stdout/stderr over an already-accepted websocket.

    Emits each line as its own text message, then a final ``\\x00exit:{code}``
    marker. Assumes the caller already called ``websocket.accept()`` and, on
    validation failure, already sent its own error and exit banner instead of
    calling this at all. Shared by every route that runs a CLI command and
    shows its live output in the frontend's DockerTerminal.

    `timeout=None` waits for output without a limit. `detach` is for commands
    that must finish even if the browser goes away: no stdin and a session of
    their own, and on exit the output is drained instead of killing the process.
    """
    process = None
    try:
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            cwd=cwd,
            **({"stdin": asyncio.subprocess.DEVNULL, "start_new_session": True} if detach else {}),
        )
        while True:
            line = await asyncio.wait_for(process.stdout.readline(), timeout=timeout)
            if not line:
                break
            await websocket.send_text(line.decode("utf-8", errors="replace").rstrip())
        await process.wait()
        await websocket.send_text(f"\x00exit:{process.returncode}")
    except WebSocketDisconnect:
        pass
    except asyncio.TimeoutError:
        try:
            await websocket.send_text("[error] Timed out after 10 minutes")
            await websocket.send_text("\x00exit:1")
        except Exception:
            pass
    except Exception as e:
        try:
            await websocket.send_text(f"[error] {e}")
            await websocket.send_text("\x00exit:1")
        except Exception:
            pass
    finally:
        if process and process.returncode is None:
            try:
                if detach:
                    while await process.stdout.read(65536):
                        pass
                    await process.wait()
                else:
                    process.kill()
            except Exception:
                pass
        try:
            await websocket.close()
        except Exception:
            pass


class TokenAuthMiddleware:
    """Require the session token on every /api and /ws request.

    CORS only constrains browsers; any local process can reach 127.0.0.1 and
    drive Docker or the filesystem through this API. The token raises that bar
    to "processes that can read the terminal running rkd gui". ASGI middleware
    is used instead of a FastAPI dependency because the 3 websocket routes are
    plain ASGI routes on `app`, outside the router, and a dependency cannot
    reach them; a `BaseHTTPMiddleware` cannot either, since it never sees the
    `websocket` scope.
    """

    def __init__(self, app, token: str):
        self.app = app
        self.token = token

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket") and self._protected(scope):
            if not self._authorized(scope):
                await self._reject(scope, receive, send)
                return
        await self.app(scope, receive, send)

    @staticmethod
    def _protected(scope) -> bool:
        # get_route_path, not scope["path"]: the router strips root_path before
        # matching, so mounting this app under a prefix would make the two
        # diverge and every protected route would answer unauthenticated.
        path = get_route_path(scope)
        return (path.startswith("/api/") or path.startswith("/ws/")) and scope.get("method") != "OPTIONS"

    def _authorized(self, scope) -> bool:
        provided = Headers(scope=scope).get("x-rkd-token") or QueryParams(scope["query_string"]).get("token")
        # isascii() first: compare_digest raises TypeError on non-ASCII strings,
        # and the value is entirely attacker-controlled. Without this a crafted
        # header answers 500 with a traceback instead of 401.
        if not provided or not provided.isascii():
            return False
        return secrets.compare_digest(provided, self.token)

    @staticmethod
    async def _reject(scope, receive, send):
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
        else:
            response = JSONResponse({"detail": "Unauthorized"}, status_code=401)
            await response(scope, receive, send)


def local_origins(host: str = "127.0.0.1", port: int = DEFAULT_PORT) -> list[str]:
    """Browser origins allowed to call this API.

    The SPA is served from this same app, so its own requests are same-origin
    and need no CORS at all. The header only ever matters for a *different*
    page calling in — which is exactly what must not be allowed: these
    endpoints drive Docker and browse the filesystem, and binding to localhost
    is no protection, since the request comes from the user's own browser.
    """
    origins = [f"http://localhost:{port}", f"http://127.0.0.1:{port}"]
    if host not in _LOOPBACK_HOSTS:
        # Explicitly bound elsewhere (e.g. --host 192.168.1.10): allow that too,
        # otherwise the page the user actually opens cannot call its own API.
        origins.append(f"http://{host}:{port}")
    return origins


def _load_asset(path: Path) -> tuple[bytes, dict[str, str], str]:
    content = path.read_bytes()
    headers = {
        "ETag": f'"{hashlib.sha256(content).hexdigest()}"',
        "Last-Modified": formatdate(path.stat().st_mtime, usegmt=True),
    }
    return content, headers, mimetypes.guess_type(path.name)[0] or "application/octet-stream"


def _asset_response(request: Request, asset: tuple[bytes, dict[str, str], str], extra: dict[str, str] | None = None):
    content, headers, media_type = asset
    headers = {**headers, **(extra or {})}
    if request.headers.get("if-none-match") == headers["ETag"]:
        return Response(status_code=304, headers=headers)
    return Response(content, media_type=media_type, headers=headers)


def create_app(
    host: str = "127.0.0.1",
    port: int = DEFAULT_PORT,
    token: str | None = None,
    initial_dir: Path | None = None,
) -> FastAPI:
    app = FastAPI(
        title="Rocketdoo GUI",
        version=__version__,
        docs_url="/api/docs",
        # Under /api so the token middleware covers it: on its default path it
        # served the full route inventory to anyone on the host.
        openapi_url="/api/openapi.json",
        redoc_url=None,
    )

    # Generated even if the caller passes nothing: there is no way to end up
    # with an unprotected API by omission.
    app.state.rkd_token = token or secrets.token_urlsafe(32)

    app.state.projects = set()
    app.state.initial_project = ""
    if initial_dir is not None and project_exists(Path(initial_dir)):
        app.state.initial_project = str(Path(initial_dir).resolve())
        app.state.projects.add(app.state.initial_project)

    # Added before CORSMiddleware so it ends up as the inner layer: CORS stays
    # the outermost middleware and keeps handling preflight and headers
    # exactly as before, unaffected by the token check.
    app.add_middleware(TokenAuthMiddleware, token=app.state.rkd_token)

    # Not allow_origins=["*"]: with allow_credentials=True Starlette echoes the
    # caller's Origin back, so any site the user visited while `rkd gui` was
    # running could read /api/workspace and POST /api/docker/down.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=local_origins(host, port),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/api/version")
    def get_version():
        """The installed rocketdoo version, so the SPA stops hardcoding it."""
        return {"version": __version__}

    from rocketdoo.core.addons_path import ensure_addons_path
    from rocketdoo.gui.api import router as api_router
    from rocketdoo.gui.api.odoo import build_update_command

    app.include_router(api_router, prefix="/api")

    _DOCKER_CMDS = {
        "up": ["docker", "compose", "up", "-d"],
        "build": ["docker", "compose", "build"],
        "rebuild": ["docker", "compose", "up", "-d", "--build"],
        "down": ["docker", "compose", "down"],
        "down-volumes": ["docker", "compose", "down", "-v"],
        "restart": ["docker", "compose", "restart"],
        "stop": ["docker", "compose", "stop"],
        "pull": ["docker", "compose", "pull"],
    }

    # The actions that bring Odoo back up with whatever odoo.conf says, the
    # same three docker_cli.sync_addons_path covers. `build` only makes an
    # image, so the conf it would read is not used until a later up: the
    # Dockerfile bakes config/odoo.conf in, but the compose file mounts
    # ./config over /etc/odoo, so the baked copy never wins at runtime.
    _SYNC_BEFORE = ("up", "restart", "rebuild")

    async def _sync_addons_path(websocket: WebSocket, root: Path) -> None:
        action, changes = await run_in_threadpool(ensure_addons_path, root)
        if action == "updated":
            message = f"[rkd] addons_path updated: {', '.join(changes)}"
        elif action == "failed":
            message = f"[rkd] could not update addons_path: {', '.join(changes)}"
        else:
            return
        try:
            await websocket.send_text(message)
        except Exception:
            pass

    async def _refuse(websocket: WebSocket, message: str) -> None:
        await websocket.send_text(f"[error] {message}")
        await websocket.send_text("\x00exit:1")
        await websocket.close()

    def _project(project: str) -> Path | None:
        return resolve_project(app.state, project)

    busy: set[tuple] = set()

    async def _run_locked(websocket: WebSocket, cmd: list[str], root: Path, key: tuple, name: str) -> None:
        if key in busy:
            await _refuse(websocket, f"an operation on {name} is already running")
            return
        busy.add(key)
        try:
            await _stream_process(websocket, cmd, timeout=None, cwd=root, detach=True)
        finally:
            busy.discard(key)

    @app.websocket("/ws/docker/{action}")
    async def ws_docker_action(websocket: WebSocket, action: str, project: str = ""):
        cmd = _DOCKER_CMDS.get(action)
        await websocket.accept()
        if not cmd:
            await _refuse(websocket, f"Unknown action: {action}")
            return
        root = _project(project)
        if root is None:
            await _refuse(websocket, "unknown project")
            return
        if action in _SYNC_BEFORE:
            await _sync_addons_path(websocket, root)
        await _stream_process(websocket, cmd, timeout=None, cwd=root, detach=True)

    @app.websocket("/ws/odoo/update")
    async def ws_odoo_update(websocket: WebSocket, module: str, db: str, project: str = ""):
        await websocket.accept()
        root = _project(project)
        if root is None:
            await _refuse(websocket, "unknown project")
            return
        # Both preparations are synchronous and slow: ensure_addons_path walks
        # addons/ and rewrites the conf, and build_update_command runs a
        # `docker exec psql` (timeout 15) plus a full module scan. On the event
        # loop they froze the GUI, log WebSockets included -- the same bug #287
        # fixes on the REST side.
        await _sync_addons_path(websocket, root)
        cmd, error = await run_in_threadpool(build_update_command, root, module, db)
        if error:
            await _refuse(websocket, error)
            return
        await _stream_process(websocket, cmd, timeout=None, cwd=root, detach=True)

    @app.websocket("/ws/instance/{action}")
    async def ws_instance_action(
        websocket: WebSocket,
        action: str,
        project: str = "",
        env: str = "",
        from_env: str = "",
        file: str = "",
        dry_run: bool = False,
        service: str = "odoo",
        backup: bool = False,
    ):
        await websocket.accept()
        if action not in ("import-db", "deploy", "traefik", "health", "logs", "backup"):
            await _refuse(websocket, f"Unknown action: {action}")
            return
        root = _project(project)
        if root is None:
            await _refuse(websocket, "unknown project")
            return
        if action == "import-db":
            cmd, error = await run_in_threadpool(build_import_command, root, env, from_env, file, dry_run, backup)
        elif action == "health":
            cmd, error = await run_in_threadpool(build_health_command, root, env)
        elif action == "logs":
            cmd, error = await run_in_threadpool(build_logs_command, root, env, service)
        elif action == "backup":
            cmd, error = await run_in_threadpool(build_backup_command, root, env)
        elif action == "traefik":
            cmd, error = await run_in_threadpool(build_traefik_command, root, env)
        else:
            cmd, error = await run_in_threadpool(build_deploy_command, root, env, dry_run)
        if error:
            await _refuse(websocket, error)
            return
        if action in ("health", "logs"):
            await _stream_process(websocket, cmd, timeout=None, cwd=root, detach=True)
            return
        await _run_locked(websocket, cmd, root, (str(root), env), env)

    @app.websocket("/ws/deploy/{action}")
    async def ws_deploy_action(
        websocket: WebSocket,
        action: str,
        project: str = "",
        target: str = "",
        modules: str = "",
        skip_backup: bool = False,
        skip_validation: bool = False,
    ):
        await websocket.accept()
        if action != "run":
            await _refuse(websocket, f"Unknown action: {action}")
            return
        root = _project(project)
        if root is None:
            await _refuse(websocket, "unknown project")
            return
        cmd, error = await run_in_threadpool(build_deploy_run_command, root, target, modules, skip_backup, skip_validation)
        if error:
            await _refuse(websocket, error)
            return
        await _run_locked(websocket, cmd, root, (str(root), "deploy", target), target)

    @app.websocket("/ws/logs/{container_name}")
    async def ws_logs(websocket: WebSocket, container_name: str, tail: int = 150):
        await websocket.accept()
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                "docker",
                "logs",
                "-f",
                "--tail",
                str(tail),
                container_name,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            while True:
                line = await asyncio.wait_for(process.stdout.readline(), timeout=30.0)
                if not line:
                    break
                await websocket.send_text(line.decode("utf-8", errors="replace").rstrip())
        except WebSocketDisconnect:
            pass
        except asyncio.TimeoutError:
            await websocket.send_text("--- [no new logs for 30s] ---")
        except Exception as e:
            try:
                await websocket.send_text(f"[error] {e}")
            except Exception:
                pass
        finally:
            if process and process.returncode is None:
                process.kill()
            try:
                await websocket.close()
            except Exception:
                pass

    # Read once and answered from memory: StaticFiles and FileResponse go
    # through anyio's threadpool, whose limiter the /api handlers share, so
    # with every slot busy the page itself stopped loading (#327).
    assets = {path.name: _load_asset(path) for path in STATIC_DIR.iterdir() if path.is_file()}

    # The SPA files have fixed names, so without "no-cache" the browser
    # keeps serving its stored copies across upgrades. It does not disable
    # caching, it requires revalidation: an unchanged file still answers 304.
    def _spa(request: Request):
        index = assets.get("index.html")
        if index is None:
            return JSONResponse({"error": "GUI not found"}, status_code=404)
        return _asset_response(request, index, _SPA_HEADERS)

    @app.get("/")
    async def root(request: Request):
        return _spa(request)

    @app.get("/health")
    async def health():
        return {"status": "ok", "version": __version__}

    @app.get("/static/{name:path}")
    async def static_asset(request: Request, name: str):
        asset = assets.get(name)
        if asset is None:
            return JSONResponse({"error": "Not found"}, status_code=404)
        return _asset_response(request, asset, _SPA_HEADERS)

    @app.get("/{path:path}")
    async def spa_fallback(request: Request, path: str):
        if path.startswith(("api/", "ws/")):
            return JSONResponse({"error": "Not found"}, status_code=404)
        return _spa(request)

    return app
