"""Prove, on a real storage account, that a create-only blob SAS refuses an overwrite.

The direct derivative upload (docs/direct-derivative-upload.md) relies on this: the browser gets a SAS with
`create` and no `write`, so it can publish a derivative name once and never replace it. Azurite agrees; this
script checks real Azure before IPWORK_DIRECT_DERIVATIVE_UPLOAD_ENABLED is turned on.

It creates ONE throwaway container (random name, prefix `sascheck-`), runs the probe inside it and deletes the
container in a `finally`. It never lists, reads or writes any other container. Refuses to run unless the account
name is passed explicitly, and refuses the live account name given with --never-account.

Auth mirrors the app (backend/app.py `_create_blob_sas_url`): by default a USER DELEGATION key from
DefaultAzureCredential (`az login`; the signed-in identity needs "Storage Blob Data Contributor", which includes
the delegation-key action, on the account). `--account-key-env NAME` uses a shared-key SAS instead, read from that
environment variable (never a command-line argument).

    az login
    python backend/scripts/verify_create_only_sas.py --account <non-live-account> --never-account <live-account>

Expected: first PUT 201, second PUT 403 (with and without If-None-Match), one control PUT through a write+create
SAS succeeds on an existing blob (proves the 403 is the missing `write` and not a broken URL). Exit 0 = pass.
"""
import argparse
import datetime
import os
import sys
import uuid

import requests
from azure.storage.blob import BlobSasPermissions, BlobServiceClient, generate_blob_sas

BODY_1 = b'first-write'
BODY_2 = b'second-write-must-not-land'


def sas_url(client, container, blob, permission, key_kwargs):
    now = datetime.datetime.now(datetime.timezone.utc)
    start, expiry = now - datetime.timedelta(minutes=5), now + datetime.timedelta(minutes=15)
    kwargs = key_kwargs(start, expiry)
    token = generate_blob_sas(account_name=client.account_name, container_name=container, blob_name=blob,
                              permission=permission, start=start, expiry=expiry, **kwargs)
    return f'{client.get_blob_client(container, blob).url}?{token}'


def put(url, body, if_none_match):
    headers = {'x-ms-blob-type': 'BlockBlob', 'x-ms-version': '2023-11-03', 'Content-Type': 'image/jpeg'}
    if if_none_match:
        headers['If-None-Match'] = '*'
    response = requests.put(url, data=body, headers=headers, timeout=30)
    if response.status_code == 403:
        print('    403 body:', response.headers.get('x-ms-error-code'), response.text[:300].replace('\n', ' '))
    return response.status_code


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--account', required=True, help='storage account name to test (must NOT be the live one)')
    parser.add_argument('--never-account', action='append', default=[], help='account name to refuse (repeatable)')
    parser.add_argument('--account-key-env', help='name of an env var holding the account key (default: user delegation key via az login)')
    args = parser.parse_args()

    if args.account in args.never_account:
        sys.exit(f'refusing: {args.account} is on the --never-account list')
    url = f'https://{args.account}.blob.core.windows.net'
    if args.account_key_env:
        key = os.environ.get(args.account_key_env)
        if not key:
            sys.exit(f'env var {args.account_key_env} is empty')
        client = BlobServiceClient(url, credential={'account_name': args.account, 'account_key': key})
        mode = 'account-key SAS'
        key_kwargs = lambda start, expiry: {'account_key': key}
    else:
        from azure.identity import DefaultAzureCredential
        client = BlobServiceClient(url, credential=DefaultAzureCredential())
        mode = 'user delegation SAS (as the app mints)'
        now = datetime.datetime.now(datetime.timezone.utc)
        delegation = client.get_user_delegation_key(now - datetime.timedelta(minutes=5), now + datetime.timedelta(hours=1))
        key_kwargs = lambda start, expiry: {'user_delegation_key': delegation}

    container = 'sascheck-' + uuid.uuid4().hex[:16]
    blob = 'derived/v1/probe/probe/thumbnail/' + uuid.uuid4().hex + '.jpg'
    print(f'account {args.account}, container {container} (created now, deleted at the end), {mode}')
    client.create_container(container)
    results = {}
    try:
        create_only = sas_url(client, container, blob, BlobSasPermissions(create=True), key_kwargs)
        results['first PUT (create-only, If-None-Match: *)'] = (put(create_only, BODY_1, True), {201})
        results['second PUT (create-only, If-None-Match: *)'] = (put(create_only, BODY_2, True), {403})
        results['third PUT (create-only, no If-None-Match)'] = (put(create_only, BODY_2, False), {403})
        try:
            stored = client.get_blob_client(container, blob).download_blob().readall()
        except Exception as error:
            stored = None
            print(f'  read-back failed: {type(error).__name__}')
        results['blob still holds the first body'] = (int(stored == BODY_1), {1})
        # Control: a write+create SAS (what init mints today for legacy names) does overwrite, so the 403s above
        # come from the missing `write` permission and not from a malformed URL or a skewed clock.
        writer = sas_url(client, container, blob, BlobSasPermissions(write=True, create=True), key_kwargs)
        results['control PUT (write+create SAS, overwrite)'] = (put(writer, BODY_2, False), {201})
    finally:
        try:
            client.delete_container(container)
            print(f'deleted container {container}')
        except Exception as error:
            print(f'WARNING: could not delete {container}: {error}; delete it by hand', file=sys.stderr)

    ok = True
    for name, (got, want) in results.items():
        good = got in want
        ok &= good
        print(f'  {"ok  " if good else "FAIL"} {name}: {got} (want {"/".join(map(str, sorted(want)))})')
    print('PASS: create-only SAS refuses overwrite' if ok else 'FAIL: do NOT enable directDerivativeUploadEnabled')
    sys.exit(0 if ok else 1)


if __name__ == '__main__':
    main()
