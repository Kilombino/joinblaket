"""JoinBlaket: maker using the coins of all jars together (merge_all_mixdepths)."""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from jmcore.models import NetworkType, Offer, OfferType
from jmwallet.wallet.models import UTXOInfo
from jmwallet.wallet.service import WalletService

from maker.all_jars import (
    all_jars_enabled,
    all_jars_max_inputs,
    eligible_pool,
    md0_restricted,
    offer_capacity,
    select_across_mixdepths,
)
from maker.coinjoin import CoinJoinSession
from maker.config import MakerConfig
from maker.offer_math import required_maker_input
from maker.offers import OfferManager

MNEMONIC = "abandon " * 11 + "about"
_counter = iter(range(1, 10_000))


def coin(
    mixdepth: int,
    value: int,
    *,
    frozen: bool = False,
    bond: bool = False,
    expired_bond: bool = False,
    confirmations: int = 10,
) -> UTXOInfo:
    n = next(_counter)
    locktime = None
    if bond:
        locktime = int(time.time()) + 365 * 86400
    if expired_bond:
        locktime = int(time.time()) - 86400
    return UTXOInfo(
        txid=f"{n:064x}",
        vout=0,
        value=value,
        address=f"bcrt1qcoin{n}",
        confirmations=confirmations,
        scriptpubkey="0014" + f"{n:040x}",
        path=f"m/84'/1'/{mixdepth}'/0/{n}",
        mixdepth=mixdepth,
        locktime=locktime,
        frozen=frozen,
    )


def pool_of(*coins: UTXOInfo, count: int = 5) -> dict[int, list[UTXOInfo]]:
    pool: dict[int, list[UTXOInfo]] = {md: [] for md in range(count)}
    for c in coins:
        pool[c.mixdepth].append(c)
    return pool


def wallet_with(tmp_path: Path, *coins: UTXOInfo) -> WalletService:
    wallet = WalletService(
        mnemonic=MNEMONIC, backend=MagicMock(), network="regtest", data_dir=tmp_path
    )
    wallet.utxo_cache = pool_of(*coins, count=wallet.mixdepth_count)
    return wallet


def maker_config(**kw: Any) -> MakerConfig:
    return MakerConfig(
        mnemonic=MNEMONIC,
        directory_servers=["localhost:5222"],
        network=NetworkType.REGTEST,
        min_size=10_000,
        cj_fee_relative="0.0002",
        size_factor=0,
        cjfee_factor=0,
        txfee_contribution_factor=0,
        no_fidelity_bond=True,
        **kw,
    )


class TestConfigHelpers:
    def test_defaults_off(self) -> None:
        cfg = maker_config()
        assert cfg.merge_all_mixdepths is False
        assert all_jars_enabled(cfg) is False
        assert md0_restricted(cfg) is True
        assert all_jars_max_inputs(cfg) == 10

    def test_all_jars_implies_md0_merge(self) -> None:
        cfg = maker_config(merge_all_mixdepths=True)
        assert all_jars_enabled(cfg) is True
        assert md0_restricted(cfg) is False

    def test_mock_config_stays_off(self) -> None:
        assert all_jars_enabled(MagicMock()) is False
        assert all_jars_max_inputs(SimpleNamespace(all_mixdepths_max_inputs=True)) == 10

    def test_max_inputs_bounded_by_taker_cap(self) -> None:
        with pytest.raises(ValueError):
            maker_config(all_mixdepths_max_inputs=16)


class TestPoolAndCapacity:
    def test_excludes_bonds_frozen_unconfirmed_and_locked(self) -> None:
        good = coin(1, 1_000)
        locked = coin(2, 2_000)
        pool = eligible_pool(
            pool_of(
                good,
                locked,
                coin(0, 10_000, bond=True),
                coin(0, 20_000, expired_bond=True),
                coin(3, 30_000, frozen=True),
                coin(4, 40_000, confirmations=0),
            ),
            5,
            min_confirmations=1,
            exclude={(locked.txid, locked.vout)},
        )
        assert [u for coins in pool.values() for u in coins] == [good]

    def test_capacity_is_sum_capped_by_inputs(self) -> None:
        pool = pool_of(coin(0, 5), coin(1, 4), coin(2, 3), coin(3, 2), coin(4, 1))
        assert offer_capacity(pool, 10) == 15
        assert offer_capacity(pool, 2) == 9
        assert offer_capacity(pool_of(), 10) == 0


class TestSelection:
    def test_fewest_jars_then_fewest_coins(self) -> None:
        # jar 1 = 9, jar 2 = 7 (one coin), jar 3 = 6: 12 needs two jars -> 1 and 2.
        a, b = coin(1, 5), coin(1, 4)
        c = coin(2, 7)
        pool = pool_of(a, b, c, coin(3, 3), coin(3, 3))
        sel = select_across_mixdepths(pool, 12, 5, 10)
        assert sel is not None
        assert {u.outpoint for u in sel.utxos} == {c.outpoint, a.outpoint}
        assert sel.mixdepths == (1, 2)
        assert sel.change_mixdepth == 2  # contributed 7 > 5
        assert sel.cj_output_mixdepth == 3

    def test_last_coin_is_smallest_that_covers(self) -> None:
        big = coin(0, 100)
        small_enough = coin(1, 21)
        pool = pool_of(big, coin(1, 50), small_enough, coin(1, 10))
        sel = select_across_mixdepths(pool, 120, 5, 10)
        assert sel is not None
        assert [u.value for u in sel.utxos] == [100, 21]

    def test_change_tie_goes_to_lower_jar_and_output_wraps(self) -> None:
        sel = select_across_mixdepths(pool_of(coin(4, 5), coin(3, 5)), 10, 5, 10)
        assert sel is not None
        assert sel.change_mixdepth == 3
        assert sel.cj_output_mixdepth == 4
        sel = select_across_mixdepths(pool_of(coin(4, 6), coin(3, 5)), 10, 5, 10)
        assert sel is not None
        assert (sel.change_mixdepth, sel.cj_output_mixdepth) == (4, 0)

    def test_insufficient_or_too_many_inputs(self) -> None:
        pool = pool_of(*(coin(md % 5, 1) for md in range(12)))
        assert select_across_mixdepths(pool, 13, 5, 15) is None
        assert select_across_mixdepths(pool, 11, 5, 10) is None
        sel = select_across_mixdepths(pool, 10, 5, 10)
        assert sel is not None and len(sel.utxos) == 10

    def test_falls_back_to_all_jars_when_chosen_jars_need_too_many_coins(self) -> None:
        # Jar 0 has the biggest balance in dust; jar 1 one big coin; jar 2 one big coin.
        dust = [coin(0, 10) for _ in range(12)]
        pool = pool_of(*dust, coin(1, 100), coin(2, 90))
        sel = select_across_mixdepths(pool, 190, 5, 3)
        assert sel is not None
        assert sorted(u.value for u in sel.utxos) == [90, 100]

    def test_deterministic(self) -> None:
        pool = pool_of(coin(0, 3), coin(1, 3), coin(2, 3), coin(3, 3))
        first = select_across_mixdepths(pool, 7, 5, 10)
        second = select_across_mixdepths(pool, 7, 5, 10)
        assert first == second


class TestOfferManager:
    @pytest.mark.asyncio
    async def test_offer_max_is_total_of_all_jars(self, tmp_path: Path) -> None:
        coins = [coin(md, (md + 1) * 1_000_000) for md in range(5)]
        coins += [
            coin(0, 50_000_000, bond=True),
            coin(1, 9_000_000, frozen=True),
            coin(2, 8_000_000, confirmations=0),
        ]
        wallet = wallet_with(tmp_path, *coins)
        off = OfferManager(wallet, maker_config(), "J5Maker")
        assert await off.get_max_offer_balance() == 5_000_000
        on = OfferManager(wallet, maker_config(merge_all_mixdepths=True), "J5Maker")
        assert await on.get_max_offer_balance() == 15_000_000
        offers = await on.create_offers()
        assert offers
        assert on.offer_balance == 15_000_000
        assert max(o.maxsize for o in offers) > 5_000_000

    @pytest.mark.asyncio
    async def test_md0_deposits_combined_in_all_jars_mode(self, tmp_path: Path) -> None:
        wallet = wallet_with(tmp_path, coin(0, 3_000_000), coin(0, 2_000_000))
        off = OfferManager(wallet, maker_config(), "J5Maker")
        assert await off.get_max_offer_balance() == 3_000_000
        on = OfferManager(wallet, maker_config(merge_all_mixdepths=True), "J5Maker")
        assert await on.get_max_offer_balance() == 5_000_000

    @pytest.mark.asyncio
    async def test_offer_respects_input_cap(self, tmp_path: Path) -> None:
        wallet = wallet_with(tmp_path, *(coin(md % 5, 1_000_000) for md in range(12)))
        on = OfferManager(
            wallet,
            maker_config(merge_all_mixdepths=True, all_mixdepths_max_inputs=4),
            "J5Maker",
        )
        assert await on.get_max_offer_balance() == 4_000_000


def _offer() -> Offer:
    return Offer(
        counterparty="J5AllJarsMaker",
        ordertype=OfferType.SW0_RELATIVE,
        oid=0,
        minsize=10_000,
        maxsize=100_000_000,
        txfee=0,
        cjfee="0.0002",
    )


def _session(wallet: WalletService, *, all_jars: bool, max_inputs: int = 10) -> CoinJoinSession:
    backend = MagicMock()
    backend.requires_neutrino_metadata.return_value = False
    session = CoinJoinSession(
        taker_nick="J5Taker",
        offer=_offer(),
        wallet=wallet,
        backend=backend,
        restrict_md0=not all_jars,
        merge_all_mixdepths=all_jars,
        all_mixdepths_max_inputs=max_inputs,
    )
    return session


class TestCoinJoinSelection:
    @pytest.mark.asyncio
    async def test_fills_across_jars_bond_untouched(self, tmp_path: Path) -> None:
        bond = coin(0, 50_000_000, bond=True)
        coins = [coin(md, (md + 1) * 1_000_000) for md in range(5)]
        wallet = wallet_with(tmp_path, bond, *coins)
        wallet.get_new_internal_address = MagicMock(side_effect=lambda md: f"addr-md{md}")
        session = _session(wallet, all_jars=True)
        session.amount = 8_000_000
        utxos, cj_addr, change_addr, mixdepth = await session._select_our_utxos()
        values = sorted(u.value for u in utxos.values())
        assert values == [4_000_000, 5_000_000]  # jars 3 and 4
        assert (bond.txid, bond.vout) not in utxos
        assert mixdepth == 4  # jar 4 contributed most
        assert change_addr == "addr-md4"
        assert cj_addr == "addr-md0"  # next jar after 4
        assert set(utxos) <= wallet.get_locked_input_outpoints()
        assert sum(values) >= required_maker_input(session.offer, session.amount)

    @pytest.mark.asyncio
    async def test_single_jar_when_it_suffices(self, tmp_path: Path) -> None:
        coins = [coin(md, (md + 1) * 1_000_000) for md in range(5)]
        wallet = wallet_with(tmp_path, *coins)
        wallet.get_new_internal_address = MagicMock(side_effect=lambda md: f"addr-md{md}")
        session = _session(wallet, all_jars=True)
        session.amount = 3_000_000
        utxos, cj_addr, change_addr, mixdepth = await session._select_our_utxos()
        assert {u.mixdepth for u in utxos.values()} == {mixdepth}
        assert (change_addr, cj_addr) == (f"addr-md{mixdepth}", f"addr-md{(mixdepth + 1) % 5}")

    @pytest.mark.asyncio
    async def test_mode_off_refuses_amount_above_largest_jar(self, tmp_path: Path) -> None:
        coins = [coin(md, (md + 1) * 1_000_000) for md in range(5)]
        wallet = wallet_with(tmp_path, *coins)
        session = _session(wallet, all_jars=False)
        session.amount = 8_000_000
        utxos, _cj, _change, mixdepth = await session._select_our_utxos()
        assert utxos == {} and mixdepth == -1
        assert wallet.get_locked_input_outpoints() == set()

    @pytest.mark.asyncio
    async def test_frozen_and_locked_never_selected(self, tmp_path: Path) -> None:
        frozen = coin(1, 9_000_000, frozen=True)
        busy = coin(2, 9_000_000)
        free = [coin(3, 2_000_000), coin(4, 2_000_000)]
        wallet = wallet_with(tmp_path, frozen, busy, *free)
        wallet.get_new_internal_address = MagicMock(side_effect=lambda md: f"addr-md{md}")
        assert wallet.reserve_coinjoin_inputs({(busy.txid, busy.vout)}, ttl=300, owner="other")
        session = _session(wallet, all_jars=True)
        session.amount = 3_500_000
        utxos, _cj, _change, mixdepth = await session._select_our_utxos()
        assert set(utxos) == {(u.txid, u.vout) for u in free}
        assert mixdepth == 3

    @pytest.mark.asyncio
    async def test_reservation_race_retries_without_lost_inputs(self, tmp_path: Path) -> None:
        a, b, c = coin(1, 2_000_000), coin(2, 2_000_000), coin(3, 1_900_000)
        wallet = wallet_with(tmp_path, a, b, c)
        wallet.get_new_internal_address = MagicMock(side_effect=lambda md: f"addr-md{md}")
        real_reserve = wallet.reserve_coinjoin_inputs
        calls: list[set[tuple[str, int]]] = []

        def racy(outpoints: set[tuple[str, int]], **kw: Any) -> bool:
            calls.append(set(outpoints))
            if len(calls) == 1:
                # Another session grabs jar 1's coin first.
                real_reserve({(a.txid, a.vout)}, ttl=300, owner="other")
                return False
            return real_reserve(outpoints, **kw)

        wallet.reserve_coinjoin_inputs = racy  # type: ignore[method-assign]
        session = _session(wallet, all_jars=True)
        session.amount = 3_500_000
        utxos, *_ = await session._select_our_utxos()
        assert set(utxos) == {(b.txid, b.vout), (c.txid, c.vout)}
        assert len(calls) == 2

    @pytest.mark.asyncio
    async def test_neutrino_rejection_excludes_and_retries(self, tmp_path: Path) -> None:
        a, b, c = coin(1, 2_000_000), coin(2, 2_000_000), coin(3, 1_900_000)
        wallet = wallet_with(tmp_path, a, b, c)
        wallet.get_new_internal_address = MagicMock(side_effect=lambda md: f"addr-md{md}")
        wallet.verify_coinjoin_inputs = AsyncMock(  # type: ignore[method-assign]
            side_effect=[{(a.txid, a.vout)}, set()]
        )
        session = _session(wallet, all_jars=True)
        session.backend.requires_neutrino_metadata.return_value = True
        session.amount = 3_500_000
        utxos, *_ = await session._select_our_utxos()
        assert set(utxos) == {(b.txid, b.vout), (c.txid, c.vout)}
        assert (a.txid, a.vout) not in wallet.get_locked_input_outpoints()


class TestProtocolWiring:
    def test_handler_passes_mode_to_session(self) -> None:
        import inspect

        import maker.protocol_handlers as protocol_handlers

        src = inspect.getsource(protocol_handlers)
        assert "merge_all_mixdepths=all_jars_enabled(self.config)" in src
        assert "restrict_md0=md0_restricted(self.config)" in src
