"""JoinBlaket: Earn (the maker) comes back on by itself.

When the maker is started through the API, the wallet name and the offer
parameters of that request are saved in ``<data_dir>/xbt-maker-wanted.json``.
Only an explicit ``maker/stop`` removes the file: locking the wallet, stopping
the process or a crash keep it. The next successful unlock of that same wallet
starts the maker again with the saved parameters, once the wallet sync and the
transaction monitor are ready (a maker started on an unsynced wallet can miss
its fidelity bond). No password or seed is ever written.

While the wallet stays unlocked and nobody pressed Stop, a maker run that ends
with an exception is retried with a growing delay (see ``maker_retry_delay``).

Both are on by default and can be switched off from Jam's Earn page (the
preference lives in ``<data_dir>/xbt-maker-resume.json``). Off means upstream
behaviour: no start on unlock and no retry after a failure.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loguru import logger

if TYPE_CHECKING:
    from jmwalletd.state import DaemonState

MAKER_WANTED_FILE = "xbt-maker-wanted.json"
MAKER_RESUME_PREF_FILE = "xbt-maker-resume.json"

# Delay before each retry of a failed maker run; the last value repeats.
MAKER_RETRY_DELAYS: tuple[float, ...] = (30.0, 60.0, 120.0, 240.0, 480.0, 600.0)
# A run that lasted this long before failing starts the delays from the beginning.
MAKER_RETRY_RESET_AFTER = 600.0


@dataclass(frozen=True)
class MakerParams:
    """The offer of a ``maker/start`` request."""

    ordertype: str
    minsize: int
    cjfee_a: int
    cjfee_r: str
    txfee: int


@dataclass(frozen=True)
class MakerWanted:
    wallet: str
    params: MakerParams


def maker_retry_delay(attempt: int) -> float:
    """Seconds to wait before retry number ``attempt`` (1-based)."""
    index = min(max(attempt, 1), len(MAKER_RETRY_DELAYS)) - 1
    return MAKER_RETRY_DELAYS[index]


def _wanted_path(data_dir: Path) -> Path:
    return Path(data_dir) / MAKER_WANTED_FILE


def save_maker_wanted(data_dir: Path, wallet: str, params: MakerParams) -> None:
    """Remember that Earn is on for ``wallet`` (atomic write, mode 600)."""
    path = _wanted_path(data_dir)
    data = {"version": 1, "wallet": wallet, "params": asdict(params)}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2, sort_keys=True)
        os.replace(tmp, path)
    except OSError as e:
        logger.warning(f"Could not save the Earn state: {e}")


def clear_maker_wanted(data_dir: Path) -> None:
    """Forget the saved Earn state (the user stopped the maker)."""
    try:
        _wanted_path(data_dir).unlink()
    except FileNotFoundError:
        pass
    except OSError as e:
        logger.warning(f"Could not clear the Earn state: {e}")


def load_maker_wanted(data_dir: Path) -> MakerWanted | None:
    """Return the saved Earn state, or ``None`` (a bad file is ignored)."""
    try:
        data = json.loads(_wanted_path(data_dir).read_text())
        params = data["params"]
        return MakerWanted(
            wallet=str(data["wallet"]),
            params=MakerParams(
                ordertype=str(params["ordertype"]),
                minsize=int(params["minsize"]),
                cjfee_a=int(params["cjfee_a"]),
                cjfee_r=str(params["cjfee_r"]),
                txfee=int(params["txfee"]),
            ),
        )
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError, KeyError) as e:
        logger.warning(f"Ignoring an unreadable Earn state file: {e}")
        return None


def load_auto_resume(data_dir: Path) -> bool:
    """Whether Earn comes back by itself (default on; a bad file counts as on)."""
    try:
        data = json.loads((Path(data_dir) / MAKER_RESUME_PREF_FILE).read_text())
    except FileNotFoundError:
        return True
    except (OSError, ValueError) as e:
        logger.warning(f"Ignoring an unreadable Earn auto-resume setting: {e}")
        return True
    enabled = data.get("enabled") if isinstance(data, dict) else None
    return enabled if isinstance(enabled, bool) else True


def save_auto_resume(data_dir: Path, enabled: bool) -> None:
    """Save the Earn auto-resume preference (atomic write, mode 600)."""
    path = Path(data_dir) / MAKER_RESUME_PREF_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"version": 1, "enabled": enabled}, f, indent=2, sort_keys=True)
    os.replace(tmp, path)


def cancel_maker_resume(state: DaemonState) -> None:
    """Drop a pending automatic start (no await, safe from any handler)."""
    task = state._maker_resume_task
    state._maker_resume_task = None
    if task is not None and not task.done():
        task.cancel()


def schedule_maker_resume(state: DaemonState, walletname: str) -> asyncio.Task[None] | None:
    """After an unlock, start the maker again if Earn was on for this wallet."""
    wanted = load_maker_wanted(state.data_dir)
    if wanted is None or wanted.wallet != walletname:
        return None
    if not load_auto_resume(state.data_dir):
        logger.info("Earn was on before, but automatic resume is off: not starting it")
        return None
    cancel_maker_resume(state)
    task = asyncio.create_task(_resume_maker(state, walletname, state.wallet_generation))
    state._maker_resume_task = task
    return task


async def _resume_maker(state: DaemonState, walletname: str, generation: int) -> None:
    from jmwalletd.state import CoinjoinState

    # Let the background wallet sync finish first (asyncio.wait never raises,
    # also not for a failed or cancelled sync).
    sync_task: Any = state._wallet_sync_task
    if sync_task is not None and not sync_task.done():
        await asyncio.wait({sync_task})
    if not await state.wait_tx_monitor_ready():
        logger.warning("Earn not resumed: the wallet is not ready")
        return

    if (
        state.wallet_generation != generation
        or not state.wallet_loaded
        or state.wallet_name != walletname
    ):
        return
    wanted = load_maker_wanted(state.data_dir)
    if wanted is None or wanted.wallet != walletname:
        return  # stopped by the user in the meantime
    if not load_auto_resume(state.data_dir):
        return  # switched off in the meantime
    if state.coinjoin_state != CoinjoinState.NOT_RUNNING:
        logger.info("Earn not resumed: another service is already running")
        return
    if not state.wallet_mnemonic:
        return

    from jmwalletd.routers.coinjoin import launch_maker

    logger.info("Earn was on before: starting the maker again")
    try:
        launch_maker(
            state,
            state.wallet_service,
            generation,
            wanted.params,
            mnemonic=state.wallet_mnemonic,
            passphrase=state.wallet_bip39_passphrase,
        )
    except Exception:
        logger.error("Earn could not be resumed")
        logger.bind(sensitive=True).exception("Earn could not be resumed")
        return
    state.maker_auto_resumed = True


async def await_cancelled(task: asyncio.Task[Any] | None) -> None:
    """Cancel ``task`` and wait for it, swallowing its outcome."""
    if task is None or task.done():
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await task
