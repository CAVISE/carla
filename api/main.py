import os
from contextlib import asynccontextmanager
import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
import signal
from enum import StrEnum
from pathlib import Path
from fastapi import FastAPI, APIRouter, HTTPException
from fastapi import Request
from fastapi.responses import JSONResponse, Response

from api.persistence import Occupancy


class QualityLevel(StrEnum):
    EPIC = "Epic"  # noqa: DC06 - Accepted by FastAPI through the quality_level query parameter.
    LOW = "Low"


logger = logging.getLogger("carla.api")

API_VERSION = "v1"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    global occupancy
    occupancy = Occupancy(Path(os.environ.get("CAVISE_ADAPTER_STATE_DIR", ".adapter-state")))
    try:
        yield
    finally:
        try:
            if process is not None and not occupancy.uncertain:
                current = process
                try:
                    await stop()
                except HTTPException as error:
                    if error.status_code != 504:
                        raise
                    _kill_if_owned(current)
                    try:
                        await asyncio.wait_for(_wait_for_group(current), timeout=5)
                    except TimeoutError:
                        logger.error("Process group still occupied at shutdown: pid=%s", current.pid)
                    else:
                        if process is current:
                            _record_stopped(current)
        finally:
            occupancy.close()
            occupancy = None


app = FastAPI(lifespan=lifespan)
router = APIRouter(prefix=f"/{API_VERSION}")
process = None
occupancy: Occupancy | None = None
process_lock = asyncio.Lock()
stop_requested = False
last_pid = None
last_returncode = None
last_state = "IDLE"


def _group_exists(group_id: int) -> bool:
    """Treat live or inaccessible process groups as occupied."""
    try:
        os.killpg(group_id, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _kill_if_owned(current: asyncio.subprocess.Process) -> None:
    """A reaped launcher no longer protects the group number from reuse."""
    if process is not current or current.returncode is not None:
        return
    logger.warning("Forcing process shutdown: pid=%s", current.pid)
    try:
        os.killpg(current.pid, signal.SIGKILL)
    except ProcessLookupError:
        logger.info("Process group already exited: pid=%s", current.pid)


async def _wait_for_group(current: asyncio.subprocess.Process) -> None:
    """Wait for both the launcher and its process group to exit."""
    await current.wait()
    while process is current and _group_exists(current.pid):
        await asyncio.sleep(0.1)


def _record_stopped(current: asyncio.subprocess.Process) -> None:
    """Release occupancy once the process group has exited."""
    global process, stop_requested, last_pid, last_returncode, last_state
    if occupancy is not None:
        occupancy.clear()
    last_pid = current.pid
    last_returncode = current.returncode
    last_state = "STOPPED" if stop_requested or current.returncode == 0 else "FAILED"
    process = None
    stop_requested = False


@app.middleware("http")
async def log_requests(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:  # noqa: DC02 - Registered middleware.
    """Report expected rejections and translate operating-system failures."""
    try:
        response = await call_next(request)
    except OSError:
        logger.exception("%s %s failed: pid=%s", request.method, request.url.path, process.pid if process else None)
        return JSONResponse(status_code=500, content={"detail": "CARLA operation failed"})
    if response.status_code >= 400:
        logger.warning("%s %s rejected: HTTP %s", request.method, request.url.path, response.status_code)
    elif request.url.path.endswith("/status"):
        logger.debug("Status requested: HTTP %s", response.status_code)
    return response


@router.get("/status")
async def status() -> dict[str, str | int | None]:  # noqa: DC02 - Registered HTTP route.
    if occupancy is not None and occupancy.uncertain:
        return {"state": "UNKNOWN", "pid": None, "returncode": None}
    # This observation and retirement share one event-loop turn, even during stop().
    if process is not None and process.returncode is not None and not _group_exists(process.pid):
        _record_stopped(process)
    if process is None:
        return {"state": last_state, "pid": last_pid, "returncode": last_returncode}
    if process.returncode is not None:
        state = "UNKNOWN"
    else:
        state = "STOPPING" if stop_requested else "RUNNING"
    return {"state": state, "pid": process.pid, "returncode": process.returncode}


@router.post("/run", responses={409: {"description": "Previous execution ownership is unknown"}})
async def run(render_off_screen: bool = True, quality_level: QualityLevel = QualityLevel.LOW) -> dict[str, str]:
    global process, stop_requested
    logger.info("Run requested: render_off_screen=%s quality_level=%s", render_off_screen, quality_level)
    async with process_lock:
        if occupancy is not None and occupancy.uncertain:
            raise HTTPException(409, "Previous execution ownership is unknown; verify container cleanup")
        if process is None or (process.returncode is not None and not _group_exists(process.pid)):
            cmd = [
                "/workspace/CarlaUnreal.sh",
                f"-quality-level={quality_level}",
            ]
            if render_off_screen:
                cmd.append("-RenderOffScreen")
            if occupancy is not None:
                if process is not None:
                    _record_stopped(process)
                occupancy.reserve()
            try:
                process = await asyncio.create_subprocess_exec(*cmd, start_new_session=True)
            except OSError:
                if occupancy is not None:
                    occupancy.clear()
                raise
            except BaseException:
                if occupancy is not None:
                    occupancy.uncertain = True
                raise
            if occupancy is not None:
                occupancy.started(process.pid)
            stop_requested = False
            logger.info("Process started: pid=%s", process.pid)
            return {"message": f"Start process {process}"}
        else:
            logger.info("Process already running: pid=%s", process.pid)
            return {"message": f"Process {process} already in progress"}


@router.post("/stop", responses={409: {"description": "Previous execution ownership is unknown"}})
async def stop() -> dict[str, str | int | None]:
    global stop_requested
    logger.info("Stop requested")
    async with process_lock:
        if occupancy is not None and occupancy.uncertain:
            raise HTTPException(409, "Cannot signal a process whose ownership is unknown")
        if process is None:
            return await status()

        current = process
        if current.returncode is None and not stop_requested:
            try:
                os.killpg(current.pid, signal.SIGINT)
            except ProcessLookupError:
                logger.info("Process group already exited: pid=%s", current.pid)
            stop_requested = True

        try:
            await asyncio.wait_for(_wait_for_group(current), timeout=30)
        except asyncio.TimeoutError:
            _kill_if_owned(current)
            try:
                await asyncio.wait_for(_wait_for_group(current), timeout=5)
            except asyncio.TimeoutError:
                logger.error("Stop timed out: pid=%s", current.pid)
                raise HTTPException(
                    status_code=504,
                    detail="CARLA process group exit could not be confirmed",
                )

        logger.info("Process stopped: pid=%s returncode=%s", current.pid, current.returncode)
        if process is current:
            _record_stopped(current)
        return await status()


app.include_router(router)
