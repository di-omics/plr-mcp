"""Run validated starlab protocol scripts as MCP tools.

These wrappers do NOT reimplement any protocol. They import the operator's
existing, hardware-validated scripts (kept outside this repository) and
call the script's own protocol functions under a selectable backend. Biological
parameters remain operator-owned in that external run card; this package does
not bundle or infer them.

Point PLR_MCP_STARLAB_DIR at the folder that holds the script. On the computer
attached to the instrument, a 'star' backend drives the real liquid handler.
"""

from __future__ import annotations

import importlib.util
import os
from typing import Any, Awaitable, Callable, Optional

import anyio

PCR_ENRICHMENT_ROUND1_SCRIPT = "01_pcr_enrichment_round1_mastermix_col1.py"


class ScriptNotFound(FileNotFoundError):
    """The operator's script is not there, so nothing was loaded or run."""


def starlab_dir() -> str:
    """The folder that holds the operator's scripts, or "" when it is not set."""
    return os.environ.get("PLR_MCP_STARLAB_DIR", "").strip()


def pcr_enrichment_round1_script_path() -> str:
    folder = starlab_dir()
    return os.path.join(folder, PCR_ENRICHMENT_ROUND1_SCRIPT) if folder else ""


def _load_script(filename: str) -> Any:
    folder = starlab_dir()
    if not folder:
        raise ScriptNotFound(
            "PLR_MCP_STARLAB_DIR is not set. Set it to the folder that holds your validated script."
        )
    path = os.path.join(folder, filename)
    if not os.path.exists(path):
        raise ScriptNotFound(
            f"validated script not found at {path}. Set PLR_MCP_STARLAB_DIR to the "
            "folder that holds your validated script."
        )
    spec = importlib.util.spec_from_file_location("starlab_pcr_enrichment_round1", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"could not load a module spec for {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _validated_transfer_contract(mod: Any) -> tuple[Any, float]:
    """Return the operator-owned transfer callable and its declared volume.

    Validate the external run card before any liquid handler is initialized.
    This keeps the wrapper fail-closed without copying biological parameters
    into MCP metadata or repository-owned defaults.
    """
    transfer = getattr(mod, "transfer_pcr1_master_mix", None)
    volume_ul = getattr(mod, "VOL_PCR1_MASTER_MIX", None)
    if not callable(transfer):
        raise ValueError("external run card must define a callable transfer_pcr1_master_mix")
    if isinstance(volume_ul, bool) or not isinstance(volume_ul, (int, float)) or volume_ul <= 0:
        raise ValueError("external run card must supply a positive VOL_PCR1_MASTER_MIX")
    return transfer, float(volume_ul)


async def run_pcr_enrichment_round1(
    backend: str = "chatterbox",
    mode: str = "deck",
    return_tips: bool = False,
    tip_col: int = 1,
    confirm: bool = False,
    before_connect: Optional[Callable[[], Awaitable[None]]] = None,
) -> dict:
    """Run the validated PCR enrichment round 1 master-mix script (starlab script 01).

    Imports the real script and calls its assign_deck / transfer_pcr1_master_mix
    functions unchanged. Transfer parameters and geometry come only from the
    operator-owned external run card and are validated before hardware setup.

    backend: 'chatterbox' (dry-run, no hardware) or 'star' (real liquid handler).
    mode: 'deck' (assign the deck, no liquid) or 'pcr1-mm' (also run the external
      transfer). On star both modes run PyLabRobot's full STAR setup, which moves
      the channels and the iSWAP, and every run ends by parking the iSWAP (a
      cancelled call parks nothing and only closes its link).
    return_tips: True returns tips (observation only); False discards (production).
    confirm: must be True for the star backend in both modes (human-gated).
    before_connect: awaited on star just before this builds its own STAR
      connection, after the script has loaded and passed its checks, so the
      caller can close a link of its own first.
    """
    backend = backend.lower()
    if backend not in ("chatterbox", "star"):
        raise ValueError("backend must be 'chatterbox' or 'star'")
    if mode not in ("deck", "pcr1-mm"):
        raise ValueError("mode must be 'deck' or 'pcr1-mm'")
    if not (1 <= tip_col <= 12):
        raise ValueError("tip_col must be 1..12")
    if backend == "star" and not confirm:
        return {
            "ok": False,
            "backend": "star",
            "simulated": False,
            "notes": [
                "real STAR run is human-gated: only the operator may approve confirm=true, "
                "with a person watching the deck, after a clean chatterbox dry-run and a "
                "mode='deck' check. Both modes run PyLabRobot's full STAR setup on "
                "connect, which moves the channels and the iSWAP."
            ],
        }

    mod = _load_script(PCR_ENRICHMENT_ROUND1_SCRIPT)
    transfer: Any = None
    volume_ul = getattr(mod, "VOL_PCR1_MASTER_MIX", None)
    if mode == "pcr1-mm":
        transfer, volume_ul = _validated_transfer_contract(mod)

    from pylabrobot.liquid_handling import LiquidHandler
    from pylabrobot.resources.hamilton import STARDeck

    if backend == "chatterbox":
        from pylabrobot.liquid_handling.backends import LiquidHandlerChatterboxBackend

        lh = LiquidHandler(backend=LiquidHandlerChatterboxBackend(num_channels=8), deck=STARDeck())
    else:
        from pylabrobot.liquid_handling.backends import STARBackend

        if before_connect is not None:
            await before_connect()
        lh = LiquidHandler(backend=STARBackend(), deck=STARDeck())

    executed = []
    cancelled = False
    try:
        if backend == "chatterbox":
            await lh.setup()
        else:
            await lh.setup(skip_autoload=True)  # homes the arm on the real instrument
        r = await mod.assign_deck(lh)
        executed.append("assign_deck")
        if mode == "pcr1-mm":
            await transfer(lh, r, discard_tips=not return_tips, tip_col=tip_col)
            executed.append("transfer_pcr1_master_mix")
    except anyio.get_cancelled_exc_class():
        cancelled = True  # the client cancelled or went away: start no new motion
        raise
    finally:
        # Shielded, so a cancelled call still closes this link, even one cut off
        # during setup (lh.stop() refuses before setup finishes).
        with anyio.CancelScope(shield=True):
            if backend == "star" and lh.setup_finished and not cancelled:
                try:
                    await lh.backend.park_iswap()
                except Exception:
                    pass
            try:
                await (lh.stop() if lh.setup_finished else lh.backend.stop())
            except Exception:
                pass

    return {
        "ok": True,
        "protocol": "pcr_enrichment_round1_mastermix_col1",
        "script": PCR_ENRICHMENT_ROUND1_SCRIPT,
        "backend": backend,
        "simulated": backend == "chatterbox",
        "mode": mode,
        "volume_ul": volume_ul,
        "tips": "returned" if return_tips else "discarded",
        "tip_col": tip_col,
        "executed": executed,
        "source": "operator-defined by external run card",
        "destination": "operator-defined by external run card",
    }
