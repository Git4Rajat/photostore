"""Writer-side exemption from library source-revision publication for unowned face writes.

`_InvalidatingTableClient` publishes a source revision before and after every face write because an
assigned-face change must invalidate the live FAISS checkpoint (and a carried-forward wave baseline).
New unowned faces are not in that index, so `upsert_entity`/`create_entity` of one is already exempt.
The vision worker's conditional writes (`update_entity`, batched `submit_transaction`) are the same
kind of write but the wrapper cannot see the row they replace. The writer can: it holds the previous
row. When the previous row (if any) and the new row are both unowned it runs the write inside
`unowned_write()`, and the wrapper skips publication. Any assigned, curated or rejected row on
either side still publishes. Off by default: LIBRARY_REVISION_UNOWNED_FACE_WRITES_EXEMPT=true.
See docs/audits/carry-forward-mutation-audit-2026-12-04.md (finding A1).
"""
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
import os

_ACTIVE = ContextVar('unowned_face_write', default=False)


def enabled():
    return os.getenv('LIBRARY_REVISION_UNOWNED_FACE_WRITES_EXEMPT', 'false').lower() in ('true', '1', 'yes')


def unowned_face(row):
    """A face that is in no person, not rejected, not curated: absent from the assigned-face index."""
    return (isinstance(row, dict) and not row.get('personId') and not row.get('rejected')
            and str(row.get('reviewStatus') or '').lower() in ('', 'suspicious')
            and not row.get('confirmedByUser') and not row.get('assignedByPropagation'))


def write_is_unowned(previous, row):
    return enabled() and unowned_face(row) and (previous is None or unowned_face(previous))


@contextmanager
def unowned_write():
    token = _ACTIVE.set(True)
    try:
        yield
    finally:
        _ACTIVE.reset(token)


def legacy_exempt(method, row):
    """The wrapper's rule for `upsert_entity`/`create_entity` when no writer proved ownership.

    A create can never overwrite a row, so an unowned create is always safe. An upsert can land on an
    existing assigned face (a REPLACE upsert of an unowned-looking row would unassign it; a partial
    payload could change its tier or version), and the wrapper cannot see the replaced row. With the
    exemption flag on, upserts therefore need the writer's proof (`active()`); with it off the old
    rule is unchanged."""
    if not unowned_face(row):
        return False
    return method == 'create_entity' or not enabled()


def scope_for(previous, row):
    """`unowned_write()` when this exact write needs no revision, else a no-op context."""
    return unowned_write() if write_is_unowned(previous, row) else nullcontext()


def active():
    return _ACTIVE.get()
