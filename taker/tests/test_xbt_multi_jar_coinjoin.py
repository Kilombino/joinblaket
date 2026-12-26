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


# ---------------------------------------------------------------------------
# JoinBlaket 0.45.0-xbt6: change of a multi-jar CoinJoin to the jar 0 address shown
# ---------------------------------------------------------------------------

JAR0_CHANGE = "bcrt1qq5zs2pg9q5zs2pg9q5zs2pg9q5zs2pg9ajutfp"
DESTINATION = "bcrt1qqvpsxqcrqvpsxqcrqvpsxqcrqvpsxqcruj60yu"


def _wallet_with_jar0_change(coins: list[UTXOInfo], *, used: bool = False) -> AsyncMock:
    wallet = _wallet(coins)
    wallet.address_cache = {JAR0_CHANGE: (0, 1, 7), "bcrt1qjar3change": (3, 1, 2)}
    wallet.addresses_with_history = {JAR0_CHANGE} if used else set()
    wallet.data_dir = None
    return wallet


def _cherry_date() -> list[UTXOInfo]:
    return [
        make_utxo(txid_char="b", value=2_000_000, mixdepth=2, path="m/84'/1'/2'/0/1"),
        make_utxo(txid_char="d", value=4_000_000, mixdepth=3, path="m/84'/1'/3'/0/1"),
    ]


def _stop_at_podle(taker: Taker) -> None:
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


@pytest.mark.asyncio
async def test_multi_jar_coinjoin_takes_the_shown_jar0_change_address(tmp_path: Path) -> None:
    coins = _cherry_date()
    wallet = _wallet_with_jar0_change(coins)
    taker = Taker(wallet, _backend(), _config(tmp_path))
    _stop_at_podle(taker)

    await taker.do_coinjoin(
        amount=5_000_000,
        destination="INTERNAL",
        mixdepth=2,
        input_utxos=_ids(coins),
        multi_jar=True,
        change_address=JAR0_CHANGE.upper(),
    )

    assert taker._session.forced_change_address == JAR0_CHANGE
    # The CoinJoin output still goes to the jar after the lowest input jar.
    wallet.get_new_internal_address.assert_any_call(3)
    assert all(c.args != (0,) for c in wallet.get_new_internal_address.call_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("used", "already used"),
        ("other_jar", "change address of jar 0"),
        ("one_jar", "several jars"),
        ("no_multi_jar", "needs a multi-jar CoinJoin"),
    ],
)
async def test_bad_change_address_fails_before_the_orderbook(
    tmp_path: Path, case: str, message: str
) -> None:
    coins = _cherry_date()
    wallet = _wallet_with_jar0_change(coins, used=case == "used")
    taker = Taker(wallet, _backend(), _config(tmp_path))
    _stop_at_podle(taker)
    inputs = _ids(coins[:1]) if case in ("one_jar", "no_multi_jar") else _ids(coins)

    result = await taker.do_coinjoin(
        amount=1_000_000,
        destination="INTERNAL",
        mixdepth=2,
        input_utxos=inputs,
        multi_jar=case != "no_multi_jar",
        change_address="bcrt1qjar3change" if case == "other_jar" else JAR0_CHANGE,
    )

    assert result is None
    assert message in (taker.last_failure_reason or "")
    taker.directory_client.fetch_orderbook.assert_not_awaited()


@pytest.mark.asyncio
async def test_build_pays_the_taker_change_to_the_forced_address(tmp_path: Path) -> None:
    from jmcore.bitcoin import address_to_scriptpubkey, parse_transaction_bytes

    from taker.models import MakerSession

    coins = _cherry_date()
    wallet = _wallet_with_jar0_change(coins)
    wallet.get_new_internal_address = Mock(
        return_value="bcrt1qqgpqyqszqgpqyqszqgpqyqszqgpqyqszazmwwa"
    )
    taker = Taker(wallet, _backend(), _config(tmp_path))
    session = taker._session
    session.cj_amount = 1_000_000
    session.preselected_utxos = coins
    session.strict_input_selection = True
    session.reserved_inputs = {(c.txid, c.vout) for c in coins}
    session._fee_rate = 1.0
    session._randomized_fee_rate = 1.0
    session.forced_change_address = JAR0_CHANGE
    offer = Offer(
        counterparty="J5maker",
        oid=0,
        ordertype=OfferType.SW0_ABSOLUTE,
        minsize=10_000,
        maxsize=100_000_000,
        txfee=0,
        cjfee=0,
    )
    maker = MakerSession(nick="J5maker", offer=offer)
    maker.responded_fill = True
    maker.responded_auth = True
    maker.utxos = [{"txid": "c" * 64, "vout": 0, "value": 2_000_000, "address": "bcrt1qm"}]
    maker.cj_address = "bcrt1qqyqszqgpqyqszqgpqyqszqgpqyqszqgpvxat9t"
    maker.change_address = "bcrt1qyg3zyg3zyg3zyg3zyg3zyg3zyg3zyg3zs4w3j0"
    session.maker_sessions = {"J5maker": maker}

    built = await session._phase_build_tx(destination=DESTINATION, mixdepth=2)
    assert built is True, session.last_failure_reason

    assert session.taker_change_address == JAR0_CHANGE
    outputs = parse_transaction_bytes(session.unsigned_tx).outputs
    change = [o for o in outputs if o.script == address_to_scriptpubkey(JAR0_CHANGE)]
    assert len(change) == 1 and change[0].value > 4_000_000
    wallet.get_new_internal_address.assert_not_called()
