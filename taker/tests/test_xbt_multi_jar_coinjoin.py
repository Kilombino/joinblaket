"""JoinBlaket: a taker CoinJoin with explicit inputs from several jars (multi_jar)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from _taker_test_helpers import initialize_test_commitment_history, make_taker_config, make_utxo
from jmcore.models import Offer, OfferType
from jmwallet.wallet.models import UTXOInfo

from taker.taker import Taker


def _wallet(utxos: list[UTXOInfo]) -> AsyncMock:
    wallet = AsyncMock()
    wallet.mixdepth_count = 5
    wallet.wallet_fingerprint = "deadbeef"
    by_md = {md: [u for u in utxos if u.mixdepth == md] for md in range(5)}
    wallet.utxo_cache = by_md
    wallet.get_utxos = AsyncMock(side_effect=lambda md: by_md[md])
    wallet.get_locked_input_outpoints = Mock(return_value=set())
    wallet.get_new_internal_address = Mock(side_effect=lambda md: f"bcrt1qinternal{md}")
    wallet.reserve_coinjoin_inputs = Mock(return_value=True)
    wallet.release_coinjoin_inputs = Mock()
    wallet.select_utxos = Mock(return_value=utxos)
    wallet.get_all_utxos = Mock(return_value=utxos)
    wallet.get_key_for_address = Mock(return_value=None)
    return wallet


def _backend() -> AsyncMock:
    backend = AsyncMock()
    backend.can_provide_neutrino_metadata = Mock(return_value=False)
    backend.requires_neutrino_metadata = Mock(return_value=False)
    backend.get_mempool_min_fee = AsyncMock(return_value=None)
    backend.get_block_height = AsyncMock(return_value=840_000)
    return backend


def _config(tmp_path: Path, **overrides: object):  # noqa: ANN202
    initialize_test_commitment_history(tmp_path)
    defaults: dict[str, object] = {
        "select_utxos": False,
        "taker_utxo_age": 5,
        "counterparty_count": 1,
        "minimum_makers": 1,
        "fee_rate": 1.0,
        "data_dir": tmp_path,
    }
    defaults.update(overrides)
    return make_taker_config(**defaults)


def _coins() -> list[UTXOInfo]:
    return [
        make_utxo(txid_char="a", value=3_000_000, mixdepth=0, path="m/84'/1'/0'/0/1"),
        make_utxo(txid_char="b", value=2_000_000, mixdepth=2, path="m/84'/1'/2'/0/1"),
        make_utxo(txid_char="c", value=4_000_000, mixdepth=4, path="m/84'/1'/4'/0/1"),
    ]


def _ids(coins: list[UTXOInfo]) -> list[str]:
    return [f"{u.txid}:{u.vout}" for u in coins]


@pytest.mark.asyncio
async def test_multi_jar_resolves_inputs_of_several_jars(tmp_path: Path) -> None:
    coins = _coins()
    taker = Taker(_wallet(coins), _backend(), _config(tmp_path))
    selected = await taker._resolve_explicit_input_utxos(
        _ids(coins), mixdepth=0, amount=8_000_000, multi_jar=True
    )
    assert selected == coins


@pytest.mark.asyncio
async def test_without_multi_jar_other_jars_are_refused(tmp_path: Path) -> None:
    coins = _coins()
    taker = Taker(_wallet(coins), _backend(), _config(tmp_path))
    reason = await taker.check_utxo_eligibility(8_000_000, 0, input_utxos=_ids(coins))
    assert reason is not None and "not the requested mixdepth 0" in reason


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["bond", "expired_bond", "frozen", "locked", "young", "jar"])
async def test_multi_jar_refusals(tmp_path: Path, failure: str) -> None:
    coins = _coins()
    wallet = _wallet(coins)
    change_jar = 0
    expected = {
        "bond": "fidelity bond",
        "expired_bond": "fidelity bond",
        "frozen": "frozen",
        "locked": "locked by another in-flight CoinJoin",
        "young": "CoinJoin requires at least 5",
        "jar": "must be the mixdepth of one of the inputs",
    }[failure]
    if failure == "bond":
        coins[1].locktime = 4_000_000_000
    elif failure == "expired_bond":
        coins[1].locktime = 1
    elif failure == "frozen":
        coins[1].frozen = True
    elif failure == "locked":
        wallet.get_locked_input_outpoints.return_value = {(coins[1].txid, coins[1].vout)}
    elif failure == "young":
        coins[1].confirmations = 2
    else:
        change_jar = 3
    taker = Taker(wallet, _backend(), _config(tmp_path))
    reason = await taker.check_utxo_eligibility(
        8_000_000, change_jar, input_utxos=_ids(coins), multi_jar=True
    )
    assert reason is not None and expected in reason


@pytest.mark.asyncio
async def test_multi_jar_needs_a_podle_sized_input(tmp_path: Path) -> None:
    coins = _coins()
    taker = Taker(_wallet(coins), _backend(), _config(tmp_path, taker_utxo_amtpercent=50))
    reason = await taker.check_utxo_eligibility(
        8_500_000, 0, input_utxos=_ids(coins), multi_jar=True
    )
    assert reason is not None and "large enough for the PoDLE" in reason


@pytest.mark.asyncio
async def test_coinjoin_preselects_inputs_of_several_jars(tmp_path: Path) -> None:
    coins = _coins()
    wallet = _wallet(coins)
    taker = Taker(wallet, _backend(), _config(tmp_path))
    offer = Offer(
        counterparty="maker1",
        oid=0,
        ordertype=OfferType.SW0_ABSOLUTE,
        minsize=10_000,
        maxsize=100_000_000,
        txfee=0,
        cjfee=0,
    )
    taker.directory_client.fetch_orderbook = AsyncMock(return_value=[offer])
    taker._update_offers_with_bond_values = AsyncMock()  # type: ignore[method-assign]
    taker.orderbook_manager.select_makers = Mock(  # type: ignore[method-assign]
        return_value=({"maker1": offer}, 0)
    )
    taker.podle_manager.generate_fresh_commitment = Mock(  # type: ignore[method-assign]
        return_value=None
    )
    result = await taker.do_coinjoin(
        amount=8_000_000,
        destination="INTERNAL",
        mixdepth=0,
        input_utxos=_ids(coins),
        multi_jar=True,
    )
    assert result is None  # stops at the (mocked) PoDLE step
    assert taker._session.preselected_utxos == coins
    assert taker._session.strict_input_selection is True
    assert taker.last_source_mixdepth == 0
    # CoinJoin output to the jar after the change jar, as for one jar.
    wallet.get_new_internal_address.assert_any_call(1)
    wallet.select_utxos.assert_not_called()


@pytest.mark.asyncio
async def test_multi_jar_without_inputs_is_ignored(tmp_path: Path) -> None:
    coins = _coins()
    taker = Taker(_wallet(coins), _backend(), _config(tmp_path))
    taker._prepare_requested_input_selection = AsyncMock(  # type: ignore[method-assign]
        return_value=None
    )
    await taker.do_coinjoin(amount=1_000_000, destination="INTERNAL", mixdepth=0, multi_jar=True)
    assert taker._prepare_requested_input_selection.call_args.args[3] is False
