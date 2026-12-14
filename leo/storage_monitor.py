"""Filesystem pressure on the volume containing LEO's database."""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
from pathlib import Path

_LOG = logging.getLogger(__name__)


def disk_sample(database: Path) -> dict[str, int]:
    try:
        total, used, free = shutil.disk_usage(database.parent)
    except OSError:
        return {}
    # Match df's ceiling and exclude blocks reserved for root.
    usable = max(1, used + free)
    return {"total_bytes": total, "available_bytes": free,
            "used_percent": (100 * used + usable - 1) // usable}


async def check_disk(app, previous: int) -> int:
    sample = disk_sample(app.settings.db_path)
    if not sample:
        return previous
    percent = sample["used_percent"]
    level = max(t for t in (0, 85, 90, 95) if percent >= t)
    if level <= previous:
        return level if percent <= previous - 2 else previous
    free = sample["available_bytes"] / 2**30
    text = f"LEO storage warning: {percent}% used on the database volume, {free:.1f} GiB available."
    _LOG.warning(text)
    notify = app.settings.security.notify
    if (notify.enabled and notify.channel == "telegram" and notify.target
            and not os.getenv("LEO_NO_NOTIFY")):
        result = await app.gateway.send("telegram", notify.target, text, persist_message=False)
        if result.get("success") is False or result.get("delivered") is False:
            _LOG.warning("Storage warning delivery unsuccessful")
            return previous
    return level


async def monitor_disk(app) -> None:
    previous = 0
    while True:
        try:
            previous = await check_disk(app, previous)
        except Exception:
            _LOG.warning("Disk monitoring failed", exc_info=True)
        await asyncio.sleep(300)
