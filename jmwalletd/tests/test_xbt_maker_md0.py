"""JoinBlaket: Jam's switch to let the maker combine jar 0 (mixdepth 0) deposits."""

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
from jmwalletd.maker_config import build_daemon_maker_config
from jmwalletd.maker_md0 import (
    MAKER_MD0_FILE,
    effective_md0_merge,
    load_md0_merge,
    md0_offer_limit,
    save_md0_merge,
)
from jmwalletd.maker_resume import MakerParams
from jmwalletd.state import CoinjoinState, DaemonState

WALLET = "test_wallet.jmdat"
URL = "/api/v1/xbt/maker-md0"
MNEMONIC = "abandon " * 11 + "about"


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _settings(merge: bool = False) -> Any:
    return SimpleNamespace(
        maker=SimpleNamespace(allow_mixdepth_zero_merge=merge, min_confirmations=1)
    )


class FakeWallet:
    """Offer balances like WalletService: jar 0 = largest deposit with the rule, sum without."""

    def __init__(self, jars: dict[int, list[int]]) -> None:
        self.jars = jars
        self.mixdepth_count = 5
        self.calls: list[dict[str, Any]] = []

    def get_locked_input_outpoints(self) -> set[tuple[str, int]]:
        return set()

    async def get_maker_rotation_lineage_outpoints(self) -> set[str]:
        return set()

    async def get_balance_for_offers(self, mixdepth: int, **kw: Any) -> int:
        self.calls.append({"mixdepth": mixdepth, **kw})
        coins = self.jars.get(mixdepth, [])
        if mixdepth == 0 and kw.get("restrict_md0", True):
            return max(coins, default=0)
        return sum(coins)


class TestSetting:
    def test_saved_private_and_overrides_config(self, tmp_path: Path) -> None:
        assert load_md0_merge(tmp_path) is None
        assert effective_md0_merge(tmp_path, _settings(False)) is False
        assert effective_md0_merge(tmp_path, _settings(True)) is True
        save_md0_merge(tmp_path, True)
        assert stat.S_IMODE((tmp_path / MAKER_MD0_FILE).stat().st_mode) == 0o600
        assert load_md0_merge(tmp_path) is True
        assert effective_md0_merge(tmp_path, _settings(False)) is True
        save_md0_merge(tmp_path, False)
        assert effective_md0_merge(tmp_path, _settings(True)) is False

    @pytest.mark.parametrize("content", ["", "{", "[]", '{"enabled": 1}', "{}"])
    def test_bad_file_falls_back_to_config(self, tmp_path: Path, content: str) -> None:
        (tmp_path / MAKER_MD0_FILE).write_text(content)
        assert load_md0_merge(tmp_path) is None
        assert effective_md0_merge(tmp_path, _settings(True)) is True

    @pytest.mark.parametrize(("configured", "override", "expected"), [
        (False, None, False), (True, None, True), (False, True, True), (True, False, False),
    ])  # fmt: skip
    def test_maker_config_override(
        self, tmp_path: Path, configured: bool, override: bool | None, expected: bool
    ) -> None:
        settings = JoinMarketSettings()
        settings.maker.allow_mixdepth_zero_merge = configured
        config = build_daemon_maker_config(
            settings, MNEMONIC, tmp_path, allow_mixdepth_zero_merge=override
        )
        assert config.allow_mixdepth_zero_merge is expected


class TestOfferLimit:
    async def test_several_deposits_in_jar_0(self) -> None:
        # Kilombino's case: jar 0 holds many deposits, the offer shows only the largest.
        ws = FakeWallet({0: [58_700_000, 90_000_000, 80_000_000, 51_300_000], 1: [1_000_000]})
        limit = await md0_offer_limit(ws, min_confirmations=1)
        assert limit.md0_offer_balance == 90_000_000
        assert limit.md0_total_balance == 280_000_000
        assert limit.offer_max_now == 90_000_000
        assert limit.offer_max_if_enabled == 280_000_000
        assert limit.limited
        # Same calls as the maker's OfferManager (lineage + locked inputs, md0 both ways).
        md0 = [c for c in ws.calls if c["mixdepth"] == 0]
        assert {c["restrict_md0"] for c in md0} == {True, False}
        assert all(c["min_confirmations"] == 1 for c in ws.calls)

    async def test_another_jar_sets_the_offer(self) -> None:
        ws = FakeWallet({0: [3_000_000, 2_000_000], 2: [40_000_000]})
        limit = await md0_offer_limit(ws, min_confirmations=1)
        assert limit.offer_max_now == limit.offer_max_if_enabled == 40_000_000
        assert not limit.limited

    async def test_small_difference_is_not_shown(self) -> None:
        ws = FakeWallet({0: [50_000_000, 50_000]})
        assert not (await md0_offer_limit(ws, min_confirmations=1)).limited

    async def test_single_deposit(self) -> None:
        ws = FakeWallet({0: [10_000_000]})
        limit = await md0_offer_limit(ws, min_confirmations=1)
        assert limit.md0_offer_balance == limit.md0_total_balance == 10_000_000
        assert not limit.limited


class TestEndpoint:
    def _wallet(self) -> FakeWallet:
        state = coinjoin_router.get_daemon_state()
        fake = FakeWallet({0: [90_000_000, 80_000_000], 1: [1_000_000]})
        ws = state.wallet_service
        ws.get_locked_input_outpoints = fake.get_locked_input_outpoints
        ws.get_maker_rotation_lineage_outpoints = fake.get_maker_rotation_lineage_outpoints
        ws.get_balance_for_offers = fake.get_balance_for_offers
        return fake

    def test_get_and_set(self, app_with_wallet: TestClient, auth_token: str) -> None:
        self._wallet()
        state = coinjoin_router.get_daemon_state()
        assert app_with_wallet.get(URL).status_code == 401
        assert app_with_wallet.post(URL, json={"enabled": True}).status_code == 401

        body = app_with_wallet.get(URL, headers=_auth(auth_token)).json()
        assert body["enabled"] is False  # upstream default
        assert body["md0_offer_balance"] == 90_000_000
        assert body["md0_total_balance"] == 170_000_000
        assert body["offer_max_now"] == 90_000_000
        assert body["limited"] is True
        assert body["running_enabled"] is None and body["applies_on_restart"] is False
        state.wallet_service.sync_with_registered_bonds.assert_awaited()  # fresh coins

        body = app_with_wallet.post(URL, json={"enabled": True}, headers=_auth(auth_token)).json()
        assert body["enabled"] is True
        assert body["limited"] is False  # nothing to hint once it is on
        assert load_md0_merge(state.data_dir) is True
        assert app_with_wallet.get(URL, headers=_auth(auth_token)).json()["enabled"] is True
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
        state._maker_ref = SimpleNamespace(config=SimpleNamespace(allow_mixdepth_zero_merge=False))
        body = app_with_wallet.get(URL, headers=_auth(auth_token)).json()
        assert body["running_enabled"] is False and body["applies_on_restart"] is False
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
        assert body["md0_total_balance"] is None and body["limited"] is False


class TestMakerStart:
    @pytest.mark.parametrize("saved", [None, True, False])
    async def test_maker_gets_the_saved_switch(
        self, daemon_state_with_wallet: DaemonState, saved: bool | None
    ) -> None:
        state = daemon_state_with_wallet
        if saved is not None:
            save_md0_merge(state.data_dir, saved)
        maker = AsyncMock()
        maker.nick = "J5Md0Test"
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
        assert build.call_args.kwargs["allow_mixdepth_zero_merge"] is saved


def test_taker_is_not_affected() -> None:
    """The switch only reaches the maker config; the taker module never reads it."""
    import inspect

    import jmwalletd.routers.coinjoin as module

    source = inspect.getsource(module.build_coinjoin_taker_config)
    assert "md0" not in source and "mixdepth_zero" not in source
