"""Upper-end monthly cost estimate for one library, for transparency (not billing).

Azure bills per resource (one storage account, shared container apps), not per
library, so a library's share is estimated from what it holds and did this
month, priced at the most expensive rate that could apply:

- storage: every byte priced as Hot LRS in the dearer of the two regions we run
  in (no credit for the Hot -> Cool -> Cold lifecycle tiering), plus a fixed
  allowance per photo for thumbnails, previews, grid images and index rows;
- upload and processing: per photo uploaded this month, from the 2026-11-14
  production benchmark (21,773 files, 114 SEK), rounded up.

Not included: viewing and downloads (browsers read storage directly, so the app
never sees those bytes) and the always-on servers every library shares.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Dict, Iterable, Optional

CURRENCY = 'SEK'
# Azure retail price, Hot LRS block blob, first 50 TB: northeurope 0.2252,
# westeurope 0.2006 SEK per GB-month (prices.azure.com, 2026-12-03).
STORAGE_SEK_PER_GB_MONTH = 0.23
# Thumbnail, preview, grid image and table/index rows per photo, generously.
DERIVATIVE_BYTES_PER_PHOTO = 1_000_000
# 2026-11-14 benchmark per 1,000 files: upload app + storage transactions
# 2.14 SEK, vision + index worker + clustering 2.41 SEK.
UPLOAD_SEK_PER_PHOTO = 0.0025
PROCESSING_SEK_PER_PHOTO = 0.0030

_GB = 1_000_000_000


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _month_key(value: object) -> str:
    """'YYYY-MM' of an ISO timestamp (or a datetime), '' when unknown."""
    if isinstance(value, datetime):
        return value.strftime('%Y-%m')
    text = str(value or '')
    return text[:7] if len(text) >= 7 and text[4] == '-' else ''


def _size(row: Dict) -> int:
    try:
        return max(0, int(row.get('size') or 0))
    except (TypeError, ValueError):
        return 0


def estimate(rows: Iterable[Dict], *, now: Optional[datetime] = None) -> Dict[str, object]:
    """Price one library's photo rows for the current calendar month.

    Trashed photos still occupy storage until purged, so they count; rows whose
    original is already gone ('deleted') do not. A photo without uploadedAt was
    uploaded before uploads were dated and counts as an earlier month."""
    month = _month_key(now or datetime.now(timezone.utc))
    photos = stored_bytes = uploaded = uploaded_bytes = 0
    for row in rows:
        if str(row.get('processing_state') or '') == 'deleted':
            continue
        size = _size(row)
        photos += 1
        stored_bytes += size
        if _month_key(row.get('uploadedAt')) == month:
            uploaded += 1
            uploaded_bytes += size
    billed_bytes = stored_bytes + photos * DERIVATIVE_BYTES_PER_PHOTO
    # Each part is rounded first, so the shown parts always add up to the shown total.
    storage = round(billed_bytes / _GB * STORAGE_SEK_PER_GB_MONTH, 2)
    upload = round(uploaded * UPLOAD_SEK_PER_PHOTO, 2)
    processing = round(uploaded * PROCESSING_SEK_PER_PHOTO, 2)
    return {
        'month': month,
        'currency': CURRENCY,
        'storage': {'photos': photos, 'originalBytes': stored_bytes, 'billedBytes': billed_bytes, 'cost': storage},
        'upload': {'photos': uploaded, 'bytes': uploaded_bytes, 'cost': upload},
        'processing': {'photos': uploaded, 'cost': processing},
        'total': round(storage + upload + processing, 2),
        'rates': {
            'storagePerGbMonth': STORAGE_SEK_PER_GB_MONTH,
            'derivativeBytesPerPhoto': DERIVATIVE_BYTES_PER_PHOTO,
            'uploadPerPhoto': UPLOAD_SEK_PER_PHOTO,
            'processingPerPhoto': PROCESSING_SEK_PER_PHOTO,
        },
    }
