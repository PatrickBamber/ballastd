"""The HTTP routes of the guard. None of them crosses a link."""

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Annotated

from fastapi import Depends, FastAPI, Path, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from ballastd.errors import BallastError
from ballastd.guard.service import GuardService
from ballastd.guard.settings import GuardSettingsChange
from ballastd.guard.wire import TicketRenewal, TicketRequest
from ballastd.strict import StrictModel

if TYPE_CHECKING:
    _Change = StrictModel
else:
    _Change = GuardSettingsChange

__all__ = ["GuardUnavailable", "register_guard"]

_Gate = Callable[[Request], Awaitable[None]]
_Id = Annotated[str, Path(pattern=r"^grd-[a-f0-9]{16}$")]


class GuardUnavailable(BallastError):
    """The guard has not started, could not start, or the daemon is stopping."""

    code = "guard_unavailable"


def _guard(request: Request) -> GuardService:
    guard: GuardService | None = request.app.state.guard
    if guard is None:
        raise GuardUnavailable("the memory guard is not running")
    return guard


def _json(model: BaseModel) -> JSONResponse:
    return JSONResponse(model.model_dump(mode="json"))


def register_guard(app: FastAPI, read: _Gate, mutate: _Gate) -> None:
    reads = [Depends(read)]
    mutates = [Depends(mutate)]

    @app.get("/guard", dependencies=reads)
    async def status(request: Request) -> JSONResponse:
        return _json(await _guard(request).status())

    @app.get("/guard/log", dependencies=reads)
    async def entries(
        request: Request, limit: Annotated[int, Query(ge=1, le=1000)] = 100
    ) -> JSONResponse:
        return _json(await _guard(request).log_entries(limit))

    @app.get("/settings/guard", dependencies=reads)
    async def settings(request: Request) -> JSONResponse:
        return _json(_guard(request).settings_view())

    @app.post("/settings/guard", dependencies=mutates)
    async def change_settings(body: _Change, request: Request) -> JSONResponse:
        return _json(await _guard(request).change_settings(body))

    @app.post("/guard/tickets", dependencies=mutates)
    async def take(body: TicketRequest, request: Request) -> JSONResponse:
        return _json(await _guard(request).request(body))

    @app.post("/guard/tickets/{ticket_id}/renew", dependencies=mutates)
    async def renew(ticket_id: _Id, body: TicketRenewal, request: Request) -> JSONResponse:
        return _json(await _guard(request).renew(ticket_id, body))

    @app.delete("/guard/tickets/{ticket_id}", dependencies=mutates)
    async def end(ticket_id: _Id, request: Request) -> Response:
        await _guard(request).end(ticket_id)
        return Response(status_code=204)
