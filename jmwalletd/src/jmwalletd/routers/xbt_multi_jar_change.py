"""Change to jar 0 for sends with coins of several jars (JoinBlaket).

A send that spends coins of SEVERAL jars (direct send or CoinJoin with
``multi_jar``) sends its change to jar 0 (Apricot), whatever the jars of the
inputs, and Jam shows the full change address before the user confirms. So the
engine picks the address and Jam passes it back as ``change_address``; the
transaction then uses exactly that address or the request is refused.

* ``GET  /wallet/{walletname}/xbt/multi-jar-change-address``
  ``{"address", "mixdepth": 0, "index"}``: the next change address of jar 0,
  durably reserved (never handed to anything else). Asking again returns the
  same address while it stays unused in this wallet session, so looking at the
  Send page many times does not open a gap of skipped addresses.
* ``POST /wallet/{walletname}/xbt/multi-jar-send-preview`` (direct-send body,
  with ``multi_jar`` and ``change_address``): builds and signs the direct send
  WITHOUT broadcasting it and reports the fee and the change at the base fee
  rate (the real send randomizes the rate up to ``tx_fee_factor`` above, so
  the change can be a little smaller), plus the change address the
  transaction uses.

Advertised as ``xbt_multi_jar_change_address`` in ``/jam/api/v0/features``.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from loguru import logger
from pydantic import BaseModel

from jmwalletd.deps import (
    get_daemon_state,
    get_optional_token,
    require_auth,
    require_wallet_match,
    require_wallet_session,
)
from jmwalletd.errors import InvalidRequestFormat, InvalidToken, TransactionFailed
from jmwalletd.models import DirectSendRequest
from jmwalletd.state import DaemonState

router = APIRouter()


class MultiJarChangeAddress(BaseModel):
    address: str
    mixdepth: int
    index: int


class MultiJarSendPreview(BaseModel):
    send_amount: int
    fee: int
    fee_rate: float
    change_amount: int
    change_address: str
    num_inputs: int
    num_outputs: int
    input_mixdepths: list[int]


def _pending_key(walletname: str, generation: int) -> str:
    return f"{walletname}\0{generation}"


@router.get(
    "/wallet/{walletname}/xbt/multi-jar-change-address",
    operation_id="xbtmultijarchangeaddress",
)
async def get_multi_jar_change_address(
    walletname: str,
    _auth: dict[str, Any] = Depends(require_auth),
    _wallet: None = Depends(require_wallet_match),
    state: DaemonState = Depends(get_daemon_state),
    token: str | None = Depends(get_optional_token),
) -> MultiJarChangeAddress:
    from jmwallet.wallet.spend import MULTI_JAR_CHANGE_MIXDEPTH, check_multi_jar_change_address

    ws, generation = require_wallet_session(state, token, walletname)
    key = _pending_key(walletname, generation)
    pending = state.xbt_multi_jar_change.get(key)
    if pending is not None:
        try:
            address, index = check_multi_jar_change_address(ws, pending)
            return MultiJarChangeAddress(
                address=address, mixdepth=MULTI_JAR_CHANGE_MIXDEPTH, index=index
            )
        except ValueError:
            pass  # used since (sent, or shared in a CoinJoin): take the next one
    address = ws.get_new_internal_address(MULTI_JAR_CHANGE_MIXDEPTH)
    _canonical, index = check_multi_jar_change_address(ws, address)
    # Older sessions of this daemon are gone; keep only the current one.
    state.xbt_multi_jar_change = {key: address}
    return MultiJarChangeAddress(address=address, mixdepth=MULTI_JAR_CHANGE_MIXDEPTH, index=index)


@router.post(
    "/wallet/{walletname}/xbt/multi-jar-send-preview",
    operation_id="xbtmultijarsendpreview",
)
async def preview_multi_jar_send(
    walletname: str,
    body: DirectSendRequest,
    _auth: dict[str, Any] = Depends(require_auth),
    _wallet: None = Depends(require_wallet_match),
    state: DaemonState = Depends(get_daemon_state),
    token: str | None = Depends(get_optional_token),
) -> MultiJarSendPreview:
    from jmcore.settings import get_settings
    from jmwallet.wallet.spend import prepare_direct_send
    from jmwalletd.fee_policy import resolve_policy_fee_overrides

    ws, generation = require_wallet_session(state, token, walletname)
    if not body.multi_jar or body.change_address is None or not body.input_utxos:
        # Without a given change address the preview would reserve one.
        raise InvalidRequestFormat("The preview needs multi_jar, input_utxos and change_address")

    def authorization_check() -> None:
        current_ws, current_generation = require_wallet_session(state, token, walletname)
        if current_ws is not ws or current_generation != generation:
            raise InvalidToken("The wallet session has ended.")

    fee_overrides = resolve_policy_fee_overrides(state.config_overrides, request_tx_fee=body.txfee)
    settings = get_settings()
    fee_target_blocks = fee_overrides.block_target
    if fee_overrides.fee_rate is None and fee_target_blocks is None:
        fee_target_blocks = settings.wallet.default_fee_block_target
    kwargs: dict[str, Any] = {}
    if fee_target_blocks is not None:
        kwargs["fee_target_blocks"] = fee_target_blocks
    try:
        # Same fresh view of the coins as the send itself (jmwalletd.send).
        await ws.sync_with_registered_bonds()
        authorization_check()
        prepared = await prepare_direct_send(
            wallet=ws,
            backend=ws.backend,
            mixdepth=body.mixdepth,
            amount_sats=body.amount_sats,
            destination=body.destination,
            fee_rate=fee_overrides.fee_rate,
            tx_fee_factor=0.0,
            max_fee_rate_sat_vb=settings.wallet.max_fee_rate_sat_vb,
            input_utxos=body.input_utxos,
            rbf=body.rbf,
            authorization_check=authorization_check,
            multi_jar=True,
            change_address=body.change_address,
            **kwargs,
        )
    except (InvalidToken, InvalidRequestFormat):
        raise
    except ValueError as exc:
        raise InvalidRequestFormat(str(exc)) from exc
    except Exception as exc:
        logger.error("Multi-jar send preview failed")
        logger.bind(sensitive=True).exception("Multi-jar send preview failed")
        raise TransactionFailed(str(exc)) from exc

    by_outpoint = {
        (u.txid, u.vout): u.mixdepth
        for md in range(ws.mixdepth_count)
        for u in ws.utxo_cache.get(md, [])
    }
    mixdepths = sorted({by_outpoint[o] for o in prepared.selected_utxos if o in by_outpoint})
    return MultiJarSendPreview(
        send_amount=prepared.send_amount,
        fee=prepared.fee,
        fee_rate=prepared.fee_rate,
        change_amount=prepared.change_amount,
        change_address=prepared.change_address,
        num_inputs=prepared.num_inputs,
        num_outputs=prepared.num_outputs,
        input_mixdepths=mixdepths,
    )
