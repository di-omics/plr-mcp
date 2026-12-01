"""Command line for the slice: `plr-mcp-slice`.

    uv run plr-mcp-slice                       # both cases into a fresh runs/ folder
    uv run plr-mcp-slice --case interrupted --run-dir runs/slice-<time>

Exits 0 when every case behaves as designed: the successful run ends
completed with QC pending, and the interrupted run ends on hold (that hold is
the expected result). A second run on the same --run-dir finds each case's
earlier run, checks it against the record, and stops without sending anything
to the instrument. A case folder that holds a run record but no run summary
is not started (exit 1). A relative --run-dir is taken from the folder that
holds the default runs/ (the repository root in a checkout), and a --run-dir
that is itself a case folder, or inside one, is refused (exit 2). The default
folder is created new for each invocation, so 2 invocations never share it.
Once the run has started, Ctrl-C prints 1 line and exits 130.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import signal
import sys
from pathlib import Path
from typing import Any, List, Optional

from ..runlog import RECORD_FILE
from .runner import CASES, FAULTS, Printer, run_slice

_interrupted = False


def default_runs_root() -> Path:
    """The repository's git-ignored runs/ folder, or ./runs outside a checkout."""
    repo = Path(__file__).resolve().parents[2]
    if (repo / "pyproject.toml").exists() and (repo / "plr_mcp" / "server.py").exists():
        return repo / "runs"
    return Path.cwd() / "runs"


def fresh_run_dir(root: Path, stamp: str, prefix: str = "slice") -> Path:
    """A new folder under root, never one another invocation already took."""
    root.mkdir(parents=True, exist_ok=True)
    n = 1
    while True:
        base = root / (f"{prefix}-{stamp}" if n == 1 else f"{prefix}-{stamp}-{n}")
        try:
            base.mkdir()
            return base
        except FileExistsError:
            n += 1


def _on_sigint(signum: int, frame: Any) -> None:
    global _interrupted
    _interrupted = True
    signal.default_int_handler(signum, frame)


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(
        prog="plr-mcp-slice",
        description="Run the agentic-lab slice on the chatterbox simulation backend.",
    )
    parser.add_argument("--case", choices=[*CASES, "both"], default="both")
    parser.add_argument(
        "--run-dir",
        type=Path,
        default=None,
        help="folder that holds the case folders (default: a fresh runs/slice-<UTC time>); "
        "a relative path is taken from the folder that holds runs/",
    )
    parser.add_argument(
        "--fault",
        choices=FAULTS,
        default=FAULTS[0],
        help="simulated fault for the interrupted case (default: %(default)s)",
    )
    args = parser.parse_args(argv)
    root = default_runs_root()
    if args.run_dir is None:
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        base = fresh_run_dir(root, stamp)
    else:
        base = (root.parent / args.run_dir).resolve()  # an absolute --run-dir stays as given
        case_dir = next((p for p in (base, *base.parents) if (p / RECORD_FILE).exists()), None)
        if case_dir is not None:
            print(
                f"plr-mcp-slice: {case_dir} holds a {RECORD_FILE}, so it is a case folder. "
                "Pass the folder that holds the case folders. Nothing was run.",
                file=sys.stderr,
            )
            raise SystemExit(2)
    cases = CASES if args.case == "both" else (args.case,)
    signal.signal(signal.SIGINT, _on_sigint)
    try:
        code, _ = asyncio.run(run_slice(cases, base, Printer(sys.stdout), args.fault))
    except BaseException:
        if not _interrupted:
            raise
        print(
            f"\nInterrupted (Ctrl-C). Run folder: {base}. In a rerun with --run-dir {base}, a "
            "case that had started is checked against the record and sends nothing.",
            file=sys.stderr,
        )
        raise SystemExit(130)
    raise SystemExit(code)


if __name__ == "__main__":
    main()
