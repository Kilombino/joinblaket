"""Jar 0 merge switch for the maker, set from Jam's Earn page (JoinBlaket).

* ``GET  /xbt/maker-md0``  the switch, what the running maker uses, and how much
  the jar 0 privacy rule lowers the offer
* ``POST /xbt/maker-md0``  ``{"enabled": bool}``; applies the next time Earn starts

See ``jmwalletd.maker_md0``.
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
from jmwalletd.maker_md0 import effective_md0_merge, md0_offer_limit, save_md0_merge
from jmwalletd.state import DaemonState

router = APIRouter()


class Md0MergeSetting(BaseModel):
    enabled: bool


class Md0MergeStatus(BaseModel):
    enabled: bool
    # What the running maker was started with (None when Earn is off).
    running_enabled: bool | None = None
    # True when Earn runs with the other value: the change applies at the next start.
    applies_on_restart: bool = False
    md0_offer_balance: int | None = None
    md0_total_balance: int | None = None
    offer_max_now: int | None = None
    offer_max_if_enabled: int | None = None
    limited: bool = False


def _running_value(state: DaemonState) -> bool | None:
    maker = state._maker_ref
    if not state.maker_running or maker is None:
        return None
    value = getattr(getattr(maker, "config", None), "allow_mixdepth_zero_merge", None)
    return value if isinstance(value, bool) else None


async def _status(state: DaemonState, token: str | None) -> Md0MergeStatus:
    settings = get_settings()
    enabled = effective_md0_merge(state.data_dir, settings)
    running = _running_value(state)
    status = Md0MergeStatus(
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
        limit = await md0_offer_limit(ws, min_confirmations=settings.maker.min_confirmations)
    except Exception:
        logger.bind(sensitive=True).exception("Could not compute the jar 0 offer limit")
        return status
    require_wallet_session(state, token, state.wallet_name)
    status.md0_offer_balance = limit.md0_offer_balance
    status.md0_total_balance = limit.md0_total_balance
    status.offer_max_now = limit.offer_max_now
    status.offer_max_if_enabled = limit.offer_max_if_enabled
    status.limited = limit.limited and not enabled
    return status


@router.get("/xbt/maker-md0", operation_id="xbtmakermd0get")
async def get_maker_md0(
    _auth: dict[str, Any] = Depends(require_auth),
    state: DaemonState = Depends(get_daemon_state),
    token: str | None = Depends(get_optional_token),
) -> Md0MergeStatus:
    return await _status(state, token)


@router.post("/xbt/maker-md0", operation_id="xbtmakermd0set")
async def set_maker_md0(
    body: Md0MergeSetting,
    _auth: dict[str, Any] = Depends(require_auth),
    state: DaemonState = Depends(get_daemon_state),
    token: str | None = Depends(get_optional_token),
) -> Md0MergeStatus:
    try:
        save_md0_merge(state.data_dir, body.enabled)
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"Could not save the setting: {e}") from e
    logger.info(f"Jar 0 merge for the maker {'on' if body.enabled else 'off'} (next Earn start)")
    return await _status(state, token)
