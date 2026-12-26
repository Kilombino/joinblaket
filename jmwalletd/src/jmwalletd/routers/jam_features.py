"""Jam's own API (``/jam/api/v0``): optional features and the daemon log.

Jam asks ``/jam/api/v0/features`` which optional features the backend offers and
enables "Show logs" only when ``logs`` is on. The log itself is fetched from
``/jam/api/v0/log/jmwalletd_stdout.log``. jm-ng has no log file, so that name is
served from the same in-memory buffer as ``/api/v1/logs``, with the same auth.
Any other file name is a 404: nothing here touches the filesystem.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse, PlainTextResponse

from jmwalletd.deps import require_auth
from jmwalletd.log_buffer import get_log_buffer

JMWALLETD_LOG_FILE_NAME = "jmwalletd_stdout.log"

router = APIRouter()


@router.get("/features", operation_id="jamfeatures")
async def get_features() -> JSONResponse:
    """Optional features this backend offers (Jam's legacy object form).

    JoinBlaket: ``xbt_multi_jar_direct_send`` = the direct-send request takes
    ``multi_jar`` (inputs from several jars); Jam offers that option only then.
    ``xbt_multi_jar_coinjoin`` = the same for ``/taker/coinjoin`` and
    ``/taker/max-coinjoin``. ``xbt_maker_all_jars`` = ``/api/v1/xbt/maker-all-jars``
    exists (Earn's "use all jars together" switch).
    ``xbt_multi_jar_change_address`` = a send with coins of several jars sends
    its change to jar 0 at an address Jam shows first:
    ``GET /api/v1/wallet/{name}/xbt/multi-jar-change-address``, ``change_address``
    on direct-send and coinjoin, ``POST .../xbt/multi-jar-send-preview``.
    """
    return JSONResponse(
        content={
            "features": {
                "logs": True,
                "xbt_multi_jar_direct_send": True,
                "xbt_multi_jar_coinjoin": True,
                "xbt_maker_all_jars": True,
                "xbt_multi_jar_change_address": True,
            }
        }
    )


@router.get("/log/{file_name}", operation_id="jamlog", response_class=PlainTextResponse)
async def get_log(
    file_name: str, _auth: dict[str, Any] = Depends(require_auth)
) -> PlainTextResponse:
    """Return the in-memory daemon log under the file name Jam asks for."""
    if file_name != JMWALLETD_LOG_FILE_NAME:
        raise HTTPException(status_code=404, detail="Not found")
    return PlainTextResponse(content=get_log_buffer().text())
