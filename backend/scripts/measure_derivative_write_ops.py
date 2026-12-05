"""Count blob operations for browser upload plus derivative promotion, with and without direct final names.

Runs the real processing_artifacts code (promote_prepared, publish_direct, verify_receipt) against a local Azurite
blob endpoint. The browser side is simulated with plain HTTP PUTs through SAS URLs exactly as the app issues them
(staging name + write SAS today, final name + create-only SAS + If-None-Match: * in direct mode). Every request is
counted by the HTTP layer, not by the code under test.

    azurite-blob --silent --location /tmp/azurite &
    python backend/scripts/measure_derivative_write_ops.py --photos 40
"""
import argparse
import collections
import datetime
import io
import json
import os
import sys
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import requests
from PIL import Image
from azure.storage.blob import BlobSasPermissions, BlobServiceClient, generate_blob_sas

ACCOUNT = 'devstoreaccount1'
KEY = 'Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/K1SZFPTOtr/KBHBeksoGMGw=='
BASE = 'http://127.0.0.1:10000/' + ACCOUNT
CONN = (f'DefaultEndpointsProtocol=http;AccountName={ACCOUNT};AccountKey={KEY};BlobEndpoint={BASE};')

counts = collections.Counter()


def classify(method, url, headers):
    path, _, query = url.partition('?')
    comp = next((part.split('=')[1] for part in query.split('&') if part.startswith('comp=')), '')
    if method == 'PUT' and not comp and headers.get('x-ms-blob-type'):
        return 'PutBlob'
    if method == 'PUT' and comp == 'block':
        return 'PutBlock'
    if method == 'PUT' and comp == 'blocklist':
        return 'PutBlockList'
    if method == 'PUT' and comp == '' and 'restype=container' in query:
        return 'CreateContainer'
    if method == 'GET':
        return 'GetBlob'
    if method == 'HEAD':
        return 'GetBlobProperties'
    return f'{method} {comp}'.strip()


def hook(response):
    request = response.http_response.request
    counts[classify(request.method, request.url, request.headers)] += 1


def jpeg(edge, color):
    out = io.BytesIO()
    Image.new('RGB', (edge, edge), color).save(out, 'JPEG')
    return out.getvalue()


def sas_url(service, container, name, permissions):
    token = generate_blob_sas(ACCOUNT, container, name, account_key=KEY, permission=permissions,
                              expiry=datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=10))
    return f'{BASE}/{container}/{name}?{token}'


def browser_put(url, data, *, create_only):
    headers = {'x-ms-blob-type': 'BlockBlob', 'Content-Type': 'image/jpeg', 'x-ms-version': '2021-08-06'}
    if create_only:
        headers['If-None-Match'] = '*'
    response = requests.put(url, data=data, headers=headers)
    counts[classify('PUT', url, headers) if response.ok else f'PUT rejected {response.status_code}'] += 1
    return response


class Table:
    def __init__(self, row):
        self.row = row

    def get_entity(self, library, filename):
        return dict(self.row)


def run(mode, photos):
    from processing_fence import ResultFence, result_fence, immutable_artifact_checks
    import processing_artifacts as artifacts
    counts.clear()
    service = BlobServiceClient.from_connection_string(CONN, raw_response_hook=hook)
    container = f'thumbs{mode}'
    for name in (container, f'images{mode}'):
        try:
            service.create_container(name)
        except Exception:
            pass
    storage = types.SimpleNamespace(_CTX={'blob_thumbnail_container': container},
        _get_blob_client=lambda c, n: service.get_blob_client(c, n))
    counts.clear()
    library = 'library'
    for index in range(photos):
        photo = f'{mode}-{index:05d}'
        # Browser: original, metadata packet, thumbnail, preview.
        browser_put(sas_url(service, f'images{mode}', photo, BlobSasPermissions(write=True, create=True)),
                    os.urandom(2048), create_only=False)
        browser_put(sas_url(service, container, f'metadata/{photo}.bin', BlobSasPermissions(write=True, create=True)),
                    os.urandom(1024), create_only=False)
        direct = mode == 'direct'
        names = {}
        for kind in ('thumbnail', 'preview'):
            if direct:
                names[kind] = artifacts.direct_name(library, photo, kind, artifacts.direct_id(library, photo))
                permissions = BlobSasPermissions(create=True)
            else:
                names[kind] = photo if kind == 'thumbnail' else f'preview/{photo}.jpg'
                permissions = BlobSasPermissions(write=True, create=True)
            browser_put(sas_url(service, container, names[kind], permissions),
                        jpeg(100 if kind == 'thumbnail' else 1000, 'red'), create_only=direct)
        # Server: the wave worker's promotion, unchanged code.
        row = {'PartitionKey': library, 'RowKey': photo + '.jpg', 'anonymousImageId': photo, 'processingRevision': 'rev',
               'processingFence': 'attempt', 'processing_lease_owner': 'owner', 'processingGeneration': 'g' * 64,
               'processing_lease_expires_at': '2999-01-01T00:00:00+00:00',
               'thumbnail_status': 'done', 'preview_status': 'done'}
        if direct:
            row['derivativeId'] = artifacts.direct_id(library, photo)
        fence = ResultFence(Table(row), library, photo + '.jpg', 'rev', 'attempt', 'owner', photo, generation='g' * 64)
        os.environ['IPWORK_ARTIFACT_PREVIEW_REUSE_ENABLED'] = 'false'
        with result_fence(fence), immutable_artifact_checks(fence):
            artifacts.promote_prepared(storage, row)
        # A later read: the receipt must verify against the stored blob.
        with result_fence(fence):
            for kind in ('thumbnail', 'preview'):
                artifacts.verify_receipt(storage, row, kind)
    return dict(counts)


def create_only_probe():
    """Does a create-only SAS refuse to overwrite an existing blob? (Azurite's answer, not Azure's.)"""
    service = BlobServiceClient.from_connection_string(CONN)
    try:
        service.create_container('probe')
    except Exception:
        pass
    url = sas_url(service, 'probe', 'once.jpg', BlobSasPermissions(create=True))
    first = browser_put(url, b'first', create_only=False)
    second = browser_put(url, b'second', create_only=False)
    third = browser_put(url, b'third', create_only=True)
    return {'first': first.status_code, 'overwrite_without_header': second.status_code, 'overwrite_with_if_none_match': third.status_code}


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--photos', type=int, default=40)
    args = parser.parse_args()
    out = {}
    for mode in ('legacy', 'direct'):
        total = run(mode, args.photos)
        out[mode] = {key: round(value / args.photos, 3) for key, value in sorted(total.items())}
        out[mode]['_total_writes_per_photo'] = round(sum(v for k, v in total.items() if k.startswith('Put')) / args.photos, 3)
    counts.clear()
    out['create_only_probe'] = create_only_probe()
    print(json.dumps(out, indent=2))
