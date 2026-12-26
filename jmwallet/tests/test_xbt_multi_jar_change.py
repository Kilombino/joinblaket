"""JoinBlaket: a send with coins of several jars sends its change to jar 0.

Real :class:`WalletService` (regtest test mnemonic), real signing: the change
output of the serialized transaction pays exactly the jar 0 address that was
chosen (and shown) beforehand, whatever the jars of the inputs.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from jmcore.bitcoin import address_to_scriptpubkey

from jmwallet.backends.base import BlockchainBackend
from jmwallet.history import TransactionHistoryEntry, append_history_entry
from jmwallet.wallet.models import UTXOInfo
from jmwallet.wallet.service import WalletService
from jmwallet.wallet.signing import deserialize_transaction
from jmwallet.wallet.spend import (
    MULTI_JAR_CHANGE_MIXDEPTH,
    check_multi_jar_change_address,
    prepare_direct_send,
    validate_multi_jar_change_address,
)

MNEMONIC = "abandon " * 11 + "about"


def _backend() -> MagicMock:
    backend = MagicMock(spec=BlockchainBackend)
    backend.get_block_height = AsyncMock(return_value=200)
    backend.estimate_fee = AsyncMock(return_value=2.0)
    backend.get_median_time_past = AsyncMock(return_value=1_700_000_000)
    return backend


def _coin(ws: WalletService, mixdepth: int, index: int, value: int, **kw: object) -> UTXOInfo:
    address = ws.get_address(mixdepth, 0, index)
    return UTXOInfo(
        txid=f"{mixdepth:02x}{index:02x}" * 16,
        vout=index,
        value=value,
        address=address,
        confirmations=10,
        scriptpubkey=address_to_scriptpubkey(address).hex(),
        path=f"m/84'/1'/{mixdepth}'/0/{index}",
        mixdepth=mixdepth,
        **kw,  # type: ignore[arg-type]
    )


@pytest.fixture
def wallet(tmp_path: Path) -> WalletService:
    ws = WalletService(mnemonic=MNEMONIC, backend=_backend(), network="regtest", data_dir=tmp_path)
    ws.utxo_cache = {
        0: [_coin(ws, 0, 0, 120_000)],
        1: [_coin(ws, 1, 0, 200_000), _coin(ws, 1, 1, 150_000)],
        2: [_coin(ws, 2, 0, 300_000), _coin(ws, 2, 1, 90_000, frozen=True)],
        3: [_coin(ws, 3, 0, 250_000), _coin(ws, 3, 1, 80_000)],
        4: [_coin(ws, 4, 0, 500_000, locktime=1_800_000_000)],
    }
    return ws


DEST = "bcrt1qw508d6qejxtdg4y5r3zarvary0c5xw7kygt080"


def _ids(*coins: UTXOInfo) -> list[str]:
    return [c.outpoint for c in coins]


def _change_outputs(tx_hex: str, address: str) -> list[int]:
    tx = deserialize_transaction(bytes.fromhex(tx_hex))
    script = address_to_scriptpubkey(address)
    return [o.value for o in tx.outputs if o.script == script]


class TestChangeAddressCheck:
    def test_fresh_jar0_change_address_is_accepted(self, wallet: WalletService) -> None:
        address = wallet.get_new_internal_address(MULTI_JAR_CHANGE_MIXDEPTH)
        canonical, index = check_multi_jar_change_address(wallet, address.upper())
        assert canonical == address
        assert wallet.address_cache[address] == (0, 1, index)

    @pytest.mark.parametrize(("mixdepth", "branch"), [(1, 1), (0, 0), (3, 1)])
    def test_other_jars_or_receive_branch_refused(
        self, wallet: WalletService, mixdepth: int, branch: int
    ) -> None:
        address = wallet.get_address(mixdepth, branch, 5)
        with pytest.raises(ValueError, match="change address of jar 0"):
            check_multi_jar_change_address(wallet, address)

    def test_foreign_address_refused(self, wallet: WalletService) -> None:
        with pytest.raises(ValueError, match="not an address of this wallet"):
            check_multi_jar_change_address(wallet, DEST)

    def test_used_on_chain_refused(self, wallet: WalletService) -> None:
        address = wallet.get_new_internal_address(0)
        wallet.addresses_with_history.add(address)
        with pytest.raises(ValueError, match="already used"):
            check_multi_jar_change_address(wallet, address)

    def test_shared_in_coinjoin_history_refused(
        self, wallet: WalletService, tmp_path: Path
    ) -> None:
        address = wallet.get_new_internal_address(0)
        append_history_entry(
            TransactionHistoryEntry(
                timestamp="2026-12-26T00:00:00",
                role="taker",
                change_address=address,
                wallet_fingerprint=wallet.wallet_fingerprint,
            ),
            tmp_path,
        )
        with pytest.raises(ValueError, match="already shared"):
            check_multi_jar_change_address(wallet, address)

    def test_needs_inputs_of_two_jars(self, wallet: WalletService) -> None:
        address = wallet.get_new_internal_address(0)
        one_jar = wallet.utxo_cache[1]
        with pytest.raises(ValueError, match="several jars"):
            validate_multi_jar_change_address(wallet, address, one_jar)
        assert (
            validate_multi_jar_change_address(
                wallet, address, [wallet.utxo_cache[1][0], wallet.utxo_cache[3][0]]
            )
            == address
        )


class TestMultiJarSendChangeToJar0:
    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("source_jars", "change_jar"),
        [((1, 0), 0), ((2, 3), 2), ((3, 1), 1), ((1, 2, 3), 1)],
        ids=["blueberry+apricot", "cherry+date", "date+blueberry", "three-jars"],
    )
    async def test_change_goes_to_the_shown_jar0_address_from_any_source(
        self, wallet: WalletService, source_jars: tuple[int, ...], change_jar: int
    ) -> None:
        coins = [wallet.utxo_cache[md][0] for md in source_jars]
        shown = wallet.get_new_internal_address(0)
        allocations_before = set(wallet.reserved_addresses)

        result = await prepare_direct_send(
            wallet=wallet,
            backend=wallet.backend,
            mixdepth=change_jar,  # Jam: the lowest jar of the inputs (CoinJoin next-jar logic)
            amount_sats=100_000,
            destination=DEST,
            fee_rate=2.0,
            input_utxos=_ids(*coins),
            multi_jar=True,
            change_address=shown,
        )

        assert result.change_address == shown
        assert result.change_amount > 0
        # The serialized, signed transaction pays the change to exactly that address.
        assert _change_outputs(result.tx_hex, shown) == [result.change_amount]
        assert sorted(f"{t}:{v}" for t, v in result.selected_utxos) == sorted(_ids(*coins))
        # No other change address was allocated (no gap, no other jar).
        assert set(wallet.reserved_addresses) == allocations_before
        # Unified sighash 0x21 on every input.
        tx = deserialize_transaction(bytes.fromhex(result.tx_hex))
        assert all(w[0][-1] == 0x21 for w in tx.witnesses)

    @pytest.mark.anyio
    async def test_subset_of_coins_of_the_chosen_jars(self, wallet: WalletService) -> None:
        picked = [wallet.utxo_cache[1][1], wallet.utxo_cache[3][1]]  # 150k + 80k, not the others
        shown = wallet.get_new_internal_address(0)
        result = await prepare_direct_send(
            wallet=wallet,
            backend=wallet.backend,
            mixdepth=1,
            amount_sats=50_000,
            destination=DEST,
            fee_rate=2.0,
            input_utxos=_ids(*picked),
            multi_jar=True,
            change_address=shown,
        )
        assert sorted(f"{t}:{v}" for t, v in result.selected_utxos) == sorted(_ids(*picked))
        assert result.change_amount == 230_000 - 50_000 - result.fee
        assert _change_outputs(result.tx_hex, shown) == [result.change_amount]

    @pytest.mark.anyio
    async def test_multi_jar_sweep_of_a_subset_has_no_change(self, wallet: WalletService) -> None:
        picked = [wallet.utxo_cache[2][0], wallet.utxo_cache[3][1]]  # from Cherry, no Apricot coin
        shown = wallet.get_new_internal_address(0)
        result = await prepare_direct_send(
            wallet=wallet,
            backend=wallet.backend,
            mixdepth=2,
            amount_sats=0,
            destination=DEST,
            fee_rate=2.0,
            input_utxos=_ids(*picked),
            multi_jar=True,
            change_address=shown,
        )
        assert result.change_amount == 0
        assert result.change_address == ""
        assert result.num_outputs == 1
        assert result.send_amount == 380_000 - result.fee
        assert _change_outputs(result.tx_hex, shown) == []
        # The frozen Cherry coin stays frozen and unspent: nothing was frozen or unfrozen.
        assert wallet.utxo_cache[2][1].frozen is True

    @pytest.mark.anyio
    async def test_frozen_coin_refused(self, wallet: WalletService) -> None:
        frozen = wallet.utxo_cache[2][1]
        with pytest.raises(ValueError, match="is frozen"):
            await prepare_direct_send(
                wallet=wallet,
                backend=wallet.backend,
                mixdepth=1,
                amount_sats=50_000,
                destination=DEST,
                fee_rate=2.0,
                input_utxos=_ids(wallet.utxo_cache[1][0], frozen),
                multi_jar=True,
                change_address=wallet.get_new_internal_address(0),
            )

    @pytest.mark.anyio
    async def test_bond_refused(self, wallet: WalletService) -> None:
        bond = wallet.utxo_cache[4][0]
        with pytest.raises(ValueError, match="fidelity bond"):
            await prepare_direct_send(
                wallet=wallet,
                backend=wallet.backend,
                mixdepth=1,
                amount_sats=50_000,
                destination=DEST,
                fee_rate=2.0,
                input_utxos=_ids(wallet.utxo_cache[1][0], bond),
                multi_jar=True,
                change_address=wallet.get_new_internal_address(0),
            )

    @pytest.mark.anyio
    async def test_change_address_of_another_jar_refused(self, wallet: WalletService) -> None:
        with pytest.raises(ValueError, match="change address of jar 0"):
            await prepare_direct_send(
                wallet=wallet,
                backend=wallet.backend,
                mixdepth=1,
                amount_sats=50_000,
                destination=DEST,
                fee_rate=2.0,
                input_utxos=_ids(wallet.utxo_cache[1][0], wallet.utxo_cache[3][0]),
                multi_jar=True,
                change_address=wallet.get_new_internal_address(1),
            )

    @pytest.mark.anyio
    async def test_change_address_without_multi_jar_refused(self, wallet: WalletService) -> None:
        with pytest.raises(ValueError, match="needs a multi-jar send"):
            await prepare_direct_send(
                wallet=wallet,
                backend=wallet.backend,
                mixdepth=1,
                amount_sats=50_000,
                destination=DEST,
                fee_rate=2.0,
                input_utxos=_ids(wallet.utxo_cache[1][0]),
                change_address=wallet.get_new_internal_address(0),
            )

    @pytest.mark.anyio
    async def test_single_jar_send_unchanged_change_to_source_jar(
        self, wallet: WalletService
    ) -> None:
        result = await prepare_direct_send(
            wallet=wallet,
            backend=wallet.backend,
            mixdepth=3,
            amount_sats=50_000,
            destination=DEST,
            fee_rate=2.0,
            input_utxos=_ids(wallet.utxo_cache[3][0]),
        )
        assert wallet.address_cache[result.change_address][:2] == (3, 1)
        assert _change_outputs(result.tx_hex, result.change_address) == [result.change_amount]

    @pytest.mark.anyio
    async def test_multi_jar_without_change_address_keeps_xbt5_behaviour(
        self, wallet: WalletService
    ) -> None:
        """An older Jam (no change_address): change to the jar it names, as in 0.45.0-xbt5."""
        result = await prepare_direct_send(
            wallet=wallet,
            backend=wallet.backend,
            mixdepth=2,
            amount_sats=50_000,
            destination=DEST,
            fee_rate=2.0,
            input_utxos=_ids(wallet.utxo_cache[2][0], wallet.utxo_cache[3][0]),
            multi_jar=True,
        )
        assert wallet.address_cache[result.change_address][:2] == (2, 1)
