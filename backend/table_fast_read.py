"""Cheap point reads of Table Storage rows (one gallery or search page is 24 of them).

The Azure SDK spends about 3.7 ms of CPU per ``get_entity`` in its pipeline (policies, tracing, request and
response objects); a plain keep-alive HTTPS GET costs about 1 ms. Core is CPU-bound on pages, so
``TableFastReader`` does the GET itself and hands the JSON to the SDK's own entity converter, which makes the
result the same ``TableEntity`` (types, ``metadata['etag']``) the SDK returns.

Only the Microsoft Entra (managed identity) setup uses it. Anything unexpected -- another status code, a dropped
connection after one retry, an unreadable body -- raises ``FastReadUnavailable`` and the caller reads that row
through the SDK, so a failure here never loses a photo."""
from __future__ import annotations

import http.client
import json
import queue
import threading
import time
from email.utils import formatdate
from typing import Callable, Dict, Iterable, Optional
from urllib.parse import quote

TABLES_SCOPE = 'https://storage.azure.com/.default'
API_VERSION = '2019-02-02'          # what azure-data-tables sends
_TOKEN_REFRESH_MARGIN_SECONDS = 300


class FastReadUnavailable(Exception):
    """The fast path could not answer; read the row through the SDK instead."""


def _entity_converter() -> Optional[Callable[[dict], object]]:
    """The SDK's own JSON-to-TableEntity function (private, so verified at start-up; None disables the fast path)."""
    try:
        from azure.data.tables._deserialize import _convert_to_entity
        return _convert_to_entity
    except Exception:
        return None


class TableFastReader:
    def __init__(
        self, account_name: str, credential, *, host_suffix: str = 'table.core.windows.net', timeout: float = 10.0,
        max_idle_connections: int = 64, connection_factory: Optional[Callable[[], object]] = None,
        converter: Optional[Callable[[dict], object]] = None, clock: Callable[[], float] = time.time,
    ):
        self._host = f'{account_name}.{host_suffix}'
        self._credential = credential
        self._timeout = timeout
        self._convert = converter or _entity_converter()
        self._clock = clock
        self._connection_factory = connection_factory or (
            lambda: http.client.HTTPSConnection(self._host, timeout=self._timeout))
        self._idle: 'queue.LifoQueue' = queue.LifoQueue(maxsize=max_idle_connections)
        self._stats_lock = threading.Lock()
        self._stats = {'reads': 0, 'connections_opened': 0, 'retried_on_fresh': 0, 'unavailable': 0}
        self._token_lock = threading.Lock()
        self._token = ''
        self._token_expires = 0.0

    @property
    def available(self) -> bool:
        return self._convert is not None and self._credential is not None

    def _bearer(self) -> str:
        now = self._clock()
        if self._token and now < self._token_expires - _TOKEN_REFRESH_MARGIN_SECONDS:
            return self._token
        with self._token_lock:
            if self._token and now < self._token_expires - _TOKEN_REFRESH_MARGIN_SECONDS:
                return self._token
            access = self._credential.get_token(TABLES_SCOPE)
            self._token, self._token_expires = access.token, float(access.expires_on)
            return self._token

    def _count(self, name: str) -> None:
        with self._stats_lock:
            self._stats[name] += 1

    def stats(self) -> Dict[str, int]:
        """Counters since start: reads, connections opened (a high ratio means connection churn), retries, hand-overs."""
        with self._stats_lock:
            return dict(self._stats)

    def _connection(self, *, fresh: bool = False):
        if not fresh:
            try:
                return self._idle.get_nowait()
            except queue.Empty:
                pass
        self._count('connections_opened')
        return self._connection_factory()

    def _release(self, connection) -> None:
        try:
            self._idle.put_nowait(connection)
        except queue.Full:
            connection.close()

    @staticmethod
    def _path(table: str, partition_key: str, row_key: str) -> str:
        def literal(value: str) -> str:
            return quote(str(value).replace("'", "''"), safe='')
        return f"/{table}(PartitionKey='{literal(partition_key)}',RowKey='{literal(row_key)}')"

    def get_entity(self, table: str, partition_key: str, row_key: str):
        """The row as the SDK would return it, or None when it does not exist."""
        if not self.available:
            raise FastReadUnavailable('fast reader is not available')
        path = self._path(table, partition_key, row_key)
        try:
            headers = {
                'Authorization': f'Bearer {self._bearer()}', 'x-ms-version': API_VERSION,
                'x-ms-date': formatdate(usegmt=True), 'Accept': 'application/json;odata=minimalmetadata',
                'DataServiceVersion': '3.0', 'MaxDataServiceVersion': '3.0;NetFx',
            }
        except Exception as exc:
            raise FastReadUnavailable(f'no access token: {exc}') from exc
        last_error: Optional[BaseException] = None
        self._count('reads')
        for attempt in range(2):   # a keep-alive connection the server closed gets one retry, always on a NEW one
            if attempt:
                self._count('retried_on_fresh')
            connection = self._connection(fresh=bool(attempt))
            try:
                connection.request('GET', path, headers=headers)
                response = connection.getresponse()
                body = response.read()
                status = response.status
            except (OSError, http.client.HTTPException) as exc:
                connection.close()
                last_error = exc
                continue
            if response.will_close:
                connection.close()
            else:
                self._release(connection)
            if status == 404:
                return None
            if status != 200:
                self._count('unavailable')
                raise FastReadUnavailable(f'table read answered HTTP {status}')
            try:
                return self._convert(json.loads(body))
            except Exception as exc:
                self._count('unavailable')
                raise FastReadUnavailable(f'unreadable table row: {exc}') from exc
        self._count('unavailable')
        raise FastReadUnavailable(f'table connection failed: {last_error}')

    def get_entities(self, table: str, partition_key: str, row_keys: Iterable[str]) -> Dict[str, Optional[object]]:
        return {name: self.get_entity(table, partition_key, name) for name in row_keys}
