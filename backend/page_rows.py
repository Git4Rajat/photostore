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
    'userCaptureDate', 'rating', 'likes', 'likedBy', 'tags', 'rotation', 'exifCount', 'faceCount', 'peopleIds', 'livePhotoClip',
    'address', 'locationCity', 'locationRegion', 'locationCountry', 'latitude', 'longitude',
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


def _physical(row: Dict) -> str:
    return str(row.get('anonymousImageId') or '').strip() or str(row.get('RowKey') or '')


def _thumbnail_receipt(partition_key: str, photo_id: str, revision: str, sha256: str) -> str:
    from processing_artifacts import published_name
    return json.dumps({
        'schemaVersion': 1, 'kind': 'thumbnail', 'library': partition_key, 'photoId': photo_id, 'revision': revision,
        'sha256': sha256, 'blob': published_name(partition_key, photo_id, revision, 'thumbnail', sha256),
    }, sort_keys=True, separators=(',', ':'))


def _compact_pointers(row: Dict, out: Dict) -> None:
    """The thumbnail receipt and grid-image record are 0.9 KB of mostly hashes. A tile reads only the blob name
    each one yields, so keep just what rebuilds a record that yields the same name (see ``decode``). A pointer
    that does not rebuild identically (or is invalid, which the summary treats as an error or as absent) stays
    verbatim, so the tile reads exactly as the row does."""
    from processing_artifacts import derivative_blob
    import grid_images
    raw = row.get('thumbnailArtifact')
    if raw:
        try:
            receipt = json.loads(raw)
            rebuilt = _thumbnail_receipt(str(row.get('PartitionKey') or ''), str(row.get('anonymousImageId') or ''),
                                         receipt['revision'], receipt['sha256'])
            same = (derivative_blob(row, 'thumbnail', None) == derivative_blob({**row, 'thumbnailArtifact': rebuilt},
                                                                               'thumbnail', None))
        except Exception:
            same = False
        if same:
            out['_th'] = [receipt['revision'], receipt['sha256']]
        else:
            out['thumbnailArtifact'] = raw
    grid = row.get(grid_images.FIELD)
    if grid:
        served = grid_images.served_blob(row)
        if served:
            out['_gr'] = 1          # the record is exactly {'v': 1, 'blob': grid/<physical>.webp} once served
        # an unserved record reads as absent, so it is left out


def is_settled(row: Dict) -> bool:
    if str(row.get('processing_lease_owner') or '').strip():
        return False
    return all(str(row.get(field) or '').strip().lower() in FINAL_STATUSES for field in STATUS_FIELDS)


def tile_row(row: Dict) -> Dict:
    """The row reduced to what a tile reads."""
    out = {field: row[field] for field in TILE_FIELDS if row.get(field) not in (None, '')}
    _compact_pointers(row, out)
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


# Preset zlib dictionary: the field names and status words every tile row repeats. Changing it changes the stored
# bytes, so it is part of the database schema (search_db.SCHEMA_VERSION).
_ZDICT = (
    '{"anonymousImageId":"","size":"","lastModified":"","uploadDate":"2024-01-01T00:00:00+00:00",'
    '"upload_started_at":"","last_processing_update":"","clientLastModified":"","rating":"0","likes":"0",'
    '"likedBy":"[]","tags":"[\\"\\"]","rotation":"0","exifCount":"","faceCount":"","peopleIds":"[]",'
    '"address":"","locationCity":"","locationRegion":"","locationCountry":"","latitude":"","longitude":"",'
    '"preview_status":"done","thumbnail_status":"done","exif_status":"done","ocr_status":"no_data",'
    '"face_status":"done","ai_vision_status":"done","map_detection_status":"done","processing_state":"",'
    '"exifData":"{\\"Model\\":\\"\\",\\"DateTimeOriginal\\":\\"2024:01:01 00:00:00\\",'
    '\\"OffsetTimeOriginal\\":\\"+01:00\\",\\"ExifImageWidth\\":\\"\\",\\"ExifImageHeight\\":\\"\\",'
    '\\"LensModel\\":\\"\\",\\"FNumber\\":\\"\\",\\"ExposureTime\\":\\"\\",\\"ISO\\":\\"\\",'
    '\\"FocalLength\\":\\"\\",\\"CreateDate\\":\\"\\",\\"ModifyDate\\":\\"\\",'
    '\\"GPS.GPSLatitude\\":\\"\\",\\"GPS.GPSLongitude\\":\\"\\",\\"GPS.LatitudeDecimal\\":\\"\\",'
    '\\"GPS.LongitudeDecimal\\":\\"\\",\\"GPS.GPSLatitudeRef\\":\\"N\\",\\"GPS.GPSLongitudeRef\\":\\"E\\"}",'
    '"processing_metadata":"{\\"client_face\\":{\\"detectionSource\\":\\"\\"},\\"client_thumbnail\\":'
    '{\\"rotationDegrees\\":0}}","tagMetadata":"[{\\"tag\\":\\"\\",\\"source\\":\\"user\\"}]",'
    '"_th":["",""],"_gr":1,"livePhotoClip":"","preDeleteStatuses":"","processing_lease_owner":""}'
).encode('utf-8')


def _compress(raw: bytes) -> bytes:
    compressor = zlib.compressobj(9, zlib.DEFLATED, zlib.MAX_WBITS, 9, zlib.Z_DEFAULT_STRATEGY, _ZDICT)
    return compressor.compress(raw) + compressor.flush()


def _decompress(blob: bytes) -> bytes:
    return zlib.decompressobj(zlib.MAX_WBITS, _ZDICT).decompress(blob)


def encode(row: Dict) -> Optional[bytes]:
    """zlib-compressed JSON stored in ``rows.page_json``, or None when the row must keep being read live.
    (Compressed because the tile rows would otherwise add about 1 KB per photo to a library's database file.)"""
    if not is_settled(row):
        return None
    raw = json.dumps(tile_row(row), ensure_ascii=False, separators=(',', ':'), default=str)
    return _compress(raw.encode('utf-8'))


def decode(blob, partition_key: str, row_key: str) -> Optional[Dict]:
    """The tile row, with the identity fields that are not stored put back. None for a row without one."""
    if not blob:
        return None
    row = json.loads(_decompress(blob).decode('utf-8'))
    row['PartitionKey'], row['RowKey'] = partition_key, row_key
    thumb = row.pop('_th', None)
    if thumb:
        row['thumbnailArtifact'] = _thumbnail_receipt(partition_key, str(row.get('anonymousImageId') or ''), *thumb)
    if row.pop('_gr', None):
        import grid_images
        row[grid_images.FIELD] = json.dumps({'v': grid_images.SCHEMA, 'blob': grid_images.blob_name(_physical(row))},
                                            sort_keys=True, separators=(',', ':'))
    return row
