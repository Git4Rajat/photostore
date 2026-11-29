"""Seed synthetic, metadata-only libraries into a TEST Photostore environment, and remove them again.

Why: the browse/search/index paths read only the library's photometadata partition (plus the account,
library and membership rows). A capacity test therefore needs rows of realistic SHAPE and SIZE, not photo
bytes. Each synthetic row is a copy of a real processed row from a template library, with its identity
fields (filename, hashes, ids, dates, coordinates) replaced. Thumbnail/preview blob references are copied
as-is and dangle, so this cannot test media delivery.

Every library is recorded under PartitionKey 'loadtest' in photostoreconfig so `cleanup` finds it even if
the manifest file is lost.

Usage (needs `az login` with Table Data Contributor on the account):
    python backend/scripts/seed_synthetic_library.py seed --account ACCT --template-library UID \\
        --libraries 3 --photos 200000 --tag lt1 --manifest /path/manifest.json
    python backend/scripts/seed_synthetic_library.py cleanup --account ACCT --tag lt1

Test environments only. Writes tens of GB of table data at 200k photos per library.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import secrets
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from azure.core.exceptions import HttpResponseError  # noqa: E402
from azure.data.tables import TableServiceClient  # noqa: E402
from azure.identity import DefaultAzureCredential  # noqa: E402

import library_utils  # noqa: E402
import password_auth  # noqa: E402
import processing_artifacts  # noqa: E402

METADATA_TABLE = 'photometadata'
CONFIG_TABLE = 'photostoreconfig'
TRACK_PK = 'loadtest'
BATCH = 100
# Tables keyed by library id in PartitionKey that an index build or a test may write to.
LIBRARY_PARTITION_TABLES = (
    'photometadata', 'photojobs', 'photosearchdirty', 'photoembeddings', 'photofaces', 'photofaceembeddings',
    'photofacebyfilename', 'photopeople', 'photopersonmembers', 'photoalbums', 'photoalbummembers',
    'photoalbumtokens', 'photofilehashes', 'photofilenameowners', 'photoimagenames', 'phototrashindex',
    'photouploadsessions', 'albumsdirtyset', 'peopledirtyset',
)
DROP_FIELDS = ('Timestamp', 'etag', 'odata.etag')


def _service(account: str) -> TableServiceClient:
    return TableServiceClient(endpoint=f'https://{account}.table.core.windows.net', credential=DefaultAzureCredential())


def _escape(value: str) -> str:
    return value.replace("'", "''")


def _plain(entity) -> dict:
    out = {}
    for key, value in dict(entity).items():
        if key in DROP_FIELDS:
            continue
        if hasattr(value, 'value') and hasattr(value, 'edm_type'):   # EntityProperty
            value = value.value
        out[key] = value
    return out


def load_templates(service, library_id: str, limit: int) -> list:
    table = service.get_table_client(METADATA_TABLE)
    flt = f"PartitionKey eq '{_escape(library_id)}' and processing_complete eq true"
    rows = []
    for entity in table.query_entities(flt):
        rows.append(_plain(entity))
        if len(rows) >= limit:
            break
    if not rows:
        raise SystemExit(f'No processed rows found in template library {library_id}')
    return rows


def synth_row(template: dict, library_id: str, tag: str, index: int, rng: random.Random) -> dict:
    row = dict(template)
    # Capture times spread over ten years, deterministic per index.
    taken = datetime(2016, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=(index * 1_000_003) % (10 * 365 * 86400))
    stamp = taken.strftime('%Y%m%d_%H%M%S')
    name = f'LT_{stamp}_{index:07d}.jpg'
    digest = hashlib.sha256(f'{tag}:{library_id}:{index}'.encode()).hexdigest()
    iso = taken.isoformat()
    upload = (taken + timedelta(days=1)).isoformat()
    row.update({
        'PartitionKey': library_id,
        'RowKey': name,
        'fileHash': digest,
        'upload_sha256_actual': digest,
        'upload_sha256_expected': digest,
        'anonymousImageId': str(uuid.uuid5(uuid.NAMESPACE_URL, digest)),
        'uploadedBy': library_id,
        'clientLastModified': iso,
        'uploadDate': upload,
        'upload_started_at': upload,
        'last_processing_update': upload,
    })
    # Derivative pointers are validated against the library and photo id (processing_artifacts.derivative_blob),
    # so they are rebuilt, not copied. The blobs they name do not exist; only thumbnails/previews would 404.
    revision = hashlib.sha256(f'rev:{digest}'.encode()).hexdigest()[:32]
    anon = row['anonymousImageId']
    for kind in ('thumbnail', 'preview'):
        raw = template.get(kind + 'Artifact')
        if not raw:
            continue
        receipt = json.loads(raw)
        content = hashlib.sha256(f'{kind}:{digest}'.encode()).hexdigest()
        receipt.update({'library': library_id, 'photoId': anon, 'revision': revision, 'sha256': content,
                        'blob': processing_artifacts.published_name(library_id, anon, revision, kind, content)})
        row[kind + 'Artifact'] = json.dumps(receipt, sort_keys=True, separators=(',', ':'))
    row['processingRevision'] = revision
    if row.get('gridImage'):
        grid = json.loads(row['gridImage'])
        grid['blob'] = f'grid/{anon}.webp'
        row['gridImage'] = json.dumps(grid, separators=(',', ':'))
    for field in ('latitude', 'longitude'):
        if row.get(field) not in (None, ''):
            try:
                row[field] = f'{float(row[field]) + rng.uniform(-0.05, 0.05):.7f}'
            except (TypeError, ValueError):
                pass
    return row


def _submit(table, ops: list) -> None:
    delay = 1.0
    for attempt in range(8):
        try:
            table.submit_transaction(ops)
            return
        except HttpResponseError as exc:
            status = getattr(exc, 'status_code', 0)
            if status in (429, 500, 503) and attempt < 7:
                time.sleep(delay)
                delay = min(delay * 2, 20)
                continue
            raise


def seed_library(service, templates: list, tag: str, number: int, photos: int, workers: int, store) -> dict:
    library_id = library_utils.new_user_id()
    email = f'loadtest-{tag}-{number:02d}@example.com'
    password = secrets.token_urlsafe(14)
    store.create_user(email=email, password_hash=password_auth.hash_password(password), user_id=library_id)
    store.ensure_personal_library(library_id, name=f'LoadTest {tag} {number}')
    config = service.get_table_client(CONFIG_TABLE)
    config.upsert_entity({'PartitionKey': TRACK_PK, 'RowKey': library_id, 'tag': tag, 'email': email,
                          'photos': photos, 'createdAt': datetime.now(timezone.utc).isoformat()})
    table = service.get_table_client(METADATA_TABLE)
    rng = random.Random(f'{tag}:{number}')
    started = time.monotonic()
    done = 0

    def write(start: int) -> int:
        end = min(start + BATCH, photos)
        ops = [('upsert', synth_row(templates[i % len(templates)], library_id, tag, i, rng)) for i in range(start, end)]
        _submit(table, ops)
        return end - start

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(write, start) for start in range(0, photos, BATCH)]
        for future in as_completed(futures):
            done += future.result()
            if done % 10000 < BATCH:
                rate = done / max(1e-6, time.monotonic() - started)
                print(f'  {email}: {done}/{photos} rows ({rate:.0f}/s)', flush=True)
    print(f'seeded {library_id} ({email}): {photos} rows in {time.monotonic() - started:.0f}s', flush=True)
    return {'libraryId': library_id, 'email': email, 'password': password, 'photoCount': photos}


def make_store(service) -> library_utils.LibraryStore:
    return library_utils.LibraryStore(
        users_table=service.get_table_client('photousers'),
        libraries_table=service.get_table_client('photolibraries'),
        memberships_table=service.get_table_client('photomemberships'),
        invites_table=service.get_table_client('photoinvites'),
        audit_table=service.get_table_client('photoaudit'),
    )


def cmd_seed(args) -> None:
    service = _service(args.account)
    templates = load_templates(service, args.template_library, args.template_rows)
    print(f'loaded {len(templates)} template rows', flush=True)
    store = make_store(service)
    sizes = [int(p) for p in str(args.photos).split(',')]
    entries = []
    for number in range(args.libraries):
        photos = sizes[number % len(sizes)]
        entries.append(seed_library(service, templates, args.tag, number, photos, args.workers, store))
        with open(args.manifest, 'w') as fh:
            json.dump(entries, fh, indent=2)
    print(f'manifest written: {args.manifest}', flush=True)


def _delete_partition(table, partition: str) -> int:
    deleted = 0
    flt = f"PartitionKey eq '{_escape(partition)}'"
    batch = []
    for entity in table.query_entities(flt, select=['PartitionKey', 'RowKey']):
        batch.append(('delete', {'PartitionKey': partition, 'RowKey': entity['RowKey']}))
        if len(batch) >= BATCH:
            _submit(table, batch)
            deleted += len(batch)
            batch = []
    if batch:
        _submit(table, batch)
        deleted += len(batch)
    return deleted


def cmd_cleanup(args) -> None:
    from azure.storage.blob import BlobServiceClient
    service = _service(args.account)
    config = service.get_table_client(CONFIG_TABLE)
    tracked = [dict(e) for e in config.query_entities(f"PartitionKey eq '{TRACK_PK}'")]
    if args.tag:
        tracked = [e for e in tracked if e.get('tag') == args.tag]
    blobs = BlobServiceClient(account_url=f'https://{args.account}.blob.core.windows.net', credential=DefaultAzureCredential())
    store = make_store(service)
    for entity in tracked:
        library_id = entity['RowKey']
        email = library_utils.normalize_email(entity.get('email'))
        print(f'cleaning {library_id} ({email})', flush=True)
        for name in LIBRARY_PARTITION_TABLES:
            try:
                count = _delete_partition(service.get_table_client(name), library_id)
                if count:
                    print(f'  {name}: {count} rows', flush=True)
            except HttpResponseError as exc:
                print(f'  {name}: skipped ({exc.message[:60] if exc.message else exc})', flush=True)
        for table_name, partition, row in (
            ('photousers', 'user', library_id), ('photousers', 'email', email),
            ('photolibraries', 'library', library_id),
        ):
            try:
                service.get_table_client(table_name).delete_entity(partition_key=partition, row_key=row)
            except Exception:
                pass
        memberships = service.get_table_client('photomemberships')
        for partition, row in ((f'lib:{library_id}', library_id), (f'usr:{library_id}', library_id)):
            try:
                memberships.delete_entity(partition_key=partition, row_key=row)
            except Exception:
                pass
        key = hashlib.sha256(library_id.encode()).hexdigest()
        removed = 0
        for container in ('lexical-index', 'people-embedding-index', 'tag-embedding-index', 'vector-index'):
            client = blobs.get_container_client(container)
            for blob in client.list_blobs(name_starts_with=key):
                client.delete_blob(blob.name)
                removed += 1
        print(f'  blobs removed: {removed}', flush=True)
        config.delete_entity(partition_key=TRACK_PK, row_key=library_id)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    seed = sub.add_parser('seed')
    seed.add_argument('--account', required=True)
    seed.add_argument('--template-library', required=True)
    seed.add_argument('--template-rows', type=int, default=3000)
    seed.add_argument('--libraries', type=int, default=1)
    seed.add_argument('--photos', default='200000', help='Photos per library; comma list cycles across libraries')
    seed.add_argument('--tag', required=True)
    seed.add_argument('--workers', type=int, default=8)
    seed.add_argument('--manifest', required=True)
    seed.set_defaults(func=cmd_seed)
    clean = sub.add_parser('cleanup')
    clean.add_argument('--account', required=True)
    clean.add_argument('--tag', default='')
    clean.set_defaults(func=cmd_cleanup)
    args = parser.parse_args()
    args.func(args)


if __name__ == '__main__':
    main()
