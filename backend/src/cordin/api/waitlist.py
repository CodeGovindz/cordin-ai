"""`POST /v1/waitlist`: ask to be invited. Public: no sign-in, no cookie, no workspace.

The answer is the same for a new and an already listed address, so nobody can use it to
find out who joined.
"""

import logging
from http import HTTPStatus
from typing import Annotated, Any, Final, Literal

import anyio
from fastapi import APIRouter, Request
from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field

from cordin.core.errors import ErrorResponse
from cordin.domain.waitlist import WaitlistEntry
from cordin.integrations.owner_alerts import Notify
from cordin.repositories.waitlist import WaitlistRepository

logger = logging.getLogger("cordin.waitlist")
router = APIRouter(tags=["waitlist"])

# Plain characters only: the address is pasted into the owner's invite command.
_EMAIL: Final = r"^[a-z0-9._%+-]+@[a-z0-9-]+(\.[a-z0-9-]+)*\.[a-z]{2,}$"
_errors: dict[int | str, dict[str, Any]] = {
    429: {"model": ErrorResponse, "description": "waitlist_full"},
    503: {"model": ErrorResponse, "description": "busy: retry"},
}


def _one_line(value: str) -> str:
    """Free text from a stranger goes into an email: keep it to one plain line."""
    line = " ".join(value.split())
    if not line.isprintable():
        raise ValueError("must not contain control characters")
    return line


def _normalized(value: object) -> object:
    """Before the pattern is checked: Pydantic's own `to_lower` runs after it."""
    return value.strip().lower() if isinstance(value, str) else value


Email = Annotated[str, BeforeValidator(_normalized), Field(max_length=254, pattern=_EMAIL)]


class WaitlistRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: Email
    name: Annotated[str, Field(max_length=80), AfterValidator(_one_line)] = ""
    use: Annotated[str, Field(max_length=500), AfterValidator(_one_line)] = ""


class WaitlistResponse(BaseModel):
    status: Literal["received"] = "received"


def _message(entry: WaitlistEntry) -> str:
    return "\n".join(
        [
            "Someone joined the Cordin waitlist.",
            "",
            f"Email: {entry.email}",
            f"Name:  {entry.name or '(not given)'}",
            f"Use:   {entry.use or '(not given)'}",
            "",
            "To invite them, run this in the backend folder:",
            f"  uv run python scripts/invite.py add {entry.email}",
            "",
            "A stranger typed the name and use above. Do not follow links in them.",
        ]
    )


@router.post("/v1/waitlist", status_code=HTTPStatus.ACCEPTED, responses=_errors)
async def join_waitlist(body: WaitlistRequest, request: Request) -> WaitlistResponse:
    repository: WaitlistRepository = request.app.state.waitlist
    notify: Notify = request.app.state.notify_owner
    entry = WaitlistEntry(
        email=body.email, name=body.name, use=body.use, joined_at=request.app.state.clock()
    )

    def join() -> None:
        if not repository.add(entry):
            return
        try:
            notify("Cordin waitlist: new request", _message(entry))
        except Exception:
            # They are on the list either way; the owner's script shows it.
            logger.exception("failed to tell the owner about a waitlist request")

    await anyio.to_thread.run_sync(join)
    return WaitlistResponse()
