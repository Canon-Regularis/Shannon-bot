from __future__ import annotations

import json
import logging
import re
from collections.abc import Sequence

from fastapi import APIRouter, Header, HTTPException, Request, status
from pydantic import BaseModel
from sqlalchemy.exc import TimeoutError as NoConnectionToSpare
from starlette.requests import ClientDisconnect

from shannon.api.dependencies import (
    DeliveryQueueDep,
    EventIntake,
    EventRouterDep,
    SettingsDep,
)
from shannon.domain.json import JsonObject, is_json_object
from shannon.github.webhooks.events import WebhookOutcome
from shannon.github.webhooks.signature import SignatureResult, verify_any
from shannon.github.webhooks.subjects import number_in, repository_in
from shannon.logs import bind
from shannon.services.delivery.queue import DeliveryInbox

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhooks", tags=["webhooks"])


# What the two headers look like when GitHub sends them. Anybody can send anything in them, and they
# go on the log's lines before the signature is checked, so one of another shape stays off. Never
# cut to fit: half an id finds nothing, or another delivery. Issue #216.
_DELIVERY_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
_EVENT = re.compile(r"[a-z0-9_]{1,64}")


class WebhookResponse(BaseModel):
    status: WebhookOutcome
    event: str
    action: str | None = None


@router.post("/github", response_model=WebhookResponse)
async def receive_github_webhook(
    request: Request,
    event_router: EventRouterDep,
    settings: SettingsDep,
    queue: DeliveryQueueDep,
    x_github_event: str = Header(default=""),
    x_github_delivery: str = Header(default=""),
    x_hub_signature_256: str | None = Header(default=None),
) -> WebhookResponse:
    bind(
        delivery_id=x_github_delivery if _DELIVERY_ID.fullmatch(x_github_delivery) else None,
        event=x_github_event if _EVENT.fullmatch(x_github_event) else None,
    )
    if not x_github_event:
        logger.warning("rejecting a delivery with no X-GitHub-Event header")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="X-GitHub-Event header is missing"
        )
    if not x_github_delivery:
        logger.warning("rejecting a delivery with no X-GitHub-Delivery header")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="X-GitHub-Delivery header is missing"
        )

    body = await _read_within_limit(request)
    _require_valid_signature(
        body,
        (
            settings.github_app_webhook_secret.get_secret_value(),
            settings.github_webhook_secret.get_secret_value(),
        ),
        x_hub_signature_256,
    )
    payload = _decode(body)
    action = payload.get("action")
    number = number_in(payload)
    bind(
        repository=repository_in(payload),
        github_object=f"#{number}" if number is not None else None,
        action=action if isinstance(action, str) else None,
    )
    if action is not None and not isinstance(action, str):
        logger.warning("rejecting a delivery whose action is not text")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Payload action must be a string"
        )

    outcome = await _accept(
        queue,
        event_router,
        event=x_github_event,
        delivery_id=x_github_delivery,
        action=action,
        payload=payload,
    )
    logger.info(
        "webhook %s.%s delivery=%s outcome=%s", x_github_event, action, x_github_delivery, outcome
    )
    return WebhookResponse(status=outcome, event=x_github_event, action=action)


async def _accept(
    queue: DeliveryInbox | None,
    event_router: EventIntake,
    *,
    event: str,
    delivery_id: str,
    action: str | None,
    payload: JsonObject,
) -> WebhookOutcome:
    """Write the delivery down and answer. The work happens in the worker.

    GitHub gives an endpoint ten seconds and never redelivers one it recorded as failed, so
    nothing below this line talks to Discord.
    """
    # Recording a repeat of an event we would ignore anyway only grows the queue.
    if not event_router.will_act_on(event, action, payload):
        return WebhookOutcome.IGNORED

    # No queue means nowhere to put the work, so it runs inline: that is how route tests run.
    if queue is None:
        return await event_router.dispatch(event, action, payload)

    try:
        accepted = await queue.enqueue(delivery_id, event, payload)
    except NoConnectionToSpare as exc:
        # 503 rather than the 500 an unhandled error would be: the delivery log then shows a full
        # pool, not a crash. GitHub retries neither on its own, so the delivery is not recorded
        # until someone presses Redeliver on it.
        logger.error("no connection to record delivery %s, asking GitHub to retry", delivery_id)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="No database connection to spare, retry this delivery",
        ) from exc
    if not accepted:
        return WebhookOutcome.DUPLICATE
    return WebhookOutcome.ACCEPTED


# GitHub will not send a payload larger than this, and says so. The endpoint is open to the
# internet and the signature covers the whole body, so the limit is applied during the read.
MAX_BODY_BYTES = 25 * 1024 * 1024


def _too_large() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_413_CONTENT_TOO_LARGE,
        detail="Body is larger than GitHub will ever send",
    )


async def _read_within_limit(request: Request) -> bytes:
    """Read the body, giving up once it goes past what GitHub would ever send.

    Content-Length is only a free early exit: nothing obliges a client to send it, so an
    anonymous caller can stream a chunked request of any size before anything is verified.
    """
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        logger.warning("rejecting a delivery declaring %s bytes", declared)
        raise _too_large()

    chunks: list[bytes] = []
    size = 0
    try:
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_BODY_BYTES:
                logger.warning("rejecting a delivery still arriving past %s bytes", MAX_BODY_BYTES)
                raise _too_large()
            chunks.append(chunk)
    except ClientDisconnect as gone:
        # A sender that hangs up mid-body is not this process failing. Left to propagate, it
        # became an ERROR traceback in the log, which anybody could write by starting a POST and
        # dropping it (#266). One line, and nothing is recorded. The 400 only ends the request
        # cleanly: uvicorn sends nothing to a sender that has already gone.
        logger.warning("abandoning a delivery whose sender left after %s bytes", size)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="The body did not arrive whole"
        ) from gone
    return b"".join(chunks)


_SIGNATURE_FAILURES = {
    SignatureResult.MISSING: "X-Hub-Signature-256 header is missing",
    SignatureResult.MALFORMED: "X-Hub-Signature-256 header is malformed",
    SignatureResult.INVALID: "Signature does not match the request body",
}


def _require_valid_signature(body: bytes, secrets: Sequence[str], header_value: str | None) -> None:
    """Accept a delivery signed with any secret this deployment knows.

    Two secrets for the changeover window. GitHub gives the repository webhook and the App's own
    different delivery ids, so nothing dedupes the two copies and every commit line posts twice.
    """
    result = verify_any(body, secrets, header_value)
    if result is SignatureResult.VALID:
        return
    # Fail closed. An unconfigured secret would otherwise let anyone post events.
    if not any(secrets):
        logger.error(
            "neither SHANNON_GITHUB_APP_WEBHOOK_SECRET nor SHANNON_GITHUB_WEBHOOK_SECRET is "
            "set, rejecting delivery"
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Webhook secret is not configured",
        )

    logger.warning("rejecting webhook delivery: %s", result)
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED, detail=_SIGNATURE_FAILURES[result]
    )


def _decode(body: bytes) -> JsonObject:
    """The body as something checked, which is what `domain.json` exists to hand back.

    `is_json_object` rather than `isinstance(payload, dict)`: only the guard carries the key
    type onwards.
    """
    try:
        payload: object = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        # Signed, so GitHub sent it. Nothing of the body is said.
        logger.warning("rejecting a delivery whose body is not JSON")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Body is not valid JSON"
        ) from exc

    if not is_json_object(payload):
        logger.warning("rejecting a delivery whose body is not a JSON object")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Body must be a JSON object"
        )
    return payload
