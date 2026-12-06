"""JoinBlaket: Earn is saved, resumed after an unlock and retried after a failure."""

from __future__ import annotations

import asyncio
import json
import stat
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import jmwalletd.maker_resume as maker_resume
import jmwalletd.routers.coinjoin as coinjoin_router
import jmwalletd.routers.wallet as wallet_router
from jmwalletd.maker_resume import (
    MAKER_WANTED_FILE,
    MakerParams,
    clear_maker_wanted,
    load_maker_wanted,
    maker_retry_delay,
    save_maker_wanted,
    schedule_maker_resume,
)
from jmwalletd.models import UnlockWalletRequest
from jmwalletd.state import CoinjoinState, DaemonState

WALLET = "test_wallet.jmdat"
PARAMS = MakerParams(
    ordertype="sw0reloffer", minsize=100_000, cjfee_a=500, cjfee_r="0.002", txfee=0
)
START_BODY = {
    "txfee": "0",
    "cjfee_a": "500",
    "cjfee_r": "0.002",
    "ordertype": "sw0reloffer",
    "minsize": "100000",
}


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


class TestPersistence:
    def test_roundtrip_private_and_without_secrets(self, tmp_path: Path) -> None:
        save_maker_wanted(tmp_path, WALLET, PARAMS)
        path = tmp_path / MAKER_WANTED_FILE
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        data = json.loads(path.read_text())
        assert set(data) == {"version", "wallet", "params"}
        assert set(data["params"]) == {"ordertype", "minsize", "cjfee_a", "cjfee_r", "txfee"}
        assert load_maker_wanted(tmp_path) == maker_resume.MakerWanted(WALLET, PARAMS)

        clear_maker_wanted(tmp_path)
        assert not path.exists()
        assert load_maker_wanted(tmp_path) is None
        clear_maker_wanted(tmp_path)  # already gone: no error

    @pytest.mark.parametrize(
        "content", ["", "{", "[]", '{"wallet": "w"}', '{"wallet":"w","params":{"minsize":"x"}}']
    )
    def test_bad_file_is_ignored(self, tmp_path: Path, content: str) -> None:
        (tmp_path / MAKER_WANTED_FILE).write_text(content)
        assert load_maker_wanted(tmp_path) is None

    def test_retry_delays(self) -> None:
        assert [maker_retry_delay(n) for n in range(1, 9)] == [
            30.0, 60.0, 120.0, 240.0, 480.0, 600.0, 600.0, 600.0,
        ]  # fmt: skip


# ---------------------------------------------------------------------------
# API: start saves, only Stop clears
# ---------------------------------------------------------------------------


@pytest.fixture
def maker_mocks() -> Any:
    maker = AsyncMock()
    maker.nick = "J5ResumeTest"
    maker.current_offers = []
    with (
        patch("jmwalletd._backend.get_backend", new_callable=AsyncMock),
        patch("maker.bot.MakerBot", return_value=maker) as maker_cls,
        patch("jmwalletd.maker_config.build_daemon_maker_config") as build_config,
    ):
        yield maker, maker_cls, build_config


class TestApi:
    def test_start_saves_and_stop_clears(
        self, app_with_wallet: TestClient, auth_token: str, maker_mocks: Any
    ) -> None:
        state = coinjoin_router.get_daemon_state()
        resp = app_with_wallet.post(
            f"/api/v1/wallet/{WALLET}/maker/start", json=START_BODY, headers=_auth(auth_token)
        )
        assert resp.status_code == 202
        assert load_maker_wanted(state.data_dir) == maker_resume.MakerWanted(WALLET, PARAMS)

        state.activate_coinjoin_state(CoinjoinState.MAKER_RUNNING)
        resp = app_with_wallet.get(f"/api/v1/wallet/{WALLET}/maker/stop", headers=_auth(auth_token))
        assert resp.status_code == 202
        assert load_maker_wanted(state.data_dir) is None

    def test_stop_clears_even_when_not_running(
        self, app_with_wallet: TestClient, auth_token: str
    ) -> None:
        """Stop during the wait before an automatic start must still cancel it."""
        state = coinjoin_router.get_daemon_state()
        save_maker_wanted(state.data_dir, WALLET, PARAMS)
        resp = app_with_wallet.get(f"/api/v1/wallet/{WALLET}/maker/stop", headers=_auth(auth_token))
        assert resp.status_code == 401  # ServiceNotStarted, as before
        assert load_maker_wanted(state.data_dir) is None

    def test_lock_keeps_it(self, app_with_wallet: TestClient, auth_token: str) -> None:
        state = coinjoin_router.get_daemon_state()
        save_maker_wanted(state.data_dir, WALLET, PARAMS)
        resp = app_with_wallet.get(f"/api/v1/wallet/{WALLET}/lock", headers=_auth(auth_token))
        assert resp.status_code == 200
        assert load_maker_wanted(state.data_dir) == maker_resume.MakerWanted(WALLET, PARAMS)

    def test_bad_params_save_nothing(self, app_with_wallet: TestClient, auth_token: str) -> None:
        state = coinjoin_router.get_daemon_state()
        resp = app_with_wallet.post(
            f"/api/v1/wallet/{WALLET}/maker/start",
            json={**START_BODY, "minsize": "lots"},
            headers=_auth(auth_token),
        )
        assert resp.status_code == 400
        assert load_maker_wanted(state.data_dir) is None


# ---------------------------------------------------------------------------
# Retry after a failed maker run
# ---------------------------------------------------------------------------


async def _wait_for(cond: Any, timeout: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not cond():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.005)


def _launch(state: DaemonState) -> None:
    coinjoin_router.launch_maker(
        state,
        state.wallet_service,
        state.wallet_generation,
        PARAMS,
        mnemonic=state.wallet_mnemonic,
        passphrase="",
    )


class TestRetry:
    async def test_failed_runs_are_retried_with_growing_delays(
        self, daemon_state_with_wallet: DaemonState, maker_mocks: Any
    ) -> None:
        state = daemon_state_with_wallet
        maker, maker_cls, _ = maker_mocks
        running = asyncio.Event()
        release = asyncio.Event()

        async def start() -> None:
            if maker.start.await_count <= 2:
                raise RuntimeError("directory unreachable")
            running.set()
            await release.wait()

        maker.start.side_effect = start
        delays: list[int] = []

        def fake_delay(attempt: int) -> float:
            delays.append(attempt)
            return 0.0

        with patch.object(coinjoin_router, "maker_retry_delay", side_effect=fake_delay):
            _launch(state)
            await asyncio.wait_for(running.wait(), 2)
            assert delays == [1, 2]
            assert maker_cls.call_count == 3
            # During and after the retries Earn stays on.
            assert state.coinjoin_state == CoinjoinState.MAKER_RUNNING
            assert state._maker_ref is maker
            release.set()
            assert state._maker_task is not None
            await asyncio.wait_for(state._maker_task, 2)
        # A clean end (stop) is not retried.
        assert delays == [1, 2]
        assert state.coinjoin_state == CoinjoinState.NOT_RUNNING

    async def test_no_retry_after_stop(
        self, daemon_state_with_wallet: DaemonState, maker_mocks: Any
    ) -> None:
        state = daemon_state_with_wallet
        maker, _, _ = maker_mocks

        async def start() -> None:
            state.maker_stop_requested = True  # Stop pressed while the run fails
            raise RuntimeError("boom")

        maker.start.side_effect = start
        delay = MagicMock(return_value=0.0)
        with patch.object(coinjoin_router, "maker_retry_delay", delay):
            _launch(state)
            assert state._maker_task is not None
            await asyncio.wait_for(state._maker_task, 2)
        delay.assert_not_called()
        assert maker.start.await_count == 1
        assert state.coinjoin_state == CoinjoinState.NOT_RUNNING

    async def test_no_retry_after_lock(
        self, daemon_state_with_wallet: DaemonState, maker_mocks: Any
    ) -> None:
        state = daemon_state_with_wallet
        maker, _, _ = maker_mocks
        maker.start.side_effect = RuntimeError("boom")
        with patch.object(coinjoin_router, "maker_retry_delay", return_value=0.05):
            _launch(state)
            await _wait_for(lambda: maker.start.await_count >= 1)
            await state.lock_wallet()
        await asyncio.sleep(0.1)
        assert maker.start.await_count == 1
        assert state.coinjoin_state == CoinjoinState.NOT_RUNNING

    async def test_stop_during_backoff(
        self, daemon_state_with_wallet: DaemonState, maker_mocks: Any
    ) -> None:
        state = daemon_state_with_wallet
        maker, _, _ = maker_mocks
        maker.start.side_effect = RuntimeError("boom")
        token = state.token_authority.issue(WALLET).token
        with patch.object(coinjoin_router, "maker_retry_delay", return_value=30.0):
            _launch(state)
            await _wait_for(lambda: maker.start.await_count >= 1)
            await asyncio.sleep(0.01)
            # Waiting for the retry: still "on", so Stop is accepted.
            assert state.maker_running
            await coinjoin_router.stop_maker(WALLET, {}, None, state, token)
        assert state.coinjoin_state == CoinjoinState.NOT_RUNNING
        assert state._maker_task is None
        assert maker.start.await_count == 1


# ---------------------------------------------------------------------------
# Resume after unlock
# ---------------------------------------------------------------------------


class TestResume:
    async def test_waits_for_sync_then_starts_with_saved_params(
        self, daemon_state_with_wallet: DaemonState
    ) -> None:
        state = daemon_state_with_wallet
        save_maker_wanted(state.data_dir, WALLET, PARAMS)
        sync_done = asyncio.Event()

        async def sync() -> None:
            await sync_done.wait()

        state._wallet_sync_task = asyncio.create_task(sync())
        launch = MagicMock()
        with patch.object(coinjoin_router, "launch_maker", launch):
            task = schedule_maker_resume(state, WALLET)
            assert task is not None
            await asyncio.sleep(0.05)
            launch.assert_not_called()  # wallet not synced yet
            sync_done.set()
            await asyncio.wait_for(task, 2)
        launch.assert_called_once()
        args, kwargs = launch.call_args
        assert args[0] is state
        assert args[2] == state.wallet_generation
        assert args[3] == PARAMS
        assert kwargs["mnemonic"] == state.wallet_mnemonic
        assert state.maker_auto_resumed is True

    async def test_failed_sync_still_resumes(self, daemon_state_with_wallet: DaemonState) -> None:
        state = daemon_state_with_wallet
        save_maker_wanted(state.data_dir, WALLET, PARAMS)

        async def sync() -> None:
            raise RuntimeError("node down")

        state._wallet_sync_task = asyncio.create_task(sync())
        launch = MagicMock()
        with patch.object(coinjoin_router, "launch_maker", launch):
            task = schedule_maker_resume(state, WALLET)
            assert task is not None
            await asyncio.wait_for(task, 2)
        launch.assert_called_once()  # the maker's own retries take over
        assert isinstance(state._wallet_sync_task.exception(), RuntimeError)

    async def test_nothing_saved_or_other_wallet(
        self, daemon_state_with_wallet: DaemonState
    ) -> None:
        state = daemon_state_with_wallet
        assert schedule_maker_resume(state, WALLET) is None
        save_maker_wanted(state.data_dir, "other.jmdat", PARAMS)
        assert schedule_maker_resume(state, WALLET) is None

    async def test_stop_or_lock_before_start(self, daemon_state_with_wallet: DaemonState) -> None:
        state = daemon_state_with_wallet
        save_maker_wanted(state.data_dir, WALLET, PARAMS)
        gate = asyncio.Event()
        state._wallet_sync_task = asyncio.create_task(gate.wait())
        launch = MagicMock()
        with patch.object(coinjoin_router, "launch_maker", launch):
            task = schedule_maker_resume(state, WALLET)
            assert task is not None
            clear_maker_wanted(state.data_dir)  # Stop pressed meanwhile
            gate.set()
            await asyncio.wait_for(task, 2)
            launch.assert_not_called()

            save_maker_wanted(state.data_dir, WALLET, PARAMS)
            state._wallet_sync_task = asyncio.create_task(asyncio.Event().wait())
            task = schedule_maker_resume(state, WALLET)
            assert task is not None
            await state.lock_wallet()
            assert task.cancelled() or task.done()
            launch.assert_not_called()
        assert load_maker_wanted(state.data_dir) is not None  # lock keeps it

    async def test_already_running(self, daemon_state_with_wallet: DaemonState) -> None:
        state = daemon_state_with_wallet
        save_maker_wanted(state.data_dir, WALLET, PARAMS)
        state.activate_coinjoin_state(CoinjoinState.TAKER_RUNNING)
        launch = MagicMock()
        with patch.object(coinjoin_router, "launch_maker", launch):
            task = schedule_maker_resume(state, WALLET)
            assert task is not None
            await asyncio.wait_for(task, 2)
        launch.assert_not_called()
        assert state.maker_auto_resumed is False

    async def test_unlock_schedules_resume(self, daemon_state: DaemonState) -> None:
        (daemon_state.wallets_dir / WALLET).touch()
        save_maker_wanted(daemon_state.data_dir, WALLET, PARAMS)
        wallet_service = MagicMock()
        wallet_service.backend.supports_tx_enumeration = False
        wallet_service.sync = AsyncMock()
        open_wallet = AsyncMock(return_value=(wallet_service, "abandon " * 11 + "about"))
        launch = MagicMock()
        with (
            patch.object(wallet_router, "open_wallet_with_mnemonic", new=open_wallet),
            patch.object(coinjoin_router, "launch_maker", launch),
        ):
            await wallet_router.wallet_unlock(
                WALLET, UnlockWalletRequest(password="pw"), daemon_state
            )
            task = daemon_state._maker_resume_task
            assert task is not None
            await asyncio.wait_for(task, 2)
        launch.assert_called_once()
        assert launch.call_args.args[3] == PARAMS
        # The password is never part of the saved state.
        assert "pw" not in (daemon_state.data_dir / MAKER_WANTED_FILE).read_text().split('"')

    def test_session_reports_auto_resume(
        self, app_with_wallet: TestClient, auth_token: str
    ) -> None:
        state = coinjoin_router.get_daemon_state()
        state.activate_coinjoin_state(CoinjoinState.MAKER_RUNNING)
        state.maker_auto_resumed = True
        body = app_with_wallet.get("/api/v1/session", headers=_auth(auth_token)).json()
        assert body["maker_auto_resumed"] is True
        state.activate_coinjoin_state(CoinjoinState.NOT_RUNNING)
        body = app_with_wallet.get("/api/v1/session", headers=_auth(auth_token)).json()
        assert body["maker_auto_resumed"] is False


# ---------------------------------------------------------------------------
# The Earn auto-resume switch (default on; off = upstream behaviour)
# ---------------------------------------------------------------------------


class TestAutoResumeSwitch:
    def test_default_on_and_persisted_private(self, tmp_path: Path) -> None:
        assert maker_resume.load_auto_resume(tmp_path) is True
        maker_resume.save_auto_resume(tmp_path, False)
        path = tmp_path / maker_resume.MAKER_RESUME_PREF_FILE
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert maker_resume.load_auto_resume(tmp_path) is False
        maker_resume.save_auto_resume(tmp_path, True)
        assert maker_resume.load_auto_resume(tmp_path) is True

    @pytest.mark.parametrize("content", ["", "{", "[]", '{"enabled": "no"}', "{}"])
    def test_bad_file_counts_as_on(self, tmp_path: Path, content: str) -> None:
        (tmp_path / maker_resume.MAKER_RESUME_PREF_FILE).write_text(content)
        assert maker_resume.load_auto_resume(tmp_path) is True

    def test_endpoint(self, app_with_wallet: TestClient, auth_token: str) -> None:
        state = coinjoin_router.get_daemon_state()
        url = "/api/v1/xbt/maker-resume"
        assert app_with_wallet.get(url).status_code == 401
        assert app_with_wallet.post(url, json={"enabled": False}).status_code == 401
        assert app_with_wallet.get(url, headers=_auth(auth_token)).json() == {"enabled": True}
        resp = app_with_wallet.post(url, json={"enabled": False}, headers=_auth(auth_token))
        assert resp.status_code == 200
        assert resp.json() == {"enabled": False}
        assert app_with_wallet.get(url, headers=_auth(auth_token)).json() == {"enabled": False}
        assert maker_resume.load_auto_resume(state.data_dir) is False
        bad = app_with_wallet.post(url, json={"enabled": "maybe"}, headers=_auth(auth_token))
        assert bad.status_code == 422

    async def test_off_means_no_resume_on_unlock(
        self, daemon_state_with_wallet: DaemonState
    ) -> None:
        state = daemon_state_with_wallet
        save_maker_wanted(state.data_dir, WALLET, PARAMS)
        maker_resume.save_auto_resume(state.data_dir, False)
        assert schedule_maker_resume(state, WALLET) is None
        # The saved offer stays, so turning it back on works next time.
        assert load_maker_wanted(state.data_dir) is not None

    async def test_switching_off_drops_a_waiting_start(
        self, daemon_state_with_wallet: DaemonState, auth_token: str
    ) -> None:
        from jmwalletd.routers.xbt_maker_resume import MakerResumeSetting, set_maker_resume

        state = daemon_state_with_wallet
        save_maker_wanted(state.data_dir, WALLET, PARAMS)
        gate = asyncio.Event()
        state._wallet_sync_task = asyncio.create_task(gate.wait())
        launch = MagicMock()
        with patch.object(coinjoin_router, "launch_maker", launch):
            task = schedule_maker_resume(state, WALLET)
            assert task is not None
            await set_maker_resume(MakerResumeSetting(enabled=False), {}, state)
            gate.set()
            await asyncio.sleep(0.05)
            assert task.done()
        launch.assert_not_called()
        state._wallet_sync_task = None

    async def test_off_means_no_retry(
        self, daemon_state_with_wallet: DaemonState, maker_mocks: Any
    ) -> None:
        state = daemon_state_with_wallet
        maker, _, _ = maker_mocks
        maker.start.side_effect = RuntimeError("boom")
        maker_resume.save_auto_resume(state.data_dir, False)
        delay = MagicMock(return_value=0.0)
        with patch.object(coinjoin_router, "maker_retry_delay", delay):
            _launch(state)
            assert state._maker_task is not None
            await asyncio.wait_for(state._maker_task, 2)
        delay.assert_not_called()
        assert maker.start.await_count == 1
        assert state.coinjoin_state == CoinjoinState.NOT_RUNNING

    async def test_switched_off_during_backoff(
        self, daemon_state_with_wallet: DaemonState, maker_mocks: Any
    ) -> None:
        state = daemon_state_with_wallet
        maker, _, _ = maker_mocks
        maker.start.side_effect = RuntimeError("boom")
        with patch.object(coinjoin_router, "maker_retry_delay", return_value=0.1):
            _launch(state)
            await _wait_for(lambda: maker.start.await_count >= 1)
            maker_resume.save_auto_resume(state.data_dir, False)
            assert state._maker_task is not None
            await asyncio.wait_for(state._maker_task, 2)
        assert maker.start.await_count == 1
        assert state.coinjoin_state == CoinjoinState.NOT_RUNNING
