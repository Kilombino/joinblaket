"""JoinBlaket: change to jar 0 at a shown address for sends with coins of several jars.

``GET /wallet/{name}/xbt/multi-jar-change-address``, the preview, and
``change_address`` on direct-send / coinjoin, against a real WalletService
(regtest test mnemonic, mock backend): the address Jam shows is the address
of the change output in the transaction that is broadcast.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from fastapi.testclient import TestClient

from jmcore.bitcoin import address_to_scriptpubkey
from jmwallet.backends.base import BlockchainBackend
from jmwallet.wallet.models import UTXOInfo
from jmwallet.wallet.service import WalletService
from jmwallet.wallet.signing import deserialize_transaction
from jmwalletd.app import create_app
from jmwalletd.deps import get_daemon_state, set_daemon_state
from jmwalletd.state import DaemonState

WALLET = "test_wallet.jmdat"
BASE = f"/api/v1/wallet/{WALLET}"
DEST = "bcrt1qw508d6qejxtdg4y5r3zarvary0c5xw7kygt080"


def _coin(ws: WalletService, mixdepth: int, index: int, value: int, **kw: Any) -> UTXOInfo:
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
        **kw,
    )


@pytest.fixture
def wallet(data_dir: Path) -> WalletService:
    backend = MagicMock(spec=BlockchainBackend)
    backend.get_block_height = AsyncMock(return_value=200)
    backend.estimate_fee = AsyncMock(return_value=2.0)
    backend.get_median_time_past = AsyncMock(return_value=1_700_000_000)
    backend.broadcast_transaction = AsyncMock(side_effect=lambda tx_hex: "ab" * 32)
    ws = WalletService(
        mnemonic="abandon " * 11 + "about", backend=backend, network="regtest", data_dir=data_dir
    )
    ws.utxo_cache = {
        0: [_coin(ws, 0, 0, 120_000)],
        1: [_coin(ws, 1, 0, 200_000), _coin(ws, 1, 1, 150_000)],
        2: [_coin(ws, 2, 0, 300_000), _coin(ws, 2, 1, 90_000, frozen=True)],
        3: [_coin(ws, 3, 0, 250_000), _coin(ws, 3, 1, 80_000)],
        4: [_coin(ws, 4, 0, 500_000, locktime=1_800_000_000)],
    }
    # The coins above are the wallet's view; no chain scan in these tests.
    ws.sync_with_registered_bonds = AsyncMock()  # type: ignore[method-assign]
    return ws


@pytest.fixture
def client(
    daemon_state: DaemonState, wallet: WalletService, monkeypatch: pytest.MonkeyPatch
) -> tuple[TestClient, dict[str, str]]:
    monkeypatch.setattr("jmwalletd._backend.get_backend", AsyncMock(return_value=wallet.backend))
    daemon_state.wallet_service = wallet
    daemon_state.wallet_mnemonic = "abandon " * 11 + "about"
    daemon_state.wallet_name = WALLET
    token = daemon_state.token_authority.issue(WALLET).token
    application = create_app(data_dir=daemon_state.data_dir)
    set_daemon_state(daemon_state)
    return TestClient(application), {"Authorization": f"Bearer {token}"}


def _ids(*coins: UTXOInfo) -> list[str]:
    return [c.outpoint for c in coins]


def _get_change(client: TestClient, headers: dict[str, str]) -> dict[str, Any]:
    resp = client.get(f"{BASE}/xbt/multi-jar-change-address", headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


class TestChangeAddressEndpoint:
    def test_requires_auth(self, client: tuple[TestClient, dict[str, str]]) -> None:
        app, _headers = client
        assert app.get(f"{BASE}/xbt/multi-jar-change-address").status_code == 401

    def test_jar0_change_address_stable_until_used(
        self, client: tuple[TestClient, dict[str, str]], wallet: WalletService
    ) -> None:
        app, headers = client
        first = _get_change(app, headers)
        assert first["mixdepth"] == 0
        assert wallet.address_cache[first["address"]] == (0, 1, first["index"])
        # Opening the Send page again shows the same address (no gap of skipped addresses).
        assert _get_change(app, headers) == first
        # Once used, the next one.
        wallet.addresses_with_history.add(first["address"])
        second = _get_change(app, headers)
        assert second["address"] != first["address"]
        assert second["index"] > first["index"]
        assert wallet.address_cache[second["address"]][:2] == (0, 1)


class TestPreviewAndSend:
    @pytest.mark.parametrize(
        ("coins", "mixdepth"),
        [([(1, 0), (0, 0)], 0), ([(2, 0), (3, 0)], 2), ([(1, 1), (3, 1)], 1)],
        ids=["blueberry+apricot", "cherry+date", "subset-blueberry+date"],
    )
    def test_shown_address_is_the_change_output_of_the_broadcast_tx(
        self,
        client: tuple[TestClient, dict[str, str]],
        wallet: WalletService,
        coins: list[tuple[int, int]],
        mixdepth: int,
    ) -> None:
        app, headers = client
        shown = _get_change(app, headers)["address"]
        ids = _ids(*(wallet.utxo_cache[md][i] for md, i in coins))
        body = {
            "mixdepth": mixdepth,
            "amount_sats": 50_000,
            "destination": DEST,
            "input_utxos": ids,
            "multi_jar": True,
            "change_address": shown,
            "txfee": 2000,
        }
        preview = app.post(f"{BASE}/xbt/multi-jar-send-preview", json=body, headers=headers)
        assert preview.status_code == 200, preview.text
        assert preview.json()["change_address"] == shown
        assert preview.json()["change_amount"] > 0
        assert preview.json()["input_mixdepths"] == sorted({md for md, _ in coins})
        wallet.backend.broadcast_transaction.assert_not_called()  # a preview never broadcasts

        resp = app.post(f"{BASE}/taker/direct-send", json=body, headers=headers)
        assert resp.status_code == 200, resp.text
        assert len(resp.json()["txinfo"]["outputs"]) == 2
        raw = wallet.backend.broadcast_transaction.await_args.args[0]
        tx = deserialize_transaction(bytes.fromhex(raw))
        change = [o for o in tx.outputs if o.script == address_to_scriptpubkey(shown)]
        assert len(change) == 1
        assert sorted(f"{i.txid_le[::-1].hex()}:{i.vout}" for i in tx.inputs) == sorted(ids)

    def test_sweep_preview_has_no_change(
        self, client: tuple[TestClient, dict[str, str]], wallet: WalletService
    ) -> None:
        app, headers = client
        shown = _get_change(app, headers)["address"]
        body = {
            "mixdepth": 2,
            "amount_sats": 0,
            "destination": DEST,
            "input_utxos": _ids(wallet.utxo_cache[2][0], wallet.utxo_cache[3][1]),
            "multi_jar": True,
            "change_address": shown,
            "txfee": 2000,
        }
        preview = app.post(f"{BASE}/xbt/multi-jar-send-preview", json=body, headers=headers)
        assert preview.status_code == 200, preview.text
        assert preview.json()["change_amount"] == 0
        assert preview.json()["change_address"] == ""
        assert preview.json()["num_outputs"] == 1

    @pytest.mark.parametrize(
        ("change", "inputs", "message"),
        [
            ("other-jar", [(1, 0), (3, 0)], "change address of jar 0"),
            ("shown", [(1, 0), (2, 1)], "is frozen"),
            ("shown", [(1, 0), (4, 0)], "fidelity bond"),
            ("shown", [(1, 0), (1, 1)], "several jars"),
            ("foreign", [(1, 0), (3, 0)], "not an address of this wallet"),
        ],
    )
    def test_refused(
        self,
        client: tuple[TestClient, dict[str, str]],
        wallet: WalletService,
        change: str,
        inputs: list[tuple[int, int]],
        message: str,
    ) -> None:
        app, headers = client
        address = {
            "shown": _get_change(app, headers)["address"],
            "other-jar": wallet.get_new_internal_address(3),
            "foreign": DEST,
        }[change]
        body = {
            "mixdepth": 1,
            "amount_sats": 50_000,
            "destination": DEST,
            "input_utxos": _ids(*(wallet.utxo_cache[md][i] for md, i in inputs)),
            "multi_jar": True,
            "change_address": address,
            "txfee": 2000,
        }
        for path in ("xbt/multi-jar-send-preview", "taker/direct-send"):
            resp = app.post(f"{BASE}/{path}", json=body, headers=headers)
            assert resp.status_code == 400, (path, resp.text)
            assert message in resp.json()["message"]
        wallet.backend.broadcast_transaction.assert_not_called()

    def test_preview_needs_change_address(
        self, client: tuple[TestClient, dict[str, str]], wallet: WalletService
    ) -> None:
        app, headers = client
        body = {
            "mixdepth": 1,
            "amount_sats": 50_000,
            "destination": DEST,
            "input_utxos": _ids(wallet.utxo_cache[1][0], wallet.utxo_cache[3][0]),
            "multi_jar": True,
        }
        resp = app.post(f"{BASE}/xbt/multi-jar-send-preview", json=body, headers=headers)
        assert resp.status_code == 400


class TestCoinjoinChangeAddress:
    @pytest.mark.parametrize(
        ("change", "message"),
        [("other-jar", "change address of jar 0"), ("no-multi-jar", "needs a multi-jar")],
    )
    def test_bad_change_address_refused_before_any_maker(
        self,
        client: tuple[TestClient, dict[str, str]],
        wallet: WalletService,
        change: str,
        message: str,
    ) -> None:
        app, headers = client
        body: dict[str, Any] = {
            "mixdepth": 1,
            "amount_sats": 100_000,
            "counterparties": 1,
            "destination": "INTERNAL",
            "input_utxos": _ids(wallet.utxo_cache[1][0], wallet.utxo_cache[3][0]),
            "multi_jar": change != "no-multi-jar",
            "change_address": (
                wallet.get_new_internal_address(3)
                if change == "other-jar"
                else wallet.get_new_internal_address(0)
            ),
        }
        with patch("taker.taker.Taker") as taker_cls:
            resp = app.post(f"{BASE}/taker/coinjoin", json=body, headers=headers)
        assert resp.status_code == 400, resp.text
        assert message in resp.json()["message"]
        taker_cls.assert_not_called()

    @patch("jmwalletd._backend.get_backend", new_callable=AsyncMock)
    @patch("taker.taker.Taker")
    @patch("taker.config.TakerConfig")
    @patch("jmwalletd.routers.coinjoin.get_settings")
    def test_shown_address_reaches_the_taker(
        self,
        get_settings: Mock,
        _config: Mock,
        taker_cls: Mock,
        _backend: AsyncMock,
        client: tuple[TestClient, dict[str, str]],
        wallet: WalletService,
    ) -> None:
        app, headers = client
        taker = AsyncMock()
        taker.state = None
        taker.txid = None
        taker.last_failure_reason = None
        taker_cls.return_value = taker
        from jmcore.models import NetworkType
        from jmcore.settings import JoinMarketSettings

        settings = JoinMarketSettings()
        settings.network_config.network = NetworkType.REGTEST
        settings.network_config.bitcoin_network = NetworkType.REGTEST
        settings.network_config.directory_servers = ["testdirectoryfakeaddress.onion:5222"]
        get_settings.return_value = settings
        shown = _get_change(app, headers)["address"]
        body = {
            "mixdepth": 1,
            "amount_sats": 100_000,
            "counterparties": 1,
            "destination": "INTERNAL",
            "input_utxos": _ids(wallet.utxo_cache[1][0], wallet.utxo_cache[3][0]),
            "multi_jar": True,
            "change_address": shown,
        }
        resp = app.post(f"{BASE}/taker/coinjoin", json=body, headers=headers)
        assert resp.status_code == 202, resp.text
        state = get_daemon_state()
        assert state.last_taker_error is None, state.last_taker_error
        assert taker.do_coinjoin.await_args.kwargs["change_address"] == shown
        assert taker.do_coinjoin.await_args.kwargs["multi_jar"] is True
