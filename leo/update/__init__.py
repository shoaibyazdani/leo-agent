"""Safer self-update for LEO: lock, receipt, snapshot, guard, verify.

Public surface:

* :class:`~leo.update.manager.UpdateManager` - the pipeline driven by the
  ``/update`` command;
* :class:`~leo.update.lock.UpdateLock` - cross-process exclusivity;
* :class:`~leo.update.receipt.ReceiptStore` - durable attempt records;
* :func:`~leo.update.snapshot.snapshot_database` - consistent SQLite copy;
* :func:`~leo.update.guard.plan_update` - fast-forward-only preconditions;
* :mod:`leo.update.verify` - the standalone verify/rollback supervisor.

Only the standard library is used, and ``verify``'s generated script imports
nothing from LEO at all - it has to keep working when the tree it judges does
not.
"""

from .guard import UpdateRefused, UpdateTarget, plan_update
from .lock import LockHeld, UpdateLock, lock_path
from .manager import STEPS, UpdateDeps, UpdateManager, UpdateReport
from .receipt import OUTCOMES, Receipt, ReceiptStore, new_id, utc_stamp
from .snapshot import SnapshotResult, snapshot_database
from .verify import (
    DEFAULT_HEALTH_URL,
    Supervisor,
    decide,
    health_url,
    start_supervisor,
    verify_timeout,
    write_supervisor_script,
)

__all__ = [
    "DEFAULT_HEALTH_URL",
    "LockHeld",
    "OUTCOMES",
    "Receipt",
    "ReceiptStore",
    "STEPS",
    "SnapshotResult",
    "Supervisor",
    "UpdateDeps",
    "UpdateLock",
    "UpdateManager",
    "UpdateRefused",
    "UpdateReport",
    "UpdateTarget",
    "decide",
    "health_url",
    "lock_path",
    "new_id",
    "plan_update",
    "snapshot_database",
    "start_supervisor",
    "utc_stamp",
    "verify_timeout",
    "write_supervisor_script",
]
