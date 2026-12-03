"""XBT build: the orderbook watcher checks bonds with gettxout only.

Up to 0.44.1-xbt1 its backend first ran listunspent on the default wallet name
"jm_descriptor_wallet", which the RPC filter denies (and logs) on every bond.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from jmwallet.backends.descriptor_wallet import DescriptorWalletBackend
from pydantic import SecretStr

from orderbook_watcher.main import _create_blockchain_backend


def _settings() -> SimpleNamespace:
    return SimpleNamespace(
        bitcoin=SimpleNamespace(
            backend_type="descriptor_wallet",
            rpc_url="http://127.0.0.1:28187",
            rpc_user="u",
            rpc_password=SecretStr("p"),
        )
    )


def test_watcher_backend_skips_wallet_lookup() -> None:
    backend = _create_blockchain_backend(_settings())
    assert isinstance(backend, DescriptorWalletBackend)
    assert backend.wallet_utxo_lookup is False


@pytest.mark.asyncio
async def test_get_utxo_without_wallet_lookup_calls_gettxout_only() -> None:
    backend = DescriptorWalletBackend(wallet_utxo_lookup=False)
    calls: list[str] = []

    async def fake_rpc(method: str, _params: object = None, **_kw: object) -> object:
        calls.append(method)
        if method == "gettxout":
            return {
                "confirmations": 3,
                "value": 0.001,
                "scriptPubKey": {"hex": "0020" + "11" * 32, "address": "bc1qx"},
            }
        if method == "getblockcount":
            return 100
        raise AssertionError(f"unexpected RPC {method}")

    backend._rpc_call = fake_rpc  # type: ignore[method-assign]
    backend.get_block_height = AsyncMock(return_value=100)  # type: ignore[method-assign]
    utxo = await backend.get_utxo("aa" * 32, 0)
    assert utxo is not None and utxo.value == 100_000 and utxo.confirmations == 3
    assert "listunspent" not in calls
    assert calls == ["gettxout"]


@pytest.mark.asyncio
async def test_get_utxo_default_still_looks_in_wallet_first() -> None:
    backend = DescriptorWalletBackend()
    calls: list[str] = []

    async def fake_rpc(method: str, _params: object = None, **_kw: object) -> object:
        calls.append(method)
        if method == "listunspent":
            return [
                {
                    "txid": "bb" * 32,
                    "vout": 1,
                    "amount": 0.002,
                    "confirmations": 5,
                    "scriptPubKey": "0014" + "22" * 20,
                }
            ]
        raise AssertionError(f"unexpected RPC {method}")

    backend._rpc_call = fake_rpc  # type: ignore[method-assign]
    utxo = await backend.get_utxo("bb" * 32, 1)
    assert utxo is not None and utxo.value == 200_000
    assert calls == ["listunspent"]
