"""Native project-directory selection for the local desktop host."""
from __future__ import annotations

import asyncio
import time
from pathlib import Path

from bridle.logging.facade import LoggingFacade, get_logging_facade


def _show_directory_dialog() -> str:
    """Show the operating-system folder dialog and return its selected path."""
    import tkinter
    from tkinter import filedialog

    root = tkinter.Tk()
    root.withdraw()
    try:
        root.attributes("-topmost", True)
        root.update_idletasks()
        return filedialog.askdirectory(
            parent=root,
            title="Open project",
            mustexist=True,
        )
    finally:
        root.destroy()


async def pick_project_directory(
    *,
    logging_facade: LoggingFacade | None = None,
) -> Path | None:
    """Pick one local directory; dialog output exits as a validated preview path."""
    started = time.perf_counter()
    logger = logging_facade or get_logging_facade()
    logger.info_event("project_directory_picker", "started")
    try:
        selected = await asyncio.to_thread(_show_directory_dialog)
        if not selected:
            logger.info_event(
                "project_directory_picker",
                "cancelled",
                duration_ms=int((time.perf_counter() - started) * 1000),
            )
            return None
        path = Path(selected).expanduser().resolve()
        if not path.is_dir():
            raise RuntimeError("Selected project directory is unavailable")
    except Exception as exc:
        logger.error_event(
            "project_directory_picker",
            "failed",
            duration_ms=int((time.perf_counter() - started) * 1000),
            detail={"error_type": type(exc).__name__},
        )
        raise

    logger.info_event(
        "project_directory_picker",
        "completed",
        duration_ms=int((time.perf_counter() - started) * 1000),
    )
    return path
