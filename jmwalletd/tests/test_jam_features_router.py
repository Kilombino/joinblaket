"""Tests for Jam's own API: /jam/api/v0/features and /jam/api/v0/log/{name}."""

from __future__ import annotations

from fastapi.testclient import TestClient
from loguru import logger

from jmwalletd.log_buffer import get_log_buffer, install_log_sink

LOG_PATH = "/jam/api/v0/log/jmwalletd_stdout.log"


def _jam_headers(token: str) -> dict[str, str]:
    # Jam sends its token in x-jm-authorization (buildAuthHeaderMap).
    return {"x-jm-authorization": f"Bearer {token}"}


FEATURES = {
    "logs": True,
    "xbt_multi_jar_direct_send": True,
    "xbt_multi_jar_coinjoin": True,
    "xbt_maker_all_jars": True,
    "xbt_multi_jar_change_address": True,
}


class TestFeatures:
    def test_logs_feature_on(self, app: TestClient) -> None:
        response = app.get("/jam/api/v0/features")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("application/json")
        assert response.json() == {"features": FEATURES}

    def test_served_before_spa_fallback(self, app_with_jam_assets: TestClient) -> None:
        response = app_with_jam_assets.get("/jam/api/v0/features")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("application/json")
        assert response.json() == {"features": FEATURES}


class TestLog:
    def test_requires_auth(self, app_with_wallet: TestClient) -> None:
        assert app_with_wallet.get(LOG_PATH).status_code == 401

    def test_bad_token(self, app_with_wallet: TestClient) -> None:
        response = app_with_wallet.get(LOG_PATH, headers=_jam_headers("nope"))
        assert response.status_code == 401

    def test_no_wallet(self, app: TestClient) -> None:
        response = app.get(LOG_PATH, headers=_jam_headers("x"))
        assert response.status_code != 200

    def test_serves_buffer_as_plain_text(
        self, app_with_wallet: TestClient, auth_token: str
    ) -> None:
        get_log_buffer().clear()
        install_log_sink()
        logger.info("jam-log-probe-777")

        response = app_with_wallet.get(LOG_PATH, headers=_jam_headers(auth_token))
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/plain")
        assert "jam-log-probe-777" in response.text

    def test_unknown_name_is_404(self, app_with_wallet: TestClient, auth_token: str) -> None:
        for name in ("other.log", "..%2F..%2Fetc%2Fpasswd", "jmwalletd_stdout.log.1"):
            response = app_with_wallet.get(
                f"/jam/api/v0/log/{name}", headers=_jam_headers(auth_token)
            )
            assert response.status_code == 404, name

    def test_unknown_name_404_with_spa(
        self, app_with_jam_assets: TestClient, daemon_state_with_wallet: object
    ) -> None:
        token = daemon_state_with_wallet.token_authority.issue("test_wallet.jmdat").token  # type: ignore[attr-defined]
        ok = app_with_jam_assets.get(LOG_PATH, headers=_jam_headers(token))
        assert ok.status_code == 200
        assert ok.headers["content-type"].startswith("text/plain")
        bad = app_with_jam_assets.get("/jam/api/v0/log/x.log", headers=_jam_headers(token))
        assert bad.status_code == 404
