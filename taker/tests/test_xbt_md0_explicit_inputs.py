"""JoinBlaket: combining jar 0 deposits with an explicit input set.

Jam's "Combine these coins anyway" sends ``input_utxos`` with every selected
coin of jar 0. That upstream path spends exactly those inputs and has no
mixdepth-0 merge rule; fidelity bonds are refused whether locked or expired.
``estimate_max_coinjoin_for_inputs`` gives the matching maximum.
"""

from __future__ import annotations

import math
import time
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from _taker_test_helpers import initialize_test_commitment_history, make_taker_config, make_utxo
from jmcore.fee_policy import estimate_p2wpkh_vsize

from taker.eligibility import estimate_max_coinjoin_for_inputs
from taker.taker import Taker


def _deposits() -> list:
    return [make_utxo(txid_char=c, value=300_000, confirmations=10) for c in "abc"]


def _wallet(utxos: list) -> AsyncMock:
    wallet = AsyncMock()
    wallet.mixdepth_count = 5
    wallet.utxo_cache = {0: utxos}
    wallet.get_utxos = AsyncMock(return_value=utxos)
    wallet.get_locked_input_outpoints = Mock(return_value=set())
    wallet.select_utxos = Mock(side_effect=AssertionError("explicit inputs never auto-select"))
    return wallet


def _backend() -> AsyncMock:
    backend = AsyncMock()
    backend.can_provide_neutrino_metadata = Mock(return_value=False)
    backend.requires_neutrino_metadata = Mock(return_value=False)
    return backend


def _taker(tmp_path: Path, utxos: list) -> Taker:
    initialize_test_commitment_history(tmp_path)
    config = make_taker_config(taker_utxo_age=5, data_dir=tmp_path)
    return Taker(_wallet(utxos), _backend(), config)


def _outpoints(utxos: list) -> list[str]:
    return [f"{u.txid}:{u.vout}" for u in utxos]


@pytest.mark.asyncio
async def test_small_amount_spends_all_selected_md0_deposits(tmp_path: Path) -> None:
    deposits = _deposits()
    taker = _taker(tmp_path, deposits)
    assert await taker.check_utxo_eligibility(100_000, 0, input_utxos=_outpoints(deposits)) is None
    selected = await taker._resolve_explicit_input_utxos(_outpoints(deposits), 0, 100_000)
    assert selected == deposits


@pytest.mark.asyncio
@pytest.mark.parametrize("offset", [10_000_000, -10_000_000], ids=["locked", "expired"])
async def test_a_bond_is_never_accepted_as_an_input(tmp_path: Path, offset: int) -> None:
    deposits = _deposits()
    bond = make_utxo(txid_char="d", value=5_000_000, confirmations=10)
    bond.locktime = int(time.time()) + offset
    taker = _taker(tmp_path, [*deposits, bond])
    reason = await taker.check_utxo_eligibility(
        100_000, 0, input_utxos=_outpoints([*deposits, bond])
    )
    assert reason is not None
    assert "CoinJoin inputs cannot be bonds" in reason


def _estimate(inputs: list, *, amtpercent: int = 20):  # noqa: ANN202
    return estimate_max_coinjoin_for_inputs(
        inputs,
        0,
        min_confirmations=5,
        amtpercent=amtpercent,
        counterparties=2,
        fee_rate_sat_vb=2.0,
        max_abs_fee=500,
        max_rel_fee=0.001,
    )


def test_estimate_is_the_sum_of_the_inputs_with_fees_for_all_of_them() -> None:
    estimate = _estimate(_deposits())
    assert estimate.input_count == 3
    assert estimate.max_selectable == 900_000
    assert estimate.limited_by == "balance"
    assert estimate.merge_restricted is False
    assert estimate.estimated_tx_fee == math.ceil(estimate_p2wpkh_vsize(3 + 6, 6) * 2.0)
    assert 0 < estimate.max_sendable < 900_000 - estimate.estimated_tx_fee


def test_estimate_applies_the_podle_rule_to_the_largest_input() -> None:
    inputs = [make_utxo(txid_char="a", value=100_000)] + [
        make_utxo(txid_char=c, value=50_000) for c in "bcdefghij"
    ]
    estimate = _estimate(inputs)
    assert estimate.eligible_value == 550_000
    assert estimate.max_selectable == 500_000
    assert estimate.limited_by == "podle_utxo_too_small"


def test_estimate_without_inputs() -> None:
    estimate = _estimate([])
    assert estimate.max_selectable == 0
    assert estimate.max_sendable == 0
    assert estimate.limited_by == "no_eligible_utxos"
