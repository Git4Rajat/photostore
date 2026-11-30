"""Fast point reads of table rows (table_fast_read) and their use for gallery/search pages."""
from __future__ import annotations

import http.client
import json
from types import SimpleNamespace

import pytest

import app as app_module
import automatic_index_updates
import table_fast_read
from table_fast_read import FastReadUnavailable, TableFastReader
from tests.fakes import FakeTable

ROW = {
    'PartitionKey': 'u1', 'RowKey': 'a b.jpg', 'rating': 4, 'caption': 'sunny',
    'size@odata.type': 'Edm.Int64', 'size': '9007199254740993',
    'uploaded@odata.type': 'Edm.DateTime', 'uploaded': '2026-11-29T12:00:00.123456Z',
    'Timestamp': '2026-11-29T12:00:01.5Z', 'odata.etag': 'W/"datetime\'x\'"',
}


class FakeResponse:
    def __init__(self, status=200, body=None, will_close=False):
        self.status, self._body, self.will_close = status, json.dumps(body if body is not None else ROW).encode(), will_close

    def read(self):
        return self._body


class FakeConnection:
    def __init__(self, script, log):
        self.script, self.log, self.closed = script, log, False

    def request(self, method, path, headers=None):
        self.log.append((method, path, dict(headers or {})))
        step = self.script.pop(0) if self.script else FakeResponse()
        if isinstance(step, BaseException):
            raise step
        self._response = step

    def getresponse(self):
        return self._response

    def close(self):
        self.closed = True


def reader_with(*script, credential=None, clock=None):
    log, connections = [], []
    steps = list(script)

    def factory():
        conn = FakeConnection(steps, log)
        connections.append(conn)
        return conn

    credential = credential or SimpleNamespace(get_token=lambda scope: SimpleNamespace(token='tok', expires_on=10_000))
    return TableFastReader('acct', credential, connection_factory=factory, clock=clock or (lambda: 0.0)), log, connections


def test_row_equals_what_the_sdk_converter_makes_of_the_same_json():
    reader, _log, _ = reader_with(FakeResponse())
    row = reader.get_entity('photometadata', 'u1', 'a b.jpg')
    expected = table_fast_read._entity_converter()(dict(ROW))
    assert dict(row) == dict(expected) and row.metadata == expected.metadata
    assert row['rating'] == 4 and row.metadata['etag'] == ROW['odata.etag']


@pytest.mark.parametrize('name, quoted', [
    ('a b.jpg', 'a%20b.jpg'), ("o'brien.jpg", "o%27%27brien.jpg"), ('x(1).jpg', 'x%281%29.jpg'),
    ('é.jpg', '%C3%A9.jpg'), ('a%20b+c.jpg', 'a%2520b%2Bc.jpg'),
])
def test_row_keys_are_odata_escaped_then_url_quoted(name, quoted):
    reader, log, _ = reader_with(FakeResponse())
    reader.get_entity('photometadata', 'u1', name)
    assert log[0][1] == f"/photometadata(PartitionKey='u1',RowKey='{quoted}')"
    headers = log[0][2]
    assert headers['Authorization'] == 'Bearer tok' and headers['x-ms-version'] == table_fast_read.API_VERSION
    assert headers['Accept'] == 'application/json;odata=minimalmetadata'


def test_missing_row_is_none_and_other_statuses_hand_over_to_the_sdk():
    reader, _log, _ = reader_with(FakeResponse(404, {}), FakeResponse(503, {}), FakeResponse(429, {}))
    assert reader.get_entity('t', 'u1', 'gone.jpg') is None
    for _ in range(2):
        with pytest.raises(FastReadUnavailable):
            reader.get_entity('t', 'u1', 'x.jpg')


def test_keep_alive_connection_is_reused_and_a_closing_one_is_dropped():
    reader, _log, connections = reader_with(FakeResponse(), FakeResponse(), FakeResponse(will_close=True), FakeResponse())
    for _ in range(2):
        reader.get_entity('t', 'u1', 'x.jpg')
    assert len(connections) == 1
    reader.get_entity('t', 'u1', 'x.jpg')          # server says it will close: not kept
    assert connections[0].closed
    reader.get_entity('t', 'u1', 'x.jpg')
    assert len(connections) == 2


def test_a_dropped_keep_alive_connection_is_retried_once_on_a_fresh_one():
    reader, _log, connections = reader_with(ConnectionResetError('stale'), FakeResponse())
    assert reader.get_entity('t', 'u1', 'x.jpg')['rating'] == 4
    assert len(connections) == 2 and connections[0].closed
    reader, _log, _ = reader_with(http.client.RemoteDisconnected('a'), http.client.RemoteDisconnected('b'))
    with pytest.raises(FastReadUnavailable):
        reader.get_entity('t', 'u1', 'x.jpg')


def test_a_retry_never_takes_another_possibly_stale_pooled_connection():
    log = []
    stale_first = FakeConnection([ConnectionResetError('stale')], log)
    stale_second = FakeConnection([ConnectionResetError('stale')], log)
    fresh = FakeConnection([FakeResponse()], log)
    made = [fresh]
    credential = SimpleNamespace(get_token=lambda scope: SimpleNamespace(token='tok', expires_on=10_000))
    reader = TableFastReader('acct', credential, connection_factory=lambda: made.pop(0), clock=lambda: 0.0)
    reader._release(stale_second)
    reader._release(stale_first)                       # the pool hands out the most recently used one first
    assert reader.get_entity('t', 'u1', 'x.jpg')['rating'] == 4
    assert stale_first.closed and not stale_second.closed and len(log) == 2 and made == []


def test_counters_show_connection_churn_and_retries():
    reader, _log, connections = reader_with(FakeResponse(will_close=True), ConnectionResetError('x'), FakeResponse(), FakeResponse(503, {}))
    reader.get_entity('t', 'u1', 'a.jpg')                     # closes: next read needs a new connection
    reader.get_entity('t', 'u1', 'b.jpg')                     # first attempt resets, retried on a fresh one
    with pytest.raises(FastReadUnavailable):
        reader.get_entity('t', 'u1', 'c.jpg')
    stats = reader.stats()
    assert stats['reads'] == 3 and stats['retried_on_fresh'] == 1 and stats['unavailable'] == 1
    assert stats['connections_opened'] == len(connections) == 3


def test_token_is_cached_until_shortly_before_it_expires():
    calls, now = [], [0.0]

    def get_token(scope):
        calls.append(scope)
        return SimpleNamespace(token=f'tok{len(calls)}', expires_on=1000.0)

    reader, log, _ = reader_with(credential=SimpleNamespace(get_token=get_token), clock=lambda: now[0])
    reader.get_entity('t', 'u1', 'a.jpg'); reader.get_entity('t', 'u1', 'b.jpg')
    assert calls == [table_fast_read.TABLES_SCOPE] and log[1][2]['Authorization'] == 'Bearer tok1'
    now[0] = 800.0                                         # inside the 300 s refresh margin
    reader.get_entity('t', 'u1', 'c.jpg')
    assert len(calls) == 2 and log[2][2]['Authorization'] == 'Bearer tok2'


def test_unreadable_body_and_token_failure_hand_over_to_the_sdk():
    reader, log, _ = reader_with(FakeResponse(200, ['not', 'an', 'entity']))
    with pytest.raises(FastReadUnavailable):
        reader.get_entity('t', 'u1', 'x.jpg')

    def broken(scope):
        raise RuntimeError('identity endpoint down')

    reader, log, _ = reader_with(credential=SimpleNamespace(get_token=broken))
    with pytest.raises(FastReadUnavailable):
        reader.get_entity('t', 'u1', 'x.jpg')
    assert log == []


def test_without_a_credential_or_converter_the_reader_is_not_available():
    assert not TableFastReader('acct', None).available
    reader = TableFastReader('acct', object(), converter=None)
    reader._convert = None
    assert not reader.available
    with pytest.raises(FastReadUnavailable):
        reader.get_entity('t', 'u1', 'x.jpg')


# --- the page read path ---------------------------------------------------------------

class StubReader:
    available = True

    def __init__(self, fail=()):
        self.fail, self.reads = set(fail), []

    def stats(self):
        return {}

    def get_entity(self, table, partition_key, row_key):
        self.reads.append((table, partition_key, row_key))
        if row_key in self.fail:
            raise FastReadUnavailable('boom')
        return None if row_key == 'missing.jpg' else {'PartitionKey': partition_key, 'RowKey': row_key, 'via': 'fast'}


@pytest.fixture
def sdk_table(monkeypatch):
    table = FakeTable()
    for i in range(30):
        table.upsert_entity({'PartitionKey': 'u', 'RowKey': f'p{i}.jpg', 'via': 'sdk'})
    monkeypatch.setattr(app_module, 'metadata_table_client', table)
    return table


def test_big_library_pages_read_rows_through_the_fast_reader(monkeypatch, sdk_table):
    reader = StubReader()
    monkeypatch.setattr(app_module, 'table_fast_reader', reader)
    sdk_reads = []
    real_get = sdk_table.get_entity
    sdk_table.get_entity = lambda partition_key, row_key: (sdk_reads.append(row_key), real_get(partition_key, row_key))[1]
    out = app_module._get_metadata_entities('u', [f'p{i}.jpg' for i in range(24)] + ['missing.jpg'], point_reads=True)
    assert sdk_reads == [] and len(reader.reads) == 25
    assert out['p3.jpg']['via'] == 'fast' and out['missing.jpg'] is None
    assert {read[0] for read in reader.reads} == {app_module.METADATA_TABLE}


def test_a_row_the_fast_reader_cannot_answer_is_read_through_the_sdk(monkeypatch, sdk_table):
    monkeypatch.setattr(app_module, 'table_fast_reader', StubReader(fail={'p5.jpg'}))
    out = app_module._get_metadata_entities('u', ['p4.jpg', 'p5.jpg', 'p6.jpg'], point_reads=True)
    assert [out[n]['via'] for n in ('p4.jpg', 'p5.jpg', 'p6.jpg')] == ['fast', 'sdk', 'fast']


def test_no_fast_reader_or_a_coalesced_write_scope_keeps_the_sdk_path(monkeypatch, sdk_table):
    monkeypatch.setattr(app_module, 'table_fast_reader', None)
    assert app_module._get_metadata_entities('u', ['p1.jpg', 'p2.jpg'], point_reads=True)['p1.jpg']['via'] == 'sdk'
    reader = StubReader()
    monkeypatch.setattr(app_module, 'table_fast_reader', reader)
    token = automatic_index_updates._COALESCED.set(object())
    try:
        assert app_module._get_metadata_entities('u', ['p1.jpg', 'p2.jpg'], point_reads=True)['p2.jpg']['via'] == 'sdk'
    finally:
        automatic_index_updates._COALESCED.reset(token)
    assert reader.reads == []
