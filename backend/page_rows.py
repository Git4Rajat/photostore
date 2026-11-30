"""Tile rows: the slice of a photo's metadata row that one gallery tile is built from.

``tile_row(row)`` keeps every field ``app._build_photo_summary`` reads, verbatim, and replaces the three bulky
ones (EXIF, processing breadcrumbs, tag provenance) with the part that is read. The summary built from a tile row
is identical to the summary built from the full row (checked over real rows by ``test_page_rows``), so a page can
come from the library's SQLite file instead of one Table Storage read per tile.

A row is only served from its tile row while it is ``settled``: no processing lease, every processing step in a
final state. Rows still being processed change on every step, so those keep being read live."""
from __future__ import annotations

import json
import zlib
from typing import Dict, Optional

TILE_FIELDS = (
    'anonymousImageId', 'processing_state', 'preDeleteStatuses',
    'size', 'lastModified', 'uploadDate', 'upload_started_at', 'last_processing_update', 'clientLastModified',
    'rating', 'likes', 'likedBy', 'tags', 'rotation', 'exifCount', 'faceCount', 'peopleIds', 'livePhotoClip',
    'address', 'locationCity', 'locationRegion', 'locationCountry', 'latitude', 'longitude',
    'thumbnailArtifact', 'gridImage',
    'preview_status', 'thumbnail_status', 'exif_status', 'ocr_status', 'face_status', 'ai_vision_status',
    'map_detection_status', 'processing_lease_owner', 'processing_lease_expires_at',
)
STATUS_FIELDS = (
    'preview_status', 'thumbnail_status', 'exif_status', 'ocr_status', 'face_status', 'ai_vision_status',
    'map_detection_status',
)
FINAL_STATUSES = frozenset({'done', 'failed', 'no_data', 'unrecoverable', 'unsupported', 'skipped', 'deleted'})
# processing_metadata sections the tile reads, and the keys of each: thumbnail rotation, face source and the
# per-step reasons (see app._processing_step_reasons).
PROCESSING_SECTIONS = {
    'client_face': ('detectionSource', 'source', 'faceFailureStage', 'filteredReason', 'noDetectionReason',
                    'deferredReason'),
    'client_thumbnail': ('rotationDegrees',),
    'client_exif': ('errorCode',), 'server_exif': ('errorCode',), 'client_ocr': ('errorCode',),
    'client_ai_vision_rejected': ('reason',), 'client_map_detection': ('errorCode',), 'server_geo': ('errorCode',),
    'client_thumbnail_rejected': ('reason',), 'client_preview_rejected': ('reason',),
}
PROTECTED_TAG_SOURCES = {'user', 'stored'}
# EXIF keys read by exif_summary, the resolution, the GPS fallback and the capture date (with its UTC offsets).
_EXIF_TILE_KEYS = frozenset({
    'Model', 'LensModel', 'LensID', 'Lens', 'DateTimeOriginal', 'CreateDate', 'DateTime', 'ModifyDate', 'FNumber',
    'ExposureTime', 'ShutterSpeed', 'ISOSpeedRatings', 'PhotographicSensitivity', 'ISO', 'FocalLength',
    'FocalLengthIn35mmFormat', 'ExifImageWidth', 'PixelXDimension', 'ImageWidth', 'ExifImageHeight',
    'PixelYDimension', 'ImageLength', 'GPS.LatitudeDecimal', 'GPS.LongitudeDecimal', 'GPS.GPSLatitude',
    'GPSLatitude', 'GPS.Latitude', 'GPS.GPSLongitude', 'GPSLongitude', 'GPS.Longitude', 'GPS.GPSLatitudeRef',
    'GPSLatitudeRef', 'GPS.GPSLongitudeRef', 'GPSLongitudeRef', 'CreationDate', 'MediaCreateDate', 'TrackCreateDate',
})


def slim_exif(raw) -> Optional[str]:
    """The stored EXIF JSON reduced to the keys a tile reads (None when none of them are present)."""
    from ordering_utils import _EXIF_OFFSET_KEYS
    keys = _EXIF_TILE_KEYS.union(*_EXIF_OFFSET_KEYS.values())
    parsed = _loads(raw, {})
    if not isinstance(parsed, dict):
        return None
    kept = {key: parsed[key] for key in keys if key in parsed}
    return json.dumps(kept, ensure_ascii=False, separators=(',', ':')) if kept else None


def _loads(raw, default):
    try:
        value = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    except (TypeError, ValueError):
        return default
    return value if value is not None else default


def _slim_processing(raw) -> Optional[str]:
    parsed = _loads(raw, {})
    if not isinstance(parsed, dict):
        return None
    kept = {}
    for section, keys in PROCESSING_SECTIONS.items():
        value = parsed.get(section)
        if isinstance(value, dict):
            kept[section] = {key: value[key] for key in keys if key in value}
    return json.dumps(kept, ensure_ascii=False, separators=(',', ':')) if kept else None


def _slim_tag_metadata(raw) -> Optional[str]:
    parsed = _loads(raw, [])
    if not isinstance(parsed, list):
        return None
    kept = [item for item in parsed
            if isinstance(item, dict) and str(item.get('source') or '').strip() in PROTECTED_TAG_SOURCES
            and (item.get('tag') or item.get('label'))]
    kept = [{key: item[key] for key in ('tag', 'label', 'source') if key in item} for item in kept]
    return json.dumps(kept, ensure_ascii=False, separators=(',', ':')) if kept else None


def is_settled(row: Dict) -> bool:
    if str(row.get('processing_lease_owner') or '').strip():
        return False
    return all(str(row.get(field) or '').strip().lower() in FINAL_STATUSES for field in STATUS_FIELDS)


def tile_row(row: Dict) -> Dict:
    """The row reduced to what a tile reads."""
    out = {field: row[field] for field in TILE_FIELDS if row.get(field) not in (None, '')}
    exif = slim_exif(row.get('exifData'))
    if exif:
        out['exifData'] = exif
    processing = _slim_processing(row.get('processing_metadata'))
    if processing:
        out['processing_metadata'] = processing
    tag_metadata = _slim_tag_metadata(row.get('tagMetadata'))
    if tag_metadata:
        out['tagMetadata'] = tag_metadata
    return out


def encode(row: Dict) -> Optional[bytes]:
    """zlib-compressed JSON stored in ``rows.page_json``, or None when the row must keep being read live.
    (Compressed because the tile rows would otherwise add about 1 KB per photo to a library's database file.)"""
    if not is_settled(row):
        return None
    raw = json.dumps(tile_row(row), ensure_ascii=False, separators=(',', ':'), default=str)
    return zlib.compress(raw.encode('utf-8'), 6)


def decode(blob, partition_key: str, row_key: str) -> Optional[Dict]:
    """The tile row, with the identity fields that are not stored put back. None for a row without one."""
    if not blob:
        return None
    row = json.loads(zlib.decompress(blob).decode('utf-8'))
    row['PartitionKey'], row['RowKey'] = partition_key, row_key
    return row
