"""JoinBlaket: Jam's switch to let the maker use the coins of all jars together."""

from __future__ import annotations

import asyncio
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi.testclient import TestClient

import jmwalletd.routers.coinjoin as coinjoin_router
from jmcore.settings import JoinMarketSettings
from jmwallet.wallet.models import UTXOInfo
from jmwalletd.maker_all_jars import (
    MAKER_ALL_JARS_FILE,
    all_jars_offer_limit,
    effective_all_jars,
    load_all_jars,
    save_all_jars,
)
from jmwalletd.maker_config import build_daemon_maker_config
from jmwalletd.maker_md0 import save_md0_merge
from jmwalletd.maker_resume import MakerParams
from jmwalletd.state import CoinjoinState, DaemonState

URL = "/api/v1/xbt/maker-all-jars"
MNEMONIC = "abandon " * 11 + "about"


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _settings(all_jars: bool = False, max_inputs: int = 10) -> Any:
    return SimpleNamespace(
        maker=SimpleNamespace(
            allow_mixdepth_zero_merge=False,
            merge_all_mixdepths=all_jars,
            all_mixdepths_max_inputs=max_inputs,
            min_confirmations=1,
        )
    )


class FakeWallet:
    """Coins per jar; offer balances like WalletService (jar 0 rule on deposits)."""

    def __init__(self, jars: dict[int, list[int]], *, bond: int = 0) -> None:
        self.mixdepth_count = 5
        self.coins: dict[int, list[UTXOInfo]] = {md: [] for md in range(5)}
        n = 0
        for md, values in jars.items():
            for value in values:
                n += 1
                self.coins[md].append(self._coin(n, md, value))
        if bond:
            self.coins[0].append(self._coin(999, 0, bond, locktime=2_000_000_000))

    @staticmethod
    def _coin(n: int, md: int, value: int, locktime: int | None = None) -> UTXOInfo:
        return UTXOInfo(
            txid=f"{n:064x}",
            vout=0,
            value=value,
            address=f"bcrt1q{n}",
            confirmations=10,
            scriptpubkey="0014" + f"{n:040x}",
            path=f"m/84'/1'/{md}'/0/{n}",
            mixdepth=md,
            locktime=locktime,
        )

    def get_locked_input_outpoints(self) -> set[tuple[str, int]]:
        return set()

    async def get_maker_rotation_lineage_outpoints(self) -> set[str]:
        return set()

    async def get_utxos(self, mixdepth: int) -> list[UTXOInfo]:
        return self.coins[mixdepth]

    async def get_balance_for_offers(self, mixdepth: int, **kw: Any) -> int:
        values = [u.value for u in self.coins[mixdepth] if not u.is_fidelity_bond]
        if mixdepth == 0 and kw.get("restrict_md0", True):
            return max(values, default=0)
        return sum(values)


class TestSetting:
    def test_saved_private_and_overrides_config(self, tmp_path: Path) -> None:
        assert load_all_jars(tmp_path) is None
        assert effective_all_jars(tmp_path, _settings(False)) is False
        assert effective_all_jars(tmp_path, _settings(True)) is True
        save_all_jars(tmp_path, True)
        assert stat.S_IMODE((tmp_path / MAKER_ALL_JARS_FILE).stat().st_mode) == 0o600
        assert effective_all_jars(tmp_path, _settings(False)) is True
        save_all_jars(tmp_path, False)
        assert effective_all_jars(tmp_path, _settings(True)) is False

    @pytest.mark.parametrize("content", ["", "{", "[]", '{"enabled": 1}', "{}"])
    def test_bad_file_falls_back_to_config(self, tmp_path: Path, content: str) -> None:
        (tmp_path / MAKER_ALL_JARS_FILE).write_text(content)
        assert load_all_jars(tmp_path) is None

    @pytest.mark.parametrize(("configured", "override", "expected"), [
        (False, None, False), (True, None, True), (False, True, True), (True, False, False),
    ])  # fmt: skip
    def test_maker_config_override(
        self, tmp_path: Path, configured: bool, override: bool | None, expected: bool
    ) -> None:
        settings = JoinMarketSettings()
        settings.maker.merge_all_mixdepths = configured
        config = build_daemon_maker_config(
            settings, MNEMONIC, tmp_path, merge_all_mixdepths=override
        )
        assert config.merge_all_mixdepths is expected
        assert config.all_mixdepths_max_inputs == 10


class TestOfferLimit:
    async def test_total_of_all_jars_without_bond(self, tmp_path: Path) -> None:
        ws = FakeWallet(
            {0: [3_000_000, 2_000_000], 1: [1_000_000], 3: [4_000_000]}, bond=50_000_000
        )
        limit = await all_jars_offer_limit(ws, data_dir=tmp_path, settings=_settings())
        assert limit.offer_max_one_jar == 4_000_000
        assert limit.offer_max_all_jars == 10_000_000
        assert limit.max_inputs == 10

    async def test_one_jar_follows_the_md0_switch(self, tmp_path: Path) -> None:
        ws = FakeWallet({0: [3_000_000, 2_000_000], 1: [1_000_000]})
        limit = await all_jars_offer_limit(ws, data_dir=tmp_path, settings=_settings())
        assert limit.offer_max_one_jar == 3_000_000
        save_md0_merge(tmp_path, True)
        limit = await all_jars_offer_limit(ws, data_dir=tmp_path, settings=_settings())
        assert limit.offer_max_one_jar == 5_000_000

    async def test_input_cap(self, tmp_path: Path) -> None:
        ws = FakeWallet({md: [1_000_000] * 3 for md in range(5)})
        limit = await all_jars_offer_limit(ws, data_dir=tmp_path, settings=_settings(max_inputs=4))
        assert limit.offer_max_all_jars == 4_000_000


class TestEndpoint:
    def _wallet(self) -> FakeWallet:
        state = coinjoin_router.get_daemon_state()
        fake = FakeWallet({0: [3_000_000], 2: [5_000_000], 4: [2_000_000]}, bond=9_000_000)
        ws = state.wallet_service
        ws.mixdepth_count = 5
        ws.get_locked_input_outpoints = fake.get_locked_input_outpoints
        ws.get_maker_rotation_lineage_outpoints = fake.get_maker_rotation_lineage_outpoints
        ws.get_balance_for_offers = fake.get_balance_for_offers
        ws.get_utxos = fake.get_utxos
        return fake

    def test_get_and_set(self, app_with_wallet: TestClient, auth_token: str) -> None:
        self._wallet()
        state = coinjoin_router.get_daemon_state()
        assert app_with_wallet.get(URL).status_code == 401
        assert app_with_wallet.post(URL, json={"enabled": True}).status_code == 401

        body = app_with_wallet.get(URL, headers=_auth(auth_token)).json()
        assert body["enabled"] is False  # default off
        assert body["offer_max_one_jar"] == 5_000_000
        assert body["offer_max_all_jars"] == 10_000_000
        assert body["max_inputs"] == 10
        assert body["running_enabled"] is None and body["applies_on_restart"] is False
        state.wallet_service.sync_with_registered_bonds.assert_awaited()

        body = app_with_wallet.post(URL, json={"enabled": True}, headers=_auth(auth_token)).json()
        assert body["enabled"] is True
        assert load_all_jars(state.data_dir) is True
        assert (
            app_with_wallet.post(URL, json={"enabled": "x"}, headers=_auth(auth_token)).status_code
            == 422
        )

    def test_change_while_running_applies_at_next_start(
        self, app_with_wallet: TestClient, auth_token: str
    ) -> None:
        self._wallet()
        state = coinjoin_router.get_daemon_state()
        state.activate_coinjoin_state(CoinjoinState.MAKER_RUNNING)
        state._maker_ref = SimpleNamespace(config=SimpleNamespace(merge_all_mixdepths=False))
        body = app_with_wallet.post(URL, json={"enabled": True}, headers=_auth(auth_token)).json()
        assert body["running_enabled"] is False
        assert body["applies_on_restart"] is True

    def test_numbers_left_out_when_the_wallet_cannot_answer(
        self, app_with_wallet: TestClient, auth_token: str
    ) -> None:
        state = coinjoin_router.get_daemon_state()
        state.wallet_service.get_balance_for_offers = AsyncMock(side_effect=RuntimeError("node"))
        state.wallet_service.get_maker_rotation_lineage_outpoints = AsyncMock(return_value=set())
        state.wallet_service.get_locked_input_outpoints = Mock(return_value=set())
        body = app_with_wallet.get(URL, headers=_auth(auth_token)).json()
        assert body["enabled"] is False
        assert body["offer_max_all_jars"] is None


class TestMakerStart:
    @pytest.mark.parametrize("saved", [None, True, False])
    async def test_maker_gets_the_saved_switch(
        self, daemon_state_with_wallet: DaemonState, saved: bool | None
    ) -> None:
        state = daemon_state_with_wallet
        if saved is not None:
            save_all_jars(state.data_dir, saved)
        maker = AsyncMock()
        maker.nick = "J5AllJarsTest"
        with (
            patch("jmwalletd._backend.get_backend", new_callable=AsyncMock),
            patch("maker.bot.MakerBot", return_value=maker),
            patch("jmwalletd.maker_config.build_daemon_maker_config") as build,
        ):
            coinjoin_router.launch_maker(
                state,
                state.wallet_service,
                state.wallet_generation,
                MakerParams("sw0reloffer", 100_000, 500, "0.002", 0),
                mnemonic=state.wallet_mnemonic,
                passphrase="",
            )
            assert state._maker_task is not None
            await asyncio.wait_for(state._maker_task, 2)
        assert build.call_args.kwargs["merge_all_mixdepths"] is saved
