"""Photos this process wrote lately, so a gallery page re-reads them live instead of from the library database.

A page served from the library's SQLite tile rows lags a write by the time the index worker needs to publish it.
The replica that took the write remembers it for ``RECENT_WRITE_SECONDS`` and reads those rows from the table;
requests are sticky per client, so the person who rated, rotated or deleted a photo sees the change at once."""
from __future__ import annotations

import os
import threading
import time
from typing import Dict, Iterable, Set, Tuple

RECENT_WRITE_SECONDS = float(os.getenv('RECENT_WRITE_SECONDS', '600') or 600)
_MAX_ENTRIES = 50000
_lock = threading.Lock()
_written: Dict[Tuple[str, str], float] = {}


def mark(user_id: str, filename: str) -> None:
    if not user_id or not filename:
        return
    now = time.monotonic()
    with _lock:
        if len(_written) >= _MAX_ENTRIES:
            for key in [key for key, at in _written.items() if now - at > RECENT_WRITE_SECONDS]:
                del _written[key]
            if len(_written) >= _MAX_ENTRIES:   # still full: drop the oldest half rather than grow
                for key in sorted(_written, key=_written.get)[:_MAX_ENTRIES // 2]:
                    del _written[key]
        _written[(user_id, filename)] = now


def note_call(name: str, args: tuple, kwargs: dict) -> None:
    """Record the rows a Table write call touches (create/update/upsert/delete entity, or a transaction)."""
    try:
        if name == 'submit_transaction':
            for operation in (args[0] if args else kwargs.get('entity_operations')) or ():
                entity = operation[1] if len(operation) > 1 else None
                if isinstance(entity, dict):
                    mark(str(entity.get('PartitionKey') or ''), str(entity.get('RowKey') or ''))
        elif name == 'delete_entity' and not (args and isinstance(args[0], dict)) and 'entity' not in kwargs:
            mark(str(kwargs.get('partition_key', args[0] if args else '')),
                 str(kwargs.get('row_key', args[1] if len(args) > 1 else '')))
        else:
            entity = args[0] if args else kwargs.get('entity')
            if isinstance(entity, dict):
                mark(str(entity.get('PartitionKey') or ''), str(entity.get('RowKey') or ''))
    except Exception:
        pass   # tracking must never break a write; the worst case is a slightly staler tile


def recent(user_id: str, filenames: Iterable[str]) -> Set[str]:
    now = time.monotonic()
    with _lock:
        return {name for name in filenames if now - _written.get((user_id, name), -1e9) <= RECENT_WRITE_SECONDS}
