"""Maker and taker (coinjoin) endpoints."""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any, cast
from uuid import uuid4

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from loguru import logger

from jmcore.paths import remove_nick_state, write_nick_state
from jmcore.settings import get_settings
from jmwalletd.deps import (
    get_daemon_state,
    get_optional_token,
    require_auth,
    require_wallet_match,
    require_wallet_session,
)
from jmwalletd.errors import (
    ActionNotAllowed,
    BackendNotReady,
    InvalidRequestFormat,
    InvalidToken,
    NoWalletFound,
    ServiceAlreadyStarted,
    ServiceNotStarted,
    TransactionFailed,
    WalletNotFound,
)
from jmwalletd.maker_all_jars import load_all_jars
from jmwalletd.maker_md0 import load_md0_merge
from jmwalletd.maker_resume import (
    MAKER_RETRY_RESET_AFTER,
    MakerParams,
    cancel_maker_resume,
    clear_maker_wanted,
    load_auto_resume,
    maker_retry_delay,
    save_maker_wanted,
)
from jmwalletd.models import (
    DirectSendRequest,
    DirectSendResponse,
    DoCoinjoinRequest,
    DoCoinjoinResponse,
    MaxCoinjoinResponse,
    StartMakerRequest,
    TakerStatusResponse,
    TxInfo,
    TxInput,
    TxOutput,
)
from jmwalletd.state import CoinjoinState, DaemonState

router = APIRouter()

# Sanity bound for the mixdepth query parameter (wallets use 5; the wallet's
# own mixdepth_count is checked in the handler).
MAX_MIXDEPTH_QUERY = 100
# Sanity bound for repeated ``input_utxos`` on taker/max-coinjoin.
MAX_INPUT_UTXOS_QUERY = 500


async def _validated_explicit_inputs(
    ws: Any,
    mixdepth: int,
    input_utxos: list[str],
    *,
    min_confirmations: int,
    multi_jar: bool = False,
) -> list[Any]:
    """Resolve ``input_utxos`` with the taker's explicit-input rules.

    Mirrors ``Taker._resolve_explicit_input_utxos`` (the check a
    ``taker/coinjoin`` with the same list runs): fidelity bonds are always
    refused, locked or expired. Problems become a 400 with the reason.
    JoinBlaket: ``multi_jar`` admits inputs of several jars (``mixdepth`` =
    change jar, it must hold one of them).
    """
    from jmwallet.wallet.spend import resolve_input_utxos, resolve_multi_jar_input_utxos

    try:
        if multi_jar:
            for md in range(ws.mixdepth_count):
                await ws.get_utxos(md)
            selected = await resolve_multi_jar_input_utxos(
                wallet=ws, change_mixdepth=mixdepth, input_utxos=input_utxos
            )
        else:
            selected, _cutoff = await resolve_input_utxos(
                wallet=ws,
                backend=ws.backend,
                mixdepth=mixdepth,
                input_utxos=input_utxos,
                allow_fidelity_bonds=False,
            )
    except ValueError as exc:
        raise InvalidRequestFormat(str(exc)) from exc
    reserved = ws.get_locked_input_outpoints()
    for utxo in selected:
        if (utxo.txid, utxo.vout) in reserved:
            raise InvalidRequestFormat(
                f"Input UTXO {utxo.txid}:{utxo.vout} is locked by another in-flight CoinJoin"
            )
        if utxo.confirmations < min_confirmations:
            raise InvalidRequestFormat(
                f"Input UTXO {utxo.txid}:{utxo.vout} has {utxo.confirmations} "
                f"confirmation(s); CoinJoin requires at least {min_confirmations} "
                "(taker_utxo_age)"
            )
    return selected


def build_coinjoin_taker_config(
    *,
    body: Any,
    mnemonic: Any,
    jm_settings: Any,
    taker_config_cls: Any,
    config_overrides: dict[str, dict[str, str]] | None = None,
    passphrase: str = "",
) -> Any:
    """Build a ``TakerConfig`` for a one-shot ``do_coinjoin`` request.

    Delegates to :func:`taker.config_builder.build_taker_config_kwargs` (the
    same mapping the CLI taker and tumbler use) so a CoinJoin started through
    the daemon honors every ``[taker]`` policy setting (passed via config or
    ``TAKER__*`` env). This endpoint used to hand-maintain a mirror of that
    mapping, which silently drifted twice (issue #530, then the adaptive
    orderbook-wait knobs).

    In particular ``minimum_makers`` is capped against the requested
    ``counterparties``: a request for fewer makers than the policy
    ``minimum_makers`` would otherwise select a valid N-maker
    CoinJoin and then reject it with ``Not enough makers selected: N``.

    ``config_overrides`` is the daemon's in-memory ``configset`` store; the
    fee policy JAM writes there (``[POLICY] tx_fees`` etc.) is applied on top
    of the settings so a sat/vB rate chosen in the UI is honored (issue #566).
    A ``txfee`` on the request itself (the fee picked on JAM's Send page)
    takes precedence over ``tx_fees`` for this CoinJoin only (issue #636).
    """
    from jmwalletd.fee_policy import resolve_policy_fee_overrides
    from taker.config_builder import build_taker_config_kwargs

    fee_overrides = resolve_policy_fee_overrides(config_overrides, request_tx_fee=body.txfee)
    kwargs = build_taker_config_kwargs(
        jm_settings,
        mnemonic,
        passphrase,
        amount=body.amount_sats,
        destination=body.destination,
        mixdepth=body.mixdepth,
        counterparties=int(body.counterparties),
        max_abs_fee=fee_overrides.max_cj_fee_abs,
        max_rel_fee=fee_overrides.max_cj_fee_rel,
        max_sweep_fee_change=fee_overrides.max_sweep_fee_change,
        fee_rate=fee_overrides.fee_rate,
        block_target=fee_overrides.block_target,
        tx_fee_factor=fee_overrides.tx_fee_factor,
    )
    return taker_config_cls(**kwargs)


# ---------------------------------------------------------------------------
# POST /api/v1/wallet/{walletname}/taker/direct-send
# ---------------------------------------------------------------------------
@router.post("/wallet/{walletname}/taker/direct-send", operation_id="directsend")
async def direct_send(
    walletname: str,
    body: DirectSendRequest,
    _auth: dict[str, Any] = Depends(require_auth),
    _wallet: None = Depends(require_wallet_match),
    state: DaemonState = Depends(get_daemon_state),
    token: str | None = Depends(get_optional_token),
) -> DirectSendResponse:
    """Send bitcoin directly (without coinjoin)."""
    ws, generation = require_wallet_session(state, token, walletname)
    if state.taker_running:
        raise ActionNotAllowed("A coinjoin is already in progress.")

    def authorization_check() -> None:
        current_ws, current_generation = require_wallet_session(state, token, walletname)
        if current_ws is not ws or current_generation != generation:
            raise InvalidToken("The wallet session has ended.")

    try:
        from jmwalletd.fee_policy import resolve_policy_fee_overrides
        from jmwalletd.send import do_direct_send

        # Honor the fee policy JAM stores via configset ([POLICY] tx_fees):
        # a manual sat/vB rate or block target set in the UI applies to
        # direct sends too (issue #566). A txfee on the request (the fee
        # picked on JAM's Send page) takes precedence for this send only
        # (issue #636).
        fee_overrides = resolve_policy_fee_overrides(
            state.config_overrides, request_tx_fee=body.txfee
        )
        settings = get_settings()
        fee_target_blocks = fee_overrides.block_target
        if fee_overrides.fee_rate is None and fee_target_blocks is None:
            fee_target_blocks = settings.wallet.default_fee_block_target
        tx_result = await do_direct_send(
            wallet_service=ws,
            mixdepth=body.mixdepth,
            amount_sats=body.amount_sats,
            destination=body.destination,
            fee_rate=fee_overrides.fee_rate,
            fee_target_blocks=fee_target_blocks,
            tx_fee_factor=(
                fee_overrides.tx_fee_factor
                if fee_overrides.tx_fee_factor is not None
                else settings.taker.tx_fee_factor
            ),
            max_fee_rate_sat_vb=settings.wallet.max_fee_rate_sat_vb,
            input_utxos=body.input_utxos,
            rbf=body.rbf,
            authorization_check=authorization_check,
            multi_jar=body.multi_jar,
            change_address=body.change_address,
        )
    except (InvalidToken, WalletNotFound, NoWalletFound):
        raise
    except ValueError as exc:
        raise InvalidRequestFormat(str(exc)) from exc
    except Exception as exc:
        logger.error("Direct send failed")
        logger.bind(sensitive=True).exception("Direct send failed")
        raise TransactionFailed(str(exc)) from exc

    # Build the txinfo response.
    txinfo = _build_txinfo(tx_result)

    # Notify WebSocket clients about the transaction immediately, and mark it
    # so the background transaction monitor does not emit a duplicate
    # first-seen notification for the same txid (it still reports confirmation).
    if state.wallet_generation == generation:
        state.mark_tx_broadcast(txinfo.txid)
        state.broadcast_ws({"txid": txinfo.txid, "txdetails": txinfo.model_dump()})

    return DirectSendResponse(txinfo=txinfo)


async def _check_coinjoin_change_address(ws: Any, body: DoCoinjoinRequest) -> None:
    """JoinBlaket: ``change_address`` of a multi-jar CoinJoin (see the model)."""
    from jmwallet.wallet.spend import (
        resolve_multi_jar_input_utxos,
        validate_multi_jar_change_address,
    )

    if not body.multi_jar or not body.input_utxos:
        raise InvalidRequestFormat("change_address needs a multi-jar CoinJoin with input_utxos")
    try:
        for md in range(ws.mixdepth_count):
            await ws.get_utxos(md)
        inputs = await resolve_multi_jar_input_utxos(
            wallet=ws, change_mixdepth=body.mixdepth, input_utxos=body.input_utxos
        )
        validate_multi_jar_change_address(ws, body.change_address, inputs)
    except ValueError as exc:
        raise InvalidRequestFormat(str(exc)) from exc


# ---------------------------------------------------------------------------
# POST /api/v1/wallet/{walletname}/taker/coinjoin
# ---------------------------------------------------------------------------
@router.post("/wallet/{walletname}/taker/coinjoin", status_code=202, operation_id="docoinjoin")
async def do_coinjoin(
    walletname: str,
    body: DoCoinjoinRequest,
    _auth: dict[str, Any] = Depends(require_auth),
    _wallet: None = Depends(require_wallet_match),
    state: DaemonState = Depends(get_daemon_state),
    token: str | None = Depends(get_optional_token),
) -> DoCoinjoinResponse:
    """Initiate a coinjoin transaction (asynchronous).

    Returns the ``run_id`` that ``taker/status`` reports for this run.
    """
    ws, generation = require_wallet_session(state, token, walletname)
    if state.coinjoin_state != CoinjoinState.NOT_RUNNING:
        raise ServiceAlreadyStarted("A coinjoin or maker service is already running.")
    if not state.wallet_mnemonic:
        raise NoWalletFound("Wallet mnemonic not available in daemon state.")
    # JoinBlaket: the jar 0 change address Jam showed is checked up front, so a
    # bad or already used one is a 400 before any maker is contacted.
    if body.change_address is not None:
        await _check_coinjoin_change_address(ws, body)
        ws, generation = require_wallet_session(state, token, walletname)
        if state.coinjoin_state != CoinjoinState.NOT_RUNNING:
            raise ServiceAlreadyStarted("A coinjoin or maker service is already running.")
    mnemonic = state.wallet_mnemonic
    passphrase = state.wallet_bip39_passphrase

    # No await from here until the task exists, so a wallet lock either sees it
    # or has already invalidated this request's token.
    try:
        from jmwalletd._backend import get_backend
        from taker.config import TakerConfig
        from taker.models import TakerState
        from taker.taker import Taker

        state.activate_coinjoin_state(CoinjoinState.TAKER_RUNNING)
        state.last_broadcast_policy = None
        state.last_broadcast_method = None
        state.last_broadcast_fallback_reason = None
        state.last_taker_status = None
        state.last_taker_txid = None
        state.last_taker_error = None
        state.last_taker_error_code = None
        state.last_taker_error_params = None
        run_id = uuid4().hex
        state.taker_run_id = run_id

        async def _run_coinjoin() -> None:
            taker: Any | None = None
            run_exception: Exception | None = None
            cancelled = False
            try:
                jm_settings = get_settings()
                bitcoin_network = (
                    jm_settings.network_config.bitcoin_network or jm_settings.network_config.network
                )
                backend = await get_backend(
                    state.data_dir,
                    force_new=True,
                    mnemonic=mnemonic,
                    network=bitcoin_network.value,
                    passphrase=passphrase,
                )
                if state.wallet_generation != generation:
                    await backend.close()
                    raise InvalidToken("The wallet session has ended.")
                config = build_coinjoin_taker_config(
                    body=body,
                    mnemonic=mnemonic,
                    jm_settings=jm_settings,
                    taker_config_cls=TakerConfig,
                    config_overrides=state.config_overrides,
                    passphrase=passphrase,
                )
                taker = Taker(
                    wallet=ws,
                    backend=backend,
                    config=config,
                )
                state._taker_ref = taker
                await taker.start()
                if state.wallet_generation != generation:
                    raise InvalidToken("The wallet session has ended.")
                await taker.do_coinjoin(
                    amount=body.amount_sats,
                    destination=body.destination,
                    mixdepth=body.mixdepth,
                    counterparty_count=body.counterparties,
                    input_utxos=body.input_utxos,
                    multi_jar=body.multi_jar,
                    change_address=body.change_address,
                )
            except asyncio.CancelledError:
                # /taker/stop cancels this task rather than raising into it, so
                # this only fires for cancellation, never a plain failure.
                # Record it and re-raise so the awaiting stop endpoint still
                # observes the cancellation as normal.
                cancelled = True
                raise
            except Exception as exc:
                run_exception = exc
                logger.error("Coinjoin failed")
                logger.bind(sensitive=True).exception("Coinjoin failed")
            finally:
                # Always tear down the taker so its directory-client and
                # background tasks do not leak. Keep the shared wallet open
                # for any subsequent operation on the daemon.
                if taker is not None:
                    if state.wallet_generation == generation:
                        state.last_broadcast_policy = taker.last_broadcast_policy or None
                        state.last_broadcast_method = taker.last_broadcast_method or None
                        state.last_broadcast_fallback_reason = (
                            taker.last_broadcast_fallback_reason or None
                        )
                    status = taker.state.value if taker.state else None
                    # A raw TakerState like "fetching_orderbook" is only a real
                    # terminal outcome when the taker reached it on its own
                    # (COMPLETE/FAILED). If a stop cancelled the run or an
                    # unhandled exception unwound it mid-phase, that leftover
                    # in-progress phase is not the final word -- normalize it,
                    # unless a broadcast already succeeded (COMPLETE), which
                    # cancellation/an exception during teardown must not erase.
                    if status != TakerState.COMPLETE.value:
                        if cancelled:
                            status = TakerState.CANCELLED.value
                        elif run_exception is not None:
                            status = TakerState.FAILED.value
                    # ``last_failure_reason`` covers the specific failure paths the
                    # taker itself recognizes (e.g. a declined confirmation); fall
                    # back to the exception that unwound this task for anything
                    # else, so a caller polling /taker/status is never left with
                    # a "failed" status and no reason.
                    if state.wallet_generation == generation:
                        state.last_taker_status = status
                        state.last_taker_txid = taker.txid or None
                        state.last_taker_error = taker.last_failure_reason or (
                            str(run_exception) if run_exception is not None else None
                        )
                        if taker.last_failure_reason:
                            state.last_taker_error_code = taker.last_failure_code
                            state.last_taker_error_params = taker.last_failure_params
                        elif run_exception is not None:
                            state.last_taker_error_code = "other"
                            state.last_taker_error_params = {}
                    try:
                        await taker.stop(close_wallet=False)
                    except Exception:
                        logger.error("Taker teardown failed")
                        logger.bind(sensitive=True).exception("Taker teardown failed")
                elif run_exception is not None and state.wallet_generation == generation:
                    # The Taker never got constructed (e.g. config/backend setup
                    # failed) -- still record something explaining why.
                    state.last_taker_status = TakerState.FAILED.value
                    state.last_taker_error = str(run_exception)
                    state.last_taker_error_code = "other"
                    state.last_taker_error_params = {}
                elif cancelled and state.wallet_generation == generation:
                    state.last_taker_status = TakerState.CANCELLED.value
                if state.wallet_generation == generation:
                    state.activate_coinjoin_state(CoinjoinState.NOT_RUNNING)
                    state._taker_ref = None

        state._taker_task = asyncio.create_task(_run_coinjoin())

    except ImportError:
        state.activate_coinjoin_state(CoinjoinState.NOT_RUNNING)
        state.taker_run_id = None
        raise BackendNotReady("Taker module not available.") from None
    except Exception as exc:
        state.activate_coinjoin_state(CoinjoinState.NOT_RUNNING)
        state.taker_run_id = None
        raise BackendNotReady(str(exc)) from exc

    return DoCoinjoinResponse(run_id=run_id)


# ---------------------------------------------------------------------------
# GET /api/v1/wallet/{walletname}/taker/stop
# ---------------------------------------------------------------------------
@router.get("/wallet/{walletname}/taker/stop", status_code=202, operation_id="stopcoinjoin")
async def stop_coinjoin(
    walletname: str,
    _auth: dict[str, Any] = Depends(require_auth),
    _wallet: None = Depends(require_wallet_match),
    state: DaemonState = Depends(get_daemon_state),
    token: str | None = Depends(get_optional_token),
) -> JSONResponse:
    """Stop a running coinjoin/tumbler."""
    require_wallet_session(state, token, walletname)
    if not state.taker_running:
        raise ServiceNotStarted()

    taker = state._taker_ref
    task = state._taker_task
    # Only stop the captured operation, never one installed during an await.
    if taker is not None:
        try:
            await taker.stop()
        except Exception:
            logger.error("Error stopping taker")
            logger.bind(sensitive=True).exception("Error stopping taker")
        require_wallet_session(state, token, walletname)

    if task is not None and not task.done():
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
        require_wallet_session(state, token, walletname)

    if state._taker_task is task:
        state.activate_coinjoin_state(CoinjoinState.NOT_RUNNING)
        state._taker_ref = None
        state._taker_task = None
    return JSONResponse(content={}, status_code=202)


# ---------------------------------------------------------------------------
# GET /api/v1/wallet/{walletname}/taker/status
# ---------------------------------------------------------------------------
@router.get("/wallet/{walletname}/taker/status", operation_id="takerstatus")
async def taker_status(
    walletname: str,
    _auth: dict[str, Any] = Depends(require_auth),
    _wallet: None = Depends(require_wallet_match),
    state: DaemonState = Depends(get_daemon_state),
    token: str | None = Depends(get_optional_token),
) -> TakerStatusResponse:
    """Report the outcome of the most recent single-shot taker/coinjoin call.

    While a run is in progress, reads live off the ``Taker`` instance so
    callers can poll for phase changes; once it tears down, falls back to the
    snapshot ``_run_coinjoin`` took right before doing so. Returns an "empty"
    response (``status`` and ``txid`` both ``None``) if no taker run has
    happened yet this session -- that is not itself evidence of anything.

    ``running`` reflects the single-shot ``taker/coinjoin`` state specifically
    (not ``state.taker_running``, which is also true while a tumbler plan is
    driving its own takers internally): a tumble in progress must not be
    reported as "running" here while showing a stale snapshot from a previous
    single-shot call underneath it.
    """
    require_wallet_session(state, token, walletname)
    running = state.coinjoin_state == CoinjoinState.TAKER_RUNNING
    taker = state._taker_ref
    if taker is not None:
        return TakerStatusResponse(
            running=running,
            status=taker.state.value if taker.state else None,
            txid=taker.txid or None,
            error=taker.last_failure_reason or None,
            broadcast_method=taker.last_broadcast_method or None,
            error_code=taker.last_failure_code,
            error_params=taker.last_failure_params if taker.last_failure_reason else None,
            run_id=state.taker_run_id,
        )

    return TakerStatusResponse(
        running=running,
        status=state.last_taker_status,
        txid=state.last_taker_txid,
        error=state.last_taker_error,
        broadcast_method=state.last_broadcast_method,
        error_code=state.last_taker_error_code,
        error_params=state.last_taker_error_params,
        run_id=state.taker_run_id,
    )


# ---------------------------------------------------------------------------
# GET /api/v1/wallet/{walletname}/taker/max-coinjoin  (JoinBlaket)
# ---------------------------------------------------------------------------
@router.get("/wallet/{walletname}/taker/max-coinjoin", operation_id="maxcoinjoin")
async def max_coinjoin(
    walletname: str,
    mixdepth: int = Query(..., ge=0, le=MAX_MIXDEPTH_QUERY),
    counterparties: int = Query(1, ge=1, le=20),
    txfee: int | None = Query(None, ge=0),
    input_utxos: list[str] | None = Query(None, max_length=MAX_INPUT_UTXOS_QUERY),
    multi_jar: bool = Query(False),
    _auth: dict[str, Any] = Depends(require_auth),
    _wallet: None = Depends(require_wallet_match),
    state: DaemonState = Depends(get_daemon_state),
    token: str | None = Depends(get_optional_token),
) -> MaxCoinjoinResponse:
    """Largest amount one CoinJoin can send from ``mixdepth`` (no sweep).

    Runs the taker's own selection rules (``WalletService.select_utxos`` via
    ``taker.eligibility.estimate_max_coinjoin``) and its fee-rate resolution
    with the current fee policy, so the answer matches what a
    ``taker/coinjoin`` started now would accept. ``txfee`` has the same
    meaning as on ``taker/coinjoin``.

    ``input_utxos`` (repeated ``txid:vout``) asks instead for a CoinJoin that
    spends exactly those inputs, as ``taker/coinjoin`` does with the same
    list: they are validated with the taker's explicit-input rules (this
    mixdepth, unfrozen, never a fidelity bond, ``taker_utxo_age``
    confirmations, not in another round) and the response has
    ``input_count``. Jam uses it to combine jar 0 deposits on request.
    JoinBlaket: with ``multi_jar=true`` the inputs may come from several jars
    (``mixdepth`` = the jar that gets the change), as on ``taker/coinjoin``.
    """
    ws, _generation = require_wallet_session(state, token, walletname)
    if mixdepth >= ws.mixdepth_count:
        raise InvalidRequestFormat(f"mixdepth must be below {ws.mixdepth_count}")
    if not state.wallet_mnemonic:
        raise NoWalletFound("Wallet mnemonic not available in daemon state.")
    try:
        from types import SimpleNamespace

        from taker.coinjoin_session import CoinJoinSession
        from taker.config import TakerConfig
        from taker.eligibility import estimate_max_coinjoin, estimate_max_coinjoin_for_inputs
    except ImportError:
        raise BackendNotReady("Taker module not available.") from None

    body = SimpleNamespace(
        amount_sats=0,
        destination="",
        mixdepth=mixdepth,
        counterparties=counterparties,
        txfee=txfee or None,
    )
    try:
        config = build_coinjoin_taker_config(
            body=body,
            mnemonic=state.wallet_mnemonic,
            jm_settings=get_settings(),
            taker_config_cls=TakerConfig,
            config_overrides=state.config_overrides,
            passphrase=state.wallet_bip39_passphrase,
        )
    except ValueError as exc:
        # Same settings a CoinJoin would use; if they are unusable (e.g. no
        # directory servers) a CoinJoin could not start either.
        raise BackendNotReady(str(exc)) from exc

    session = CoinJoinSession()
    session.attach(
        cast(
            Any,
            SimpleNamespace(wallet=ws, backend=ws.backend, config=config, directory_client=None),
        )
    )
    try:
        base_rate = await session._resolve_fee_rate()
    except Exception as exc:
        raise BackendNotReady(f"Cannot estimate the mining fee: {exc}") from exc
    # Upper end of the per-round fee randomization (tx_fee_factor).
    fee_rate = min(base_rate * (1 + config.tx_fee_factor), config.max_fee_rate_sat_vb)

    await ws.get_utxos(mixdepth)
    if input_utxos is not None:
        inputs = await _validated_explicit_inputs(
            ws,
            mixdepth,
            input_utxos,
            min_confirmations=config.taker_utxo_age,
            multi_jar=multi_jar,
        )
        estimate = estimate_max_coinjoin_for_inputs(
            inputs,
            mixdepth,
            min_confirmations=config.taker_utxo_age,
            amtpercent=config.taker_utxo_amtpercent,
            counterparties=counterparties,
            fee_rate_sat_vb=fee_rate,
            max_abs_fee=int(config.max_cj_fee.abs_fee),
            max_rel_fee=float(config.max_cj_fee.rel_fee),
        )
        return MaxCoinjoinResponse.model_validate(estimate.as_dict())
    estimate = estimate_max_coinjoin(
        ws,
        mixdepth,
        min_confirmations=config.taker_utxo_age,
        amtpercent=config.taker_utxo_amtpercent,
        counterparties=counterparties,
        fee_rate_sat_vb=fee_rate,
        max_abs_fee=int(config.max_cj_fee.abs_fee),
        max_rel_fee=float(config.max_cj_fee.rel_fee),
        reserved_outpoints=ws.get_locked_input_outpoints(),
    )
    return MaxCoinjoinResponse.model_validate(estimate.as_dict())


def launch_maker(
    state: DaemonState,
    ws: Any,
    generation: int,
    params: MakerParams,
    *,
    mnemonic: str,
    passphrase: str,
) -> None:
    """Start the maker task for the loaded wallet session (no await inside).

    A run that ends with an exception is retried with a growing delay while the
    same wallet session stays unlocked and Stop was not pressed. During the
    wait the maker counts as running, so Stop still works.
    """
    from jmwalletd._backend import get_backend
    from jmwalletd.maker_config import build_daemon_maker_config
    from maker.bot import MakerBot

    state.activate_coinjoin_state(CoinjoinState.MAKER_RUNNING)
    state.maker_stop_requested = False

    def _session_wants_maker() -> bool:
        return (
            state.wallet_generation == generation
            and state.wallet_loaded
            and not state.maker_stop_requested
        )

    async def _run_once() -> None:
        maker: MakerBot | None = None
        backend: Any | None = None
        try:
            backend = await get_backend(
                state.data_dir,
                force_new=True,
                wallet_service=ws,
            )
            if state.wallet_generation != generation:
                raise InvalidToken("The wallet session has ended.")
            jm_settings = get_settings()
            config = build_daemon_maker_config(
                jm_settings,
                mnemonic,
                state.data_dir,
                offer_type=params.ordertype,
                min_size=params.minsize,
                cj_fee_relative=params.cjfee_r,
                cj_fee_absolute=params.cjfee_a,
                tx_fee_contribution=params.txfee,
                passphrase=passphrase,
                # Jam's "combine jar 0 deposits" switch, read at every (re)start.
                allow_mixdepth_zero_merge=load_md0_merge(state.data_dir),
                # Jam's "use all jars together" switch, read at every (re)start.
                merge_all_mixdepths=load_all_jars(state.data_dir),
            )

            def _publish_maker_nick(_old_nick: str, new_nick: str) -> None:
                if state.wallet_generation == generation:
                    state.nickname = new_nick
                    write_nick_state(state.data_dir, "maker", new_nick)

            maker = MakerBot(
                wallet=ws,
                backend=backend,
                config=config,
                nick_change_callback=_publish_maker_nick,
            )
            state._maker_ref = maker
            state.nickname = maker.nick
            write_nick_state(state.data_dir, "maker", maker.nick)

            await maker.start()
            # NOTE: maker.start() blocks until shutdown (it awaits
            # asyncio.gather on listen tasks).  The session endpoint
            # now reads current_offers directly from the maker ref,
            # so there is nothing to do here.
        finally:
            if maker is not None:
                try:
                    await maker.stop()
                except Exception:
                    logger.error("Error stopping maker after its run ended")
                    logger.bind(sensitive=True).exception(
                        "Error stopping maker after its run ended"
                    )
            if backend is not None:
                try:
                    await backend.close()
                except Exception:
                    logger.error("Error closing maker blockchain backend")
                    logger.bind(sensitive=True).exception("Error closing maker blockchain backend")
            if state.wallet_generation == generation:
                state.offer_list = None
                state.nickname = None
                state._maker_ref = None
                remove_nick_state(state.data_dir, "maker")

    async def _run_maker() -> None:
        loop = asyncio.get_running_loop()
        attempt = 0
        try:
            while True:
                started = loop.time()
                try:
                    await _run_once()
                    return
                except Exception:
                    logger.error("Maker failed")
                    logger.bind(sensitive=True).exception("Maker failed")
                if not _session_wants_maker():
                    return
                if not load_auto_resume(state.data_dir):
                    logger.info("Earn: automatic resume is off, so the maker is not retried")
                    return
                if loop.time() - started >= MAKER_RETRY_RESET_AFTER:
                    attempt = 0
                attempt += 1
                delay = maker_retry_delay(attempt)
                logger.warning(f"Earn: starting the maker again in {delay:.0f} s (retry {attempt})")
                await asyncio.sleep(delay)
                if not _session_wants_maker() or not load_auto_resume(state.data_dir):
                    return
                logger.info(f"Earn: starting the maker again (retry {attempt})")
        finally:
            if state.wallet_generation == generation:
                state.activate_coinjoin_state(CoinjoinState.NOT_RUNNING)
                state.offer_list = None
                state.nickname = None
                state._maker_ref = None
                state._maker_task = None

    state._maker_task = asyncio.create_task(_run_maker())


# ---------------------------------------------------------------------------
# POST /api/v1/wallet/{walletname}/maker/start
# ---------------------------------------------------------------------------
@router.post("/wallet/{walletname}/maker/start", status_code=202, operation_id="startmaker")
async def start_maker(
    walletname: str,
    body: StartMakerRequest,
    _auth: dict[str, Any] = Depends(require_auth),
    _wallet: None = Depends(require_wallet_match),
    state: DaemonState = Depends(get_daemon_state),
    token: str | None = Depends(get_optional_token),
) -> JSONResponse:
    """Start the yield generator (maker) service.

    JoinBlaket: the offer is saved so that Earn comes back on after a restart
    once this wallet is unlocked again; only ``maker/stop`` forgets it.
    """
    ws, generation = require_wallet_session(state, token, walletname)
    if state.coinjoin_state != CoinjoinState.NOT_RUNNING:
        raise ServiceAlreadyStarted("A coinjoin or maker service is already running.")
    if not state.wallet_mnemonic:
        raise NoWalletFound("Wallet mnemonic not available in daemon state.")

    # Parse maker parameters.
    try:
        params = MakerParams(
            ordertype=body.ordertype,
            minsize=int(body.minsize),
            cjfee_a=int(body.cjfee_a),
            cjfee_r=str(body.cjfee_r),
            txfee=int(body.txfee),
        )
    except ValueError as exc:
        raise InvalidRequestFormat(f"Invalid maker parameter: {exc}") from exc

    # No await from here until the task exists, so a wallet lock either sees it
    # or has already invalidated this request's token.
    cancel_maker_resume(state)
    try:
        launch_maker(
            state,
            ws,
            generation,
            params,
            mnemonic=state.wallet_mnemonic,
            passphrase=state.wallet_bip39_passphrase,
        )
    except ImportError:
        state.activate_coinjoin_state(CoinjoinState.NOT_RUNNING)
        raise BackendNotReady("Maker module not available.") from None
    except Exception as exc:
        state.activate_coinjoin_state(CoinjoinState.NOT_RUNNING)
        raise BackendNotReady(str(exc)) from exc

    state.maker_auto_resumed = False
    save_maker_wanted(state.data_dir, walletname, params)
    return JSONResponse(content={}, status_code=202)


# ---------------------------------------------------------------------------
# GET /api/v1/wallet/{walletname}/maker/stop
# ---------------------------------------------------------------------------
@router.get("/wallet/{walletname}/maker/stop", status_code=202, operation_id="stopmaker")
async def stop_maker(
    walletname: str,
    _auth: dict[str, Any] = Depends(require_auth),
    _wallet: None = Depends(require_wallet_match),
    state: DaemonState = Depends(get_daemon_state),
    token: str | None = Depends(get_optional_token),
) -> JSONResponse:
    """Stop the yield generator (maker) service.

    JoinBlaket: this is the only place that forgets the saved Earn state.
    """
    require_wallet_session(state, token, walletname)
    clear_maker_wanted(state.data_dir)
    cancel_maker_resume(state)
    state.maker_auto_resumed = False
    if not state.maker_running:
        raise ServiceNotStarted()

    state.maker_stop_requested = True
    maker = state._maker_ref
    task = state._maker_task
    if maker is not None:
        try:
            await maker.stop()
        except Exception:
            logger.error("Error stopping maker")
            logger.bind(sensitive=True).exception("Error stopping maker")
        require_wallet_session(state, token, walletname)

    if task is not None and not task.done():
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
        require_wallet_session(state, token, walletname)

    if state._maker_task is task:
        state.activate_coinjoin_state(CoinjoinState.NOT_RUNNING)
        state.offer_list = None
        state.nickname = None
        state._maker_ref = None
        state._maker_task = None
    return JSONResponse(content={}, status_code=202)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _build_txinfo(tx_result: Any) -> TxInfo:
    """Convert a transaction result from jmwallet into a TxInfo response model.

    Prefers the shared hex-based builder (single source of truth for the
    ``txdetails`` shape, also used by the transaction monitor); falls back to
    the result's structured inputs/outputs when no tx hex is available.
    """
    # DirectSendResult uses ``tx_hex``; fall back to ``hex`` for compat.
    tx_hex = getattr(tx_result, "tx_hex", None) or getattr(tx_result, "hex", "")
    if tx_hex:
        try:
            from jmwalletd.txinfo import build_txinfo_from_hex
            from jmwalletd.wallet_ops import _get_network

            network = _get_network()
            return build_txinfo_from_hex(
                tx_hex, network, txid=getattr(tx_result, "txid", None) or None
            )
        except Exception:
            logger.debug("Falling back to structured txinfo build", exc_info=True)

    inputs = [
        TxInput(
            outpoint=inp.get("outpoint", ""),
            scriptSig=inp.get("scriptSig", ""),
            nSequence=inp.get("nSequence", 4294967295),
            witness=inp.get("witness", ""),
        )
        for inp in getattr(tx_result, "inputs", [])
    ]

    outputs = [
        TxOutput(
            value_sats=out.get("value_sats", 0),
            scriptPubKey=out.get("scriptPubKey", ""),
            address=out.get("address", ""),
        )
        for out in getattr(tx_result, "outputs", [])
    ]

    return TxInfo(
        hex=cast(str, tx_hex),
        inputs=inputs,
        outputs=outputs,
        txid=getattr(tx_result, "txid", ""),
        nLockTime=getattr(tx_result, "locktime", 0),
        nVersion=getattr(tx_result, "version", 2),
    )
