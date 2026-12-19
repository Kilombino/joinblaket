"""External CoinJoin destinations must be valid for the configured Bitcoin network."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from _taker_test_helpers import initialize_test_commitment_history, make_taker_config, make_utxo
from bitcointx.segwit_addr import encode as encode_segwit_address
from jmcore.models import NetworkType

from taker.taker import Taker, TakerState


def _address(hrp: str) -> str:
    addr = encode_segwit_address(hrp, 0, b"\xaa" * 20)
    assert addr is not None
    return addr


def _make_taker(tmp_path: Path, **config_overrides: object) -> Taker:
    initialize_test_commitment_history(tmp_path)
    utxo = make_utxo(txid_char="a", value=25_000_000, mixdepth=0, confirmations=10)
    wallet = AsyncMock()
    wallet.mixdepth_count = 5
    wallet.wallet_fingerprint = "deadbeef"
    wallet.get_utxos = AsyncMock(return_value=[utxo])
    wallet.get_locked_input_outpoints = Mock(return_value=set())
    wallet.select_utxos = Mock(return_value=[utxo])
    wallet.reserve_coinjoin_inputs = Mock(return_value=True)

    backend = AsyncMock()
    backend.can_provide_neutrino_metadata = Mock(return_value=False)
    backend.requires_neutrino_metadata = Mock(return_value=False)
    backend.get_block_height = AsyncMock(return_value=840_000)
    backend.get_mempool_min_fee = AsyncMock(return_value=None)

    if config_overrides.get("network", NetworkType.REGTEST) is not NetworkType.REGTEST:
        directory = "a" * 56 + ".onion:5222"
        config_overrides.setdefault("directory_servers", [directory])
        config_overrides.setdefault("nick_auth_directory_ids", {directory: "test:taker-directory"})
    config = make_taker_config(data_dir=tmp_path, fee_rate=1.0, **config_overrides)
    taker = Taker(wallet, backend, config)
    taker.directory_client.fetch_orderbook = AsyncMock(return_value=[])
    return taker


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "destination",
    [_address("bc"), _address("tb"), "bcrt1qnotavalidaddress", "not_an_address"],
)
async def test_invalid_destination_fails_before_orderbook(tmp_path: Path, destination: str) -> None:
    taker = _make_taker(tmp_path)

    result = await taker.do_coinjoin(amount=5_000_000, destination=destination, mixdepth=0)

    assert result is None
    assert taker.state == TakerState.FAILED
    assert taker.last_failure_reason is not None
    assert destination not in taker.last_failure_reason
    taker.directory_client.fetch_orderbook.assert_not_called()


@pytest.mark.asyncio
async def test_valid_destination_proceeds_to_orderbook(tmp_path: Path) -> None:
    taker = _make_taker(tmp_path)

    await taker.do_coinjoin(amount=5_000_000, destination=_address("bcrt"), mixdepth=0)

    taker.directory_client.fetch_orderbook.assert_awaited_once()


def test_xbt_build_refuses_a_bitcoin_network_other_than_the_protocol_network(tmp_path: Path) -> None:
    """XBT build: upstream's test checks a destination against bitcoin_network when it differs
    from the protocol network. Here the two must be the same (config.py refuses otherwise), so
    no taker can be made that would check against another chain's addresses."""
    with pytest.raises(ValueError, match="must equal network"):
        _make_taker(tmp_path, network=NetworkType.TESTNET, bitcoin_network=NetworkType.REGTEST)


@pytest.mark.asyncio
async def test_destination_of_another_network_is_refused_before_contacting_makers(tmp_path: Path) -> None:
    """The check upstream's test was after, with both networks equal: a regtest address on a
    testnet taker never reaches the makers."""
    taker = _make_taker(tmp_path, network=NetworkType.TESTNET, bitcoin_network=NetworkType.TESTNET)
    result = await taker.do_coinjoin(amount=5_000_000, destination=_address("bcrt"), mixdepth=0)
    assert result is None
    assert taker.state == TakerState.FAILED
    taker.directory_client.fetch_orderbook.assert_not_called()