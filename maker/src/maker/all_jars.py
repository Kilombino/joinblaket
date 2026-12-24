"""JoinBlaket: a maker that uses the coins of all jars (mixdepths) together.

Opt-in (``merge_all_mixdepths``, off by default; Jam's Earn page sets it per
wallet data directory). Upstream fills every CoinJoin from ONE mixdepth, so the
offer is capped by the largest jar. In this mode the eligible coins of every
mixdepth form one pool:

* Eligible coins are exactly those of automatic CoinJoin selection: not frozen,
  never a fidelity bond (locked or expired), at least ``min_confirmations``,
  not reserved by an in-flight round. The mixdepth 0 deposit rule does NOT
  apply: this mode implies ``allow_mixdepth_zero_merge`` (keeping jar 0
  deposits apart is meaningless once all jars are spent together).
* Offer capacity = the sum of the ``max_inputs`` largest eligible coins, so a
  taker never sees an offer the maker can only fill with more inputs than
  takers accept (``max_maker_utxos``, 15 by default).
* Filling: when one jar can fund the CoinJoin alone, the usual one-jar
  selection is used (same as with the mode off). Otherwise
  :func:`select_across_mixdepths`: the fewest jars (largest balances first),
  then the fewest coins of those jars (largest first, the last coin being the
  smallest that still covers the target, to keep the change small).
* Change goes to the jar that contributed the most value (lowest index on a
  tie) and the CoinJoin output to the next jar after it, as upstream does with
  its single source jar.

The wire protocol is unchanged: takers and directories only see a larger
offer and, sometimes, more inputs.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from jmwallet.wallet.models import UTXOInfo


def all_jars_enabled(config: Any) -> bool:
    """Whether the maker config turns the all-jars mode on (strict bool)."""
    return getattr(config, "merge_all_mixdepths", False) is True


def md0_restricted(config: Any) -> bool:
    """Whether the mixdepth 0 deposit rule applies to this maker config."""
    return not (config.allow_mixdepth_zero_merge or all_jars_enabled(config))


def all_jars_max_inputs(config: Any) -> int:
    value = getattr(config, "all_mixdepths_max_inputs", 10)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 10


def eligible_pool(
    utxo_cache: Mapping[int, Sequence[UTXOInfo]],
    mixdepth_count: int,
    *,
    min_confirmations: int,
    exclude: set[tuple[str, int]] | None = None,
) -> dict[int, list[UTXOInfo]]:
    """Coins usable by the all-jars maker, per mixdepth.

    Same filters as ``WalletService.get_coinjoin_balance`` without the
    mixdepth 0 rule: never frozen, never a fidelity bond, confirmed enough and
    not reserved by an in-flight round.
    """
    excluded = exclude or set()
    pool: dict[int, list[UTXOInfo]] = {}
    for mixdepth in range(mixdepth_count):
        pool[mixdepth] = [
            u
            for u in utxo_cache.get(mixdepth, [])
            if not u.frozen
            and not u.is_fidelity_bond
            and u.confirmations >= min_confirmations
            and (u.txid, u.vout) not in excluded
        ]
    return pool


async def wallet_pool(
    wallet: Any,
    *,
    min_confirmations: int,
    exclude: set[tuple[str, int]] | None = None,
) -> dict[int, list[UTXOInfo]]:
    """:func:`eligible_pool` over the wallet's current coins (syncing as needed)."""
    cache = {md: list(await wallet.get_utxos(md)) for md in range(wallet.mixdepth_count)}
    return eligible_pool(
        cache, wallet.mixdepth_count, min_confirmations=min_confirmations, exclude=exclude
    )


def _by_value_desc(utxos: Iterable[UTXOInfo]) -> list[UTXOInfo]:
    # Deterministic: value descending, then outpoint.
    return sorted(utxos, key=lambda u: (-u.value, u.txid, u.vout))


def offer_capacity(pool: Mapping[int, Sequence[UTXOInfo]], max_inputs: int) -> int:
    """Largest amount the pool can fund with at most ``max_inputs`` coins."""
    coins = _by_value_desc(u for utxos in pool.values() for u in utxos)
    return sum(u.value for u in coins[:max_inputs])


def _fewest_coins(coins: Sequence[UTXOInfo], target: int) -> list[UTXOInfo] | None:
    """Largest-first prefix (the minimum coin count), last coin as small as possible."""
    ordered = _by_value_desc(coins)
    total = 0
    for index, utxo in enumerate(ordered):
        if total + utxo.value >= target:
            needed = target - total
            # Every later coin is <= utxo; take the smallest one that still covers.
            last = min(
                (u for u in ordered[index:] if u.value >= needed),
                key=lambda u: (u.value, u.txid, u.vout),
            )
            return [*ordered[:index], last]
        total += utxo.value
    return None


@dataclass(frozen=True)
class AllJarsSelection:
    utxos: list[UTXOInfo]
    change_mixdepth: int
    cj_output_mixdepth: int
    mixdepths: tuple[int, ...]  # jars that contributed, ascending


def select_across_mixdepths(
    pool: Mapping[int, Sequence[UTXOInfo]],
    target: int,
    mixdepth_count: int,
    max_inputs: int,
) -> AllJarsSelection | None:
    """Fund ``target`` from several jars; ``None`` when it cannot be done.

    1. Jars by eligible balance (descending, lower index first on a tie); take
       the shortest prefix that covers the target (the fewest jars).
    2. Within those jars, the fewest coins (see :func:`_fewest_coins`).
    3. If that needs more than ``max_inputs`` coins, retry over all jars.
    """
    if target <= 0:
        return None
    balances = {md: sum(u.value for u in utxos) for md, utxos in pool.items()}
    order = sorted((md for md in balances if balances[md] > 0), key=lambda md: (-balances[md], md))
    chosen: list[int] = []
    covered = 0
    for md in order:
        chosen.append(md)
        covered += balances[md]
        if covered >= target:
            break
    if covered < target:
        return None

    selected = _fewest_coins([u for md in chosen for u in pool[md]], target)
    if selected is None or len(selected) > max_inputs:
        selected = _fewest_coins([u for utxos in pool.values() for u in utxos], target)
    if selected is None or len(selected) > max_inputs:
        return None

    contributed: dict[int, int] = {}
    for utxo in selected:
        contributed[utxo.mixdepth] = contributed.get(utxo.mixdepth, 0) + utxo.value
    change_mixdepth = min(contributed, key=lambda md: (-contributed[md], md))
    return AllJarsSelection(
        utxos=selected,
        change_mixdepth=change_mixdepth,
        cj_output_mixdepth=(change_mixdepth + 1) % mixdepth_count,
        mixdepths=tuple(sorted(contributed)),
    )
