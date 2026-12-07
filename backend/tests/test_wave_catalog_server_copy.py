"""Projection copies stay inside the storage account; any failure streams as before."""
import json
from types import SimpleNamespace

import pytest

import storage_utils as su
import wave_catalog
from execution_lease import execution_scope
from test_wave_catalog import world  # noqa: F401
from wave_catalog import CatalogPublisher


def with_server_copy(blobs, monkeypatch, *, mode='ok'):
    original = blobs.get_blob_client
    calls = SimpleNamespace(downloads=0, copies=0)

    def client(container, blob):
        inner = original(container, blob)
        inner.url = f'https://account/{container}/{blob}'
        real_props, real_download = inner.get_blob_properties, inner.download_blob

        def props():
            result = real_props()
            result.copy = SimpleNamespace(status='pending' if mode == 'pending' and blob.startswith('wave-projections/')
                                          else 'success')
            return result

        def download(**kw):
            calls.downloads += 1
            return real_download(**kw)

        def start_copy(source_url, metadata=None, source_if_match=None, if_none_match=None, **kw):
            calls.copies += 1
            if mode == 'error':
                raise OSError('copy unavailable')
            source = source_url.split('/', 3)[3:]
            container_name, source_blob = source[0].split('/', 1)[0], source_url.split('/', 4)[4]
            data, etag, settings, _ = blobs.rows[container_name, source_blob]
            assert source_if_match == etag
            blobs.counter += 1
            blobs.rows[container, blob] = (data, str(blobs.counter), settings, metadata or {})

        inner.get_blob_properties, inner.download_blob, inner.start_copy_from_url = props, download, start_copy
        return inner
    monkeypatch.setattr(blobs, 'get_blob_client', client)
    return calls


def publish(world, monkeypatch, mode):
    store, wave, leases, owner, blobs, check = world
    calls = with_server_copy(blobs, monkeypatch, mode=mode)
    publisher = CatalogPublisher(store, wave['waveId'], su, check)
    with execution_scope(leases, owner, store, check):
        generation = publisher.publish('people', 'a' * 64)
        publisher.verify('people', 'a' * 64)
    proof = json.loads(store._get(f"publication!{wave['waveId']}!" + 'a' * 64)['payload'])
    return proof, calls, generation


def test_copy_is_server_side_and_identified_by_source_etag(world, monkeypatch):
    proof, calls, _ = publish(world, monkeypatch, 'ok')
    assert calls.copies == len(proof['outputs']) > 0
    for output in proof['outputs']:
        assert 'sha256' not in output and output['sourceEtag']
        assert output['blob'].startswith('wave-projections/') and '/e-' in output['blob']
    # Only the build's own reads stream; the artifact bytes are never downloaded for the copy.
    assert calls.downloads == 0


def test_failed_server_copy_falls_back_to_streaming(world, monkeypatch):
    proof, calls, _ = publish(world, monkeypatch, 'error')
    assert calls.copies > 0 and calls.downloads > 0
    assert all('sha256' in o and 'sourceEtag' not in o for o in proof['outputs'])


def test_copy_that_never_completes_falls_back(world, monkeypatch):
    monkeypatch.setattr(wave_catalog, 'SERVER_COPY_TIMEOUT_SECONDS', 0)
    monkeypatch.setattr(wave_catalog, 'SERVER_COPY_POLL_SECONDS', 0)
    proof, _, _ = publish(world, monkeypatch, 'pending')
    assert all('sha256' in o for o in proof['outputs'])


def test_tampered_server_copy_fails_verification(world, monkeypatch):
    store, wave, leases, owner, blobs, check = world
    proof, _, _ = publish(world, monkeypatch, 'ok')
    output = proof['outputs'][0]
    data, etag, settings, metadata = blobs.rows[output['container'], output['blob']]
    blobs.rows[output['container'], output['blob']] = (data, etag, settings, dict(metadata, sourceEtag='other'))
    publisher = CatalogPublisher(store, wave['waveId'], su, check)
    with execution_scope(leases, owner, store, check):
        with pytest.raises(RuntimeError, match='missing or changed'):
            publisher.verify('people', 'a' * 64)
