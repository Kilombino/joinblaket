"""Use all jars together for the maker, set from Jam's Earn page (JoinBlaket).

* ``GET  /xbt/maker-all-jars``  the switch, what the running maker uses, and the
  offer with one jar and with all jars together
* ``POST /xbt/maker-all-jars``  ``{"enabled": bool}``; applies the next time Earn starts

See ``jmwalletd.maker_all_jars`` and ``maker.all_jars``.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from loguru import logger
from pydantic import BaseModel

from jmcore.settings import get_settings
from jmwalletd.deps import (
    get_daemon_state,
    get_optional_token,
    require_auth,
    require_wallet_session,
)
from jmwalletd.maker_all_jars import all_jars_offer_limit, effective_all_jars, save_all_jars
from jmwalletd.state import DaemonState

router = APIRouter()


class AllJarsSetting(BaseModel):
    enabled: bool


class AllJarsStatus(BaseModel):
    enabled: bool
    # What the running maker was started with (None when Earn is off).
    running_enabled: bool | None = None
    # True when Earn runs with the other value: the change applies at the next start.
    applies_on_restart: bool = False
    offer_max_one_jar: int | None = None
    offer_max_all_jars: int | None = None
    max_inputs: int | None = None


def _running_value(state: DaemonState) -> bool | None:
    maker = state._maker_ref
    if not state.maker_running or maker is None:
        return None
    value = getattr(getattr(maker, "config", None), "merge_all_mixdepths", None)
    return value if isinstance(value, bool) else None


async def _status(state: DaemonState, token: str | None) -> AllJarsStatus:
    settings = get_settings()
    enabled = effective_all_jars(state.data_dir, settings)
    running = _running_value(state)
    status = AllJarsStatus(
        enabled=enabled,
        running_enabled=running,
        applies_on_restart=running is not None and running != enabled,
    )
    ws = state.wallet_service
    if ws is None:
        return status
    try:
        # Fresh coins, as the wallet pages do (/utxos, /display), unless Core is rescanning.
        rescanning, _progress = await state.live_rescan_status()
        if not rescanning:
            await ws.sync_with_registered_bonds()
        limit = await all_jars_offer_limit(ws, data_dir=state.data_dir, settings=settings)
    except Exception:
        logger.bind(sensitive=True).exception("Could not compute the all-jars offer")
        return status
    require_wallet_session(state, token, state.wallet_name)
    status.offer_max_one_jar = limit.offer_max_one_jar
    status.offer_max_all_jars = limit.offer_max_all_jars
    status.max_inputs = limit.max_inputs
    return status


@router.get("/xbt/maker-all-jars", operation_id="xbtmakeralljarsget")
async def get_maker_all_jars(
    _auth: dict[str, Any] = Depends(require_auth),
    state: DaemonState = Depends(get_daemon_state),
    token: str | None = Depends(get_optional_token),
) -> AllJarsStatus:
    return await _status(state, token)


@router.post("/xbt/maker-all-jars", operation_id="xbtmakeralljarsset")
async def set_maker_all_jars(
    body: AllJarsSetting,
    _auth: dict[str, Any] = Depends(require_auth),
    state: DaemonState = Depends(get_daemon_state),
    token: str | None = Depends(get_optional_token),
) -> AllJarsStatus:
    try:
        save_all_jars(state.data_dir, body.enabled)
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"Could not save the setting: {e}") from e
    logger.info(
        f"All jars together for the maker {'on' if body.enabled else 'off'} (next Earn start)"
    )
    return await _status(state, token)
