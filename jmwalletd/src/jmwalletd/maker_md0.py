"""JoinBlaket: let the maker combine jar 0 (mixdepth 0) deposits, set from Jam.

Upstream keeps a privacy rule for mixdepth 0: a CoinJoin may use only one
deposit (a coin that did not come out of a CoinJoin) from it, so a maker
offers at most its largest single deposit there. ``maker.allow_mixdepth_zero_merge``
turns that off; Jam's Earn page sets it per data directory in
``<data_dir>/xbt-maker-md0.json`` (mode 600). With no file the configured setting
applies. The maker reads it each time it starts, so a change applies the next
time Earn starts. The taker is not affected.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loguru import logger

MAKER_MD0_FILE = "xbt-maker-md0.json"

# The hint is shown only when the switch would raise the offer by at least this
# much (absolute, and relative to the larger offer).
MD0_HINT_MIN_SATS = 100_000
MD0_HINT_MIN_FRACTION = 0.01


def load_switch(path: Path, what: str) -> bool | None:
    """A saved Earn switch, or ``None`` when Jam never set it (or the file is bad)."""
    try:
        data = json.loads(Path(path).read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        logger.warning(f"Ignoring an unreadable {what} setting: {e}")
        return None
    enabled = data.get("enabled") if isinstance(data, dict) else None
    return enabled if isinstance(enabled, bool) else None


def save_switch(path: Path, enabled: bool) -> None:
    """Save an Earn switch (atomic write, mode 600)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"version": 1, "enabled": enabled}, f, indent=2, sort_keys=True)
    os.replace(tmp, path)


def load_md0_merge(data_dir: Path) -> bool | None:
    """The saved switch, or ``None`` when Jam never set it (or the file is bad)."""
    return load_switch(Path(data_dir) / MAKER_MD0_FILE, "jar 0 merge")


def save_md0_merge(data_dir: Path, enabled: bool) -> None:
    """Save the switch (atomic write, mode 600)."""
    save_switch(Path(data_dir) / MAKER_MD0_FILE, enabled)


def effective_md0_merge(data_dir: Path, settings: Any) -> bool:
    """What the next maker start uses: Jam's switch, else the configured setting."""
    saved = load_md0_merge(data_dir)
    return bool(settings.maker.allow_mixdepth_zero_merge) if saved is None else saved


@dataclass(frozen=True)
class Md0OfferLimit:
    md0_offer_balance: int  # jar 0 under the privacy rule
    md0_total_balance: int  # jar 0 without it
    offer_max_now: int  # largest jar balance for offers with the rule
    offer_max_if_enabled: int  # the same without it
    limited: bool  # the rule noticeably lowers the offer


async def md0_offer_limit(ws: Any, *, min_confirmations: int) -> Md0OfferLimit:
    """Offer capacity with and without the jar 0 rule, as the maker computes it.

    Same calls as ``maker.offers.OfferManager.get_mixdepth_offer_balances``.
    """
    exclude = ws.get_locked_input_outpoints()
    lineage = await ws.get_maker_rotation_lineage_outpoints()
    restricted = await ws.get_balance_for_offers(
        0,
        min_confirmations=min_confirmations,
        restrict_md0=True,
        md0_mergeable_outpoints=lineage,
        exclude=exclude,
    )
    unrestricted = await ws.get_balance_for_offers(
        0, min_confirmations=min_confirmations, restrict_md0=False, exclude=exclude
    )
    others = [
        await ws.get_balance_for_offers(md, min_confirmations=min_confirmations, exclude=exclude)
        for md in range(1, ws.mixdepth_count)
    ]
    best_other = max(others, default=0)
    now = max(restricted, best_other)
    enabled = max(unrestricted, best_other)
    gain = enabled - now
    limited = gain >= MD0_HINT_MIN_SATS and gain >= enabled * MD0_HINT_MIN_FRACTION
    return Md0OfferLimit(restricted, unrestricted, now, enabled, limited)
