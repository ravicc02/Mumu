"""Per-account concurrency primitives for the collection paths.

Collection work is de-duplicated per account **per collection kind**: two
assignment collections for one account still block each other, but an
assignment collection and a learning collection for the same account no longer
share a lock and can run side by side (they write independent tables and open
independent browsers).

Job execution (assignment and learning) is intentionally *not* guarded here.
Execution still serialises through the orchestrator's global browser slots, and
each attempt owns an isolated task browser profile, so it never needs a
collection lock.
"""
from __future__ import annotations

import asyncio


KIND_ASSIGNMENT_COLLECTION = "assignment-collection"
KIND_LEARNING_COLLECTION = "learning-collection"

# kind -> account_id -> lock
_COLLECTION_LOCKS: dict[str, dict[str, asyncio.Lock]] = {
    KIND_ASSIGNMENT_COLLECTION: {},
    KIND_LEARNING_COLLECTION: {},
}


def collection_lock(kind: str, account_id: str) -> asyncio.Lock:
    """Return the lock guarding one collection kind for one account."""
    account_locks = _COLLECTION_LOCKS.setdefault(kind, {})
    lock = account_locks.get(account_id)
    if lock is None:
        lock = asyncio.Lock()
        account_locks[account_id] = lock
    return lock


def collection_busy(kind: str, account_id: str) -> bool:
    return collection_lock(kind, account_id).locked()


def any_collection_busy(account_id: str) -> bool:
    return any(collection_lock(kind, account_id).locked() for kind in _COLLECTION_LOCKS)
