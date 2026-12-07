"""Old waves' projection copies (O(library) bytes each) are pruned outside full clean."""
import json
from types import SimpleNamespace

from azure.core.exceptions import ResourceNotFoundError

import processing_cleanup as pc

DAY = 24 * 60 * 60
NOW = 100 * DAY


class Store:
    partition = 'p'

    def __init__(self):
        self.rows = {}
        self.deleted_rows = []
        self.table = SimpleNamespace(delete_entity=self._delete)

    def clock(self):
        return NOW

    def _delete(self, partition, key):
        self.deleted_rows.append(key)
        del self.rows[key]

    def _page(self, prefix, after='', *, size=20):
        keys = sorted(k for k in self.rows if k.startswith(prefix) and k > after)
        return [self.rows[k] for k in keys[:size]]

    def add_wave(self, wave_id, age_days, state='complete', outputs=2):
        self.rows['wave!' + wave_id] = dict(RowKey='wave!' + wave_id, waveId=wave_id, state=state,
                                            createdAt=NOW - age_days * DAY)
        blobs = [dict(container='lexical-index', blob=f'wave-projections/x/{wave_id}/{i}') for i in range(outputs)]
        key = f'publication!{wave_id}!ob'
        self.rows[key] = dict(RowKey=key, payload=json.dumps(dict(outputs=blobs)))
        return blobs


class Storage:
    def __init__(self):
        self.blobs = set()

    def _get_blob_client(self, container, blob):
        storage = self

        class Client:
            def delete_blob(self):
                if (container, blob) not in storage.blobs:
                    raise ResourceNotFoundError('gone')
                storage.blobs.discard((container, blob))
        return Client()


def setup(waves):
    store, storage = Store(), Storage()
    for wave_id, age, state in waves:
        for blob in store.add_wave(wave_id, age, state):
            storage.blobs.add((blob['container'], blob['blob']))
    return store, storage


def prune(store, storage, budget=1000):
    return pc._prune_projection_copies(store, storage, budget, lambda: None)


def test_keeps_newest_two_and_young_waves_and_prunes_the_rest():
    store, storage = setup([('w1', 30, 'complete'), ('w2', 20, 'complete'), ('w3', 10, 'complete'),
                            ('w4', 5, 'complete'), ('w5', 0.5, 'complete')])
    used, pending = prune(store, storage)
    assert not pending
    assert {b[1].split('/')[2] for b in storage.blobs} == {'w4', 'w5'}
    assert sorted(k for k in store.rows if k.startswith('publication!')) == ['publication!w4!ob', 'publication!w5!ob']
    assert all(k in store.rows for k in ('wave!w1', 'wave!w5'))  # wave rows stay as the retry anchor


def test_young_wave_beyond_the_newest_two_is_kept_for_a_day():
    store, storage = setup([('w1', 0.2, 'complete'), ('w2', 0.1, 'complete'), ('w3', 0.05, 'complete')])
    assert prune(store, storage) == (0, False)
    assert len(storage.blobs) == 6


def test_open_waves_are_never_touched_and_do_not_count_as_newest():
    store, storage = setup([('w0', 40, 'complete'), ('w1', 30, 'complete'), ('w2', 20, 'complete'),
                            ('w3', 1, 'collecting'), ('w4', 0.5, 'indexing')])
    prune(store, storage)
    left = {b[1].split('/')[2] for b in storage.blobs}
    assert left == {'w1', 'w2', 'w3', 'w4'}


def test_budget_resumes_and_blob_precedes_proof_row():
    store, storage = setup([('w1', 30, 'complete'), ('w2', 20, 'complete'), ('w3', 1, 'complete'), ('w4', 0.5, 'complete')])
    used, pending = prune(store, storage, budget=1)
    assert pending and used == 1
    assert 'publication!w1!ob' in store.rows          # one blob gone, proof row not yet
    used, pending = prune(store, storage, budget=1000)
    assert not pending
    assert sorted(k for k in store.rows if k.startswith('publication!')) == ['publication!w3!ob', 'publication!w4!ob']
    assert prune(store, storage) == (0, False)        # idempotent


def test_missing_blob_is_tolerated():
    store, storage = setup([('w1', 30, 'complete'), ('w2', 20, 'complete'), ('w3', 1, 'complete'), ('w4', 0.5, 'complete')])
    storage.blobs.clear()
    assert prune(store, storage)[1] is False
    assert 'publication!w1!ob' not in store.rows
