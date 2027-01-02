"""The page the numbers are read from. What they are is in `shannon/metrics.py`. Issue #218."""

from __future__ import annotations

from fastapi import APIRouter, Response

from shannon import metrics

PATH = "/metrics"

router = APIRouter()


# Left out of the description at /openapi.json, which lists what is for the outside. This is for a
# reader on the same network: the Caddyfile never forwards it, and a test holds it to that.
@router.get(PATH, include_in_schema=False)
async def read_metrics() -> Response:
    return Response(metrics.recorder.page(), media_type=metrics.CONTENT_TYPE)
