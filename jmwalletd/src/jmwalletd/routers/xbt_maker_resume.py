"""Earn auto-resume switch, set from Jam's Earn page (JoinBlaket).

* ``GET  /xbt/maker-resume``  ``{"enabled": bool}`` (on by default)
* ``POST /xbt/maker-resume``  ``{"enabled": bool}`` saves it in
  ``<data_dir>/xbt-maker-resume.json`` (mode 600)

On: Earn comes back after a restart once the wallet is unlocked, and a failed
maker is retried (see ``jmwalletd.maker_resume``). Off: neither, as upstream.
Turning it off also drops an automatic start that is still waiting.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from loguru import logger
from pydantic import BaseModel

from jmwalletd.deps import get_daemon_state, require_auth
from jmwalletd.maker_resume import cancel_maker_resume, load_auto_resume, save_auto_resume
from jmwalletd.state import DaemonState

router = APIRouter()


class MakerResumeSetting(BaseModel):
    enabled: bool


@router.get("/xbt/maker-resume", operation_id="xbtmakerresumeget")
async def get_maker_resume(
    _auth: dict[str, Any] = Depends(require_auth),
    state: DaemonState = Depends(get_daemon_state),
) -> MakerResumeSetting:
    return MakerResumeSetting(enabled=load_auto_resume(state.data_dir))


@router.post("/xbt/maker-resume", operation_id="xbtmakerresumeset")
async def set_maker_resume(
    body: MakerResumeSetting,
    _auth: dict[str, Any] = Depends(require_auth),
    state: DaemonState = Depends(get_daemon_state),
) -> MakerResumeSetting:
    try:
        save_auto_resume(state.data_dir, body.enabled)
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"Could not save the setting: {e}") from e
    if not body.enabled:
        cancel_maker_resume(state)
    logger.info(f"Earn automatic resume {'on' if body.enabled else 'off'}")
    return MakerResumeSetting(enabled=body.enabled)
