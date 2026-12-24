"""JoinBlaket: let the maker use the coins of all jars together, set from Jam.

Upstream fills each CoinJoin from one jar (mixdepth), so a maker offers at most
its largest jar. ``maker.merge_all_mixdepths`` pools the eligible coins of all
jars (see ``maker.all_jars``); Jam's Earn page sets it per data directory in
``<data_dir>/xbt-maker-all-jars.json`` (mode 600). With no file the configured
setting applies (default off). The maker reads it each time it starts, so a
change applies the next time Earn starts. Takers are not affected.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jmwalletd.maker_md0 import effective_md0_merge, load_switch, md0_offer_limit, save_switch
from maker.all_jars import offer_capacity, wallet_pool

MAKER_ALL_JARS_FILE = "xbt-maker-all-jars.json"


def load_all_jars(data_dir: Path) -> bool | None:
    """The saved switch, or ``None`` when Jam never set it (or the file is bad)."""
    return load_switch(Path(data_dir) / MAKER_ALL_JARS_FILE, "all jars together")


def save_all_jars(data_dir: Path, enabled: bool) -> None:
    """Save the switch (atomic write, mode 600)."""
    save_switch(Path(data_dir) / MAKER_ALL_JARS_FILE, enabled)


def effective_all_jars(data_dir: Path, settings: Any) -> bool:
    """What the next maker start uses: Jam's switch, else the configured setting."""
    saved = load_all_jars(data_dir)
    return bool(settings.maker.merge_all_mixdepths) if saved is None else saved


@dataclass(frozen=True)
class AllJarsOfferLimit:
    offer_max_one_jar: int  # what the maker offers with the mode off (jar 0 switch as set)
    offer_max_all_jars: int  # what it offers with the mode on
    max_inputs: int  # most inputs one CoinJoin may use in the mode


async def all_jars_offer_limit(ws: Any, *, data_dir: Path, settings: Any) -> AllJarsOfferLimit:
    """Offer capacity with one jar and with all jars, as the maker computes them."""
    md0 = await md0_offer_limit(ws, min_confirmations=settings.maker.min_confirmations)
    one_jar = (
        md0.offer_max_if_enabled if effective_md0_merge(data_dir, settings) else md0.offer_max_now
    )
    max_inputs = int(settings.maker.all_mixdepths_max_inputs)
    pool = await wallet_pool(
        ws,
        min_confirmations=settings.maker.min_confirmations,
        exclude=ws.get_locked_input_outpoints(),
    )
    return AllJarsOfferLimit(one_jar, offer_capacity(pool, max_inputs), max_inputs)
