import contextlib
import copy
import contextvars
import gzip
import io
import hashlib
import hmac
import json
import math
import logging
import os
import re
import uuid
import base64
import shutil
import sys
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import BinaryIO, Callable, Dict, List, Optional, Sequence, Set, Tuple, Union

import numpy as np
from azure.core import MatchConditions
from azure.core.exceptions import ResourceExistsError, ResourceNotFoundError, ResourceModifiedError
from azure.data.tables import EdmType, EntityProperty, TableEntity, UpdateMode
from azure.storage.blob import ContentSettings as BlobContentSettings
from werkzeug.utils import secure_filename
from upload_diagnostics import timed_call, upload_phase
from catalog_metadata import CATALOG_ADMISSION_FIELDS, is_live_photo_clip, is_upload_reservation_only

# This module otherwise swallows failures silently (`except Exception: pass`)
# because they happen inside a request a caller will retry or already
# handles the None/fallback case for. The one exception is
# _rebuild_lexical_index_in_background below: it runs on a detached daemon
# thread with no request/caller to report to, so a failure there would
# otherwise be invisible forever. Root logger is configured by app.py
# (logging.basicConfig) before this module's functions ever run.
_LOGGER = logging.getLogger(__name__)

from image_utils import (
    convert_image_to_jpeg,
    compute_file_hash,
    create_thumbnail_data,
    create_video_thumbnail_data,
    crop_face_thumbnail,
    extract_raw_preview_bytes,
    is_video_file,
    RAW_EXTENSIONS_CINEMA,
    RAW_EXTENSIONS_RAWPY,
    RAW_EXTENSIONS_TIFF_CONTAINER,
)
from exif_utils import extract_exif_from_bytes, extract_gps_decimal_from_exif
from ordering_utils import capture_iso, metadata_capture_datetime, metadata_capture_source, parse_iso_date
from search_utils import AI_TAG_MIN_CONFIDENCE, MAX_TAGS_STORED, PERSON_SCORE_THRESHOLD, build_semantic_layers, build_semantic_text, curate_tag_records, effective_tags, is_sensitive_auto_tag_label, normalize_tags, visible_tags
import album_store
import share_snapshot
import index_files
import table_scan
import maps_utils
import perf_instrumentation
import processing_diagnostics
import index_merge_diagnostics
import processing_metrics
import vision_utils

CLIENT_PROCESSING_SCHEMA_VERSION = 2
CLIENT_PROCESSING_MAX_EXIF_KEYS = 200
CLIENT_PROCESSING_MAX_EXIF_VALUE_LENGTH = 512
CLIENT_PROCESSING_MAX_AI_TAGS = 400
CLIENT_PROCESSING_MAX_AI_TEXT_LENGTH = 2048
# Browser-computed CLIP image embedding (Xenova/clip-vit-base-patch32, i.e.
# openai/clip-vit-base-patch32 exported to ONNX). Must match vision_utils'
# server-side text embedding model/checkpoint so image and text vectors are
# comparable by cosine similarity.
PHOTO_EMBEDDING_MODEL_VERSION = 'clip-vit-base-patch32:openai:browser-v1'
PHOTO_EMBEDDING_DIMENSION = 512

# Narrow field set sufficient for gallery/timeline/filter display (rating,
# tags, location, status badges, ...) -- deliberately excludes large fields
# only search needs (ocrText, tagMetadata, weakTags, objects, faces,
# processing_metadata) or that live in their own table now (photoEmbedding,
# semanticEmbedding). Canonical definition lives here so both the raw-scan
# fallback (app.py's _query_metadata_rows_for_user) and the "listing" search
# index projection (_build_user_lexical_index_snapshot's sibling below) stay
# in lockstep -- see PHOTO_LIST_SELECT_FIELDS's original comment in app.py for
# the live-measured cost this was added to fix.
PHOTO_LIST_SELECT_FIELDS = [
    'PartitionKey', 'RowKey',
    'size', 'uploadedAt', 'lastModified', 'exifData', 'likedBy', 'processing_metadata',
    'rating', 'likes', 'tags', 'rotation',
    'latitude', 'longitude', 'address', 'locationCity', 'locationCountry',
    'exifCount', 'faceCount', 'peopleIds',
    'preview_status', 'thumbnail_status', 'exif_status', 'ocr_status',
    'face_status', 'ai_vision_status', 'map_detection_status',
    'processing_lease_owner', 'processing_lease_expires_at',
    'anonymousImageId', 'thumbnailArtifact', 'previewArtifact', 'processing_state', 'deletedAt',
    'uploadDate', 'upload_started_at', 'last_processing_update', 'clientLastModified', 'userCaptureDate',
]
# Off by default: encoding each photo's text description costs about 126 ms per photo in Vision.
SEMANTIC_TEXT_EMBEDDING_ENABLED = os.getenv('SEMANTIC_TEXT_EMBEDDING_ENABLED', 'false').lower() in ('1', 'true', 'yes')
SUSPICIOUS_FACE_CONFIDENCE = float(os.getenv('SUSPICIOUS_FACE_CONFIDENCE', '0.60'))
FACE_MIN_STORE_CONFIDENCE = float(os.getenv('FACE_MIN_STORE_CONFIDENCE', '0.24'))
FACE_LOW_CONFIDENCE_REJECT_BELOW = float(os.getenv('FACE_LOW_CONFIDENCE_REJECT_BELOW', '0.32'))
# Face-detection failure stages that mean "a model wasn't ready yet" (cold-cache
# load timeout / model still downloading) rather than a genuine failure. These
# are left retryable ('pending') so the automatic pipeline re-runs them once the
# YOLO/ArcFace models are warm, instead of surfacing a hard 'failed'.
_TRANSIENT_FACE_FAILURE_STAGES = {
    'timeout',
    'model_load_failed',
    'embedding_model_load_failed',
    'face_api_load_failed',
}
FACE_LOW_CONFIDENCE_MAX_AREA_RATIO = float(os.getenv('FACE_LOW_CONFIDENCE_MAX_AREA_RATIO', '0.08'))
FACE_LOW_CONFIDENCE_MAX_SIDE_RATIO = float(os.getenv('FACE_LOW_CONFIDENCE_MAX_SIDE_RATIO', '0.42'))
CLIENT_PROCESSING_ALLOWED_STEPS = {'preview', 'thumbnail', 'exif', 'ocr', 'ai_vision', 'map_detection', 'face'}
CLIENT_PROCESSING_ALLOWED_STATUSES = {'done', 'skipped', 'failed', 'timeout', 'unsupported'}


def row_after_write(row, response):
    """The row we just wrote, carrying the ETag that write produced.

    Table Storage returns the new ETag with every successful write. Handing it to the next
    read-modify-write on the same row (see ``initial_entity`` on ``app._update_metadata_entity_fields``)
    saves that write's read; a change made by anyone else in between still fails the conditional write
    and the writer re-reads. Without an ETag in the response (a client that does not return one) the
    row is returned unchanged and the next writer reads as before."""
    try:
        etag = response['etag']
    except Exception:
        return row
    if not etag:
        return row
    fresh = TableEntity(row)
    fresh._metadata = {'etag': etag, 'timestamp': None}
    return fresh


def _safe_json_load(value, default=None):
    """Best-effort JSON parse: returns ``default`` (a fresh ``{}`` when
    ``default`` is omitted) instead of raising for missing, empty, or
    malformed JSON payloads read back from table/blob storage. Centralizes
    the ``try: json.loads(x) except Exception: x = {}`` pattern that used to
    be repeated at every metadata/table read site."""
    if not value:
        return {} if default is None else default
    try:
        return json.loads(value)
    except Exception:
        return {} if default is None else default


def _safe_get_entity(table_client, partition_key: str, row_key: str, default=None):
    """Best-effort single-entity fetch: returns ``default`` instead of raising
    when the row is missing or the table call otherwise fails. Centralizes the
    ``try: table.get_entity(...) except Exception: <default>`` pattern used at
    read sites where a missing row is an expected, non-error outcome."""
    if table_client is None:
        return default
    try:
        return table_client.get_entity(partition_key=partition_key, row_key=row_key)
    except Exception:
        return default
BROWSER_PROCESSING_STEPS = ('preview', 'thumbnail', 'exif', 'ocr', 'ai_vision', 'map_detection', 'face')
# Mirrors app.py's BROWSER_PROCESSING_TERMINAL_STATUSES (duplicated, not
# imported -- app.py imports from this module, not the reverse). Deliberately
# includes 'no_data': that's the normal terminal outcome for e.g. a
# GPS-less photo's map_detection step or a text-less photo's ocr step, not a
# failure -- excluding it here would mean most real photos' processing_complete
# below never flips true.
_PROCESSING_STEP_TERMINAL_STATUSES = {'done', 'no_data', 'deleted', 'skipped', 'unsupported', 'failed', 'timeout', 'unrecoverable'}


def _photo_processing_complete(entity: Dict) -> bool:
    """True once every BROWSER_PROCESSING_STEPS status field on this
    (already-read) row has reached a terminal state. Callers stamp the
    result into a persisted `processing_complete` column right before their
    own write, so a downstream full-partition scan (e.g. the lexical index
    rebuild) can filter server-side on one boolean column instead of
    re-deriving this from 7 separate fields for every row on every rebuild --
    see _build_user_lexical_index_snapshot."""
    for step in BROWSER_PROCESSING_STEPS:
        status = str(entity.get(f'{step}_status') or '').strip().lower()
        if status not in _PROCESSING_STEP_TERMINAL_STATUSES:
            return False
    return True
HEIF_EXTENSIONS = {'heic', 'heif', 'hif'}
CLIENT_PROCESSING_ALLOWED_REASONS = {
    'done',
    'offline',
    'poor_network',
    'save_data_enabled',
    'unsupported_runtime',
    'model_download_timeout',
    'model_load_failed',
    'model_unavailable',
    'model_budget_exceeded',
    'file_too_large',
    'image_too_large',
    'memory_budget',
    'inference_timeout',
    'finalize_grace_expired',
    'background_throttled',
    'upstream_incomplete',
    'sas_expired_or_upload_retry',
    'user_cancelled',
    'raw_preview_missing',
    'raw_preview_invalid',
    'raw_container_unsupported',
    'raw_orientation_unknown',
    'raw_exif_only',
    'video_unsupported',
    'unknown_error',
}
CLIENT_PROCESSING_ALLOWED_SOURCE_KINDS = {
    'original',
    'raw_embedded_jpeg',
    'raw_converted_jpeg',
    'backend_converted_jpeg',
    'raw_exif_only',
    'unsupported',
    'browser_shrunk',
}
CLIENT_PROCESSING_ALLOWED_MODEL_AVAILABILITY = {
    'available',
    'cached',
    'downloaded',
    'unavailable',
    'skipped',
}
CLIENT_PROCESSING_ALLOWED_MODEL_CACHE_STATUS = {
    'hit',
    'miss',
    'downloaded',
    'failed',
}
LOCAL_VISION_FALLBACK_MODEL = 'photostore-local-vision-fallback'
LOCAL_VISION_FALLBACK_TAXONOMY_VERSION = 'photostore-local-vision-v1'
LOCAL_VISION_FALLBACK_RUNTIME = 'browser-worker/local-vision-heuristics'
AI_VISION_RETRYABLE_REASONS = {
    'model_download_timeout',
    'model_load_failed',
    'model_unavailable',
    'model_budget_exceeded',
    'inference_timeout',
    'raw_container_unsupported',
    'raw_preview_invalid',
    'raw_preview_missing',
    'upstream_incomplete',
}

_METADATA_UPDATE_MAX_RETRIES = 5
_METADATA_UPDATE_RETRY_BASE_SECONDS = 0.05


class _KeyedLockRegistry:
    """On-demand, never-evicted per-key lock registry (one threading.Lock per
    key, created lazily). Mirrors app.py's _UserScanCache._lock_for so an
    expensive per-user rebuild can be coalesced across concurrent callers
    instead of each one redoing the same work -- a gap the vector index below
    still has (its rebuild path has no per-user lock at all); new per-user
    caches in this module should use this instead of leaving that gap open.

    Protects against orphaned locks from dead daemon threads by tracking
    lock acquisition timestamps and force-releasing locks older than
    MAX_LOCK_AGE_SECONDS (indicating the holder crashed mid-operation)."""

    MAX_LOCK_AGE_SECONDS = 3600  # 1 hour: if a rebuild takes longer, it's stuck

    def __init__(self) -> None:
        self._locks: Dict[str, threading.Lock] = {}
        self._lock_acquired_at: Dict[str, float] = {}  # timestamp when lock was acquired
        self._guard = threading.Lock()

    def lock_for(self, key: str) -> threading.Lock:
        with self._guard:
            lock = self._locks.get(key)
            acquired_at = self._lock_acquired_at.get(key)

            # Force-release stuck locks (thread died while holding). A dead
            # thread never calls .release(), so the only way to actually free
            # this up is to discard the Lock object itself and hand out a
            # fresh, unlocked one -- clearing just the timestamp leaves the
            # real lock permanently un-acquirable.
            if lock is not None and acquired_at is not None:
                age_seconds = time.monotonic() - acquired_at
                if age_seconds > self.MAX_LOCK_AGE_SECONDS:
                    _LOGGER.warning(
                        'Releasing stuck lock for %s (held for %.0f seconds); '
                        'likely orphaned from dead rebuild thread',
                        key, age_seconds
                    )
                    self._lock_acquired_at.pop(key, None)
                    lock = None

            if lock is None:
                lock = threading.Lock()
                self._locks[key] = lock
            return lock

    def mark_acquired(self, key: str) -> None:
        """Called after successfully acquiring a lock, to timestamp it."""
        with self._guard:
            self._lock_acquired_at[key] = time.monotonic()

    def mark_released(self, key: str) -> None:
        """Called after releasing a lock, to clear the timestamp."""
        with self._guard:
            self._lock_acquired_at.pop(key, None)

    @contextlib.contextmanager
    def acquire_and_track(self, key: str):
        """Context manager: acquire lock, track timestamp, auto-release on exit.
        Yields True if lock was acquired, False if already held by another thread."""
        lock = self.lock_for(key)
        acquired = lock.acquire(blocking=False)
        if acquired:
            self.mark_acquired(key)
        try:
            yield acquired
        finally:
            if acquired:
                self.mark_released(key)
                lock.release()


_VECTOR_INDEX_CACHE_LOCK = threading.RLock()

# --- Bounded per-library index caches ---------------------------------------------------
# Every index kind used to keep its finished rows in an unbounded module-level dict
# keyed by library: one library's vector index is ~266MB, a sort/access index
# ~70MB, and nothing ever evicted them -- so a worker building for many libraries
# (or a replica serving many) only ever grew until the OOM killer. These keep at most
# INDEX_CACHE_MAX_ENTRIES libraries per kind (oldest evicted). Processes that BUILD
# indexes but never serve them keep none of the serve-only kinds.
INDEX_CACHE_MAX_ENTRIES = int(os.getenv('INDEX_CACHE_MAX_ENTRIES', '2'))
from index_ownership import configured_build_roles, catalog_publisher, model_tag_publisher

_BUILD_ROLE_NAMES = configured_build_roles()
_IS_BUILD_ROLE = os.getenv('APP_ROLE', 'core').strip().lower() in _BUILD_ROLE_NAMES


class _BoundedCache(dict):
    """dict with a size cap: inserting beyond ``max_entries`` evicts the oldest
    entry. max_entries=0 stores nothing. (Locking stays with each cache's lock.)"""

    def __init__(self, max_entries: int) -> None:
        super().__init__()
        self.max_entries = max(0, int(max_entries))

    def __setitem__(self, key, value) -> None:
        if self.max_entries == 0:
            return
        if key in self:
            super().__delitem__(key)
        super().__setitem__(key, value)
        while len(self) > self.max_entries:
            super().__delitem__(next(iter(self)))


def _serve_only_cache() -> '_BoundedCache':
    return _BoundedCache(0 if _IS_BUILD_ROLE else INDEX_CACHE_MAX_ENTRIES)


_VECTOR_INDEX_CACHE: Dict[str, Dict[str, object]] = _BoundedCache(1)   # ~266MB per library at 130k photos

_PEOPLE_EMBEDDING_INDEX_CACHE_LOCK = threading.RLock()
_PEOPLE_EMBEDDING_INDEX_CACHE: Dict[str, Dict[str, object]] = _BoundedCache(1)
_PEOPLE_EMBEDDING_INDEX_REBUILD_LOCKS = _KeyedLockRegistry()
_VECTOR_INDEX_RELEVANT_FIELDS = {
    'address',
    'aiPersonLabel',
    'aiPersonScore',
    'caption',
    'faceCount',
    'faces',
    'locationCity',
    'locationCountry',
    'locationRegion',
    'objects',
    'ocrText',
    'peopleIds',
    'processing_metadata',
    'semanticEmbedding',
    'semanticEmbeddingVersion',
    'semanticLayers',
    'photoEmbedding',
    'photoEmbeddingVersion',
    'semanticText',
    'backgroundTags',
    'subjectTags',
    'tags',
    'tagBuckets',
    'tagMetadata',
    'weakTags',
}
# Gallery ordering and tile fields. Search-relevant writes already dirty sort
# through touch_user_search_indexes_state; tile-only edits need only this index.
_SORT_INDEX_RELEVANT_FIELDS = {
    'rating', 'likes', 'likedBy', 'rotation', 'tags', 'peopleIds',
    'processing_metadata', 'processing_state', 'anonymousImageId',
    'preview_status', 'thumbnail_status', 'thumbnailArtifact', 'previewArtifact', 'exif_status', 'ocr_status',
    'face_status', 'ai_vision_status', 'map_detection_status',
    'exifData', 'clientLastModified', 'userCaptureDate', 'uploadDate', 'tagMetadata',
    'address', 'locationCity', 'locationCountry', 'locationRegion',
    'livePhotoOf', 'livePhotoClip',
}

_CTX: Dict[str, object] = {}

# Image name anonymization: caches mapping of library_id + anonymous_id -> original_filename
# and the reverse (original_filename -> anonymous_id) so both the download path
# (blob id -> real name) and the SAS/direct-URL path (real name -> physical blob)
# resolve in O(1) once the library's mappings are warm.
_ANONYMOUS_IMAGE_CACHE_LOCK = threading.RLock()
_ANONYMOUS_IMAGE_CACHE: Dict[str, Dict[str, str]] = {}  # {library_id: {anonymous_id: original_filename}}
_ANONYMOUS_IMAGE_REVERSE_CACHE: Dict[str, Dict[str, str]] = {}  # {library_id: {'kind:original_filename': anonymous_id}}


def _reverse_cache_key(kind: str, original_filename: str) -> str:
    return f'{kind}:{original_filename}'


def _cache_image_name(library_id: str, anonymous_id: str, original_filename: str, kind: str = 'image') -> None:
    """Populate both the forward and reverse in-memory caches for one mapping."""
    if not library_id or not anonymous_id:
        return
    with _ANONYMOUS_IMAGE_CACHE_LOCK:
        _ANONYMOUS_IMAGE_CACHE.setdefault(library_id, {})[anonymous_id] = original_filename
        if original_filename:
            _ANONYMOUS_IMAGE_REVERSE_CACHE.setdefault(library_id, {})[_reverse_cache_key(kind, original_filename)] = anonymous_id



# --- Where index builds may run ------------------------------------------------------
# Index builds scan whole partitions and hold embeddings; one OOM-crash-looped the
# 1Gi `archive` replica (and would any serving process). Only configured build
# roles may run them: only index-worker. Vision has a separate model-owned tag
# artifact exception. Other processes request work instead of publishing.
_INDEX_BUILD_ROLES = _BUILD_ROLE_NAMES.copy()
_ROLE_MAY_BUILD_INDEXES = os.getenv('APP_ROLE', 'core').strip().lower() in _INDEX_BUILD_ROLES
INDEX_BUILD_REQUEST_HOOK: Optional[Callable[..., object]] = None


def index_build_allowed() -> bool:
    return _ROLE_MAY_BUILD_INDEXES


def request_index_build(user_id: str, kind: Optional[str] = None) -> None:
    """Ask for the affected index, not a full-library build on a stale read."""
    hook = INDEX_BUILD_REQUEST_HOOK
    if hook is None or not user_id:
        return
    try:
        if kind is None:
            hook(str(user_id))
        else:
            hook(str(user_id), kind=kind)
    except Exception:
        _LOGGER.warning('Index build request failed for user %s', user_id, exc_info=True)


def _builds_only_where_allowed(fn):
    """Decorator for the `_rebuild_*_in_background(key, manifest)` kickers: in a
    serving process they become "request a worker build" instead."""
    import functools

    @functools.wraps(fn)
    def wrapper(key, *args, **kwargs):
        if not index_build_allowed():
            kind = fn.__name__.removeprefix('_rebuild_').removesuffix('_index_in_background')
            request_index_build(key, kind=kind)
            return None
        return fn(key, *args, **kwargs)
    return wrapper

@dataclass
class VectorIndexSnapshot:
    user_id: str
    source_version: str
    embedding_version: str
    updated_at: str
    row_keys: List[str]
    embeddings: np.ndarray


@dataclass
class LexicalIndexSnapshot:
    user_id: str
    source_version: str
    schema_version: str
    updated_at: str
    rows: List[Dict[str, object]]


@dataclass
class PeopleEmbeddingIndexSnapshot:
    """Durable counterpart to app.py's in-process _load_people_embedding_index/
    _people_embedding_index_cache -- a person-level rep-embedding index for
    worker's clustering matcher (_best_two_person_matches), not to be
    confused with VectorIndexSnapshot (photo-level, search) or
    LexicalIndexSnapshot-via-touch_user_people_index_state (the People-page
    listing index, names/cover photos, no embeddings at all)."""
    user_id: str
    source_version: str
    embedding_version: str
    updated_at: str
    person_ids: List[str]
    embeddings: np.ndarray
    # Aligned by index with person_ids/embeddings. {'name': str, 'faceIds':
    # List[str]} per person -- deliberately NOT confirmedFaceCount, which
    # needs a face-summary scan to compute; the consumer (app.py) recomputes
    # that cheaply from whatever face-summary cache it already has warm,
    # rather than duplicating that scan here.
    people_meta: List[Dict[str, object]]


@dataclass
class TagEmbeddingIndexSnapshot:
    user_id: str
    source_version: str
    embedding_version: str
    updated_at: str
    tags: List[str]
    embeddings: np.ndarray


def _escape_odata(value: str) -> str:
    return str(value).replace("'", "''")


def configure_storage(
    *,
    metadata_table_client,
    face_table_client=None,
    person_table_client=None,
    albums_table_client=None,
    blob_service_client=None,
    blob_image_container: Optional[str] = None,
    blob_thumbnail_container: Optional[str] = None,
    blob_cover_container: Optional[str] = None,
    blob_vector_index_container: Optional[str] = None,
    blob_lexical_index_container: Optional[str] = None,
    blob_people_embedding_index_container: Optional[str] = None,
    blob_tag_embedding_index_container: Optional[str] = None,
    image_names_table_client=None,
    hash_index_table_client=None,
    filename_owners_table_client=None,
    embeddings_table_client=None,
    face_embeddings_table_client=None,
    face_by_filename_table_client=None,
    person_members_table_client=None,
    search_index_dirty_table_client=None,
    queue_map_on_upload: bool = False,
    face_summary_lookup=None,
    face_summary_cache_writer=None,
    source_completion_delivery=None,
    source_artifact_receipt_capture=None,
    source_policy_check=None,
    wave_owned=None,
) -> None:
    _CTX['metadata_table_client'] = metadata_table_client
    _CTX['source_policy_check'] = source_policy_check
    _CTX['wave_owned'] = wave_owned
    import processing_fence
    processing_fence.POLICY_CHECK = source_policy_check
    _CTX['face_table_client'] = face_table_client
    _CTX['person_table_client'] = person_table_client
    _CTX['albums_table_client'] = albums_table_client
    _CTX['blob_service_client'] = blob_service_client
    _CTX['blob_image_container'] = (blob_image_container or '').strip()
    _CTX['blob_thumbnail_container'] = (blob_thumbnail_container or '').strip()
    _CTX['blob_cover_container'] = (blob_cover_container or '').strip()
    _CTX['blob_vector_index_container'] = (blob_vector_index_container or '').strip()
    _CTX['blob_lexical_index_container'] = (blob_lexical_index_container or '').strip()
    _CTX['blob_people_embedding_index_container'] = (blob_people_embedding_index_container or '').strip()
    _CTX['blob_tag_embedding_index_container'] = (blob_tag_embedding_index_container or '').strip()
    _CTX['image_names_table_client'] = image_names_table_client
    _CTX['hash_index_table_client'] = hash_index_table_client
    _CTX['filename_owners_table_client'] = filename_owners_table_client
    _CTX['embeddings_table_client'] = embeddings_table_client
    _CTX['face_embeddings_table_client'] = face_embeddings_table_client
    _CTX['face_by_filename_table_client'] = face_by_filename_table_client
    _CTX['person_members_table_client'] = person_members_table_client
    _CTX['search_index_dirty_table_client'] = search_index_dirty_table_client
    _CTX['queue_map_on_upload'] = bool(queue_map_on_upload)
    # Retained for caller compatibility. Face ingestion deliberately does not
    # read or republish whole-user summaries; writes invalidate via the client.
    _CTX['face_summary_lookup'] = face_summary_lookup
    _CTX['face_summary_cache_writer'] = face_summary_cache_writer
    _CTX['source_completion_delivery'] = source_completion_delivery
    _CTX['source_artifact_receipt_capture'] = source_artifact_receipt_capture


def _require_context() -> None:
    required = [
        'metadata_table_client',
        'blob_service_client',
    ]
    missing = [key for key in required if key not in _CTX]
    if missing:
        raise RuntimeError(f'storage_utils is not configured. Missing: {", ".join(missing)}')


def _generate_anonymous_id() -> str:
    return str(uuid.uuid4())


def _blob_tag_secret() -> bytes:
    # Must be identical on every replica, so only the explicitly configured
    # secret counts (app.py falls back to a random per-process value).
    return os.getenv('SESSION_SECRET', '').strip().encode('utf-8')


def _blob_name_tag(library_id: str, head: str) -> str:
    return hmac.new(_blob_tag_secret(), f'blob:{library_id}:{head}'.encode('utf-8'), hashlib.sha256).hexdigest()[:12]


def generate_library_blob_name(library_id: str) -> str:
    """UUID-shaped blob name whose last 12 hex chars are an HMAC bound to the library.

    Lets /finalize prove a client-echoed blobName was reserved for the calling
    library without a lookup (the echo exists because many same-named files share
    one metadata row). Falls back to a plain uuid4 when no secret is configured.
    """
    if not _blob_tag_secret():
        return _generate_anonymous_id()
    head = uuid.uuid4().hex[:20]
    raw = head + _blob_name_tag(library_id, head)
    return f'{raw[:8]}-{raw[8:12]}-{raw[12:16]}-{raw[16:20]}-{raw[20:]}'


def blob_name_belongs_to_library(library_id: str, blob_name: str) -> bool:
    if not _blob_tag_secret():
        return True  # tagging not configured: legacy behaviour
    raw = str(blob_name or '').replace('-', '').lower()
    if len(raw) != 32:
        return False
    return hmac.compare_digest(raw[20:], _blob_name_tag(library_id, raw[:20]))


def _store_image_name_mapping(
    library_id: str,
    original_filename: str,
    kind: str,
    blob_container: str,
    anonymous_id: Optional[str] = None,
) -> Optional[str]:
    image_names_table_client = _CTX.get('image_names_table_client')
    if image_names_table_client is None:
        return None

    try:
        # Use the caller-supplied id (the UUID the blob was actually uploaded under
        # at /upload/init) when given, so the mapping matches the real blob name;
        # only mint a fresh id when none was provided.
        anonymous_id = str(anonymous_id or '').strip() or _generate_anonymous_id()
        ext = _filename_extension(original_filename)
        entity = {
            'PartitionKey': library_id,
            'RowKey': anonymous_id,
            'original_filename': original_filename,
            'original_extension': ext,
            'kind': kind,
            'blob_container': blob_container,
            'created_at': datetime.now(timezone.utc).isoformat(),
        }
        image_names_table_client.upsert_entity(entity)
        _cache_image_name(library_id, anonymous_id, original_filename, kind)
        return anonymous_id
    except Exception:
        return None


def _get_anonymous_id_for_filename(
    library_id: str,
    original_filename: str,
    kind: str,
) -> Optional[str]:
    """Look up existing anonymous ID for a file (reverse cache first, then table)."""
    if not library_id or not original_filename:
        return None

    with _ANONYMOUS_IMAGE_CACHE_LOCK:
        reverse = _ANONYMOUS_IMAGE_REVERSE_CACHE.get(library_id)
        if reverse is not None:
            cached = reverse.get(_reverse_cache_key(kind, original_filename))
            if cached:
                return cached

    image_names_table_client = _CTX.get('image_names_table_client')
    if image_names_table_client is None:
        return None

    try:
        query = f"PartitionKey eq '{_escape_odata(library_id)}' and original_filename eq '{_escape_odata(original_filename)}' and kind eq '{_escape_odata(kind)}'"
        results = list(image_names_table_client.query_entities(query))
        if results:
            anonymous_id = str(results[0].get('RowKey') or '').strip()
            if anonymous_id:
                _cache_image_name(library_id, anonymous_id, original_filename, kind)
                return anonymous_id
    except Exception:
        pass

    return None


def _get_original_filename(library_id: str, anonymous_id: str) -> Optional[str]:
    """Look up original filename from anonymous ID, with caching."""
    if not library_id or not anonymous_id:
        return None

    with _ANONYMOUS_IMAGE_CACHE_LOCK:
        if library_id in _ANONYMOUS_IMAGE_CACHE:
            cached = _ANONYMOUS_IMAGE_CACHE[library_id].get(anonymous_id)
            if cached:
                return cached

    image_names_table_client = _CTX.get('image_names_table_client')
    if image_names_table_client is None:
        return None

    entity = _safe_get_entity(image_names_table_client, library_id, anonymous_id)
    if entity:
        original = str(entity.get('original_filename') or '').strip()
        kind = str(entity.get('kind') or 'image').strip() or 'image'
        _cache_image_name(library_id, anonymous_id, original, kind)
        return original if original else None

    return None


def resolve_physical_blob_name(library_id: str, original_filename: str, kind: str = 'image') -> str:
    """Resolve the physical blob name for a real filename: the anonymous UUID when
    the file was anonymized, else the original filename (pre-anonymization photos).

    Used by the SAS/direct-URL paths that only hold the original filename (e.g.
    People-page face thumbnails), where the metadata row isn't already in hand.
    Resolution is O(1) once the library's mappings are warm in the reverse cache."""
    if not library_id or not original_filename:
        return original_filename
    anonymous_id = _get_anonymous_id_for_filename(library_id, original_filename, kind)
    return anonymous_id or original_filename


def original_filename_for_anonymous_id(library_id: str, anonymous_id: str) -> Optional[str]:
    """Reverse of resolve_physical_blob_name: whichever real filename currently
    owns this anonymous blob id (stamped into the name-mapping table at
    finalize), or None if nothing currently claims it.

    Used to tell a genuinely orphaned blob reservation apart from a stale
    pre-rename metadata row whose blob was since claimed by a *different*,
    successfully finalized filename (see _resolve_filename_for_upload) --
    deleting the blob by UUID in the latter case would silently break that
    other, live row.
    """
    if not library_id or not anonymous_id:
        return None
    return _get_original_filename(library_id, anonymous_id)


def load_image_names_cache(library_id: str) -> None:
    """Load all image name mappings for a library into memory cache."""
    image_names_table_client = _CTX.get('image_names_table_client')
    if image_names_table_client is None:
        return

    try:
        query = f"PartitionKey eq '{_escape_odata(library_id)}'"
        results = list(image_names_table_client.query_entities(query))
        for entity in results:
            anonymous_id = str(entity.get('RowKey') or '').strip()
            original = str(entity.get('original_filename') or '').strip()
            kind = str(entity.get('kind') or 'image').strip() or 'image'
            if anonymous_id and original:
                _cache_image_name(library_id, anonymous_id, original, kind)
    except Exception:
        pass


def invalidate_image_names_cache(library_id: Optional[str] = None) -> None:
    """Clear image names cache for a library or all libraries."""
    with _ANONYMOUS_IMAGE_CACHE_LOCK:
        if library_id:
            _ANONYMOUS_IMAGE_CACHE.pop(library_id, None)
            _ANONYMOUS_IMAGE_REVERSE_CACHE.pop(library_id, None)
        else:
            _ANONYMOUS_IMAGE_CACHE.clear()
            _ANONYMOUS_IMAGE_REVERSE_CACHE.clear()


def delete_image_name_mapping(library_id: str, anonymous_id: str) -> None:
    """Delete the anonymous-ID mapping row for a deleted image and drop it from
    the cache. Best-effort: a missing row is not an error. Leaving the row behind
    would keep the original filename on record (partly defeating anonymization)
    and accumulate dead rows over time."""
    if not library_id or not anonymous_id:
        return
    image_names_table_client = _CTX.get('image_names_table_client')
    if image_names_table_client is not None:
        try:
            image_names_table_client.delete_entity(partition_key=library_id, row_key=anonymous_id)
        except Exception:
            pass
    with _ANONYMOUS_IMAGE_CACHE_LOCK:
        cached = _ANONYMOUS_IMAGE_CACHE.get(library_id)
        if cached is not None:
            cached.pop(anonymous_id, None)
        reverse = _ANONYMOUS_IMAGE_REVERSE_CACHE.get(library_id)
        if reverse is not None:
            # Drop any reverse entries (across kinds) that point at this id.
            for key in [k for k, v in reverse.items() if v == anonymous_id]:
                reverse.pop(key, None)


def get_anonymous_blob_name(
    library_id: str,
    original_filename: str,
    kind: str = 'image',
    blob_container: str = '',
) -> Optional[str]:
    """
    Get or create an anonymous ID for a file. Returns just the ID (no extension).
    For new uploads: creates a new mapping.
    For re-processing: looks up existing ID and reuses it.
    """
    if not library_id or not original_filename:
        return None

    # For re-processing (e.g., thumbnail regeneration), check if we already have an ID
    existing_id = _get_anonymous_id_for_filename(library_id, original_filename, kind)
    if existing_id:
        return existing_id

    # New upload: create mapping
    return _store_image_name_mapping(library_id, original_filename, kind, blob_container)


# The anonymous blob name the browser uploads to is reserved at /upload/init and
# read back at /finalize. It MUST be durable and stable for the whole init ->
# upload -> finalize lifecycle, because:
#   * finalize can land on a different backend replica than init (HTTP ingress
#     round-robins across up to 300 replicas, and the app scales to zero), so an
#     in-process map would miss and finalize would 404 "blob not found"; and
#   * a resumed/retried upload re-calls /upload/init, and Azure block-blob blocks
#     are staged against a specific blob name — a fresh UUID per init would orphan
#     the already-staged blocks and make commitBlockList fail (InvalidBlockList).
# Persisting it on the upload-tracking metadata row (keyed by filename) gives both
# durability across replicas and a stable name to reuse on resume.
PENDING_ANONYMOUS_BLOB_FIELD = 'pendingAnonymousBlob'


def _upload_cleanup_owns_blob(entity, blob):
    try:
        pending = json.loads(entity.get('uploadCleanupBlobs') or '[]')
        return not isinstance(pending, list) or blob in pending
    except (ValueError, TypeError):
        return True  # Do not reuse a reservation with uncertain cleanup state.


def _pending_blob_adopted_elsewhere(user_id: str, filename: str, blob: str) -> bool:
    """True when a pending reservation was promoted to another row's original.

    A name clash at finalize renames the upload and adopts its reserved blob
    under the new filename, leaving the pre-rename row's pending marker. A later
    upload of that filename must not stage bytes into (or clean up) that blob.
    """
    owner = original_filename_for_anonymous_id(user_id, blob) if blob else None
    return bool(owner) and owner != filename


def reserve_pending_anonymous_blob(user_id: str, original_filename: str, expected_hash: Optional[str] = None) -> Optional[str]:
    """Return the anonymous blob name for this upload, reserving one on the
    metadata row if none exists yet. Reused verbatim on a resumed /upload/init so
    the browser keeps staging blocks to the SAME blob.

    Deliberately only reuses the transient PENDING_ANONYMOUS_BLOB_FIELD, never a
    permanent anonymousImageId: the same (user_id, filename) row is reused across
    completely unrelated uploads (e.g. Apple Photos exporting many distinct edits
    all as "FullSizeRender.heic"), so once a prior upload has finalized -- and
    finalize_uploaded_file has already popped this field -- an anonymousImageId
    left on the row belongs to THAT finished photo, not this new one. Treating it
    as reusable here would stage the new file's bytes directly onto the old
    photo's blob, silently overwriting it.

    A pending reservation can ALSO belong to a still-in-flight upload of a
    DIFFERENT file that just happens to share this filename (two distinct
    photos both named "FullSizeRender.heic" uploaded around the same time,
    one not yet finalized) -- reusing it then would stage two unrelated
    files' chunks onto the same blob (positional block IDs, so they clobber
    each other -- see the "Uploaded blob size mismatch" finalize check). When
    `expected_hash` is available on both sides, only reuse the pending
    reservation if it matches; otherwise treat it as unrelated and reserve a
    fresh blob. If either hash is unavailable, fall back to the old
    always-reuse behavior rather than block the upload.
    """
    _require_context()
    metadata_table_client = _CTX['metadata_table_client']
    if not user_id or not original_filename:
        return None
    entity = _safe_get_entity(
        metadata_table_client, user_id, original_filename,
        default={'PartitionKey': user_id, 'RowKey': original_filename},
    )
    existing = str(entity.get(PENDING_ANONYMOUS_BLOB_FIELD) or '').strip()
    existing_hash = str(entity.get('upload_sha256_expected') or '').strip()
    if (existing and not _upload_cleanup_owns_blob(entity, existing)
            and not _pending_blob_adopted_elsewhere(user_id, original_filename, existing)
            and (not expected_hash or not existing_hash or existing_hash == expected_hash)):
        return existing
    reserved = generate_library_blob_name(user_id)
    entity[PENDING_ANONYMOUS_BLOB_FIELD] = reserved
    if expected_hash:
        entity['upload_sha256_expected'] = expected_hash
    # An unpersisted reservation can't be found again at finalize, so let the
    # failure propagate and have /upload/init refuse rather than hand out a name.
    metadata_table_client.upsert_entity(entity)
    return reserved


def read_pending_anonymous_blob(user_id: str, original_filename: str) -> Optional[str]:
    """Read the anonymous blob name reserved at /upload/init (durable, replica-safe)."""
    _require_context()
    metadata_table_client = _CTX['metadata_table_client']
    if not user_id or not original_filename:
        return None
    entity = _safe_get_entity(metadata_table_client, user_id, original_filename)
    if entity is None:
        return None
    value = str(entity.get(PENDING_ANONYMOUS_BLOB_FIELD) or entity.get('anonymousImageId') or '').strip()
    return value or None


def restore_original_filename(
    library_id: str,
    anonymous_id: str,
) -> Optional[str]:
    """Look up the original filename for an anonymous ID."""
    return _get_original_filename(library_id, anonymous_id)


def metadata_updates_affect_search_indexes(updates: Dict) -> bool:
    if not isinstance(updates, dict) or not updates:
        return False
    return bool(_VECTOR_INDEX_RELEVANT_FIELDS.intersection(updates.keys()))


def metadata_updates_affect_sort_index(updates: Dict) -> bool:
    if not isinstance(updates, dict) or not updates:
        return False
    return bool(_SORT_INDEX_RELEVANT_FIELDS.intersection(updates.keys()))


DURABLE_INDEX_UPDATES = bool(os.getenv('INDEX_MAINTENANCE_QUEUE_NAME', '').strip())
METADATA_INDEX_REQUEST_HOOK = None
# (user_id, names) -> [(name, row or None, error)]; set by the app. Without it outboxes clear one row at a time.
BULK_ROW_LOADER = None
PEOPLE_EMBEDDING_MODEL_VERSION_HOOK = None
# app.attach_live_photo_after_upload: pairs a Live Photo's still once its EXIF is read (see live_photos.py).
LIVE_PHOTO_EXIF_HOOK = None


def track_index_source_table(table, source):
    """Install at client construction, inside cache proxies (also used by FAISS)."""
    from automatic_index_updates import SourceTable
    return table if isinstance(table, SourceTable) else SourceTable(table, source)


#  peopleIds/faces/faceCount are deliberately absent: a person-only change
# (rename/merge/clustering) can never change which photo is picked as an
# album's cover -- see metadata_updates_affect_album_covers below, shared
# with the non-durable fallback in app.py's _update_metadata_entity_fields so
# the two paths can't drift apart the way the old duplicated field lists did.
_ALBUM_COVER_RELEVANT_FIELDS = {'rating', 'likes', 'exifData', 'clientLastModified', 'userCaptureDate', 'uploadDate', 'processing_state'}


def metadata_updates_affect_album_covers(updates) -> bool:
    return bool(updates) and bool(_ALBUM_COVER_RELEVANT_FIELDS.intersection(updates))


def metadata_index_kinds(updates):
    """Dependencies of the actual projections, not a generic metadata fan-out."""
    fields = set(updates)
    kinds = set()
    if fields.intersection(_STREAM_SELECT_FIELDS):
        kinds.add('lexical')
    sort_fields = _SORT_INDEX_RELEVANT_FIELDS - {'address', 'locationCity', 'locationCountry', 'locationRegion'}
    if fields.intersection(sort_fields):
        kinds.add('sort')
    if fields.intersection({'anonymousImageId', 'thumbnail_status', 'preview_status', 'thumbnailArtifact', 'previewArtifact'}):
        kinds.add('access')
    if fields.intersection(_VECTOR_META_COLUMNS):
        kinds.add('vector')
    if fields.intersection(_TAG_META_COLUMNS):
        kinds.add('tag_embedding')
    if metadata_updates_affect_album_covers(fields):
        kinds.add('albums')
    return kinds


def wave_owns_source_changes(user_id) -> bool:
    """True while an upload wave publishes this library's changes itself. A durable read: a bulk writer asks
    once for each group, not once for each photo."""
    from wave_policy import source_change_active
    return bool(source_change_active() and _CTX.get('wave_owned') and _CTX['wave_owned'](user_id))


def prepare_metadata_index_intent(entity, updates, *, wave_owned=None):
    """Stored atomically with the source row, before any queue/dirty-table write."""
    if not DURABLE_INDEX_UPDATES:
        return
    if wave_owns_source_changes(entity['PartitionKey']) if wave_owned is None else wave_owned:
        return
    kinds = metadata_index_kinds(updates)
    previous = _safe_json_load(entity.get('indexPending'))
    kinds.update(previous.get('kinds') or [])
    if kinds:
        entity['indexPending'] = json.dumps({'revision': str(uuid.uuid4()), 'kinds': sorted(kinds)})


_DEFERRED_INTENTS: Dict[str, Dict[str, str]] = {}
_DEFERRED_INTENTS_LOCK = threading.Lock()


@contextlib.contextmanager
def deferred_index_publication(user_id):
    """Hold back per-photo index publication for one library and send it once.

    A batch job that stamps many photos would otherwise touch
    the same index manifests, dirty rows and scheduler once per photo, and its
    workers race each other (and the index worker) on those shared files. Rows
    keep their ``indexPending`` outbox until the single publication at the end,
    so a crash in between leaves them for recovery exactly like a failed publish.
    """
    key = str(user_id or '').strip()
    with _DEFERRED_INTENTS_LOCK:
        owner = key not in _DEFERRED_INTENTS
        if owner:
            _DEFERRED_INTENTS[key] = {}
    try:
        yield
    finally:
        if owner:
            with _DEFERRED_INTENTS_LOCK:
                held = _DEFERRED_INTENTS.pop(key, {})
            _publish_deferred_intents(key, held)


def _publish_index_kinds(user_id, kinds, filenames_by_kind):
    touchers = {
        'lexical': touch_user_lexical_index_state, 'access': touch_user_access_index_state,
        'vector': touch_user_vector_index_state, 'tag_embedding': touch_user_tag_embedding_index_state,
        'albums': touch_user_albums_index_state,
    }
    for kind in kinds:
        if kind in ('vector', 'tag_embedding'):
            # Their owner is another process; its successful rebuild
            # cannot clear this writer's process-local debounce flag.
            _clear_manifest_dirty_flag(user_id, kind)
        if kind == 'sort':
            if not sort_index_skipped(user_id):
                touch_user_sort_index_state(user_id, touch_albums=False)
        elif kind in touchers:
            touchers[kind](user_id)
    marked = kinds.intersection(_SEARCH_INDEX_KINDS)
    for kind in marked:
        _mark_search_index_dirty_filenames(user_id, filenames_by_kind[kind], kinds=(kind,))
    for kind in marked:
        _flush_dirty_filename_buffer(user_id, kind)
    if METADATA_INDEX_REQUEST_HOOK is None:
        raise RuntimeError('Metadata index scheduler unavailable')
    import index_updates
    for kind in sorted(kinds):
        # Scheduler routes model-owned tags into vision's durable scope;
        # neither the HTTP role nor the index worker loads CLIP.
        if kind == 'sort' and sort_index_skipped(user_id):
            continue
        if METADATA_INDEX_REQUEST_HOOK(user_id, index_updates.scope_for_index(kind)) == 'unavailable':
            raise RuntimeError('Metadata index schedule unavailable')


def _clear_index_outbox(user_id, filename, pending):
    """Clear only this source outbox version, never an edit written while the
    publication was in flight."""
    table = _CTX.get('metadata_table_client')
    current = table.get_entity(user_id, filename)
    if current.get('indexPending') == pending:
        table.update_entity({'PartitionKey': user_id, 'RowKey': filename, 'indexPending': ''},
                            mode=UpdateMode.MERGE, etag=current.metadata['etag'],
                            match_condition=MatchConditions.IfNotModified)


def _clear_index_outboxes(user_id, items):
    """``_clear_index_outbox`` for many rows: grouped reads and one transaction per 100 rows. Returns the
    items it could not settle, for the one-row path."""
    table = _CTX.get('metadata_table_client')
    if BULK_ROW_LOADER is None or table is None or len(items) < 2:
        return items
    import automatic_index_updates
    left, groups, batches, held = [], [], [], []
    for start in range(0, len(items), 100):
        group = dict(items[start:start + 100])
        operations = []
        try:
            for name, current, failure in BULK_ROW_LOADER(user_id, list(group)):
                version = getattr(current, 'metadata', {}).get('etag') if current is not None else None
                if failure is not None or not version:
                    left.append((name, group[name]))
                elif current.get('indexPending') == group[name]:
                    held.append((user_id, name, current))
                    operations.append(('update', {'PartitionKey': user_id, 'RowKey': name, 'indexPending': ''},
                                       {'mode': UpdateMode.MERGE, 'etag': version,
                                        'match_condition': MatchConditions.IfNotModified}))
        except Exception:
            _LOGGER.info('Index intent group for %s goes one by one', user_id, exc_info=True)
            left.extend(group.items())
            continue
        if operations:
            batches.append(operations)
            groups.append(group)
    if batches:
        submit = getattr(table, 'submit_transactions', None)
        with automatic_index_updates.held_metadata_rows(held):
            if submit is not None:
                errors = submit(batches)
            else:
                errors = []
                for operations in batches:
                    try:
                        table.submit_transaction(operations)
                        errors.append(None)
                    except Exception as error:
                        errors.append(error)
        for group, error in zip(groups, errors):
            if error is not None:
                _LOGGER.info('Index intent group for %s goes one by one', user_id, exc_info=error)
                left.extend(group.items())
    return left


def _publish_deferred_intents(user_id, held):
    if not held:
        return
    try:
        kinds, filenames_by_kind = set(), {}
        for filename, pending in held.items():
            for kind in json.loads(pending)['kinds']:
                kinds.add(kind)
                filenames_by_kind.setdefault(kind, []).append(filename)
        _publish_index_kinds(user_id, kinds, filenames_by_kind)
    except Exception:
        _LOGGER.warning('Metadata index intents retained for recovery user=%s count=%d', user_id, len(held), exc_info=True)
        return

    def clear(item):
        try:
            _clear_index_outbox(user_id, *item)
        except Exception:
            _LOGGER.warning('Metadata index intent retained for recovery user=%s', user_id, exc_info=True)

    left = _clear_index_outboxes(user_id, list(held.items()))
    if left:
        with ThreadPoolExecutor(max_workers=min(8, len(left))) as pool:
            list(pool.map(clear, left))


def publish_metadata_index_intent(user_id, filename, entity):
    pending = str(entity.get('indexPending') or '')
    if not DURABLE_INDEX_UPDATES or not pending:
        return True
    with _DEFERRED_INTENTS_LOCK:
        held = _DEFERRED_INTENTS.get(str(user_id or '').strip())
        if held is not None:
            held[filename] = pending
            return True
    try:
        kinds = set(json.loads(pending)['kinds'])
        _publish_index_kinds(user_id, kinds, {kind: [filename] for kind in kinds})
        # Queue/intent persistence succeeded.
        _clear_index_outbox(user_id, filename, pending)
        return True
    except Exception:
        _LOGGER.warning('Metadata index intent retained for recovery user=%s', user_id, exc_info=True)
        return False


def publish_source_completion_intent(user_id, filename, entity, *, committed_etag=None):
    from processing_completion import completion_capture_enabled, relay_completion
    deliver = _CTX.get('source_completion_delivery')
    if not completion_capture_enabled() or not deliver or not json.loads(entity.get('processingCompletionOutbox') or '[]'):
        return False
    try:
        options = dict(committed=entity, committed_etag=committed_etag) if committed_etag else {}
        return relay_completion(_CTX['metadata_table_client'], user_id, filename,
                                lambda intent: deliver(user_id, intent), **options)
    except Exception:
        # Result commit already succeeded. Retain outbox evidence for recovery.
        _LOGGER.warning('Source completion intent retained user=%s file=%s', user_id, filename, exc_info=True)
        return False


def _update_metadata_fields(user_id: str, filename: str, updates: Dict) -> Dict:
    _require_context()
    metadata_table_client = _CTX['metadata_table_client']
    last_exc = None
    for attempt in range(_METADATA_UPDATE_MAX_RETRIES):
        try:
            entity = metadata_table_client.get_entity(partition_key=user_id, row_key=filename)
        except Exception as exc:
            raise RuntimeError(f'Metadata entity not found for {user_id}/{filename}') from exc
        if str(entity.get('processing_state') or '').strip().lower() == 'deleted':
            raise RuntimeError('Photo has been deleted.')
        if (DURABLE_INDEX_UPDATES and all(entity.get(k) == v for k, v in (updates or {}).items())
                and entity.get('processing_complete') == _photo_processing_complete(entity)):
            publish_metadata_index_intent(user_id, filename, entity)
            return dict(entity)
        changed = {k: v for k, v in (updates or {}).items() if entity.get(k) != v}
        entity.update(updates or {})
        complete = _photo_processing_complete(entity)
        if entity.get('processing_complete') != complete:
            changed['processing_complete'] = complete
        prepare_metadata_index_intent(entity, changed)
        entity['last_processing_update'] = datetime.now(timezone.utc).isoformat()
        entity['processing_complete'] = complete
        from processing_completion import completion_capture_enabled, prepare_completion
        if completion_capture_enabled():
            prepare_completion(entity)
        try:
            # Conditional on the etag just read -- a concurrent writer (another
            # processing step, a user edit, a lease race) between our get_entity
            # above and this write now loses this attempt instead of silently
            # clobbering it, and gets retried against a fresh read.
            metadata_table_client.update_entity(entity, mode=UpdateMode.MERGE, match_condition=MatchConditions.IfNotModified)
            publish_source_completion_intent(user_id, filename, entity)
            if DURABLE_INDEX_UPDATES:
                publish_metadata_index_intent(user_id, filename, entity)
            elif metadata_updates_affect_search_indexes(updates):
                touch_user_search_indexes_state(user_id, filenames=filename)
            elif metadata_updates_affect_sort_index(updates):
                touch_user_sort_index_dirty(user_id, [filename])
            return dict(entity)
        except ResourceModifiedError as exc:
            last_exc = exc
            import time
            time.sleep(_METADATA_UPDATE_RETRY_BASE_SECONDS * (2 ** attempt))
            continue
        except ResourceNotFoundError as exc:
            # The row was deleted between our read and this write -- nothing
            # left to retry against.
            raise RuntimeError(f'Photo was deleted during update: {user_id}/{filename}') from exc
    raise RuntimeError(f'Concurrent modification on {user_id}/{filename}') from last_exc


def _normalize_face_bbox(face: Dict) -> Dict[str, int]:
    bbox = face.get('bbox', {}) if isinstance(face, dict) else {}
    if isinstance(bbox, str):
        bbox = _safe_json_load(bbox)
    def px(key: str) -> int:
        try:
            return int(round(float(bbox.get(key, 0) or 0)))
        except Exception:
            return 0
    summary = {
        'left': max(0, px('left')),
        'top': max(0, px('top')),
        'width': max(0, px('width')),
        'height': max(0, px('height')),
    }
    return summary


def _face_identity_key(user_id: str, filename: str, face: Dict) -> str:
    normalized = _normalize_face_bbox(face)
    return json.dumps({
        'v': 1,
        'userId': user_id,
        'filename': filename,
        **normalized,
    }, sort_keys=True, separators=(',', ':'))


def _deterministic_face_id(user_id: str, filename: str, face: Dict) -> str:
    digest = hashlib.sha256(_face_identity_key(user_id, filename, face).encode('utf-8')).hexdigest()
    return f'face-v1-{digest[:40]}'


_FACE_REDETECT_IOU_THRESHOLD = 0.35


def _bbox_iou(a: Dict, b: Dict) -> float:
    ax1, ay1 = a['left'], a['top']
    ax2, ay2 = a['left'] + a['width'], a['top'] + a['height']
    bx1, by1 = b['left'], b['top']
    bx2, by2 = b['left'] + b['width'], b['top'] + b['height']
    iw = max(0, min(ax2, bx2) - max(ax1, bx1))
    ih = max(0, min(ay2, by2) - max(ay1, by1))
    intersection = iw * ih
    if intersection <= 0:
        return 0.0
    union = (a['width'] * a['height']) + (b['width'] * b['height']) - intersection
    return intersection / union if union > 0 else 0.0


def _match_faces_by_iou(new_bboxes: List[Dict], existing_bboxes: List[Dict]) -> Dict[int, int]:
    """Greedily match new-detection indices to existing-row indices by bbox
    overlap so a re-run under a different detector/model still recognizes the
    same physical face even though its bbox shifted. Returns
    ``{new_index: existing_index}`` for matched pairs only (best IoU first,
    each index used at most once)."""
    candidates = []
    for new_idx, new_bbox in enumerate(new_bboxes):
        for existing_idx, existing_bbox in enumerate(existing_bboxes):
            iou = _bbox_iou(new_bbox, existing_bbox)
            if iou >= _FACE_REDETECT_IOU_THRESHOLD:
                candidates.append((iou, new_idx, existing_idx))
    candidates.sort(key=lambda item: item[0], reverse=True)
    matched_new: set = set()
    matched_existing: set = set()
    result: Dict[int, int] = {}
    for _iou, new_idx, existing_idx in candidates:
        if new_idx in matched_new or existing_idx in matched_existing:
            continue
        matched_new.add(new_idx)
        matched_existing.add(existing_idx)
        result[new_idx] = existing_idx
    return result


def _client_face_passes_quality_gate(face: Dict) -> bool:
    try:
        confidence = float(face.get('confidence', 0.0) or 0.0)
    except Exception:
        confidence = 0.0
    if confidence < FACE_MIN_STORE_CONFIDENCE:
        return False
    bbox = _normalize_face_bbox(face)
    if bbox['width'] <= 0 or bbox['height'] <= 0:
        return False
    try:
        image_width = max(0, int(face.get('imageWidth', 0) or 0))
    except Exception:
        image_width = 0
    try:
        image_height = max(0, int(face.get('imageHeight', 0) or 0))
    except Exception:
        image_height = 0
    if image_width <= 0 or image_height <= 0 or confidence >= FACE_LOW_CONFIDENCE_REJECT_BELOW:
        return True
    image_area = max(1, image_width * image_height)
    area_ratio = (bbox['width'] * bbox['height']) / image_area
    side_ratio = max(bbox['width'] / max(1, image_width), bbox['height'] / max(1, image_height))
    return area_ratio <= FACE_LOW_CONFIDENCE_MAX_AREA_RATIO and side_ratio <= FACE_LOW_CONFIDENCE_MAX_SIDE_RATIO


_FACE_FILENAME_SCHEMA_VERSION = 1
_FACE_FILENAME_LEASE_SECONDS = 120
_FACE_FILENAME_CAS_ATTEMPTS = 5


class FaceFilenameLookupRetryableError(RuntimeError):
    """A filename writer is active or its generation/lease was lost; retry."""


class FaceReconciliationCancelled(FaceFilenameLookupRetryableError):
    def __init__(self, reason):
        super().__init__('Batch reconciliation cancelled: ' + reason)
        self.reason = reason


def _face_query_request_options():
    """Bound each SDK page request, not the entire multi-page enumeration.

    The queue/application retries the operation. Do not multiply a stalled
    partition scan with SDK retries/backoff. A process watchdog is still
    required for calls that ignore socket timeouts (e.g. credential/native IO).
    """
    return dict(timeout=10, connection_timeout=5, read_timeout=15,
                retry_total=0, retry_connect=0, retry_read=0, retry_status=0)


def _validated_face_filename_ids(entity) -> Optional[List[str]]:
    """Only this protocol's complete generations are authoritative."""
    if (type(entity.get('schemaVersion')) is not int
            or entity['schemaVersion'] != _FACE_FILENAME_SCHEMA_VERSION
            or entity.get('state') != 'complete'
            or not isinstance(entity.get('generation'), str)
            or not re.fullmatch(r'[0-9a-f]{32}', entity['generation'])
            or entity.get('leaseExpiresAt') != ''):
        return None
    try:
        ids = json.loads(entity['faceIds'])
    except (KeyError, TypeError, ValueError):
        return None
    if (not isinstance(ids, list)
            or any(not isinstance(fid, str) or not fid.strip() for fid in ids)
            or len(ids) != len(set(ids))):
        return None
    return ids


def _face_filename_row(table, user_id: str, filename: str):
    try:
        return table.get_entity(partition_key=user_id, row_key=filename)
    except ResourceNotFoundError:
        return None


class _OwnLookupRow(dict):
    """The lookup row as this writer last wrote or read it, carrying the ETag that write or read returned."""
    def __init__(self, row, etag):
        super().__init__(row)
        self.metadata = {'etag': etag}


_OWN_LOOKUP_ROWS = threading.local()


def _own_lookup_reuse_enabled() -> bool:
    """IPWORK_FACE_LOOKUP_REUSE (default on): publishing a lookup row conditions its write on the ETag of this
    writer's own last write or read instead of reading the row again."""
    return os.getenv('IPWORK_FACE_LOOKUP_REUSE', 'true').lower() in ('1', 'true', 'yes')


def _remember_own_lookup_row(user_id: str, filename: str, generation: str, row, result) -> None:
    """Keep the row this thread holds the lease on, with the ETag the service returned for the write.

    Only a writer holding the generation's lease reaches here, and only the thread that wrote it reads it back,
    so the entry never outlives that writer's begin..finish. A write that returned no ETag leaves nothing."""
    rows = getattr(_OWN_LOOKUP_ROWS, 'rows', None)
    if rows is None:
        rows = _OWN_LOOKUP_ROWS.rows = {}
    etag = result.get('etag') if isinstance(result, dict) else None
    key = (user_id, filename, generation)
    if not _own_lookup_reuse_enabled() or not etag or etag == '*':
        rows.pop(key, None)
        return
    if len(rows) > 64:
        rows.clear()  # Abandoned attempts (a crash between begin and finish) cannot accumulate.
    rows[key] = _OwnLookupRow(row, etag)


def _own_lookup_row(user_id: str, filename: str, generation: str):
    rows = getattr(_OWN_LOOKUP_ROWS, 'rows', None)
    return rows.pop((user_id, filename, generation), None) if rows else None


def _face_filename_etag(entity):
    etag = getattr(entity, 'metadata', {}).get('etag')
    if not etag:
        raise FaceFilenameLookupRetryableError('Filename lookup has no ETag')
    return etag


def _face_filename_lease_active(entity) -> bool:
    value = entity.get('leaseExpiresAt')
    if not value:
        return False
    try:
        expires = datetime.fromisoformat(value)
        return expires > datetime.now(timezone.utc)
    except (TypeError, ValueError):
        # Malformed nonempty leases fail closed rather than stealing a writer.
        return True


def get_face_ids_for_filename(user_id: str, filename: str) -> Optional[List[str]]:
    """Return validated complete IDs (including []); unknown/dirty => None.

    Storage transport failures propagate, unlike a genuinely missing row.
    """
    table = _CTX.get('face_by_filename_table_client')
    if table is None:
        _LOGGER.info('face filename lookup fallback user=%s filename=%s reason=client_unavailable',
                                user_id, filename)
        return None
    entity = _face_filename_row(table, user_id, filename)
    ids = _validated_face_filename_ids(entity) if entity is not None else None
    if ids is None:
        if entity is None:
            reason = 'missing_row'
        elif type(entity.get('schemaVersion')) is not int or entity.get('schemaVersion') != _FACE_FILENAME_SCHEMA_VERSION:
            reason = 'schema_mismatch'
        elif entity.get('state') != 'complete':
            reason = 'state_' + str(entity.get('state') or 'missing')
        elif not isinstance(entity.get('generation'), str) or not re.fullmatch(r'[0-9a-f]{32}', entity['generation']):
            reason = 'invalid_generation'
        elif entity.get('leaseExpiresAt') != '':
            reason = 'lease_not_cleared'
        else:
            reason = 'invalid_face_ids'
        _LOGGER.info('face filename lookup fallback user=%s filename=%s reason=%s',
                                user_id, filename, reason)
    return ids


def get_face_ids_for_filenames(user_id: str, filenames, load) -> Dict[str, Optional[List[str]]]:
    """``get_face_ids_for_filename`` for many photos. ``load(table, user_id, keys)`` reads the lookup rows
    in groups. A name without an authoritative row maps to None, for the caller's own fallback."""
    table = _CTX.get('face_by_filename_table_client')
    if table is None:
        return {name: None for name in filenames}
    return {name: _validated_face_filename_ids(row) if row is not None and failure is None else None
            for name, row, failure in load(table, user_id, list(filenames))}


def _begin_face_filename_write(user_id: str, filename: str, *, first_read=None):
    """Durably invalidate before mutation; return (generation, prior IDs).

    Missing/legacy/dirty/expired generations require a fresh filename query.
    CAS retries are bounded; no local locks or wildcard ETags are sufficient.

    first_read: (row or None,) the caller's own read of the lookup row, used for the first attempt only. The
    write it leads to is conditional on that row, so a change since makes the attempt fail and read again.
    """
    table = _CTX.get('face_by_filename_table_client')
    if table is None:
        return None, None
    generation = uuid.uuid4().hex
    for _ in range(_FACE_FILENAME_CAS_ATTEMPTS):
        if first_read is not None:
            (previous,), first_read = first_read, None
        else:
            previous = _face_filename_row(table, user_id, filename)
        if previous is not None and _face_filename_lease_active(previous):
            raise FaceFilenameLookupRetryableError('Filename face writer is active')
        entity = {
            'PartitionKey': user_id, 'RowKey': filename,
            'schemaVersion': _FACE_FILENAME_SCHEMA_VERSION,
            'generation': generation, 'state': 'writing', 'faceIds': '[]',
            'leaseExpiresAt': (datetime.now(timezone.utc) + timedelta(
                seconds=_FACE_FILENAME_LEASE_SECONDS)).isoformat(),
        }
        from processing_fence import current_fence
        fence = current_fence(user_id, filename)
        if fence:
            fence.check()
            entity.update(fence.headers())
        try:
            if previous is None:
                written = table.create_entity(entity)
            else:
                written = table.update_entity(entity, mode=UpdateMode.REPLACE,
                                              etag=_face_filename_etag(previous),
                                              match_condition=MatchConditions.IfNotModified)
            _remember_own_lookup_row(user_id, filename, generation, entity, written)
            # Absence is not proof of freshness: legacy faces and degraded
            # writers can predate the lookup. Only a valid complete generation
            # supplies authoritative IDs, including an explicit empty set.
            return generation, (_validated_face_filename_ids(previous)
                                if previous is not None else None)
        except (ResourceExistsError, ResourceModifiedError, ResourceNotFoundError):
            continue
    raise FaceFilenameLookupRetryableError('Filename lookup acquisition conflict')


def _finish_face_filename_write(user_id: str, filename: str, generation: str,
                                face_ids: Optional[List[str]], *, extra: Optional[Dict] = None) -> None:
    """CAS publish complete IDs or release as dirty, never another writer's row.

    extra: additional fields merged into the published row (e.g. marking an
    asserted-not-scanned origin) -- never applied on the dirty/release path.
    """
    if generation is None:
        return
    table = _CTX['face_by_filename_table_client']
    # Publishing is conditional on the row's ETag. The one this writer got from its own last write or read of
    # the row stands in for a read: if anyone changed the row since, the write below fails exactly as it
    # would have after reading the changed row. A release (face_ids None) always reads.
    remembered = _own_lookup_row(user_id, filename, generation) if face_ids is not None else None
    current = remembered if remembered is not None else _face_filename_row(table, user_id, filename)
    allowed_states = {'writing', 'complete'} if face_ids is None else {'writing'}
    if (current is None or current.get('generation') != generation
            or current.get('state') not in allowed_states):
        raise FaceFilenameLookupRetryableError('Filename lookup generation lost')
    if face_ids is not None and not _face_filename_lease_active(current):
        raise FaceFilenameLookupRetryableError('Filename lookup lease expired')
    entity = dict(current)
    entity.update(state='dirty' if face_ids is None else 'complete',
                  faceIds=json.dumps(sorted(set(face_ids or []))), leaseExpiresAt='')
    if face_ids is not None and extra:
        entity.update(extra)
    from processing_fence import current_fence
    fence = current_fence(user_id, filename)
    if fence:
        fence.check()
        entity.update(fence.headers())
    try:
        table.update_entity(entity, mode=UpdateMode.REPLACE,
                            etag=_face_filename_etag(current),
                            match_condition=MatchConditions.IfNotModified)
    except ResourceModifiedError:
        if remembered is None:
            raise
        # The row moved since this writer last saw it (a takeover, an expired lease): what reading it
        # first would have reported.
        raise FaceFilenameLookupRetryableError('Filename lookup generation lost')


def _renew_face_filename_write(user_id: str, filename: str, generation: str, *, artifact_checks_source=False) -> None:
    """Fence every mutation; extend only when less than 90 seconds remain."""
    if generation is None:
        return
    table = _CTX['face_by_filename_table_client']
    current = _face_filename_row(table, user_id, filename)
    if (current is None or current.get('generation') != generation
            or current.get('state') != 'writing'
            or not _face_filename_lease_active(current)):
        raise FaceFilenameLookupRetryableError('Filename face writer lost its lease')
    from processing_fence import current_fence
    fence = current_fence(user_id, filename)
    etag = _face_filename_etag(current)
    now = datetime.now(timezone.utc)
    try:
        remaining = (datetime.fromisoformat(current['leaseExpiresAt']) - now).total_seconds()
    except (TypeError, ValueError):
        remaining = 0  # Cannot prove headroom: retain the conditional renewal.
    renewed = remaining <= _FACE_FILENAME_LEASE_SECONDS * .75
    # The immediately following conditional artifact writer checks the source
    # after reading its artifact ETag. Do not duplicate that metadata GET.
    # A lookup renewal is itself a write and retains its own source check.
    if fence and (not artifact_checks_source or renewed):
        fence.check()
    if renewed:
        entity = dict(current)
        entity['leaseExpiresAt'] = (now + timedelta(seconds=_FACE_FILENAME_LEASE_SECONDS)).isoformat()
        written = table.update_entity(entity, mode=UpdateMode.REPLACE, etag=etag,
                                      match_condition=MatchConditions.IfNotModified)
        _remember_own_lookup_row(user_id, filename, generation, entity, written)
    else:
        _remember_own_lookup_row(user_id, filename, generation, current, {'etag': etag})
    processing_diagnostics.file_event('face_index_lease_check', user_id, filename, renewed=renewed)


def _set_face_ids_for_filename(user_id: str, filename: str, face_ids: List[str],
                               *, extra: Optional[Dict] = None) -> None:
    """Publish caller's authoritative IDs, including a complete zero row.

    Deletes/dedupe callers must handle propagated storage/CAS failures.
    """
    if any(not isinstance(fid, str) or not fid.strip() for fid in face_ids):
        raise ValueError('Face IDs must be nonempty strings')
    generation, _ = _begin_face_filename_write(user_id, filename)
    try:
        _finish_face_filename_write(user_id, filename, generation, face_ids, extra=extra)
    except Exception:
        _release_failed_face_filename_write(user_id, filename, generation)
        raise


def _release_failed_face_filename_write(user_id: str, filename: str, generation) -> None:
    try:
        # A transport error can follow a committed completion. The same
        # generation may be complete already; conditionally dirty it too.
        _finish_face_filename_write(user_id, filename, generation, None)
    except Exception:
        # Original error still propagates. A failed release leaves 'writing'
        # discoverably incomplete; expiry permits a fresh authoritative query.
        _LOGGER.exception('Failed to release filename face lease for %s/%s', user_id, filename)


class _FaceFilenameGenerations(dict):
    """Per-scope renewal clock, never shared across requests or libraries."""
    def __init__(self):
        super().__init__()
        self.renewed_at = time.monotonic()


def _renew_face_filename_mutations(user_id: str, generations, *, force=False) -> None:
    """Refresh a group periodically; individual face writes renew their key.

    Avoid an O(filenames * faces/people) renewal storm in batch cleanup.
    Force at authoritative scan boundaries to validate every held generation.
    """
    if not force and time.monotonic() - generations.renewed_at < 30:
        return
    for filename, generation in generations.items():
        _renew_face_filename_write(user_id, filename, generation)
    generations.renewed_at = time.monotonic()


@contextlib.contextmanager
def _face_filename_mutations(user_id: str, filenames):
    """Invalidate all affected lookups BEFORE cleanup reads or mutations.

    Callers renew before source/shadow writes and publish their authoritative
    result with these same generations. Any failure (even after one filename
    completed) leaves every acquired generation dirty for fresh reconciliation.
    Cleanup fails closed if the durable coordination table is unavailable.
    """
    if _CTX.get('face_by_filename_table_client') is None:
        raise FaceFilenameLookupRetryableError('Filename lookup unavailable for cleanup')
    generations = _FaceFilenameGenerations()
    try:
        for filename in sorted(set(filenames)):
            generation, _ = _begin_face_filename_write(user_id, filename)
            generations[filename] = generation
            _renew_face_filename_mutations(user_id, generations)
        yield generations
    except Exception:
        for filename, generation in generations.items():
            _release_failed_face_filename_write(user_id, filename, generation)
        raise


def reconcile_face_filename_indexes_batch(user_id: str, filenames, *, cancelled=None, force=False) -> Dict:
    """Amortize UNKNOWN filename lookups with one streamed authoritative scan.

    This is not a library cache or a freshness guess. Acquire every unknown
    filename generation before scanning, exhaust every page, then CAS-publish
    each actual ID set (including proven zeros). Existing complete generations
    are untouched. Normal photo writers still point-read fresh face/curation
    rows when applying results. Memory is bounded by batch names and retained
    IDs, not library size; excessive IDs or any failure leave acquired rows
    dirty. The caller may abandon preparation on shutdown/visibility deadline.

    force=True skips both "trust what's already there" shortcuts below and
    always re-scans every requested name, even ones the lookup already
    claims are complete -- an explicit operator-invoked verification pass
    (see admin_verify_face_index), not the normal amortization path.
    """
    names = sorted(set(filenames))
    if len(names) > 32 or any(not isinstance(name, str) or not name.strip() for name in names):
        raise ValueError('Face reconciliation requires at most 32 nonempty filenames')
    started = time.monotonic()
    metrics = {'requested': len(names), 'indexed': 0, 'reconciled': 0,
               'pages': 0, 'rows_returned': 0, 'ids_retained': 0, 'query_ms': 0,
               'path': 'indexed', 'filter': 'none', 'outcome': 'error'}
    generations = _FaceFilenameGenerations()

    def check_cancelled():
        if cancelled is not None and cancelled():
            metrics['cancellation_reason'] = 'caller_cancelled'
            raise FaceReconciliationCancelled('caller_cancelled')
        if time.monotonic() - started >= 90:
            metrics['cancellation_reason'] = 'scan_timeout'
            raise FaceReconciliationCancelled('scan_timeout')

    try:
        face_table = _CTX.get('face_table_client')
        lookup_table = _CTX.get('face_by_filename_table_client')
        if face_table is None or lookup_table is None:
            raise FaceFilenameLookupRetryableError('Face reconciliation storage unavailable')
        for name in names:
            check_cancelled()
            if not force:
                row = _face_filename_row(lookup_table, user_id, name)
                if row is not None and _validated_face_filename_ids(row) is not None:
                    metrics['indexed'] += 1
                    continue
            generation, prior_ids = _begin_face_filename_write(user_id, name)
            generations[name] = generation
            _renew_face_filename_mutations(user_id, generations)
            if prior_ids is not None and not force:
                # Another writer completed between our read and acquisition.
                # Restore that authoritative set, never replace it from a
                # scan that started before its generation was acquired.
                _finish_face_filename_write(user_id, name, generation, prior_ids)
                del generations[name]
                metrics['indexed'] += 1
        if generations:
            metrics['path'] = 'partition_scan'
            ids_by_name = {name: set() for name in generations}
            query = f"PartitionKey eq '{_escape_odata(user_id)}'"
            metrics['filter'] = 'partition'
            if len(generations) == 1:
                metrics['filter'] = 'filename'
                query += f" and filename eq '{_escape_odata(next(iter(generations)))}'"
            elif len(generations) <= 14:
                metrics['filter'] = 'filename_or'
                # Azure Table limits filters to 15 comparisons (one is PK).
                # Still a library-scale SERVER scan, but return only this
                # batch's IDs rather than transferring the entire library.
                query += ' and (' + ' or '.join(
                    f"filename eq '{_escape_odata(name)}'" for name in generations) + ')'
            query_started = time.monotonic()
            try:
                rows = face_table.query_entities(query, select=['RowKey', 'filename'],
                                                **_face_query_request_options())
                # Azure's paging API lets us measure and cancel even when a
                # server-side filtered page is empty. Fakes may be flat lists.
                pages = rows.by_page() if hasattr(rows, 'by_page') else iter([rows])
                for page in pages:
                    check_cancelled()
                    _renew_face_filename_mutations(user_id, generations)
                    metrics['pages'] += 1
                    for row in page:
                        check_cancelled()
                        _renew_face_filename_mutations(user_id, generations)
                        metrics['rows_returned'] += 1
                        name = str(row.get('filename') or '')
                        if name not in ids_by_name:
                            continue
                        face_id = row.get('RowKey')
                        if not isinstance(face_id, str) or not face_id.strip():
                            raise ValueError('Face row has invalid ID')
                        ids = ids_by_name[name]
                        if face_id not in ids:
                            ids.add(face_id)
                            metrics['ids_retained'] += 1
                        if len(ids) > 4096 or metrics['ids_retained'] > 8192:
                            raise FaceFilenameLookupRetryableError('Batch face ID bound exceeded')
                check_cancelled()
                # Validate all leases AFTER exhaustion; an expired scan must
                # never be converted to a complete-empty answer.
                _renew_face_filename_mutations(user_id, generations, force=True)
            finally:
                metrics['query_ms'] = round((time.monotonic() - query_started) * 1000, 3)
            for name, generation in generations.items():
                check_cancelled()
                _renew_face_filename_write(user_id, name, generation)
                _finish_face_filename_write(user_id, name, generation, sorted(ids_by_name[name]))
                metrics['reconciled'] += 1
        metrics['outcome'] = 'done'
        return metrics
    except Exception:
        for name, generation in generations.items():
            _release_failed_face_filename_write(user_id, name, generation)
        raise
    finally:
        metrics['total_ms'] = round((time.monotonic() - started) * 1000, 3)
        # No filenames, payloads or exception text in the aggregate record.
        _LOGGER.info('face index batch timings metrics=%s', json.dumps(metrics, sort_keys=True))


def _candidate_client_faces(faces):
    """The reported faces that pass the quality gate and have a real box, with their normalized boxes."""
    candidate_faces: List[Dict] = []
    candidate_bboxes: List[Dict] = []
    for face in faces:
        if not isinstance(face, dict):
            continue
        if not _client_face_passes_quality_gate(face):
            continue
        bbox = _normalize_face_bbox(face)
        if bbox['width'] <= 0 or bbox['height'] <= 0:
            continue
        candidate_faces.append(face)
        candidate_bboxes.append(bbox)
    return candidate_faces, candidate_bboxes


def _publish_faceless_filename_lookup(user_id: str, filename: str, faces, *, force_reconcile: bool) -> bool:
    """Publish the lookup of a photo with nothing to store in one create, not a begin and a finish.

    Only for a filename with no lookup row yet and no face that would be stored. Such a pass mutates no
    face row: what it publishes is the faces already in the face table for this filename (a query, as the
    begin-and-finish path does for a filename without a row), complete, in the row that path would leave.
    The begin step's 'writing' row exists to fence concurrent writers and a crash during mutation; with
    nothing to mutate the exclusive create is the fence: a writer that began since the read above has
    already created the row, so the create fails and the caller takes the begin-and-finish path unchanged.
    Returns (True, None) once published. Otherwise (False, first_read) with nothing written: the lookup read
    made on the way, for the begin step to reuse, or None when no read was made."""
    table = _CTX.get('face_by_filename_table_client')
    face_table_client = _CTX.get('face_table_client')
    if table is None or face_table_client is None or force_reconcile or _candidate_client_faces(faces)[0]:
        return False, None
    previous = _face_filename_row(table, user_id, filename)
    if previous is not None:
        return False, (previous,)
    rows = face_table_client.query_entities(
        f"PartitionKey eq '{_escape_odata(user_id)}' and filename eq '{_escape_odata(filename)}'",
        **_face_query_request_options())
    ids = sorted({str(row.get('RowKey') or '') for row in rows} - {''})
    entity = {
        'PartitionKey': user_id, 'RowKey': filename,
        'schemaVersion': _FACE_FILENAME_SCHEMA_VERSION,
        'generation': uuid.uuid4().hex, 'state': 'complete', 'faceIds': json.dumps(ids),
        'leaseExpiresAt': '',
    }
    from processing_fence import current_fence
    fence = current_fence(user_id, filename)
    if fence:
        fence.check()
        entity.update(fence.headers())
    try:
        table.create_entity(entity)
    except (ResourceExistsError, ResourceNotFoundError):
        return False, None  # Someone began since the read: read again, as the begin step does.
    processing_diagnostics.file_event('face_lookup_single_write', user_id, filename, face_ids=len(ids))
    return True, None


def _store_client_face_entities(user_id: str, filename: str, faces, *, force_reconcile: bool = False) -> List[str]:
    if _CTX.get('face_table_client') is None or not isinstance(faces, list):
        return []
    published, first_read = _publish_faceless_filename_lookup(user_id, filename, faces, force_reconcile=force_reconcile)
    if published:
        return []
    started = time.monotonic()
    diagnostics = {'phase': 'acquire', 'phase_started': started, 'path': 'unknown',
                   'ids_count': None, 'existing_row_count': None, 'input_face_count': len(faces),
                   'candidate_face_count': None, 'stored_face_count': 0, 'deleted_face_count': 0,
                   'query_enumeration_ms': 0, 'existing_retrieval_complete': False}
    generation = None
    outcome = 'error'
    try:
        from processing_fence import current_fence
        if force_reconcile and current_fence(user_id, filename):
            raise FaceFilenameLookupRetryableError('Fenced destructive face reconciliation is not yet supported')
        generation, previous_ids = _begin_face_filename_write(user_id, filename, first_read=first_read)
        _face_storage_phase(diagnostics, 'prepare')
        diagnostics.update(path='indexed_point_reads' if previous_ids is not None else 'filename_query',
                           ids_count=len(previous_ids) if previous_ids is not None else None)
        result = _store_client_face_generation(user_id, filename, faces,
                                              force_reconcile=force_reconcile,
                                              generation=generation, previous_ids=previous_ids,
                                              diagnostics=diagnostics)
        outcome = 'done'
        return result
    except Exception:
        diagnostics['failure_phase'] = diagnostics['phase']
        _face_storage_phase(diagnostics, 'failure_cleanup')
        if generation is not None:
            _release_failed_face_filename_write(user_id, filename, generation)
        raise
    finally:
        phase = diagnostics['phase']
        finished = _face_storage_phase(diagnostics, phase)
        diagnostics.pop('phase_started')
        for name in ('acquire', 'prepare', 'existing_retrieval', 'mutation',
                     'finish_publication', 'failure_cleanup'):
            diagnostics.setdefault(name + '_ms', 0)
        diagnostics.update(outcome=outcome, total_ms=round((finished - started) * 1000, 3),
                           force_reconcile=force_reconcile)
        _LOGGER.info('face storage timings user=%s file=%s metrics=%s',
                     user_id, filename, json.dumps(diagnostics, sort_keys=True))


def _face_storage_phase(diagnostics, phase):
    if diagnostics is None:
        return
    now = time.monotonic()
    key = diagnostics['phase'] + '_ms'
    diagnostics[key] = round(diagnostics.get(key, 0) + (now - diagnostics['phase_started']) * 1000, 3)
    diagnostics.update(phase=phase, phase_started=now)
    return now


def _store_client_face_generation(user_id: str, filename: str, faces, *,
                                  force_reconcile: bool, generation,
                                  previous_ids: Optional[List[str]], diagnostics=None) -> List[str]:
    from face_write_batch import face_write_batch, enabled
    from processing_fence import current_fence
    use = enabled() and len(faces) > 1 and not force_reconcile and current_fence(user_id, filename) is not None
    with face_write_batch(use, lambda: _renew_face_filename_write(
            user_id, filename, generation, artifact_checks_source=True)):
        return _store_client_face_generation_rows(user_id, filename, faces,
            force_reconcile=force_reconcile, generation=generation,
            previous_ids=previous_ids, diagnostics=diagnostics)


def _store_client_face_generation_rows(user_id: str, filename: str, faces, *,
                                  force_reconcile: bool, generation,
                                  previous_ids: Optional[List[str]], diagnostics=None) -> List[str]:
    face_table_client = _CTX.get('face_table_client')
    if face_table_client is None or not isinstance(faces, list):
        return []

    candidate_faces, candidate_bboxes = _candidate_client_faces(faces)

    # Only IDs from the complete generation acquired above can bound reads.
    # Never consult or publish a whole-user summary: curation must be fresh,
    # and a filename result is not a full cache snapshot.
    if diagnostics is not None:
        diagnostics.update(candidate_face_count=len(candidate_faces), existing_row_count=0)
    _face_storage_phase(diagnostics, 'existing_retrieval')
    if previous_ids is not None:
        existing_rows = []
        for fid in previous_ids:
            try:
                row = face_table_client.get_entity(partition_key=user_id, row_key=fid)
            except ResourceNotFoundError:
                continue
            if row.get('filename') != filename:
                raise FaceFilenameLookupRetryableError('Filename lookup references another photo')
            existing_rows.append(row)
            if diagnostics is not None:
                diagnostics['existing_row_count'] = len(existing_rows)
    else:
        rows = face_table_client.query_entities(
            f"PartitionKey eq '{_escape_odata(user_id)}' and filename eq '{_escape_odata(filename)}'",
            **_face_query_request_options(),
        )
        # Azure returns a lazy paged iterable: time every page through exhaustion,
        # not just query construction. Preserve partial progress on read failure.
        existing_rows = []
        enumeration_started = time.monotonic()
        renewed_at = enumeration_started
        deadline = enumeration_started + 90

        def check_enumeration():
            nonlocal renewed_at
            now = time.monotonic()
            if now >= deadline:
                raise FaceFilenameLookupRetryableError('Filename query deadline exceeded')
            if now - renewed_at >= 30:
                _renew_face_filename_write(user_id, filename, generation)
                renewed_at = now

        try:
            pages = rows.by_page() if hasattr(rows, 'by_page') else iter([rows])
            for page in pages:
                check_enumeration()
                if diagnostics is not None:
                    diagnostics['query_pages'] = diagnostics.get('query_pages', 0) + 1
                for row in page:
                    check_enumeration()
                    existing_rows.append(row)
                    if diagnostics is not None:
                        diagnostics['existing_row_count'] = len(existing_rows)
            # Even an empty terminal continuation can consume the budget.
            check_enumeration()
        finally:
            if diagnostics is not None:
                diagnostics['query_enumeration_ms'] = round(
                    (time.monotonic() - enumeration_started) * 1000, 3)
    _face_storage_phase(diagnostics, 'mutation')
    if diagnostics is not None:
        diagnostics['existing_retrieval_complete'] = True
    existing_bboxes = [_normalize_face_bbox(row) for row in existing_rows]

    # Match by bbox overlap rather than exact pixels, so re-processing under a
    # different detector/model (the whole point of a forced re-run) still
    # recognizes an already-stored face instead of treating every detection as
    # brand new. An exact-hash id only matches when the SAME detector
    # reproduces a bit-identical bbox, which a detector swap never does.
    matches = _match_faces_by_iou(candidate_bboxes, existing_bboxes)

    stored_ids: List[str] = []
    deleted_face_ids: List[str] = []
    for new_idx, face in enumerate(candidate_faces):
        bbox = candidate_bboxes[new_idx]
        existing_idx = matches.get(new_idx)
        existing = existing_rows[existing_idx] if existing_idx is not None else None
        # Never resurrect a face the user rejected, whether or not the new
        # detection lands at the exact same pixel as the rejected one.
        if existing is not None:
            existing_rejected = bool(existing.get('rejected', False)) or str(existing.get('reviewStatus') or '').lower() == 'rejected'
            if existing_rejected:
                continue
        face_id = str(existing.get('RowKey')) if existing is not None else _deterministic_face_id(user_id, filename, face)
        embedding = face.get('embedding', [])
        if not isinstance(embedding, list):
            embedding = []
        embedding_values = [float(v) for v in embedding if isinstance(v, (int, float))]
        embedding_version = _sanitize_client_text(
            face.get('embeddingVersion') or face.get('modelTaxonomyVersion') or '',
            100,
        )
        # A non-numeric imageWidth/imageHeight/confidence (a buggy or corrupted
        # client report) must not raise here -- this writes inside the same
        # call as every other step's status update, so an uncaught exception
        # would abort the whole photo's processing-results write, not just
        # this one face.
        try:
            face_image_width = int(face.get('imageWidth', 0) or 0)
        except Exception:
            face_image_width = 0
        try:
            face_image_height = int(face.get('imageHeight', 0) or 0)
        except Exception:
            face_image_height = 0
        try:
            face_confidence = float(face.get('confidence', 0.0) or 0.0)
        except Exception:
            face_confidence = 0.0
        entity = {
            'PartitionKey': user_id,
            'RowKey': face_id,
            'filename': filename,
            'bbox': json.dumps(bbox),
            'imageWidth': face_image_width,
            'imageHeight': face_image_height,
            'confidence': face_confidence,
            'embedding': json.dumps(embedding_values),
            'identityKey': _face_identity_key(user_id, filename, face),
            'identityVersion': 'face-v1',
            'embeddingVersion': embedding_version,
            'modelTaxonomyVersion': embedding_version,
            'modelVersion': _sanitize_client_text(face.get('modelVersion') or '', 100),
            'model': _sanitize_client_text(face.get('model') or '', 100),
            'runtime': _sanitize_client_text(face.get('runtime') or '', 100),
            'detector': _sanitize_client_text(face.get('detector') or '', 50),
            'alignmentMethod': _sanitize_client_text(face.get('alignmentMethod') or '', 20),
            'alignmentFailureReason': _sanitize_client_text(face.get('alignmentFailureReason') or '', 200),
            'createdAt': face.get('createdAt') or None,
            'rejected': bool(face.get('rejected', False)),
        }
        if embedding_values and entity['confidence'] < SUSPICIOUS_FACE_CONFIDENCE:
            entity['reviewStatus'] = 'suspicious'
            entity['suspiciousReason'] = 'low_confidence'
        # Explicit client-provided values take precedence over the fresh defaults.
        if face.get('personId'):
            entity['personId'] = face.get('personId')
        if face.get('reviewStatus'):
            entity['reviewStatus'] = face.get('reviewStatus')
        if face.get('suspiciousReason'):
            entity['suspiciousReason'] = face.get('suspiciousReason')
        # Preserve the user's (and identity-propagation's) curation when this is
        # a re-detection of an already-stored face. Without this, a re-process
        # would overwrite the row and silently drop personId / confirmedByUser /
        # reviewStatus='confirmed', detaching merged clusters and reverting the
        # names the user set on the very next recluster. The new detection's
        # embedding and model versions are still stored (the point of a re-run);
        # only the human/curation signals are carried forward.
        if existing is not None:
            existing_person_id = str(existing.get('personId') or '')
            existing_confirmed = (
                bool(existing.get('confirmedByUser', False))
                or str(existing.get('reviewStatus') or '').lower() == 'confirmed'
            )
            existing_propagated = bool(existing.get('assignedByPropagation', False))
            if existing_person_id:
                entity['personId'] = existing_person_id
            if existing_confirmed:
                entity['confirmedByUser'] = True
                entity['reviewStatus'] = 'confirmed'
                entity.pop('suspiciousReason', None)
            if existing_propagated:
                entity['assignedByPropagation'] = True
            if existing_confirmed or existing_propagated:
                try:
                    entity['confidence'] = max(
                        float(entity.get('confidence', 0.0) or 0.0),
                        float(existing.get('confidence', 0.0) or 0.0),
                    )
                except Exception:
                    pass
        # Pops 'embedding' off entity (in place) into FACE_EMBEDDINGS_TABLE --
        # must run before upsert_entity below so the large array never lands
        # on the photofaces row. No-op (puts the field back) if the table
        # isn't configured, so older deploys keep today's inline behavior.
        from face_write_batch import defers_writes
        if not defers_writes(_CTX.get('face_embeddings_table_client')):
            _renew_face_filename_write(user_id, filename, generation, artifact_checks_source=True)
        _extract_and_store_face_embedding(user_id, face_id, entity, strict=True)
        if not defers_writes(face_table_client):
            _renew_face_filename_write(user_id, filename, generation, artifact_checks_source=True)
        from processing_fence import write_artifact
        write_artifact(face_table_client, entity, previous=existing, previous_known=True)
        stored_ids.append(face_id)
        if diagnostics is not None:
            diagnostics['stored_face_count'] = len(stored_ids)

    # A forced full re-run (Tools > Backfill all photos) is the browser's
    # authoritative statement of every face in this photo right now. Any
    # existing row that matched nothing this pass -- not just shifted bbox,
    # since IoU matching above already absorbs that -- genuinely has no
    # corresponding detection any more. Clean those up (and the person they
    # belonged to) so a backfill actually replaces stale clusters instead of
    # leaving them behind alongside the fresh ones. Rejected rows are explicit
    # user curation, not stale data, so they're left untouched either way.
    if force_reconcile and existing_rows:
        matched_existing_indices = set(matches.values())
        person_table_client = _CTX.get('person_table_client')
        for existing_idx, row in enumerate(existing_rows):
            if existing_idx in matched_existing_indices:
                continue
            if bool(row.get('rejected', False)) or str(row.get('reviewStatus') or '').lower() == 'rejected':
                continue
            face_id = str(row.get('RowKey') or '')
            if not face_id:
                continue
            person_id = str(row.get('personId') or '')
            person = None
            if person_id and person_table_client is not None:
                try:
                    person = person_table_client.get_entity(partition_key=user_id, row_key=person_id)
                except ResourceNotFoundError:
                    pass
            # Named/confirmed/propagated identities are curated, not stale.
            if (bool(row.get('confirmedByUser')) or bool(row.get('assignedByPropagation'))
                    or str(row.get('reviewStatus') or '').lower() == 'confirmed'
                    or (person is not None and str(person.get('name') or '').strip())):
                continue
            _renew_face_filename_write(user_id, filename, generation)
            _remove_face_person_member(person_id, face_id)
            _renew_face_filename_write(user_id, filename, generation)
            delete_face_embeddings_entry(user_id, face_id, strict=True)
            if person is not None:
                person_face_ids = json.loads(person.get('faceIds', '[]') or '[]')
                next_face_ids = [fid for fid in person_face_ids if str(fid) != face_id]
                if next_face_ids != person_face_ids:
                    _renew_face_filename_write(user_id, filename, generation)
                    if next_face_ids:
                        person['faceIds'] = json.dumps(next_face_ids)
                        person_table_client.upsert_entity(person)
                    else:
                        try:
                            person_table_client.delete_entity(partition_key=user_id, row_key=person_id)
                        except ResourceNotFoundError:
                            pass
            # Delete the source last: any earlier failure keeps it discoverable
            # by the next fresh filename query so retry can repair all shadows.
            _renew_face_filename_write(user_id, filename, generation)
            try:
                face_table_client.delete_entity(partition_key=user_id, row_key=face_id)
            except ResourceNotFoundError:
                pass
            deleted_face_ids.append(face_id)
            if diagnostics is not None:
                diagnostics['deleted_face_count'] = len(deleted_face_ids)

    # Keep the keyed photofacebyfilename lookup in sync with whatever rows
    # this call actually leaves behind for this filename -- every existing
    # row not deleted above, plus every row just written (new detections and
    # IoU-matched re-detections, which reuse an existing RowKey). Mirrors
    # exactly what a `filename eq X` query would return.
    from face_write_batch import flush
    flush()  # Never mark a filename generation complete before both tables persist.
    _face_storage_phase(diagnostics, 'finish_publication')
    if diagnostics is not None:
        diagnostics.update(stored_face_count=len(stored_ids), deleted_face_count=len(deleted_face_ids))
    _finish_face_filename_write(
        user_id, filename, generation,
        sorted({
            str(row.get('RowKey') or '') for row in existing_rows
            if str(row.get('RowKey') or '') not in deleted_face_ids
        } | set(stored_ids)),
    )

    return stored_ids


def _remove_face_person_member(person_id: str, face_id: str) -> None:
    """Remove the membership shadow; only genuine not-found is a no-op."""
    table = _CTX.get('person_members_table_client')
    if table is None or not person_id or not face_id:
        return
    try:
        table.delete_entity(partition_key=person_id, row_key=face_id)
    except ResourceNotFoundError:
        pass


def _face_cover_blob_name(user_id: str, face_id: str) -> str:
    return f'{hashlib.sha256(user_id.encode("utf-8")).hexdigest()[:16]}/{secure_filename(face_id)}.jpg'


def _face_crop_warm_limit() -> int:
    try:
        return max(0, min(8, int(os.getenv('FACE_CROP_WARM_CONCURRENCY', '2'))))
    except ValueError:
        return 2


_FACE_CROP_WARM_CONCURRENCY = _face_crop_warm_limit()
_FACE_CROP_WARM_SLOTS = threading.BoundedSemaphore(_FACE_CROP_WARM_CONCURRENCY)


def _start_face_crop_warming(user_id, filename, face_ids, get_image_bytes, rotation) -> bool:
    """Optional work: no waiting queue and no retained closures when saturated."""
    slots = _FACE_CROP_WARM_SLOTS
    if not slots.acquire(blocking=False):
        processing_diagnostics.file_event('face_cover_admission', user_id, filename,
            role=os.getenv('APP_ROLE', 'unknown'), outcome='busy')
        return False

    download_context = processing_diagnostics.media_download_context()

    def warm():
        try:
            with processing_diagnostics.media_download_scope(
                    'face_cover', user=user_id, filename=filename, context=download_context):
                _warm_face_crops_for_photo(user_id, filename, face_ids, get_image_bytes, rotation)
        finally:
            slots.release()

    try:
        threading.Thread(target=warm, name='face-crop-warm', daemon=True).start()
    except Exception:
        slots.release()
        _LOGGER.exception('Failed to start optional face crop warming')
        return False
    return True


def _warm_face_crops_for_photo(
    user_id: str, filename: str, face_ids: List[str], get_image_bytes: Callable[[], bytes], rotation: int,
) -> None:
    """Best-effort background pre-generation of each newly-detected face's
    cover-crop cache entry, run off-thread right after _store_client_face_entities
    (see that call site above) instead of waiting for a human to open the
    People page. Without this, routes/people.py's face_crop() generates each
    face's crop on first view -- download the full original, decode, crop,
    re-encode, upload -- synchronously in that request; fine for one face,
    but a library with thousands of faces nobody has ever viewed turns
    opening People into a multi-minute wait (see the 2026-09-29 forenkla-qa
    HAR investigation). get_image_bytes supplies immutable worker-preview
    bytes when available, otherwise the existing memoized original getter.
    Multiple faces share one source read, not one download per face.
    Never raises and never blocks the caller
    (run via threading.Thread) -- any face this misses just falls back to
    face_crop()'s on-demand path exactly as if this had never run.
    """
    face_table_client = _CTX.get('face_table_client')
    if not face_ids or face_table_client is None:
        return
    image_bytes: Optional[bytes] = None
    from ipwork_image import CropPreview
    source = 'preview' if isinstance(get_image_bytes, CropPreview) else 'original'
    generated, cached, failed = 0, 0, 0
    for face_id in face_ids:
        cover_blob = _face_cover_blob_name(user_id, face_id)
        try:
            if get_media_properties('cover', cover_blob):
                cached += 1
                continue  # already generated -- e.g. a re-detection of an existing face
        except Exception:
            pass
        try:
            entity = face_table_client.get_entity(partition_key=user_id, row_key=face_id)
            bbox = json.loads(entity.get('bbox') or '{}')
            img_w = int(entity.get('imageWidth', 0) or 0)
            img_h = int(entity.get('imageHeight', 0) or 0)
            if img_w <= 0 or img_h <= 0:
                failed += 1
                continue
            if image_bytes is None:
                image_bytes = get_image_bytes()
            # Reused previews contain oriented JPEG pixels, even under RAW names.
            crop_filename = 'preview.jpg' if isinstance(get_image_bytes, CropPreview) else filename
            cover_bytes = crop_face_thumbnail(image_bytes, crop_filename, bbox, img_w, img_h, rotation)
            if cover_bytes:
                upload_media_file('cover', cover_blob, cover_bytes, 'image/jpeg')
                generated += 1
            else:
                failed += 1
        except Exception:
            failed += 1
            continue
    processing_diagnostics.emit('face_cover_result', **processing_diagnostics.media_download_context(),
        role=os.getenv('APP_ROLE', 'unknown'), source=source if image_bytes is not None else 'unused',
        generated=generated, cached=cached, failed=failed,
        input_bytes=len(image_bytes) if image_bytes is not None else 0)


# --- Index files on the shared Azure Files volume -----------------------------
# INDEX_DISK_CACHE_DIR points at the mounted share (backend/tools/...). Every
# index blob (lexical, listing, slim search, sort, access, albums, people,
# vector, people/tag embeddings, explore, timeline) lives in one of four index
# containers, all of which are handed out by _get_blob_client -- so wrapping
# the client there covers every index kind at once:
#   * write-through: each upload also lands on the share (tools builds -> every
#     replica/role sees the file immediately);
#   * read-through: a download is served from the share when its ETag sidecar
#     matches the blob's current ETag (one tiny get_blob_properties), else it
#     downloads once and fills the share;
#   * warm_index_file(): streams a blob to the share without holding it in
#     memory (used at session start).
# Small blobs (manifests) bypass it: they must always be read fresh. Blob
# storage stays the source of truth; every share failure falls back to it.
INDEX_DISK_CACHE_DIR = os.getenv('INDEX_DISK_CACHE_DIR', '').strip()
INDEX_DISK_CACHE_MIN_BYTES = int(os.getenv('INDEX_DISK_CACHE_MIN_BYTES', '65536'))


def _index_container_names() -> Set[str]:
    return {
        _lexical_index_container_name(), _vector_index_container_name(),
        _people_embedding_index_container_name(), _tag_embedding_index_container_name(),
    } - {''}


class _Bytes:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def readall(self) -> bytes:
        return self._data


class _ShareBackedBlob:
    def __init__(self, inner, container: str, blob: str) -> None:
        self._inner = inner
        safe = lambda v: re.sub(r'[^A-Za-z0-9._-]', '_', v)
        self._path = os.path.join(INDEX_DISK_CACHE_DIR, safe(container), safe(blob))
        self._kind = f'{container}/{blob}'

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def _write(self, data: bytes, etag: Optional[str]) -> None:
        try:
            if not etag or len(data) < INDEX_DISK_CACHE_MIN_BYTES:
                self._forget()
                return
            os.makedirs(os.path.dirname(self._path), exist_ok=True)
            tag = f'.{os.getpid()}.{threading.get_ident()}.tmp'
            with open(self._path + tag, 'wb') as fh:
                fh.write(data)
            os.replace(self._path + tag, self._path)
            with open(self._path + '.etag' + tag, 'w') as fh:
                fh.write(etag)
            os.replace(self._path + '.etag' + tag, self._path + '.etag')
            perf_instrumentation.log_event('index_share_store', blob=self._kind, mb=round(len(data) / 1048576, 1))
        except OSError:
            _LOGGER.warning('Index share write failed for %s', self._path, exc_info=True)

    def _forget(self) -> None:
        for suffix in ('', '.etag'):
            try:
                os.remove(self._path + suffix)
            except OSError:
                pass

    def _cached_bytes(self) -> Optional[bytes]:
        try:
            with open(self._path + '.etag') as fh:
                cached = fh.read().strip()
            if not cached or str(self._inner.get_blob_properties().etag or '') != cached:
                return None
            with open(self._path, 'rb') as fh:
                return fh.read()
        except Exception:
            return None

    def upload_blob(self, data, *args, **kwargs):
        result = self._inner.upload_blob(data, *args, **kwargs)
        if isinstance(data, (bytes, bytearray)):
            etag = result.get('etag') if isinstance(result, dict) else getattr(result, 'etag', None)
            self._write(bytes(data), str(etag) if etag else None)
        else:
            self._forget()
        return result

    def upload_file(self, path: str, **kwargs):
        """Upload a finished local file and mirror it to the share, both streamed
        (never the whole payload in memory)."""
        with open(path, 'rb') as fh:
            result = self._inner.upload_blob(fh, **kwargs)
        etag = result.get('etag') if isinstance(result, dict) else getattr(result, 'etag', None)
        try:
            if not etag or os.path.getsize(path) < INDEX_DISK_CACHE_MIN_BYTES:
                self._forget()
                return result
            os.makedirs(os.path.dirname(self._path), exist_ok=True)
            tag = f'.{os.getpid()}.{threading.get_ident()}.tmp'
            shutil.copyfile(path, self._path + tag)
            os.replace(self._path + tag, self._path)
            with open(self._path + '.etag', 'w') as fh:
                fh.write(str(etag))
        except OSError:
            self._forget()
            _LOGGER.warning('Index share write failed for %s', self._path, exc_info=True)
        return result

    def fetch_to(self, dest: str) -> None:
        """Materialise the current blob at ``dest``, streaming (from the share
        when its copy is current)."""
        try:
            with open(self._path + '.etag') as fh:
                cached = fh.read().strip()
            if cached and str(self._inner.get_blob_properties().etag or '') == cached:
                shutil.copyfile(self._path, dest)
                return
        except Exception:
            pass
        downloader = self._inner.download_blob()
        with open(dest, 'wb') as fh:
            downloader.readinto(fh)

    def download_blob(self, *args, **kwargs):
        if args or kwargs:
            return self._inner.download_blob(*args, **kwargs)
        with perf_instrumentation.span('index.share.read', blob=self._kind):
            cached = self._cached_bytes()
        if cached is not None:
            perf_instrumentation.log_event('index_share_hit', blob=self._kind, mb=round(len(cached) / 1048576, 1))
            return _Bytes(cached)
        downloader = self._inner.download_blob()
        payload = downloader.readall()
        etag = getattr(getattr(downloader, 'properties', None), 'etag', None)
        self._write(payload, str(etag) if etag else None)
        return _Bytes(payload)

    def delete_blob(self, *args, **kwargs):
        self._forget()
        return self._inner.delete_blob(*args, **kwargs)

    def warm(self) -> str:
        """Ensure the share holds the blob's current version, streaming to disk
        (never the whole blob in memory). Returns 'hit' | 'filled' | 'skipped'."""
        try:
            etag = str(self._inner.get_blob_properties().etag or '')
        except Exception:
            return 'skipped'
        try:
            with open(self._path + '.etag') as fh:
                if etag and fh.read().strip() == etag:
                    return 'hit'
        except OSError:
            pass
        try:
            size = int(self._inner.get_blob_properties().size or 0)
            if size < INDEX_DISK_CACHE_MIN_BYTES:
                return 'skipped'
            os.makedirs(os.path.dirname(self._path), exist_ok=True)
            tmp = f'{self._path}.{os.getpid()}.{threading.get_ident()}.warm'
            downloader = self._inner.download_blob()
            with open(tmp, 'wb') as fh:
                downloader.readinto(fh)
            got = str(getattr(getattr(downloader, 'properties', None), 'etag', '') or '')
            if not got:
                os.remove(tmp)
                return 'skipped'
            os.replace(tmp, self._path)
            with open(self._path + '.etag', 'w') as fh:
                fh.write(got)
            return 'filled'
        except Exception:
            _LOGGER.warning('Index share warm failed for %s', self._kind, exc_info=True)
            return 'skipped'


def _get_blob_client(container_name: str, filename: str):
    blob_service_client = _CTX.get('blob_service_client')
    if not blob_service_client or not container_name:
        return None
    if not hasattr(blob_service_client, 'get_blob_client'):
        return None
    try:
        client = blob_service_client.get_blob_client(container=container_name, blob=filename)
    except Exception:
        return None
    # The SQLite search DB must live on LOCAL EPHEMERAL disk (search_db.py), never
    # on the SMB share -- so it bypasses the share-backed client.
    import index_publication
    client = index_publication.fenced(client)
    if INDEX_DISK_CACHE_DIR and container_name in _index_container_names() and '-searchdb' not in filename:
        return _ShareBackedBlob(client, container_name, filename)
    return client


def _user_index_blob_locations(user_id: str, *, include_immutable=False):
    key = str(user_id or '').strip()
    lexical = _lexical_index_container_name()
    locations = [
        (lexical, _sort_index_json_blob_name(key)),
        (lexical, _listing_index_json_blob_name(key)),
        (lexical, _access_index_json_blob_name(key)),
        (lexical, _albums_index_json_blob_name(key)),
        (lexical, _people_index_json_blob_name(key)),
        (lexical, _lexical_index_json_blob_name(key)),
        (_vector_index_container_name(), _vector_index_npz_blob_name(key)),
        (_people_embedding_index_container_name(), _people_embedding_index_npz_blob_name(key)),
        (_tag_embedding_index_container_name(), _tag_embedding_index_npz_blob_name(key)),
    ]
    if not include_immutable or not key:
        return locations
    # Purge discovery only. Session warming retains its fixed, scan-free list;
    # immutable generations/sidecars are streamed, never materialized in RAM.
    import index_artifact_cleanup
    from itertools import chain
    import sys
    return chain(locations, ((container, item.name) for container, item in
                 index_artifact_cleanup.iter_immutable_locations(sys.modules[__name__], key)))


def _purge_user_immutable_index_artifacts(user_id, kind):
    """Existing library/account purge fence owns quiescence, not read-side GC."""
    service = _CTX.get('blob_service_client')
    if service is None or not callable(getattr(service, 'get_container_client', None)):
        return
    import index_artifact_cleanup
    import sys
    # Conditional-delete failures deliberately reach the purge's retry path.
    index_artifact_cleanup.purge_immutable_artifacts(sys.modules[__name__], user_id, kinds=(kind,))


_WARM_LOCK = threading.Lock()
_WARM_LAST: Dict[str, float] = {}
INDEX_WARM_COOLDOWN_SECONDS = float(os.getenv('INDEX_WARM_COOLDOWN_SECONDS', '300'))


def warm_user_index_files(user_id: str) -> Dict[str, str]:
    """Make sure the shared volume holds the current version of every index
    blob for this user (streamed to disk, nothing held in memory). Called in the
    background at session start so later loads -- on any replica or role -- read
    local disk instead of Blob Storage. No-op without INDEX_DISK_CACHE_DIR."""
    key = str(user_id or '').strip()
    if not key or not INDEX_DISK_CACHE_DIR:
        return {}
    results: Dict[str, str] = {}
    with perf_instrumentation.span('index.share.warm', user=key):
        for container, blob in _user_index_blob_locations(key):
            client = _get_blob_client(container, blob)
            if isinstance(client, _ShareBackedBlob):
                results[f'{container}/{blob}'] = client.warm()
    perf_instrumentation.log_event(
        'index_share_warm', user=key,
        filled=sum(v == 'filled' for v in results.values()), hit=sum(v == 'hit' for v in results.values()),
        skipped=sum(v == 'skipped' for v in results.values()),
    )
    return results


def warm_user_index_files_async(user_id: str) -> bool:
    """Single-flight, cooled-down background warm. True if one was started."""
    key = str(user_id or '').strip()
    if not key or not INDEX_DISK_CACHE_DIR:
        return False
    now = time.monotonic()
    with _WARM_LOCK:
        last = _WARM_LAST.get(key)
        if last is not None and now - last < INDEX_WARM_COOLDOWN_SECONDS:
            return False
        _WARM_LAST[key] = now

    def _run() -> None:
        try:
            warm_user_index_files(key)
        except Exception:
            _LOGGER.exception('Index share warm failed for user %s', key)

    threading.Thread(target=_run, name='index-share-warm', daemon=True).start()
    return True


def upload_file_to_blob(container_name: str, filename: str, content: Union[bytes, BinaryIO], content_type: str) -> None:
    blob_client = _get_blob_client(container_name, filename)
    if blob_client is None:
        return
    blob_client.upload_blob(content, overwrite=True, content_settings=BlobContentSettings(content_type=content_type))


def download_file_from_blob(container_name: str, filename: str) -> bytes:
    blob_client = _get_blob_client(container_name, filename)
    if blob_client is None:
        raise ResourceNotFoundError('Blob storage is not configured')
    # max_concurrency=1 (the SDK default) fetches a large blob's chunks one
    # HTTP range-GET at a time -- fine for thumbnails, but measured at
    # 3000-4700ms of mostly-serial network time for 100-150MP medium-format
    # RAW originals (forenkladev, 2026-10-08: Phase One IQ4 150MP, Fujifilm
    # GFX100, Hasselblad X2D). Parallelizing those range-GETs is the fix;
    # harmless for small files since the whole-blob-in-one-request path below
    # that threshold doesn't chunk at all.
    return blob_client.download_blob(max_concurrency=4).readall()


def get_blob_properties(container_name: str, filename: str):
    blob_client = _get_blob_client(container_name, filename)
    if blob_client is None:
        raise ResourceNotFoundError('Blob storage is not configured')
    return blob_client.get_blob_properties()


def download_preview_bytes_bounded(filename: str, limit: int) -> bytes:
    container = _CTX.get('blob_thumbnail_container')
    blob = _get_blob_client(container, filename) if container else None
    if blob is None:
        raise ResourceNotFoundError('Preview storage is not configured')
    data = blob.download_blob(offset=0, length=limit + 1, max_concurrency=1,
        connection_timeout=5, read_timeout=15, retry_total=0).readall()
    import processing_metrics
    processing_metrics.add(preview_prefetch_transfer_bytes=len(data))
    if len(data) > limit:
        raise ValueError('Preview exceeds prefetch limit')
    return data


def download_media_bytes(kind: str, filename: str) -> bytes:
    if kind == 'thumbnail':
        container_name = _CTX.get('blob_thumbnail_container')
    elif kind == 'cover':
        container_name = _CTX.get('blob_cover_container') or _CTX.get('blob_thumbnail_container')
    else:
        container_name = _CTX.get('blob_image_container')
    if not container_name:
        raise ResourceNotFoundError(f'{kind} storage is not configured')
    started = time.monotonic()
    size, outcome = 0, 'error'
    try:
        data = download_file_from_blob(str(container_name), filename)
        size, outcome = len(data), 'success'
        return data
    finally:
        processing_diagnostics.media_download(kind, size, (time.monotonic() - started) * 1000, outcome)


def get_media_properties(kind: str, filename: str):
    if kind == 'thumbnail':
        container_name = _CTX.get('blob_thumbnail_container')
    elif kind == 'cover':
        container_name = _CTX.get('blob_cover_container') or _CTX.get('blob_thumbnail_container')
    else:
        container_name = _CTX.get('blob_image_container')
    if not container_name:
        raise ResourceNotFoundError(f'{kind} storage is not configured')
    props = get_blob_properties(str(container_name), filename)
    content_type = getattr(getattr(props, 'content_settings', None), 'content_type', None) or 'image/jpeg'
    return {'content_type': content_type, 'size': getattr(props, 'size', None), 'last_modified': getattr(props, 'last_modified', None)}


def upload_media_file(kind: str, filename: str, content: Union[bytes, BinaryIO], content_type: str) -> None:
    if kind == 'thumbnail':
        container_name = _CTX.get('blob_thumbnail_container')
    elif kind == 'cover':
        container_name = _CTX.get('blob_cover_container') or _CTX.get('blob_thumbnail_container')
    else:
        container_name = _CTX.get('blob_image_container')
    if not container_name:
        raise RuntimeError(f'{kind} storage is not configured')
    upload_file_to_blob(str(container_name), filename, content, content_type)


def _vector_index_container_name() -> str:
    return str(
        _CTX.get('blob_vector_index_container')
        or os.getenv('BLOB_VECTOR_INDEX_CONTAINER', 'vector-index')
    ).strip()


def get_vector_index_blob_location(user_id: str) -> Tuple[str, str]:
    """(container_name, blob_name) for user_id's vector-index .npz blob --
    mirrors get_lexical_index_blob_location, the pair a caller needs to mint
    its own SAS URL (see routes/photos.py:photos_search_index, which hands
    this straight to the browser for client-side semantic search -- Phase B
    of backend-cpu-optimization-2026-09)."""
    manifest = _load_vector_index_manifest(user_id)
    return _vector_index_container_name(), _vector_index_manifest_data_name(user_id, manifest)


def _vector_index_blob_key(user_id: str) -> str:
    return hashlib.sha256(str(user_id or '').encode('utf-8')).hexdigest()


def _vector_index_npz_blob_name(user_id: str) -> str:
    return f'{_vector_index_blob_key(user_id)}.npz'


def _vector_index_manifest_blob_name(user_id: str) -> str:
    return f'{_vector_index_blob_key(user_id)}.json'


def _vector_index_manifest_data_name(user_id: str, manifest: Dict) -> str:
    """Only an absent pointer permits the legacy alias; present pointers fail closed."""
    name = manifest.get('blobName', _vector_index_npz_blob_name(user_id))
    if (not isinstance(name, str) or
            not name.startswith(_vector_index_blob_key(user_id) + '.') or
            not name.endswith('.npz')):
        raise ValueError('invalid vector manifest blob pointer')
    return name


def _vector_index_blob_client(blob_name: str):
    container_name = _vector_index_container_name()
    return _get_blob_client(container_name, blob_name) if container_name else None


def invalidate_user_vector_index_cache(user_id: str) -> None:
    key = str(user_id or '').strip()
    if not key:
        return
    with _VECTOR_INDEX_CACHE_LOCK:
        _VECTOR_INDEX_CACHE.pop(key, None)


def delete_user_vector_index_data(user_id: str) -> None:
    """Delete a library's cached vector-index blobs (npz + manifest) and drop
    it from the in-memory cache. Best-effort: a missing blob is not an error."""
    key = str(user_id or '').strip()
    if not key:
        return
    _purge_user_immutable_index_artifacts(key, 'vector')
    for blob_name in (_vector_index_npz_blob_name(key), _vector_index_manifest_blob_name(key)):
        blob_client = _vector_index_blob_client(blob_name)
        if blob_client is None:
            continue
        try:
            blob_client.delete_blob()
        except Exception:
            pass
    invalidate_user_vector_index_cache(key)


# Shared by all four touch_user_*_index_state functions below: a burst of
# per-step metadata writes (e.g. a large upload's OCR/face/vision/geo steps
# landing for thousands of photos) each independently call
# touch_user_search_indexes_state -> all four of these, unconditionally
# rewriting every manifest blob to the SAME {dirty: True} it already said,
# plus invalidating an in-memory cache that was already invalidated one
# call ago. None of that repetition adds information a rebuild needs -- the
# per-filename dirty set (_mark_search_index_dirty_filenames) is the actual
# record of *what* changed; the manifest's dirty flag only needs to flip
# true ONCE per dirty period to tell a reader "go check". This flag is
# cleared right before each refresh_user_*_index writes its own clean
# (dirty: False) manifest -- deliberately *before*, not after, so a touch
# racing concurrently with that clean write falls through to a real write
# (worst case: its write is immediately clobbered by the clean write that
# was already in flight -- the same narrow race this code already accepted
# pre-existing) rather than seeing a stale "already dirty" flag and staying
# silently stuck at dirty=False forever.
_INDEX_MANIFEST_DIRTY_FLAGS: Dict[Tuple[str, str], bool] = {}
_INDEX_MANIFEST_DIRTY_LOCK = threading.Lock()


def _manifest_already_marked_dirty(user_id: str, kind: str) -> bool:
    key = (user_id, kind)
    with _INDEX_MANIFEST_DIRTY_LOCK:
        if _INDEX_MANIFEST_DIRTY_FLAGS.get(key):
            return True
        _INDEX_MANIFEST_DIRTY_FLAGS[key] = True
        return False


def _clear_manifest_dirty_flag(user_id: str, kind: str) -> None:
    with _INDEX_MANIFEST_DIRTY_LOCK:
        _INDEX_MANIFEST_DIRTY_FLAGS.pop((user_id, kind), None)


# Caps how often a background rebuild can actually START for one user+kind,
# independent of how often a read requests one. The per-user Lock these
# _rebuild_*_in_background functions already take only stops two rebuilds
# from running AT THE SAME TIME -- it does nothing to stop a brand new one
# from starting the instant the previous one finishes, which under a
# sustained upload (steady stream of dirty-marking writes, see
# _INDEX_MANIFEST_DIRTY_FLAGS above) plus frequent reads (e.g. a client
# polling /api/photos/search-index) can still mean near-continuous
# back-to-back rebuilds. This is a soft, in-process, best-effort cooldown
# (wall-clock, not monotonic -- consistent with this module's existing
# datetime.now(timezone.utc) style elsewhere): worst case under a clock
# adjustment is one skipped or one extra rebuild, not a correctness issue,
# since a skipped rebuild just serves the existing (still-correct, just
# staler) cached snapshot.
INDEX_REBUILD_COOLDOWN_SECONDS = float(os.getenv('INDEX_REBUILD_COOLDOWN_SECONDS', '15'))
_INDEX_REBUILD_LAST_COMPLETED_AT: Dict[Tuple[str, str], datetime] = {}
_INDEX_REBUILD_COOLDOWN_LOCK = threading.Lock()


def _index_rebuild_in_cooldown(user_id: str, kind: str) -> bool:
    with _INDEX_REBUILD_COOLDOWN_LOCK:
        last = _INDEX_REBUILD_LAST_COMPLETED_AT.get((user_id, kind))
    if last is None:
        return False
    return (datetime.now(timezone.utc) - last).total_seconds() < INDEX_REBUILD_COOLDOWN_SECONDS


def _mark_index_rebuild_completed(user_id: str, kind: str) -> None:
    with _INDEX_REBUILD_COOLDOWN_LOCK:
        _INDEX_REBUILD_LAST_COMPLETED_AT[(user_id, kind)] = datetime.now(timezone.utc)



def _defer_manifest_touch(user_id: str) -> bool:
    """Skip a dirty-manifest write while a catalog publication holds this
    library's lease; it is replayed on release (see
    index_publication.defer_dirty_touch)."""
    import index_publication
    return index_publication.defer_dirty_touch(
        _CTX.get('blob_service_client'), _lexical_index_container_name(), user_id)


def replay_catalog_dirty_touches(user_id: str) -> None:
    """Re-dirty every manifest a publication pins, after touches were deferred
    during it. Over-dirtying is safe; a lost touch would leave stale indexes."""
    key = str(user_id or '').strip()
    if not key:
        return
    for kind in ('vector', 'lexical', 'sort', 'access', 'albums'):
        _clear_manifest_dirty_flag(key, kind)
    touch_user_vector_index_state(key)
    touch_user_lexical_index_state(key)
    if not sort_index_skipped(key):
        touch_user_sort_index_state(key, touch_albums=False)
    touch_user_access_index_state(key)
    touch_user_albums_index_state(key)

def touch_user_vector_index_state(user_id: str, *, embedding_version: Optional[str] = None) -> str:
    key = str(user_id or '').strip()
    if not key:
        return ''
    if _defer_manifest_touch(key):
        return ''
    if _manifest_already_marked_dirty(key, 'vector'):
        return ''
    source_version = datetime.now(timezone.utc).isoformat()
    blob_client = _vector_index_blob_client(_vector_index_manifest_blob_name(key))
    if blob_client is not None:
        try:
            # Preserve committed NPZ/model provenance; never replace the
            # immutable pointer or relabel the base embeddings on a touch.
            try:
                props = blob_client.get_blob_properties()
            except ResourceNotFoundError:
                props = None
            if props is not None:
                manifest = json.loads(blob_client.download_blob(
                    etag=props.etag, match_condition=MatchConditions.IfNotModified,
                ).readall())
                if not isinstance(manifest, dict):
                    raise ValueError('invalid vector manifest')
            else:
                manifest = {'userId': key, 'embeddingVersion': str(
                    embedding_version or vision_utils.get_text_embedding_version())}
            if not manifest.get('dirty'):
                manifest['baseSourceVersion'] = manifest.get('sourceVersion', '')
            manifest.update(sourceVersion=source_version, dirty=True, updatedAt=source_version)
            blob_client.upload_blob(
                json.dumps(manifest, ensure_ascii=False, separators=(',', ':')).encode('utf-8'),
                overwrite=props is not None,
                content_settings=BlobContentSettings(content_type='application/json'),
                **({'etag': props.etag, 'match_condition': MatchConditions.IfNotModified} if props is not None else {}),
            )
        except Exception:
            _clear_manifest_dirty_flag(key, 'vector')  # Let a later touch retry.
    else:
        _clear_manifest_dirty_flag(key, 'vector')
    invalidate_user_vector_index_cache(key)
    return source_version



def _load_vector_index_manifest(user_id: str) -> Dict[str, str]:
    blob_client = _vector_index_blob_client(_vector_index_manifest_blob_name(user_id))
    if blob_client is None:
        return {}
    try:
        payload = blob_client.download_blob().readall()
    except Exception:
        return {}
    try:
        parsed = json.loads(payload.decode('utf-8'))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _load_vector_index_npz(user_id: str) -> Optional[VectorIndexSnapshot]:
    manifest = _load_vector_index_manifest(user_id)
    try:
        blob_name = _vector_index_manifest_data_name(user_id, manifest)
    except ValueError:
        return None
    blob_client = _vector_index_blob_client(blob_name)
    if blob_client is None:
        return None
    try:
        payload = blob_client.download_blob().readall()
    except Exception:
        return None
    try:
        with np.load(io.BytesIO(payload), allow_pickle=False) as data:
            embeddings = np.asarray(data['embeddings'], dtype=np.float32)
            row_keys_raw = data['row_keys']
            source_version = str(data['source_version'].item() if np.asarray(data['source_version']).shape == () else data['source_version'][0])
            embedding_version = str(data['embedding_version'].item() if np.asarray(data['embedding_version']).shape == () else data['embedding_version'][0])
            updated_at = str(data['updated_at'].item() if np.asarray(data['updated_at']).shape == () else data['updated_at'][0])
            row_keys_json = str(row_keys_raw.item() if np.asarray(row_keys_raw).shape == () else row_keys_raw[0])
            row_keys = json.loads(row_keys_json) if row_keys_json else []
            if not isinstance(row_keys, list):
                row_keys = []
            row_keys = [str(item) for item in row_keys if str(item).strip()]
            if embeddings.ndim != 2 or len(row_keys) != int(embeddings.shape[0]):
                return None
            return VectorIndexSnapshot(
                user_id=str(user_id),
                source_version=source_version,
                embedding_version=embedding_version,
                updated_at=updated_at,
                row_keys=row_keys,
                embeddings=embeddings,
            )
    except Exception:
        return None


def _serialize_vector_index(snapshot: VectorIndexSnapshot) -> bytes:
    buffer = io.BytesIO()
    np.savez_compressed(
        buffer,
        embeddings=np.asarray(snapshot.embeddings, dtype=np.float32),
        row_keys=np.asarray([json.dumps(snapshot.row_keys, ensure_ascii=False, separators=(',', ':'))]),
        source_version=np.asarray([snapshot.source_version]),
        embedding_version=np.asarray([snapshot.embedding_version]),
        updated_at=np.asarray([snapshot.updated_at]),
    )
    return buffer.getvalue()


def _query_projected(table, query: str, select: List[str]):
    """query_entities with a server-side column projection; tolerates clients
    that do not accept ``select`` by returning the unprojected (still lazy) query."""
    try:
        return table.query_entities(query, select=select)
    except TypeError:
        return table.query_entities(query)


def _stored_photo_vector(embedding_row: Dict, photo_embeddings_compatible: bool) -> Optional[np.ndarray]:
    """The browser-computed CLIP image embedding stored on an embeddings-table
    (or legacy inline) row as a normalized float32 unit vector, or None when the
    row has no usable one (wrong model version/dimension, malformed, zero norm)."""
    if not photo_embeddings_compatible or str(embedding_row.get('photoEmbeddingVersion') or '').strip() != PHOTO_EMBEDDING_MODEL_VERSION:
        return None
    try:
        candidate = json.loads(embedding_row.get('photoEmbedding', '[]') or '[]')
    except Exception:
        return None
    if not isinstance(candidate, list) or len(candidate) != PHOTO_EMBEDDING_DIMENSION:
        return None
    vector = np.asarray([v for v in candidate if isinstance(v, (int, float))], dtype=np.float32)
    if vector.ndim != 1 or vector.size == 0:
        return None
    norm = float(np.linalg.norm(vector))
    if norm <= 0:
        return None
    return (vector / norm).astype(np.float32, copy=False)


def _text_photo_vector(filename: str, row: Dict) -> Optional[np.ndarray]:
    """Fallback for photos without an image embedding: a text embedding of the
    photo's tag/semantic text."""
    embedding = vision_utils.encode_text_embedding(build_semantic_text(filename, row))
    if not embedding:
        return None
    vector = np.asarray(embedding, dtype=np.float32)
    if vector.ndim != 1 or vector.size == 0:
        return None
    norm = float(np.linalg.norm(vector))
    if norm <= 0:
        return None
    return (vector / norm).astype(np.float32, copy=False)


def _compute_photo_vector(
    filename: str, row: Dict, embedding_row: Dict, photo_embeddings_compatible: bool,
) -> Optional[np.ndarray]:
    """Shared per-photo vector computation for both the full vector-index
    build and the incremental merge below, so the two paths can never drift
    apart on what counts as "this photo's embedding". Returns a normalized
    unit vector, or None if no usable embedding could be found/computed.

    Prefers the browser-computed CLIP image embedding (real visual signal) over
    a text embedding of the tag list, so search isn't purely a function of
    (possibly wrong) tags; falls back to the tag-text embedding for photos that
    haven't been reprocessed with the image-embedding pipeline yet."""
    stored = _stored_photo_vector(embedding_row, photo_embeddings_compatible)
    return stored if stored is not None else _text_photo_vector(filename, row)


# Columns the vector build reads from a photo's metadata row: the text-fallback
# inputs (see build_semantic_text / effective_tags) plus a legacy inline embedding.
_VECTOR_META_COLUMNS = [
    'PartitionKey', 'RowKey', 'processing_state', 'photoEmbedding', 'photoEmbeddingVersion',
    'subjectTags', 'peopleNames', 'tags', 'objects', 'backgroundTags', 'processing_metadata',
    'locationCity', 'locationRegion', 'locationCountry', 'address', 'latitude', 'longitude',
    'exifData', 'faceCount', 'aiPersonLabel', 'caption', 'ocrText',
]


def _build_user_vector_index_snapshot(user_id: str, source_version: str) -> Optional[VectorIndexSnapshot]:
    metadata_table_client = _CTX.get('metadata_table_client')
    if metadata_table_client is None:
        return None
    embedding_version = vision_utils.get_text_embedding_version()
    # Photo embeddings only share a vector space with query text embeddings when the
    # server is actually running CLIP (not the hashing fallback, which uses a
    # different dimension/space entirely).
    photo_embeddings_compatible = vision_utils.get_text_embedding_dimension() == PHOTO_EMBEDDING_DIMENSION

    # Embeddings live in EMBEDDINGS_TABLE (see _extract_and_store_embeddings), not
    # on the photometadata row. Stream that table once and keep ONLY a compact
    # normalized float32 vector per photo -- the old code held every full
    # embeddings row (an ~8KB JSON string each) in a dict, ~1GB at 130k photos
    # before the index (itself ~266MB) was even assembled. ``None`` records "a
    # table row exists but holds no usable embedding" (-> text fallback, as before).
    stored_vectors: Dict[str, Optional[np.ndarray]] = {}
    embeddings_table_client = _CTX.get('embeddings_table_client')
    if embeddings_table_client is not None:
        try:
            for emb_row in _query_projected(
                embeddings_table_client, f"PartitionKey eq '{_escape_odata(user_id)}'",
                ['RowKey', 'photoEmbedding', 'photoEmbeddingVersion'],
            ):
                key = str(emb_row.get('RowKey') or '')
                if key:
                    stored_vectors[key] = _stored_photo_vector(emb_row, photo_embeddings_compatible)
        except Exception:
            stored_vectors = {}

    row_keys: List[str] = []
    vectors: List[np.ndarray] = []
    try:
        # Streamed metadata scan with a narrow projection (no embedding columns
        # beyond a legacy inline one, no faces/tagMetadata/...).
        for row in _query_projected(
            metadata_table_client, f"PartitionKey eq '{_escape_odata(user_id)}'", _VECTOR_META_COLUMNS,
        ):
            filename = str(row.get('RowKey') or '').strip()
            if not filename:
                continue
            if str(row.get('processing_state') or '').strip().lower() == 'deleted':
                continue
            if filename in stored_vectors:
                vector = stored_vectors.pop(filename)
                if vector is None:
                    vector = _text_photo_vector(filename, row)
            else:
                vector = _compute_photo_vector(filename, row, row, photo_embeddings_compatible)
            if vector is None:
                continue
            row_keys.append(filename)
            vectors.append(vector)
    except Exception:
        # A failed scan must not be persisted as "an empty library" (that would
        # overwrite a good index with a dirty:false empty one) -- abort the build.
        _LOGGER.exception('Vector index scan failed for user %s', user_id)
        return None
    finally:
        stored_vectors.clear()

    if not row_keys:
        return VectorIndexSnapshot(
            user_id=str(user_id),
            source_version=source_version,
            embedding_version=embedding_version,
            updated_at=source_version,
            row_keys=[],
            embeddings=np.zeros((0, 0), dtype=np.float32),
        )

    embeddings = np.vstack(vectors).astype(np.float32, copy=False)
    return VectorIndexSnapshot(
        user_id=str(user_id),
        source_version=source_version,
        embedding_version=embedding_version,
        updated_at=source_version,
        row_keys=row_keys,
        embeddings=embeddings,
    )


def _build_user_vector_index_file(user_id: str, source_version: str, workdir: str, sqlite_dir: str):
    """Disk-backed full build of the vector index: returns
    (npz_path, row_keys, embedding_version) or None if the scan failed.

    Vectors are never gathered in Python lists: stored embeddings stream into a
    raw float32 file (with a SQLite position table), the final row-ordered
    matrix streams into a second raw file, and the compressed .npz is written
    from a memory map. Peak RAM is the row-key list plus a few buffers."""
    metadata_table_client = _CTX.get('metadata_table_client')
    if metadata_table_client is None:
        return None
    embedding_version = vision_utils.get_text_embedding_version()
    compatible = vision_utils.get_text_embedding_dimension() == PHOTO_EMBEDDING_DIMENSION
    dim = int(PHOTO_EMBEDDING_DIMENSION)

    stored_path = os.path.join(workdir, 'stored.f32')
    out_path = os.path.join(workdir, 'ordered.f32')
    positions = index_files.DiskKV(sqlite_dir, 'positions.sqlite')
    stored_count = 0
    embeddings_table_client = _CTX.get('embeddings_table_client')
    try:
        with open(stored_path, 'wb') as stored_fh:
            if embeddings_table_client is not None:
                try:
                    for emb_row in _query_projected(
                        embeddings_table_client, f"PartitionKey eq '{_escape_odata(user_id)}'",
                        ['RowKey', 'photoEmbedding', 'photoEmbeddingVersion'],
                    ):
                        key = str(emb_row.get('RowKey') or '')
                        if not key:
                            continue
                        vector = _stored_photo_vector(emb_row, compatible)
                        if vector is not None and vector.size == dim:
                            stored_fh.write(vector.tobytes())
                            positions.put(key, {'p': stored_count})
                            stored_count += 1
                        else:
                            positions.put(key, {'p': -1})   # row exists but unusable -> text fallback
                except Exception:
                    _LOGGER.exception('Vector index embeddings scan failed for user %s', user_id)
                    return None
        positions.flush()
        stored = np.memmap(stored_path, dtype=np.float32, mode='r', shape=(stored_count, dim)) if stored_count else None

        row_keys: List[str] = []
        try:
            with open(out_path, 'wb') as out_fh:
                batch: List[str] = []
                batch_rows: List[Dict] = []

                def _flush() -> None:
                    pos = positions.get_many([str(r.get('RowKey')) for r in batch_rows])
                    for r in batch_rows:
                        name = str(r.get('RowKey'))
                        entry = pos.get(name)
                        if entry is None:
                            vector = _compute_photo_vector(name, r, r, compatible)
                        elif entry['p'] >= 0 and stored is not None:
                            vector = np.asarray(stored[entry['p']])
                        else:
                            vector = _text_photo_vector(name, r)
                        if vector is None or vector.size != dim:
                            continue
                        out_fh.write(np.ascontiguousarray(vector, dtype=np.float32).tobytes())
                        row_keys.append(name)
                    batch_rows.clear()

                for row in _query_projected(
                    metadata_table_client, f"PartitionKey eq '{_escape_odata(user_id)}'", _VECTOR_META_COLUMNS,
                ):
                    filename = str(row.get('RowKey') or '').strip()
                    if not filename or str(row.get('processing_state') or '').strip().lower() == 'deleted':
                        continue
                    batch_rows.append(row)
                    if len(batch_rows) >= 500:
                        _flush()
                _flush()
        except Exception:
            _LOGGER.exception('Vector index scan failed for user %s', user_id)
            return None   # never persist an empty index because a scan failed

        n = len(row_keys)
        matrix = np.memmap(out_path, dtype=np.float32, mode='r', shape=(n, dim)) if n else np.zeros((0, 0), dtype=np.float32)
        npz_path = os.path.join(workdir, 'vector.npz')
        np.savez_compressed(
            npz_path,
            embeddings=matrix,
            row_keys=np.asarray([json.dumps(row_keys, ensure_ascii=False, separators=(',', ':'))]),
            source_version=np.asarray([source_version]),
            embedding_version=np.asarray([embedding_version]),
            updated_at=np.asarray([source_version]),
        )
        del matrix, stored
        return npz_path, row_keys, embedding_version
    finally:
        positions.close()



@catalog_publisher
def refresh_user_vector_index(
    user_id: str, *, source_version: Optional[str] = None, force_full: bool = False,
    affected_filenames: Optional[Sequence[str]] = None,
    incremental_only: bool = False, previous_source_version: Optional[str] = None,
):
    """Rebuild the vector index with a disk-backed full build and publish the file.
    (The old incremental path loaded the entire existing array into RAM; nothing
    reads this index on a serving path any more, so a streamed full rebuild --
    run only on demand/by the worker -- is the safe shape.) Returns a snapshot
    carrying the row keys and versions but NOT the matrix, which now lives only in
    the published blob. Explicit affected_filenames opts into a strict bounded
    merge and returns a VectorPublication receipt (no keys/matrix). The caller
    MUST supply every changed/deleted filename since previous_source_version
    and serialize source mutations. Automatic dirty sets are incomplete and
    never used for this API. incremental_only without explicit IDs defers.
    No implicit full fallback, even when incremental_only is False. Omit both
    options to retain existing full-builder behavior."""
    key = str(user_id or '').strip()
    if not key:
        return None
    source_version = str(source_version or datetime.now(timezone.utc).isoformat())
    if affected_filenames is not None or incremental_only:
        import vector_incremental
        if affected_filenames is None or force_full:
            return None
        try:
            ids = vector_incremental.bounded_ids(affected_filenames)
            compatible = vision_utils.get_text_embedding_dimension() == PHOTO_EMBEDDING_DIMENSION

            def compute(filename, row, embedding_row):
                if embedding_row is None:
                    return _compute_photo_vector(filename, row, row, compatible)
                stored = _stored_photo_vector(embedding_row, compatible)
                return stored if stored is not None else _text_photo_vector(filename, row)

            receipt = vector_incremental.merge_and_publish(
                user=key, ids=ids, source=source_version,
                expected=str(previous_source_version or ''),
                version=vision_utils.get_text_embedding_version(), dim=PHOTO_EMBEDDING_DIMENSION,
                metadata_table=_CTX.get('metadata_table_client'),
                embeddings_table=_CTX.get('embeddings_table_client'),
                manifest_client=_vector_index_blob_client(_vector_index_manifest_blob_name(key)),
                blob_client=_vector_index_blob_client, blob_prefix=_vector_index_blob_key(key),
                compute=compute, content_settings=lambda kind: BlobContentSettings(content_type=kind),
            )
        except Exception:
            _LOGGER.exception('Vector incremental refresh deferred for user %s', key)
            return None
        _clear_manifest_dirty_flag(key, 'vector')
        invalidate_user_vector_index_cache(key)
        return receipt
    import index_publication
    # Retain captured row versions (not a set copy) for conditional dirty ack.
    dirty_to_clear = _get_dirty_search_index_filenames(key, 'vector')
    try:
        manifest_client = _vector_index_blob_client(_vector_index_manifest_blob_name(key))
        if manifest_client is None:
            raise RuntimeError('Vector manifest storage unavailable')
        # Re-arm touches BEFORE capture/build so a touch while already dirty
        # changes the manifest ETag and fences this build. Never clear this
        # flag after commit: that could erase a concurrent post-commit touch.
        _clear_manifest_dirty_flag(key, 'vector')
        index_publication.check()
        condition = index_publication.declared_build_alias_conditions(manifest_client)
        guarded_full = condition is not None
        if guarded_full:
            blob_name = _vector_index_npz_blob_name(key)
            blob_client = _vector_index_blob_client(blob_name)
            data_condition = index_publication.declared_build_alias_conditions(blob_client)
        else:
            try:
                props = manifest_client.get_blob_properties()
            except ResourceNotFoundError:
                props = None
            if props is not None and not props.etag:
                raise RuntimeError('Vector manifest ETag unavailable')
            condition = ({'overwrite': True, 'etag': props.etag,
                          'match_condition': MatchConditions.IfNotModified}
                         if props is not None else {'overwrite': False})
            data_condition = {'overwrite': False}

        with index_files.workspace() as workdir, index_files.workspace(sqlite=True) as sqlite_dir:
            built = _build_user_vector_index_file(key, source_version, workdir, sqlite_dir)
            if built is None:
                return None
            npz_path, row_keys, embedding_version = built
            if not guarded_full:
                blob_name = _vector_index_blob_key(key) + '.' + uuid.uuid4().hex + '.npz'
                blob_client = _vector_index_blob_client(blob_name)
            if blob_client is None:
                raise RuntimeError('Vector data storage unavailable')
            index_publication.check()
            with open(npz_path, 'rb') as fh:
                blob_client.upload_blob(
                    fh, **data_condition,
                    content_settings=BlobContentSettings(content_type='application/octet-stream'),
                )
            index_publication.check()
            manifest_client.upload_blob(
                json.dumps({
                    'userId': key, 'sourceVersion': source_version, 'embeddingVersion': embedding_version,
                    'rowCount': len(row_keys), 'dirty': False, 'updatedAt': source_version,
                    'blobName': blob_name, 'schemaVersion': 1,
                }, ensure_ascii=False, separators=(',', ':')).encode('utf-8'),
                content_settings=BlobContentSettings(content_type='application/json'),
                **condition,
            )
        index_publication.check()
        if dirty_to_clear:
            _clear_dirty_search_index_filenames(key, 'vector', dirty_to_clear)
        invalidate_user_vector_index_cache(key)
    except Exception as error:
        _LOGGER.exception('Vector full publication failed for user %s', key)
        index_publication.propagate_build_failure(error)
        return None
    return VectorIndexSnapshot(
        user_id=key, source_version=source_version, embedding_version=embedding_version,
        updated_at=source_version, row_keys=row_keys, embeddings=np.zeros((0, 0), dtype=np.float32),
    )


def get_user_vector_index(user_id: str, *, allow_refresh: bool = True) -> Optional[Dict[str, object]]:
    key = str(user_id or '').strip()
    if not key:
        return None

    manifest = _load_vector_index_manifest(key)
    manifest_source_version = str(manifest.get('sourceVersion') or '').strip()
    manifest_dirty = bool(manifest.get('dirty'))
    current_embedding_version = vision_utils.get_text_embedding_version()

    with _VECTOR_INDEX_CACHE_LOCK:
        cached = _VECTOR_INDEX_CACHE.get(key)
        if cached:
            if (
                cached.get('source_version') == manifest_source_version
                and cached.get('embedding_version') == current_embedding_version
                and not manifest_dirty
            ):
                return cached

    snapshot = _load_vector_index_npz(key)
    if snapshot and snapshot.source_version == manifest_source_version and snapshot.embedding_version == current_embedding_version and not manifest_dirty:
        data = {
            'source_version': snapshot.source_version,
            'embedding_version': snapshot.embedding_version,
            'updated_at': snapshot.updated_at,
            'row_keys': snapshot.row_keys,
            'embeddings': snapshot.embeddings,
        }
        with _VECTOR_INDEX_CACHE_LOCK:
            _VECTOR_INDEX_CACHE[key] = data
        return data

    if not allow_refresh:
        return None
    if not index_build_allowed():
        # Serving process: never scan the library here. The worker builds it.
        request_index_build(key, kind='vector')
        return None

    source_version = manifest_source_version or datetime.now(timezone.utc).isoformat()
    refreshed = refresh_user_vector_index(key, source_version=source_version)
    if refreshed is None:
        return None
    return {
        'source_version': refreshed.source_version,
        'embedding_version': refreshed.embedding_version,
        'updated_at': refreshed.updated_at,
        'row_keys': refreshed.row_keys,
        'embeddings': refreshed.embeddings,
    }


# --- Per-user people-embedding index (clustering) ----------------------------
# Durable counterpart to app.py's in-process _load_people_embedding_index --
# a person-level rep-embedding blob the `worker` role's clustering matcher
# can load on a cold start instead of always rebuilding from a Table Storage
# scan. At real scale (~1,913 people on the account this was built against)
# the blob is a few MB; the win is skipping the scan+rebuild's Table Storage
# round trips and unvectorized CPU cost on the first message after
# worker scales up from zero, not solving a cross-replica staleness problem
# that doesn't exist here -- `worker` runs at a confirmed maxReplicas=1
# (deploy/resources.bicep), so there is only ever one in-process cache to
# keep warm, never multiple copies to reconcile. Deliberately simpler than
# the photo vector index above: a full rebuild every time (no incremental
# per-person dirty-set merge) since a full scan is already cheap at this
# data scale, and dirty-marking only needs to flip a cheap manifest flag
# (reusing _manifest_already_marked_dirty's existing dedup) -- the actual
# rebuild stays lazy, happening on the next read that finds it dirty, not
# synchronously inside the hot per-message assignment path.
def _people_embedding_index_container_name() -> str:
    return str(
        _CTX.get('blob_people_embedding_index_container')
        or os.getenv('BLOB_PEOPLE_EMBEDDING_INDEX_CONTAINER', 'people-embedding-index')
    ).strip()


def _people_embedding_index_blob_key(user_id: str) -> str:
    return hashlib.sha256(str(user_id or '').encode('utf-8')).hexdigest()


def _people_embedding_index_npz_blob_name(user_id: str) -> str:
    return f'{_people_embedding_index_blob_key(user_id)}.npz'


def _people_embedding_index_manifest_blob_name(user_id: str) -> str:
    return f'{_people_embedding_index_blob_key(user_id)}.json'


def _people_embedding_index_blob_client(blob_name: str):
    container_name = _people_embedding_index_container_name()
    return _get_blob_client(container_name, blob_name) if container_name else None


def invalidate_user_people_embedding_index_cache(user_id: str) -> None:
    key = str(user_id or '').strip()
    if not key:
        return
    with _PEOPLE_EMBEDDING_INDEX_CACHE_LOCK:
        _PEOPLE_EMBEDDING_INDEX_CACHE.pop(key, None)


def delete_user_people_embedding_index_data(user_id: str) -> None:
    """Delete a library's cached people-embedding-index blobs (npz +
    manifest) and drop it from the in-memory cache. Best-effort: a missing
    blob is not an error. Mirrors delete_user_vector_index_data."""
    key = str(user_id or '').strip()
    if not key:
        return
    _purge_user_immutable_index_artifacts(key, 'people_embedding')
    published = _load_people_embedding_index_manifest(key).get('npzBlobName')
    blob_names = [_people_embedding_index_npz_blob_name(key), _people_embedding_index_manifest_blob_name(key)]
    # Never trust a corrupt manifest to expand an account's deletion scope.
    if (isinstance(published, str)
            and re.fullmatch(re.escape(_people_embedding_index_blob_key(key))
                             + r'\.[0-9a-f]{32}\.npz', published)):
        blob_names.append(published)
    for blob_name in blob_names:
        blob_client = _people_embedding_index_blob_client(blob_name)
        if blob_client is None:
            continue
        try:
            blob_client.delete_blob()
        except Exception:
            pass
    invalidate_user_people_embedding_index_cache(key)


# Schema version for the blob format itself, NOT an ML embedding-model
# version -- unlike the photo vector index (which must gate on CLIP model
# compatibility for query-time matching), this blob is just a faster path
# to the same repEmbedding data Table Storage already holds, already
# versioned/validated at the source (person rows' own embeddingVersion
# tracking via face rows). Bump this only if the NPZ layout changes.
_PEOPLE_EMBEDDING_INDEX_SCHEMA_VERSION = '1'


def touch_user_people_embedding_index_state(user_id: str) -> str:
    """Dirty-mark the people-embedding-index manifest. Call this (not an
    eager rebuild) wherever a person's faceIds/repEmbedding changes -- the
    actual expensive rebuild happens lazily on the next
    get_user_people_embedding_index call that finds it dirty."""
    key = str(user_id or '').strip()
    if not key:
        return ''
    if _manifest_already_marked_dirty(key, 'people_embedding'):
        return ''
    source_version = datetime.now(timezone.utc).isoformat()
    previous = _load_people_embedding_index_manifest(key)
    manifest = {
        'userId': key,
        'sourceVersion': source_version,
        'embeddingVersion': _PEOPLE_EMBEDDING_INDEX_SCHEMA_VERSION,
        'dirty': True,
        'updatedAt': source_version,
    }
    # Retain the published base provenance/pointer across dirty marking.
    for field in ('modelVersion', 'rowCount', 'npzBlobName'):
        if field in previous:
            manifest[field] = previous[field]
    manifest['baseSourceVersion'] = previous.get('baseSourceVersion') if previous.get('dirty') else previous.get('sourceVersion')
    blob_client = _people_embedding_index_blob_client(_people_embedding_index_manifest_blob_name(key))
    if blob_client is not None:
        try:
            blob_client.upload_blob(
                json.dumps(manifest, ensure_ascii=False, separators=(',', ':')).encode('utf-8'),
                overwrite=True,
                content_settings=BlobContentSettings(content_type='application/json'),
            )
        except Exception:
            pass
    invalidate_user_people_embedding_index_cache(key)
    return source_version


def _load_people_embedding_index_manifest(user_id: str) -> Dict[str, str]:
    blob_client = _people_embedding_index_blob_client(_people_embedding_index_manifest_blob_name(user_id))
    if blob_client is None:
        return {}
    try:
        payload = blob_client.download_blob().readall()
    except Exception:
        return {}
    try:
        parsed = json.loads(payload.decode('utf-8'))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _load_people_embedding_index_npz(user_id: str) -> Optional[PeopleEmbeddingIndexSnapshot]:
    manifest = _load_people_embedding_index_manifest(user_id)
    # Only an absent pointer permits the legacy alias, not a present empty or
    # invalid pointer (which could otherwise hide a failed publication).
    blob_name = manifest.get('npzBlobName', _people_embedding_index_npz_blob_name(user_id))
    if (not isinstance(blob_name, str) or len(blob_name) > 1024 or '/' in blob_name
            or not blob_name.startswith(_people_embedding_index_blob_key(user_id) + '.')
            or not blob_name.endswith('.npz')):
        return None
    blob_client = _people_embedding_index_blob_client(blob_name)
    if blob_client is None:
        return None
    try:
        payload = blob_client.download_blob().readall()
    except Exception:
        return None
    try:
        with np.load(io.BytesIO(payload), allow_pickle=False) as data:
            embeddings = np.asarray(data['embeddings'], dtype=np.float32)
            person_ids_json = str(data['person_ids'].item() if np.asarray(data['person_ids']).shape == () else data['person_ids'][0])
            people_meta_json = str(data['people_meta'].item() if np.asarray(data['people_meta']).shape == () else data['people_meta'][0])
            source_version = str(data['source_version'].item() if np.asarray(data['source_version']).shape == () else data['source_version'][0])
            embedding_version = str(data['embedding_version'].item() if np.asarray(data['embedding_version']).shape == () else data['embedding_version'][0])
            updated_at = str(data['updated_at'].item() if np.asarray(data['updated_at']).shape == () else data['updated_at'][0])
            person_ids = json.loads(person_ids_json) if person_ids_json else []
            people_meta = json.loads(people_meta_json) if people_meta_json else []
            if not isinstance(person_ids, list) or not isinstance(people_meta, list):
                return None
            person_ids = [str(item) for item in person_ids]
            if embeddings.ndim != 2 or len(person_ids) != int(embeddings.shape[0]) or len(people_meta) != len(person_ids):
                return None
            return PeopleEmbeddingIndexSnapshot(
                user_id=str(user_id),
                source_version=source_version,
                embedding_version=embedding_version,
                updated_at=updated_at,
                person_ids=person_ids,
                embeddings=embeddings,
                people_meta=people_meta,
            )
    except Exception:
        return None


def _serialize_people_embedding_index(snapshot: PeopleEmbeddingIndexSnapshot) -> bytes:
    buffer = io.BytesIO()
    extra = {}
    if hasattr(snapshot, '_incremental_rep_sizes'):
        extra['rep_sizes'] = np.asarray([json.dumps(snapshot._incremental_rep_sizes, separators=(',', ':'))])
        extra['model_version'] = np.asarray([getattr(snapshot, '_incremental_model_version', '')])
    np.savez_compressed(
        buffer,
        embeddings=np.asarray(snapshot.embeddings, dtype=np.float32),
        person_ids=np.asarray([json.dumps(snapshot.person_ids, ensure_ascii=False, separators=(',', ':'))]),
        people_meta=np.asarray([json.dumps(snapshot.people_meta, ensure_ascii=False, separators=(',', ':'))]),
        source_version=np.asarray([snapshot.source_version]),
        embedding_version=np.asarray([snapshot.embedding_version]),
        updated_at=np.asarray([snapshot.updated_at]),
        **extra,
    )
    return buffer.getvalue()


def _build_user_people_embedding_index_snapshot(user_id: str, source_version: str) -> Optional[PeopleEmbeddingIndexSnapshot]:
    person_table_client = _CTX.get('person_table_client')
    face_table_client = _CTX.get('face_table_client')
    empty = PeopleEmbeddingIndexSnapshot(
        user_id=str(user_id), source_version=source_version,
        embedding_version=_PEOPLE_EMBEDDING_INDEX_SCHEMA_VERSION, updated_at=source_version,
        person_ids=[], embeddings=np.zeros((0, 0), dtype=np.float32), people_meta=[],
    )
    empty._incremental_rep_sizes = []
    if person_table_client is None or face_table_client is None:
        return None
    try:
        # Projected to the four columns used (name/faceIds/repEmbedding + key) and
        # consumed lazily below -- never list()ed with every column.
        person_rows = person_table_client.query_entities(
            f"PartitionKey eq '{_escape_odata(user_id)}'",
            select=['RowKey', 'name', 'faceIds', 'repEmbedding'],
        )
    except Exception:
        return None

    # Active-face cross-verification, same shape as app.py's
    # _active_face_ids_for_person: a person's faceIds list is only trusted
    # for faces that ALSO point back to that person (and aren't rejected).
    # One cheap metadata-only scan (no embedding column -- this function
    # never needs individual face embeddings, only each person's own
    # repEmbedding) instead of a per-person point-read per face_id.
    try:
        face_rows = list(face_table_client.query_entities(
            f"PartitionKey eq '{_escape_odata(user_id)}'",
            select=['RowKey', 'personId', 'rejected', 'reviewStatus'],
        ))
    except Exception:
        return None
    face_owner_by_id: Dict[str, str] = {}
    for row in face_rows:
        if row.get('rejected') or str(row.get('reviewStatus') or '').strip().lower() == 'rejected':
            continue
        fid = str(row.get('RowKey') or '')
        if fid:
            face_owner_by_id[fid] = str(row.get('personId') or '')

    person_ids: List[str] = []
    people_meta: List[Dict[str, object]] = []
    raw_reps: List[np.ndarray] = []   # float32 arrays, not Python float lists (~28B per number)
    for row in person_rows:
        person_id = str(row.get('RowKey') or '')
        if not person_id:
            continue
        try:
            face_ids = [str(fid) for fid in json.loads(row.get('faceIds', '[]') or '[]')]
        except Exception:
            face_ids = []
        active_face_ids = [fid for fid in face_ids if face_owner_by_id.get(fid) == person_id]
        if not active_face_ids:
            continue
        try:
            rep = json.loads(row.get('repEmbedding', '[]') or '[]')
        except Exception:
            rep = []
        if not rep:
            continue
        person_ids.append(person_id)
        people_meta.append({'name': row.get('name', ''), 'faceIds': active_face_ids})
        raw_reps.append(np.asarray([v for v in rep if isinstance(v, (int, float))], dtype=np.float32))

    if not person_ids:
        return empty

    target_dim = max(rep.size for rep in raw_reps)
    embeddings = np.zeros((len(raw_reps), target_dim), dtype=np.float32)
    for index, rep in enumerate(raw_reps):
        width = min(rep.size, target_dim)   # longer reps truncate, shorter ones zero-pad
        embeddings[index, :width] = rep[:width]
    rep_sizes = [int(rep.size) for rep in raw_reps]
    del raw_reps
    snapshot = PeopleEmbeddingIndexSnapshot(
        user_id=str(user_id),
        source_version=source_version,
        embedding_version=_PEOPLE_EMBEDDING_INDEX_SCHEMA_VERSION,
        updated_at=source_version,
        person_ids=person_ids,
        embeddings=embeddings,
        people_meta=people_meta,
    )
    snapshot._incremental_rep_sizes = rep_sizes
    return snapshot


@catalog_publisher
def refresh_user_people_embedding_index(
    user_id: str, *, source_version: Optional[str] = None,
    affected_person_ids=None, incremental_only: bool = False,
    previous_source_version: Optional[str] = None, model_version: Optional[str] = None,
) -> Optional[object]:
    """Full snapshot by default; explicit deltas return a publication receipt.

    Incremental callers must supply a complete bounded dirty set since
    previous_source_version and the representative embedding model identity.
    Strict calls return None on any deferral, never scan or hydrate the index.
    Non-strict incompatibility/read failure falls back to the existing builder.
    Publication failures never fall back and never report success.
    """
    key = str(user_id or '').strip()
    if not key:
        return None
    source_version = str(source_version or datetime.now(timezone.utc).isoformat())
    if affected_person_ids is None and model_version is None and PEOPLE_EMBEDDING_MODEL_VERSION_HOOK:
        # Seed the full snapshot with the actual configured representative
        # lineage. Never label it with a synthetic schema/model placeholder.
        model_version = PEOPLE_EMBEDDING_MODEL_VERSION_HOOK()
    if affected_person_ids is not None:
        from people_embedding_incremental import bounded_ids, merge_and_publish
        try:
            ids = bounded_ids(affected_person_ids)
        except Exception:
            # Invalid/incomplete captures are not permission for a full scan.
            return None
        try:
            # Do not use the whole-snapshot loader or cache in this path.
            result = merge_and_publish(
                user=key, ids=ids, source=source_version,
                expected=str(previous_source_version or ''), model=str(model_version or ''),
                schema=_PEOPLE_EMBEDDING_INDEX_SCHEMA_VERSION,
                person_table=_CTX.get('person_table_client'), face_table=_CTX.get('face_table_client'),
                manifest_client=_people_embedding_index_blob_client(_people_embedding_index_manifest_blob_name(key)),
                blob_client=_people_embedding_index_blob_client,
                blob_prefix=_people_embedding_index_blob_key(key),
                content_settings=lambda mime: BlobContentSettings(content_type=mime),
            )
        except Exception as error:
            # merge_and_publish marks publication exceptions separately so a
            # failed commit cannot accidentally trigger a full fallback.
            from people_embedding_incremental import PublicationFailed
            if incremental_only or isinstance(error, PublicationFailed):
                return None
            _LOGGER.debug('People embedding merge deferred for %s; using full builder', key, exc_info=True)
        else:
            _clear_manifest_dirty_flag(key, 'people_embedding')
            invalidate_user_people_embedding_index_cache(key)
            return result
    elif incremental_only:
        return None
    import index_publication
    try:
        manifest_client = _people_embedding_index_blob_client(_people_embedding_index_manifest_blob_name(key))
        if manifest_client is None:
            raise RuntimeError('People embedding manifest storage unavailable')
        # Re-arm dirty touches before capturing the ETag, so mutations during
        # the full build fence its commit rather than being deduplicated away.
        _clear_manifest_dirty_flag(key, 'people_embedding')
        condition = index_publication.declared_build_alias_conditions(manifest_client)
        guarded_full = condition is not None
        if guarded_full:
            blob_name = _people_embedding_index_npz_blob_name(key)
            blob_client = _people_embedding_index_blob_client(blob_name)
            data_condition = index_publication.declared_build_alias_conditions(blob_client)
        else:
            condition = {'overwrite': True}
            data_condition = {'overwrite': False}
        # Older in-process fakes have no properties API. Still publish a new
        # immutable pointer; real Azure clients always take the CAS path.
        if not guarded_full and callable(getattr(manifest_client, 'get_blob_properties', None)):
            from azure.core import MatchConditions
            try:
                props = manifest_client.get_blob_properties()
            except ResourceNotFoundError as error:
                if getattr(error, 'error_code', None) not in (None, 'BlobNotFound', 'ResourceNotFound'):
                    raise
                condition = {'overwrite': False}
            else:
                if not props.etag:
                    return None
                condition = {'overwrite': True, 'etag': props.etag,
                             'match_condition': MatchConditions.IfNotModified}
    except Exception as error:
        index_publication.propagate_build_failure(error)
        return None
    snapshot = _build_user_people_embedding_index_snapshot(key, source_version)
    if snapshot is None:
        return None
    snapshot._incremental_model_version = str(model_version or '')
    container_name = _people_embedding_index_container_name()
    if container_name:
        if not guarded_full:
            blob_name = _people_embedding_index_blob_key(key) + '.' + uuid.uuid4().hex + '.npz'
            blob_client = _people_embedding_index_blob_client(blob_name)
        if blob_client is not None:
            try:
                blob_client.upload_blob(
                    _serialize_people_embedding_index(snapshot),
                    **data_condition,
                    content_settings=BlobContentSettings(content_type='application/octet-stream'),
                )
            except Exception as error:
                index_publication.propagate_build_failure(error)
                return None
        else:
            return None
        manifest = {
            'userId': key,
            'sourceVersion': snapshot.source_version,
            'embeddingVersion': snapshot.embedding_version,
            'rowCount': len(snapshot.person_ids),
            'dirty': False,
            'updatedAt': snapshot.updated_at,
            'modelVersion': snapshot._incremental_model_version,
            'npzBlobName': blob_name,
        }
        if manifest_client is not None:
            try:
                manifest_client.upload_blob(
                    json.dumps(manifest, ensure_ascii=False, separators=(',', ':')).encode('utf-8'),
                    content_settings=BlobContentSettings(content_type='application/json'),
                    **condition,
                )
            except Exception as error:
                index_publication.propagate_build_failure(error)
                return None
        else:
            return None
    else:
        return None
    with _PEOPLE_EMBEDDING_INDEX_CACHE_LOCK:
        _PEOPLE_EMBEDDING_INDEX_CACHE[key] = {
            'source_version': snapshot.source_version,
            'embedding_version': snapshot.embedding_version,
            'updated_at': snapshot.updated_at,
            'person_ids': snapshot.person_ids,
            'embeddings': snapshot.embeddings,
            'people_meta': snapshot.people_meta,
        }
    return snapshot


@_builds_only_where_allowed
def _rebuild_people_embedding_index_in_background(key: str, manifest: Dict[str, object]) -> None:
    """Mirrors _rebuild_people_index_in_background: kicks off a rebuild off
    the request thread if one isn't already running for this user, gated by
    the same _index_rebuild_in_cooldown check.

    Without this, every message that dirty-marks the manifest (i.e. nearly
    every incremental assignment) forced the NEXT get_user_people_embedding_index
    call to pay for a full person+face table scan plus NPZ/blob upload
    synchronously, inline, in the clustering worker's message loop -- a
    recurring ~18-20s stall roughly every PEOPLE_SCAN_CACHE_TTL_SECONDS,
    capping throughput far below what the dedicated faces table alone should
    allow. Serving the still-correct-as-of-last-write stale snapshot and
    refreshing off-thread removes that stall from the hot path entirely.
    """
    if _index_rebuild_in_cooldown(key, 'people_embedding'):
        return

    with _PEOPLE_EMBEDDING_INDEX_REBUILD_LOCKS.acquire_and_track(key) as acquired:
        if not acquired:
            return

        def _worker() -> None:
            try:
                source_version = str(manifest.get('sourceVersion') or '') or datetime.now(timezone.utc).isoformat()
                refresh_user_people_embedding_index(key, source_version=source_version)
                _mark_index_rebuild_completed(key, 'people_embedding')
            except Exception:
                _LOGGER.exception('Background people-embedding index rebuild failed for user %s', key)

        threading.Thread(target=_worker, name='people-embedding-index-rebuild', daemon=True).start()


def get_user_people_embedding_index(user_id: str, *, allow_refresh: bool = True) -> Optional[Dict[str, object]]:
    key = str(user_id or '').strip()
    if not key:
        return None

    manifest = _load_people_embedding_index_manifest(key)
    manifest_source_version = str(manifest.get('sourceVersion') or '').strip()
    manifest_dirty = bool(manifest.get('dirty'))

    with _PEOPLE_EMBEDDING_INDEX_CACHE_LOCK:
        cached = _PEOPLE_EMBEDDING_INDEX_CACHE.get(key)
        if cached and cached.get('source_version') == manifest_source_version:
            return cached
        if cached and manifest_dirty:
            # Dirty just means a newer sourceVersion was stamped by a
            # touch_* call -- the cached snapshot is still correct as of its
            # own source_version, just not the very latest. Serve it
            # immediately and refresh off-thread instead of blocking here.
            _rebuild_people_embedding_index_in_background(key, manifest)
            return cached

    snapshot = _load_people_embedding_index_npz(key)
    if snapshot and snapshot.source_version == manifest_source_version:
        data = {
            'source_version': snapshot.source_version,
            'embedding_version': snapshot.embedding_version,
            'updated_at': snapshot.updated_at,
            'person_ids': snapshot.person_ids,
            'embeddings': snapshot.embeddings,
            'people_meta': snapshot.people_meta,
        }
        with _PEOPLE_EMBEDDING_INDEX_CACHE_LOCK:
            _PEOPLE_EMBEDDING_INDEX_CACHE[key] = data
        return data
    if snapshot and manifest_dirty:
        data = {
            'source_version': snapshot.source_version,
            'embedding_version': snapshot.embedding_version,
            'updated_at': snapshot.updated_at,
            'person_ids': snapshot.person_ids,
            'embeddings': snapshot.embeddings,
            'people_meta': snapshot.people_meta,
        }
        with _PEOPLE_EMBEDDING_INDEX_CACHE_LOCK:
            _PEOPLE_EMBEDDING_INDEX_CACHE[key] = data
        _rebuild_people_embedding_index_in_background(key, manifest)
        return data

    if not allow_refresh:
        return None
    if not index_build_allowed():
        # Serving process: never scan the library here. The worker builds it.
        request_index_build(key, kind='people_embedding')
        return None

    source_version = manifest_source_version or datetime.now(timezone.utc).isoformat()
    refreshed = refresh_user_people_embedding_index(key, source_version=source_version)
    if refreshed is None:
        return None
    return {
        'source_version': refreshed.source_version,
        'embedding_version': refreshed.embedding_version,
        'updated_at': refreshed.updated_at,
        'person_ids': refreshed.person_ids,
        'embeddings': refreshed.embeddings,
        'people_meta': refreshed.people_meta,
    }


# --- Per-user tag-embedding index --------------------------------------------
# Lets search expand an out-of-vocabulary query word (e.g. "puppy") to
# whichever of a user's *actual* tags are nearest to it in CLIP's embedding
# space (e.g. "dog"), the same generalization Apple's NLEmbedding gives their
# fixed-taxonomy tagger (see machinelearning.apple.com/research/on-device-scene-analysis
# and WWDC19's "Advances in Natural Language Framework"). Real CLIP text
# embeddings are only ever available where torch/open_clip are installed --
# ipworker, never the plain backend role that serves /photos/search (see
# docs/ipworker-architecture.md) -- so this mirrors the vector index's
# blob-cache-plus-dirty-flag shape exactly, but the expensive rebuild is only
# ever attempted where vision_utils.image_encoder_available() is true
# (_build_user_tag_embedding_index_snapshot short-circuits otherwise). Reading
# the cached result back is pure numpy, so backend can do that part fine.
_TAG_EMBEDDING_INDEX_CACHE_LOCK = threading.RLock()
_TAG_EMBEDDING_INDEX_CACHE: Dict[str, Dict[str, object]] = _BoundedCache(1)
_TAG_EMBEDDING_INDEX_SCHEMA_VERSION = 'v2'  # v2: excludes reverse-geocoded/GPS pseudo-tags


def _tag_embedding_index_container_name() -> str:
    return str(
        _CTX.get('blob_tag_embedding_index_container')
        or os.getenv('BLOB_TAG_EMBEDDING_INDEX_CONTAINER', 'tag-embedding-index')
    ).strip()


def _tag_embedding_index_blob_key(user_id: str) -> str:
    return hashlib.sha256(str(user_id or '').encode('utf-8')).hexdigest()


def _tag_embedding_index_npz_blob_name(user_id: str) -> str:
    return f'{_tag_embedding_index_blob_key(user_id)}.npz'


def _tag_embedding_index_manifest_blob_name(user_id: str) -> str:
    return f'{_tag_embedding_index_blob_key(user_id)}.json'


def _tag_embedding_index_blob_client(blob_name: str):
    container_name = _tag_embedding_index_container_name()
    return _get_blob_client(container_name, blob_name) if container_name else None


def invalidate_user_tag_embedding_index_cache(user_id: str) -> None:
    key = str(user_id or '').strip()
    if not key:
        return
    with _TAG_EMBEDDING_INDEX_CACHE_LOCK:
        _TAG_EMBEDDING_INDEX_CACHE.pop(key, None)


def delete_user_tag_embedding_index_data(user_id: str) -> None:
    key = str(user_id or '').strip()
    if not key:
        return
    _purge_user_immutable_index_artifacts(key, 'tag_embedding')
    manifest = _load_tag_embedding_index_manifest(key)
    names = [_tag_embedding_index_npz_blob_name(key), _tag_embedding_index_manifest_blob_name(key)]
    for field, suffix in [('npzBlobName', '.npz'), ('blobName', '.npz'),
                          ('contributionBlobName', '.sqlite'), ('stateBlobName', '.sqlite')]:
        name = manifest.get(field)
        if (isinstance(name, str) and re.fullmatch(re.escape(_tag_embedding_index_blob_key(key))
                + r'\.[0-9a-f]{32}' + re.escape(suffix), name)):
            names.append(name)
    for blob_name in names:
        blob_client = _tag_embedding_index_blob_client(blob_name)
        if blob_client is None:
            continue
        try:
            blob_client.delete_blob()
        except Exception:
            pass
    invalidate_user_tag_embedding_index_cache(key)


def touch_user_tag_embedding_index_state(user_id: str) -> str:
    key = str(user_id or '').strip()
    if not key:
        return ''
    if _manifest_already_marked_dirty(key, 'tag_embedding'):
        return ''
    published = False
    try:
        source_version = datetime.now(timezone.utc).isoformat()
        blob_client = _tag_embedding_index_blob_client(_tag_embedding_index_manifest_blob_name(key))
        from tag_embedding_incremental import _manifest
        from azure.core import MatchConditions
        previous, etag = _manifest(blob_client, allow_missing=True)
        # Dirty sourceVersion is NOT the source represented by the NPZ or
        # sidecar. Preserve the real model and base across repeated touches,
        # including default full generations without contribution state.
        manifest = dict(previous) if previous else {
            'userId': key,
            'schemaVersion': _TAG_EMBEDDING_INDEX_SCHEMA_VERSION,
            'embeddingVersion': vision_utils.get_text_embedding_version(),
        }
        manifest.update(sourceVersion=source_version, dirty=True, updatedAt=source_version,
                        baseSourceVersion=previous.get('baseSourceVersion') if previous.get('dirty')
                        else previous.get('sourceVersion'))
        condition = ({'overwrite': True, 'etag': etag, 'match_condition': MatchConditions.IfNotModified}
                     if etag is not None else {'overwrite': False})
        blob_client.upload_blob(
            json.dumps(manifest, ensure_ascii=False, separators=(',', ':')).encode('utf-8'),
            content_settings=BlobContentSettings(content_type='application/json'),
            **condition,
        )
        published = True
    except Exception:
        return ''
    finally:
        # The latch certifies a durable write, not an attempted write. Missing
        # clients and failures at any stage must permit the next caller retry.
        if not published:
            _clear_manifest_dirty_flag(key, 'tag_embedding')
    invalidate_user_tag_embedding_index_cache(key)
    return source_version


def _load_tag_embedding_index_manifest(user_id: str) -> Dict[str, str]:
    blob_client = _tag_embedding_index_blob_client(_tag_embedding_index_manifest_blob_name(user_id))
    if blob_client is None:
        return {}
    try:
        payload = blob_client.download_blob().readall()
    except Exception:
        return {}
    try:
        parsed = json.loads(payload.decode('utf-8'))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _load_tag_embedding_index_npz(user_id: str, manifest=None) -> Optional[TagEmbeddingIndexSnapshot]:
    manifest = _load_tag_embedding_index_manifest(user_id) if manifest is None else manifest
    name = manifest.get('npzBlobName', _tag_embedding_index_npz_blob_name(user_id))
    if (not isinstance(name, str) or not name.startswith(_tag_embedding_index_blob_key(user_id) + '.')
            or not name.endswith('.npz') or '/' in name or len(name) > 1024):
        return None
    blob_client = _tag_embedding_index_blob_client(name)
    if blob_client is None:
        return None
    try:
        payload = blob_client.download_blob().readall()
    except Exception:
        return None
    try:
        with np.load(io.BytesIO(payload), allow_pickle=False) as data:
            embeddings = np.asarray(data['embeddings'], dtype=np.float32)
            tags_raw = data['tags']
            source_version = str(data['source_version'].item() if np.asarray(data['source_version']).shape == () else data['source_version'][0])
            embedding_version = str(data['embedding_version'].item() if np.asarray(data['embedding_version']).shape == () else data['embedding_version'][0])
            updated_at = str(data['updated_at'].item() if np.asarray(data['updated_at']).shape == () else data['updated_at'][0])
            tags_json = str(tags_raw.item() if np.asarray(tags_raw).shape == () else tags_raw[0])
            tags = json.loads(tags_json) if tags_json else []
            if not isinstance(tags, list):
                tags = []
            tags = [str(item) for item in tags if str(item).strip()]
            if embeddings.ndim != 2 or len(tags) != int(embeddings.shape[0]):
                return None
            return TagEmbeddingIndexSnapshot(
                user_id=str(user_id),
                source_version=source_version,
                embedding_version=embedding_version,
                updated_at=updated_at,
                tags=tags,
                embeddings=embeddings,
            )
    except Exception:
        return None


def _serialize_tag_embedding_index(snapshot: TagEmbeddingIndexSnapshot) -> bytes:
    buffer = io.BytesIO()
    np.savez_compressed(
        buffer,
        embeddings=np.asarray(snapshot.embeddings, dtype=np.float32),
        tags=np.asarray([json.dumps(snapshot.tags, ensure_ascii=False, separators=(',', ':'))]),
        source_version=np.asarray([snapshot.source_version]),
        embedding_version=np.asarray([snapshot.embedding_version]),
        updated_at=np.asarray([snapshot.updated_at]),
    )
    return buffer.getvalue()


_TAG_META_COLUMNS = [
    'PartitionKey', 'RowKey', 'subjectTags', 'peopleNames', 'tags', 'objects', 'backgroundTags',
    'processing_metadata', 'faceCount', 'aiPersonLabel',
]


def _build_user_tag_embedding_index_snapshot(user_id: str, source_version: str, *, contribution_hook=None,
                                             known_vectors=None) -> Optional[TagEmbeddingIndexSnapshot]:
    import index_progress
    # The one guard that matters: only ever build where real CLIP is loaded.
    # Building this from the backend role would silently produce hash-
    # fallback vectors that could never meaningfully compare against the
    # static common-word CLIP table search_photos() looks query words up in.
    if not vision_utils.image_encoder_available():
        return None
    metadata_table_client = _CTX.get('metadata_table_client')
    if metadata_table_client is None:
        return None
    embedding_version = vision_utils.get_text_embedding_version()
    # Only the distinct tag strings matter: stream the rows with just the columns
    # effective_tags reads (previously every column -- embeddings, OCR, ... -- of
    # every photo was loaded into one list first).
    tag_set = set()
    try:
        for row in table_scan.scan_partition(
            metadata_table_client.query_entities, f"PartitionKey eq '{_escape_odata(user_id)}'",
            select=_TAG_META_COLUMNS,
        ):
            if contribution_hook is not None:
                contribution_hook(row)
            tag_set.update(effective_tags(row))
            index_progress.completed()
    except Exception:
        _LOGGER.exception('Tag embedding index scan failed for user %s', user_id)
        return None   # never persist "no tags" because a scan failed
    tags = sorted(tag_set)
    if not tags:
        return TagEmbeddingIndexSnapshot(
            user_id=str(user_id), source_version=source_version, embedding_version=embedding_version,
            updated_at=source_version, tags=[], embeddings=np.zeros((0, 0), dtype=np.float32),
        )

    # Complete bounded encoding batches so a large vocabulary reports real
    # work to Vision's watchdog. A blocked encoder emits no progress.
    from tag_embedding_incremental import ENCODE_BATCH
    # Vectors already published for this model are reused verbatim; only new tags are encoded.
    reused = known_vectors.lookup(tags) if known_vectors is not None else {}

    def encode(names):
        raw = []
        for start in range(0, len(names), ENCODE_BATCH):
            batch = names[start:start + ENCODE_BATCH]
            encoded = vision_utils.encode_text_embeddings_batch(batch)
            if not encoded or len(encoded) != len(batch):
                return None
            raw.extend(encoded)
            index_progress.completed()
        array = np.asarray(raw, dtype=np.float32)
        if array.size:
            norms = np.linalg.norm(array, axis=1, keepdims=True)
            norms[norms == 0] = 1.0
            array = (array / norms).astype(np.float32, copy=False)
        return array

    fresh = encode([tag for tag in tags if tag not in reused])
    if fresh is None:
        return None
    if reused and fresh.size and fresh.shape[1] != known_vectors.dim:
        reused = {}   # model dimension changed: reuse nothing, encode every tag
        fresh = encode(tags)
        if fresh is None:
            return None
    width = fresh.shape[1] if fresh.size else known_vectors.dim
    matrix = np.zeros((len(tags), width), dtype=np.float32)
    fresh_rows = iter(fresh)
    for position, tag in enumerate(tags):
        matrix[position] = reused[tag] if tag in reused else next(fresh_rows)
    return TagEmbeddingIndexSnapshot(
        user_id=str(user_id), source_version=source_version, embedding_version=embedding_version,
        updated_at=source_version, tags=tags, embeddings=matrix,
    )


@model_tag_publisher
def refresh_user_tag_embedding_index(
    user_id: str, *, source_version: Optional[str] = None,
    affected_filenames=None, previous_source_version: Optional[str] = None,
    model_version: Optional[str] = None, incremental_only: bool = False,
    bootstrap_incremental: bool = False,
) -> Optional[object]:
    """Full streamed build by default; explicit deltas never fall back to scans.

    bootstrap_incremental seeds per-photo contributions in the existing full
    scan and publishes immutable NPZ/SQLite with manifest CAS. Delta callers
    must certify complete coverage since previous_source_version and serialize
    source mutations; dirty-touch notifications alone are NOT such coverage.
    model_version must match the real encoder's version. Returns a bounded
    publication receipt for deltas, a snapshot for full/bootstrap, None on defer.
    """
    key = str(user_id or '').strip()
    if not key:
        return None
    source_version = str(source_version or datetime.now(timezone.utc).isoformat())
    if affected_filenames is not None or bootstrap_incremental or incremental_only:
        if (not vision_utils.image_encoder_available() or
                model_version != vision_utils.get_text_embedding_version() or
                (bootstrap_incremental and (affected_filenames is not None or incremental_only))):
            return None
        from tag_embedding_incremental import bounded_ids, bootstrap_and_publish, merge_and_publish
        try:
            def checked_encode(tags):
                if vision_utils.get_text_embedding_version() != model_version:
                    raise ValueError('tag model changed before encoding')
                encoded = vision_utils.encode_text_embeddings_batch(tags)
                if vision_utils.get_text_embedding_version() != model_version:
                    raise ValueError('tag model changed during encoding')
                return encoded

            def checked_build(hook, known=None):
                built = _build_user_tag_embedding_index_snapshot(
                    key, source_version, contribution_hook=hook, known_vectors=known)
                if vision_utils.get_text_embedding_version() != model_version:
                    raise ValueError('tag model changed during bootstrap')
                return built

            options = dict(user=key, source=source_version, model=model_version,
                           schema=_TAG_EMBEDDING_INDEX_SCHEMA_VERSION, columns=_TAG_META_COLUMNS,
                           effective=effective_tags,
                           manifest_client=_tag_embedding_index_blob_client(_tag_embedding_index_manifest_blob_name(key)),
                           blob_client=_tag_embedding_index_blob_client, blob_prefix=_tag_embedding_index_blob_key(key),
                           content_settings=lambda mime: BlobContentSettings(content_type=mime))
            if bootstrap_incremental:
                from tag_embedding_incremental import known_vectors
                with known_vectors(user=key, model=model_version, schema=_TAG_EMBEDDING_INDEX_SCHEMA_VERSION,
                                   manifest_client=options['manifest_client'],
                                   blob_client=options['blob_client']) as known:
                    result = bootstrap_and_publish(
                        **options, build=lambda hook: checked_build(hook, known))
            elif affected_filenames is not None:
                result = merge_and_publish(**options, ids=bounded_ids(affected_filenames),
                                           expected=str(previous_source_version or ''),
                                           table=_CTX.get('metadata_table_client'),
                                           encode=checked_encode)
            else:
                return None
        except Exception:
            _LOGGER.debug('Tag embedding incremental publication deferred for %s', key, exc_info=True)
            return None
        _clear_manifest_dirty_flag(key, 'tag_embedding')
        invalidate_user_tag_embedding_index_cache(key)
        return result
    import index_publication
    try:
        manifest_client = _tag_embedding_index_blob_client(_tag_embedding_index_manifest_blob_name(key))
        # Capture before the original full scan. A concurrent touch/publisher
        # must prevent this build from advertising a stale generation.
        _clear_manifest_dirty_flag(key, 'tag_embedding')
        condition = index_publication.declared_build_alias_conditions(manifest_client)
        guarded_full = condition is not None
        if guarded_full:
            blob_name = _tag_embedding_index_npz_blob_name(key)
            blob_client = _tag_embedding_index_blob_client(blob_name)
            data_condition = index_publication.declared_build_alias_conditions(blob_client)
        else:
            from tag_embedding_incremental import _manifest
            from azure.core import MatchConditions
            _, etag = _manifest(manifest_client, allow_missing=True)
            condition = ({'overwrite': True, 'etag': etag, 'match_condition': MatchConditions.IfNotModified}
                         if etag is not None else {'overwrite': False})
            data_condition = {'overwrite': False}
    except Exception as error:
        index_publication.propagate_build_failure(error)
        # Retain the default builder/owner behavior even when publication is
        # unavailable, but never upload or report success without a capture.
        manifest_client = None
    snapshot = _build_user_tag_embedding_index_snapshot(key, source_version)
    if snapshot is None or manifest_client is None:
        return None
    container_name = _tag_embedding_index_container_name()
    if container_name:
        if not guarded_full:
            blob_name = _tag_embedding_index_blob_key(key) + '.' + uuid.uuid4().hex + '.npz'
            blob_client = _tag_embedding_index_blob_client(blob_name)
        if blob_client is not None:
            try:
                blob_client.upload_blob(
                    _serialize_tag_embedding_index(snapshot),
                    **data_condition,
                    content_settings=BlobContentSettings(content_type='application/octet-stream'),
                )
            except Exception as error:
                index_publication.propagate_build_failure(error)
                return None
        else:
            return None
        manifest = {
            'userId': key,
            'sourceVersion': snapshot.source_version,
            'schemaVersion': _TAG_EMBEDDING_INDEX_SCHEMA_VERSION,
            'embeddingVersion': snapshot.embedding_version,
            'tagCount': len(snapshot.tags),
            'dirty': False,
            'updatedAt': snapshot.updated_at,
            'npzBlobName': blob_name,
        }
        if manifest_client is not None:
            try:
                manifest_client.upload_blob(
                    json.dumps(manifest, ensure_ascii=False, separators=(',', ':')).encode('utf-8'),
                    content_settings=BlobContentSettings(content_type='application/json'),
                    **condition,
                )
            except Exception as error:
                index_publication.propagate_build_failure(error)
                return None
        else:
            return None
    else:
        return None
    with _TAG_EMBEDDING_INDEX_CACHE_LOCK:
        _TAG_EMBEDDING_INDEX_CACHE[key] = {
            'source_version': snapshot.source_version,
            'embedding_version': snapshot.embedding_version,
            'updated_at': snapshot.updated_at,
            'tags': snapshot.tags,
            'embeddings': snapshot.embeddings,
        }
    return snapshot


def get_user_tag_embedding_index(user_id: str, *, allow_refresh: bool = True) -> Optional[Dict[str, object]]:
    key = str(user_id or '').strip()
    if not key:
        return None

    manifest = _load_tag_embedding_index_manifest(key)
    manifest_source_version = str(manifest.get('sourceVersion') or '').strip()
    manifest_dirty = bool(manifest.get('dirty')) or manifest.get('schemaVersion') != _TAG_EMBEDDING_INDEX_SCHEMA_VERSION
    current_embedding_version = vision_utils.get_text_embedding_version()

    with _TAG_EMBEDDING_INDEX_CACHE_LOCK:
        cached = _TAG_EMBEDDING_INDEX_CACHE.get(key)
        if cached:
            if (
                cached.get('source_version') == manifest_source_version
                and cached.get('embedding_version') == current_embedding_version
                and not manifest_dirty
            ):
                return cached

    snapshot = _load_tag_embedding_index_npz(key, manifest)
    if snapshot and snapshot.source_version == manifest_source_version and snapshot.embedding_version == current_embedding_version and not manifest_dirty:
        data = {
            'source_version': snapshot.source_version,
            'embedding_version': snapshot.embedding_version,
            'updated_at': snapshot.updated_at,
            'tags': snapshot.tags,
            'embeddings': snapshot.embeddings,
        }
        with _TAG_EMBEDDING_INDEX_CACHE_LOCK:
            _TAG_EMBEDDING_INDEX_CACHE[key] = data
        return data

    if not allow_refresh:
        return None
    if DURABLE_INDEX_UPDATES:
        # Even the model owner uses the durable worker policy so cold builds
        # seed the tag contribution sidecar. Read paths never do a legacy
        # untracked full build (and core never attempts to load CLIP).
        request_index_build(key, kind='tag_embedding')
        return None
    model_owner = (DURABLE_INDEX_UPDATES and os.getenv('APP_ROLE', '').strip().lower() == 'vision'
                   and vision_utils.image_encoder_available())
    if not index_build_allowed() and not model_owner:
        # Model-dependent tag maintenance stays with the vision owner.
        if not DURABLE_INDEX_UPDATES:
            request_index_build(key, kind='tag_embedding')
        return None

    source_version = manifest_source_version or datetime.now(timezone.utc).isoformat()
    refreshed = refresh_user_tag_embedding_index(key, source_version=source_version)
    if refreshed is None:
        return None
    return {
        'source_version': refreshed.source_version,
        'embedding_version': refreshed.embedding_version,
        'updated_at': refreshed.updated_at,
        'tags': refreshed.tags,
        'embeddings': refreshed.embeddings,
    }


def nearest_tags_for_word(
    word_embedding: List[float],
    tag_index: Dict[str, object],
    *,
    top_k: int = 3,
    min_similarity: float = 0.75,
) -> List[str]:
    """Cosine-similarity nearest neighbors of `word_embedding` among a user's
    actual tags -- pure numpy, safe to call from the backend role. Used to
    expand an out-of-vocabulary query word (looked up in the static
    common-word CLIP table) to whichever real tags in this library are
    semantically closest to it."""
    if not word_embedding or not tag_index:
        return []
    tags = tag_index.get('tags') or []
    embeddings = tag_index.get('embeddings')
    if not tags or not isinstance(embeddings, np.ndarray) or embeddings.ndim != 2 or embeddings.shape[0] == 0:
        return []
    query = np.asarray(word_embedding, dtype=np.float32)
    if query.ndim != 1 or query.size != embeddings.shape[1]:
        return []
    norm = float(np.linalg.norm(query))
    if norm <= 0:
        return []
    query = query / norm
    scores = embeddings @ query
    candidate_count = min(top_k, scores.size)
    if candidate_count <= 0:
        return []
    ranked_indices = np.argsort(scores)[::-1][:candidate_count]
    return [tags[int(idx)] for idx in ranked_indices if scores[int(idx)] >= min_similarity]


_LEXICAL_INDEX_SCHEMA_VERSION = 'v1'
# The only two fields no consumer of the lexical index (search's lexical/
# location/people/date matching, or any of the other listing endpoints that
# still read the raw scan) needs -- both are large JSON float arrays already
# available, compactly, via the vector index above. Excluding just these two
# (rather than an include-list of what search *does* need) means a future
# schema field automatically flows through the index without anyone having
# to remember to add it to a select list.
_LEXICAL_INDEX_EXCLUDED_FIELDS = {'photoEmbedding', 'semanticEmbedding'}
_LEXICAL_INDEX_CACHE_LOCK = threading.RLock()
_LEXICAL_INDEX_CACHE: Dict[str, Dict[str, object]] = _serve_only_cache()
# Coalesces concurrent rebuilds for the same user onto one expensive Table
# scan -- a gap the vector index above still has (see _KeyedLockRegistry).
_LEXICAL_INDEX_REBUILD_LOCKS = _KeyedLockRegistry()


def _lexical_index_container_name() -> str:
    return str(
        _CTX.get('blob_lexical_index_container')
        or os.getenv('BLOB_LEXICAL_INDEX_CONTAINER', 'lexical-index')
    ).strip()


def _lexical_index_json_blob_name(user_id: str) -> str:
    return f'{_vector_index_blob_key(user_id)}.json.gz'


def get_lexical_index_blob_location(user_id: str) -> Tuple[str, str]:
    """(container_name, blob_name) for user_id's lexical index data blob --
    the pair a caller needs to mint its own SAS URL (see
    routes/photos.py:photos_search_index, which hands this blob straight to
    the browser for client-side lexical search instead of proxying it
    through a backend request)."""
    # Snapshot data is immutable now; SAS consumers must use the same pointer
    # as the server loader rather than the obsolete fixed-name alias.
    name = _lexical_index_data_blob_name(user_id, _load_lexical_index_manifest(user_id))
    if name is None:
        raise ValueError('Invalid lexical snapshot pointer')
    return _lexical_index_container_name(), name


def _lexical_index_manifest_blob_name(user_id: str) -> str:
    return f'{_vector_index_blob_key(user_id)}.json'


def _lexical_index_blob_client(blob_name: str):
    container_name = _lexical_index_container_name()
    return _get_blob_client(container_name, blob_name) if container_name else None


def invalidate_user_lexical_index_cache(user_id: str) -> None:
    key = str(user_id or '').strip()
    if not key:
        return
    with _LEXICAL_INDEX_CACHE_LOCK:
        _LEXICAL_INDEX_CACHE.pop(key, None)


# --- "Listing" projection of the lexical index -------------------------------
# A narrower blob (PHOTO_LIST_SELECT_FIELDS only -- no ocrText, tagMetadata,
# weakTags, objects, faces, processing_metadata) for plain gallery/timeline
# browsing, which never needs those heavier search-only fields. Written as a
# side effect of refresh_user_lexical_index (same rows, same rebuild pass --
# no extra Table Storage reads), so it's always in lockstep with the lexical
# index rather than having its own independent dirty/rebuild cycle. Lives in
# the same container, just a differently-named blob pair.
_LISTING_INDEX_CACHE_LOCK = threading.RLock()
_LISTING_INDEX_CACHE: Dict[str, Dict[str, object]] = _serve_only_cache()


def _listing_index_json_blob_name(user_id: str) -> str:
    return f'{_vector_index_blob_key(user_id)}-listing.json.gz'


def _listing_index_manifest_blob_name(user_id: str) -> str:
    return f'{_vector_index_blob_key(user_id)}-listing.json'


def _listing_index_blob_client(blob_name: str):
    container_name = _lexical_index_container_name()
    return _get_blob_client(container_name, blob_name) if container_name else None


def invalidate_user_listing_index_cache(user_id: str) -> None:
    key = str(user_id or '').strip()
    if not key:
        return
    with _LISTING_INDEX_CACHE_LOCK:
        _LISTING_INDEX_CACHE.pop(key, None)


def _load_gz_json_index_blob(kind: str, user_id: str, blob_client) -> Optional['LexicalIndexSnapshot']:
    """Shared, instrumented loader for the gzip+JSON index blobs (lexical,
    listing, sort). Separate spans for download / gunzip / json-parse so the
    PERF log shows which phase dominates and how much RSS each one adds."""
    if blob_client is None:
        return None
    try:
        with perf_instrumentation.span(f'index.{kind}.download', user=user_id):
            payload = blob_client.download_blob().readall()
    except Exception:
        return None
    try:
        with perf_instrumentation.span(f'index.{kind}.gunzip', user=user_id, gz_mb=round(len(payload) / 1048576, 1)):
            raw = gzip.decompress(payload)
        del payload
        with perf_instrumentation.span(f'index.{kind}.json_parse', user=user_id, raw_mb=round(len(raw) / 1048576, 1)):
            parsed = json.loads(raw)
        del raw
        rows = parsed.get('rows')
        if not isinstance(rows, list):
            return None
        perf_instrumentation.log_event('index_loaded', kind=kind, user=user_id, rows=len(rows))
        return LexicalIndexSnapshot(
            user_id=str(user_id),
            source_version=str(parsed.get('sourceVersion') or ''),
            schema_version=str(parsed.get('schemaVersion') or ''),
            updated_at=str(parsed.get('updatedAt') or ''),
            rows=rows,
        )
    except Exception:
        return None


def _load_listing_index_blob(user_id: str) -> Optional[LexicalIndexSnapshot]:
    return _load_gz_json_index_blob('listing', user_id, _listing_index_blob_client(_listing_index_json_blob_name(user_id)))


def _listing_index_published(user_id: str) -> Optional[Tuple[str, int]]:
    """(sourceVersion, row count) of the stored listing blob, read one row at a time.

    For verifying a publication: parsing the whole file (_load_listing_index_blob) took several GB.
    """
    client = _listing_index_blob_client(_listing_index_json_blob_name(user_id))
    if client is None:
        return None
    try:
        payload = client.download_blob().readall()
        version = str(index_files.read_header(io.BytesIO(payload)).get('sourceVersion') or '')
        return version, sum(1 for _ in index_files.iter_rows(io.BytesIO(payload)))
    except Exception:
        _LOGGER.warning('Listing index read-back failed for %s', user_id, exc_info=True)
        return None


def _write_user_listing_index(user_id: str, lexical_snapshot: LexicalIndexSnapshot) -> None:
    """Derive and upload the narrow listing projection from an already-built
    lexical snapshot. Best-effort and non-fatal -- a failure here must never
    block the (already-succeeded) lexical index write it piggybacks on;
    get_user_listing_index falls back to the full lexical index if this blob
    is missing or stale."""
    container_name = _lexical_index_container_name()
    if not container_name:
        return
    listing_rows = [
        {k: v for k, v in row.items() if k in PHOTO_LIST_SELECT_FIELDS}
        for row in lexical_snapshot.rows
    ]
    listing_snapshot = LexicalIndexSnapshot(
        user_id=lexical_snapshot.user_id,
        source_version=lexical_snapshot.source_version,
        schema_version=lexical_snapshot.schema_version,
        updated_at=lexical_snapshot.updated_at,
        rows=listing_rows,
    )
    blob_client = _get_blob_client(container_name, _listing_index_json_blob_name(user_id))
    if blob_client is not None:
        try:
            blob_client.upload_blob(
                _serialize_lexical_index(listing_snapshot),
                overwrite=True,
                content_settings=BlobContentSettings(content_type='application/json', content_encoding='gzip'),
            )
        except Exception:
            pass
    manifest_client = _get_blob_client(container_name, _listing_index_manifest_blob_name(user_id))
    if manifest_client is not None:
        try:
            manifest_client.upload_blob(
                json.dumps({
                    'userId': user_id,
                    'sourceVersion': listing_snapshot.source_version,
                    'schemaVersion': listing_snapshot.schema_version,
                    'rowCount': len(listing_snapshot.rows),
                    'updatedAt': listing_snapshot.updated_at,
                }, ensure_ascii=False, separators=(',', ':')).encode('utf-8'),
                overwrite=True,
                content_settings=BlobContentSettings(content_type='application/json'),
            )
        except Exception:
            pass
    with _LISTING_INDEX_CACHE_LOCK:
        _LISTING_INDEX_CACHE[user_id] = {
            'source_version': listing_snapshot.source_version,
            'schema_version': listing_snapshot.schema_version,
            'updated_at': listing_snapshot.updated_at,
            'rows': listing_snapshot.rows,
        }


def get_user_listing_index(
    user_id: str, *, allow_refresh: bool = True, allow_sync_build: bool = True,
) -> Optional[Dict[str, object]]:
    """Narrow gallery/timeline-listing projection of the lexical index (see
    _write_user_listing_index). Never triggers its own rebuild -- it's purely
    a byproduct of refresh_user_lexical_index -- so a stale/missing listing
    blob just falls back to the full lexical index (which will itself
    (re)build the listing blob as a side effect for next time).

    allow_sync_build=False threads straight through to that fallback's own
    get_user_lexical_index call: without this, a cold listing blob fell back
    to get_user_lexical_index's *default* (blocking) allow_sync_build=True,
    silently defeating _cached_metadata_list_rows_for_user's own
    allow_sync_build=False for /photos/timeline -- the calling thread still
    blocked ~47-80s (or, worse, on the lexical rebuild's lock if another
    caller like /explore had already kicked one in the background, since a
    blocking lock_for(key) acquire waits for that whole rebuild to finish
    too). See the 2026-09-29 forenkla-qa HAR investigation, round 2."""
    key = str(user_id or '').strip()
    if not key:
        return None

    with _LISTING_INDEX_CACHE_LOCK:
        cached = _LISTING_INDEX_CACHE.get(key)
    if cached and cached.get('schema_version') == _LEXICAL_INDEX_SCHEMA_VERSION:
        manifest = _load_lexical_index_manifest(key)
        if not bool(manifest.get('dirty')) and cached.get('source_version') == str(manifest.get('sourceVersion') or ''):
            return cached

    snapshot = _load_listing_index_blob(key)
    if snapshot is not None and snapshot.schema_version == _LEXICAL_INDEX_SCHEMA_VERSION:
        manifest = _load_lexical_index_manifest(key)
        if not bool(manifest.get('dirty')) and snapshot.source_version == str(manifest.get('sourceVersion') or ''):
            data = {
                'source_version': snapshot.source_version,
                'schema_version': snapshot.schema_version,
                'updated_at': snapshot.updated_at,
                'rows': snapshot.rows,
            }
            with _LISTING_INDEX_CACHE_LOCK:
                _LISTING_INDEX_CACHE[key] = data
            return data

    # Not current (or never built). Deliberately NO fallback to building the
    # full lexical snapshot here: that is a multi-GB allocation, and this runs on
    # the 1Gi backend. The index build (worker) writes this blob; until then
    # callers fall back to their own bounded paths.
    return None


# --- Search-database row reduction helpers -------------------------------------
# Used by search_db.reduced_row to keep the SQLite search database small: tags
# are de-duplicated and confidence-filtered, AI predictions cut to a few labels,
# EXIF to the keys search reads, and OCR capped.
# Browser-index size knobs. Everything here only affects the slim BROWSER blob;
# the full lexical blob (server-side fallback search) is untouched.
SEARCH_INDEX_OCR_MAX_CHARS = int(os.getenv('SEARCH_INDEX_OCR_MAX_CHARS', '400'))
# AI tags are already curated at write time (AI_TAG_MIN_CONFIDENCE); the index keeps the same ones.
# Stored confidences are raw CLIP cosine scores (~0.25-0.35), so a stricter floor (it was 0.45) drops
# every AI tag and tag search finds nothing. User-added/stored tags always stay.
SEARCH_INDEX_TAG_MIN_CONFIDENCE = float(os.getenv('SEARCH_INDEX_TAG_MIN_CONFIDENCE', str(AI_TAG_MIN_CONFIDENCE)))
SEARCH_INDEX_MAX_TAGS = int(os.getenv('SEARCH_INDEX_MAX_TAGS', '20'))
# Raw AI-vision predictions (up to 160 per photo, >=0.2) used to be shipped
# verbatim; now only the top few confident labels, as bare strings.
SEARCH_INDEX_PREDICTION_MIN_SCORE = float(os.getenv('SEARCH_INDEX_PREDICTION_MIN_SCORE', '0.5'))
SEARCH_INDEX_MAX_PREDICTIONS = int(os.getenv('SEARCH_INDEX_MAX_PREDICTIONS', '8'))
_SEARCH_SLIM_PASSTHROUGH_FIELDS = (
    'peopleIds', 'locationCity', 'locationRegion', 'locationCountry', 'address',
    'faceCount', 'aiPersonLabel', 'caption', 'clientLastModified', 'userCaptureDate',
)
_SEARCH_SLIM_EXIF_KEYS = (
    'Model', 'DateTimeOriginal', 'DateTime', 'CreationDate', 'CreateDate',
    'MediaCreateDate', 'TrackCreateDate',
)
_PROTECTED_TAG_SOURCES = {'user', 'stored'}


def _json_list(raw) -> List[str]:
    if isinstance(raw, list):
        return [str(v) for v in raw if str(v).strip()]
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except Exception:
            return []
        if isinstance(parsed, list):
            return [str(v) for v in parsed if str(v).strip()]
    return []


def _slim_exif_for_search(raw) -> str:
    try:
        exif = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
    except Exception:
        return '{}'
    if not isinstance(exif, dict):
        return '{}'
    slim = {k: exif[k] for k in _SEARCH_SLIM_EXIF_KEYS if k in exif}
    # gpsPresenceTags only tests for presence of GPSInfo / GPS.* keys.
    if 'GPSInfo' in exif or any(str(k).startswith('GPS.') for k in exif):
        slim['GPSInfo'] = '1'
    return json.dumps(slim, ensure_ascii=False, separators=(',', ':'))


def _confident_tag_filter(row: Dict):
    """Predicate over tag strings: True for user/stored tags, tags with no
    recorded confidence, and AI tags at/above SEARCH_INDEX_TAG_MIN_CONFIDENCE."""
    meta: Dict[str, Tuple[float, str]] = {}
    for item in _json_list_of_objects(row.get('tagMetadata')):
        tag = str(item.get('tag') or '').strip()
        if tag:
            try:
                conf = float(item.get('confidence'))
            except Exception:
                conf = 1.0
            meta[tag] = (conf, str(item.get('source') or ''))

    def keep(tag: str) -> bool:
        found = meta.get(tag)
        if is_sensitive_auto_tag_label(tag):
            return bool(found and found[1] in _PROTECTED_TAG_SOURCES)
        if found is None:
            return True
        conf, source = found
        return source in _PROTECTED_TAG_SOURCES or conf >= SEARCH_INDEX_TAG_MIN_CONFIDENCE
    return keep


def _json_list_of_objects(raw) -> List[Dict]:
    if isinstance(raw, str) and raw.strip():
        try:
            raw = json.loads(raw)
        except Exception:
            return []
    return [x for x in raw if isinstance(x, dict)] if isinstance(raw, list) else []


def _search_slim_tags(row: Dict) -> Tuple[List[str], List[str]]:
    """(subjectTags, tags). effective_tags unions tags/objects/backgroundTags/
    subjectTags into one set, so the browser only needs subjectTags (kept
    separate: semantic text uses them) plus ONE deduped list of the rest --
    lossless de-duplication, then the confidence filter and per-photo cap."""
    keep = _confident_tag_filter(row)
    subject: List[str] = []
    seen = set()
    for tag in _json_list(row.get('subjectTags')):
        if tag not in seen and keep(tag):
            seen.add(tag)
            subject.append(tag)
    subject = subject[:SEARCH_INDEX_MAX_TAGS]
    others: List[str] = []
    budget = max(0, SEARCH_INDEX_MAX_TAGS - len(subject))
    for source in ('tags', 'objects', 'backgroundTags'):
        for tag in _json_list(row.get(source)):
            if len(others) >= budget:
                break
            if tag not in seen and keep(tag):
                seen.add(tag)
                others.append(tag)
    return subject, others


def _search_prediction_labels(raw, already: set) -> List[str]:
    try:
        pm = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
        predictions = ((pm or {}).get('client_ai_vision') or {}).get('predictions')
    except Exception:
        return []
    if not isinstance(predictions, list):
        return []
    scored = []
    for item in predictions[:160]:
        if not isinstance(item, dict):
            continue
        try:
            score = float(item.get('score') or 0)
        except Exception:
            continue
        label = str(item.get('label') or '').strip()
        if (
            label
            and score >= SEARCH_INDEX_PREDICTION_MIN_SCORE
            and label not in already
            and not is_sensitive_auto_tag_label(label)
        ):
            scored.append((score, label))
    scored.sort(key=lambda x: -x[0])
    out: List[str] = []
    for _, label in scored:
        if label not in out:
            out.append(label)
        if len(out) >= SEARCH_INDEX_MAX_PREDICTIONS:
            break
    return out




# --- Streaming library build ---------------------------------------------------
# ONE paged pass over the metadata partition feeds every derived artifact that
# used to be built from a full in-memory snapshot of the library (the lexical
# blob alone was ~700MB of JSON at ~130k photos -- several GB as Python objects,
# plus a serialized copy, a listing copy and per-consumer reloads: the OOM that
# killed index builds). Rows are offered to small "sinks" (listing blob, SQLite
# search database, Explore and timeline aggregators) and then dropped, so memory
# stays flat no matter how big the library is.
#
# Server-side projection (select=) matters as much as streaming: the old scan
# downloaded the ~10KB-per-photo embedding columns just to discard them.
_STREAM_SELECT_FIELDS = sorted(set(PHOTO_LIST_SELECT_FIELDS) | {
    'subjectTags', 'peopleNames', 'tags', 'objects', 'backgroundTags', 'tagMetadata',
    'ocrText', 'caption', 'aiPersonLabel', 'locationRegion', 'processing_complete',
    'faceCount', 'peopleIds', 'latitude', 'longitude', 'address', 'locationCity',
    'locationCountry', 'exifData', 'processing_metadata',
} | set(CATALOG_ADMISSION_FIELDS))

# Set by app.py at import: callable(user_id, source_version=None) running the
# streaming build with the app-level sinks (Explore needs app helpers).
LEXICAL_BUILD_HOOK: Optional[Callable[..., object]] = None


def iter_library_rows(user_id: str):
    """Yield the library's non-deleted metadata rows one at a time (projected
    columns only), leaving out uploads that never finalized. Photos whose
    processing has not finished are included, as delta updates include them.
    Raises if the scan fails, so callers never persist a partial result as if
    it were the whole library."""
    metadata_table_client = _CTX.get('metadata_table_client')
    if metadata_table_client is None:
        raise RuntimeError('metadata table not configured')
    # Page fetches are latency-bound, so the partition is read as several RowKey ranges at once
    # (still in RowKey order) -- see table_scan.py.
    for row in table_scan.scan_partition(
        metadata_table_client.query_entities,
        f"PartitionKey eq '{_escape_odata(user_id)}'",
        select=_STREAM_SELECT_FIELDS,
    ):
        if not str(row.get('RowKey') or '').strip():
            continue
        if str(row.get('processing_state') or '').strip().lower() == 'deleted':
            continue
        if is_upload_reservation_only(row):
            continue
        yield row


class ListingSink:
    """Writes the narrow listing projection (PHOTO_LIST_SELECT_FIELDS) as a
    gzip JSON file incrementally, then uploads it on finish()."""

    def __init__(self, user_id: str, source_version: str, workdir: str) -> None:
        self.user_id = user_id
        self.source_version = source_version
        self.path = os.path.join(workdir, 'listing.json.gz')
        self._fh = gzip.open(self.path, 'wb', compresslevel=5)
        header = {
            'userId': user_id, 'sourceVersion': source_version,
            'schemaVersion': _LEXICAL_INDEX_SCHEMA_VERSION, 'updatedAt': source_version,
        }
        self._fh.write((json.dumps(header, separators=(',', ':'))[:-1] + ',"rows":[').encode('utf-8'))
        self.count = 0

    def add(self, row: Dict) -> None:
        projected = {k: v for k, v in row.items() if k in PHOTO_LIST_SELECT_FIELDS}
        self._fh.write((',' if self.count else '').encode('utf-8'))
        self._fh.write(json.dumps(projected, ensure_ascii=False, separators=(',', ':'), default=str).encode('utf-8'))
        self.count += 1

    def abort(self) -> None:
        try:
            self._fh.close()
        except Exception:
            pass

    @catalog_publisher
    def finish(self) -> None:
        self._fh.write(b']}')
        self._fh.close()
        container_name = _lexical_index_container_name()
        if not container_name:
            return
        blob_client = _get_blob_client(container_name, _listing_index_json_blob_name(self.user_id))
        manifest_client = _get_blob_client(container_name, _listing_index_manifest_blob_name(self.user_id))
        if blob_client is None or manifest_client is None:
            return
        with open(self.path, 'rb') as fh:
            blob_client.upload_blob(
                fh, overwrite=True,
                content_settings=BlobContentSettings(content_type='application/json', content_encoding='gzip'),
            )
        manifest_client.upload_blob(
            json.dumps({
                'userId': self.user_id, 'sourceVersion': self.source_version,
                'schemaVersion': _LEXICAL_INDEX_SCHEMA_VERSION, 'rowCount': self.count, 'updatedAt': self.source_version,
            }, separators=(',', ':')).encode('utf-8'),
            overwrite=True, content_settings=BlobContentSettings(content_type='application/json'),
        )
        invalidate_user_listing_index_cache(self.user_id)


@catalog_publisher
def stream_library_artifacts(user_id: str, source_version: Optional[str], sinks_factory) -> Optional[int]:
    """Run the single streaming pass. ``sinks_factory(source_version, workdir)``
    returns the sinks (objects with add(row) / finish() / abort()). Nothing is
    published unless the whole scan succeeds. Returns the photo count, or None
    on failure (an empty-looking partial result must never replace a good one)."""
    import shutil
    import tempfile
    key = str(user_id or '').strip()
    if not key:
        return None
    version = str(source_version or datetime.now(timezone.utc).isoformat())
    dirty_before = _get_dirty_search_index_filenames(key, 'lexical') or set()
    workdir = tempfile.mkdtemp(prefix='library-build-')
    sinks = []
    count = 0
    try:
        sinks = list(sinks_factory(version, workdir))
        # Attribute the scan's wall time: waiting on the table (paging + row
        # decode) versus each sink's add(). The one that dominates is what to fix.
        sink_ms = {type(sink).__name__: 0.0 for sink in sinks}
        fetch_ms, mark = 0.0, time.perf_counter()
        with perf_instrumentation.step('index.stream.scan', user=key):
            for row in iter_library_rows(key):
                now = time.perf_counter()
                fetch_ms += (now - mark) * 1000
                for sink in sinks:
                    sink_start = time.perf_counter()
                    sink.add(row)
                    sink_ms[type(sink).__name__] += (time.perf_counter() - sink_start) * 1000
                count += 1
                mark = time.perf_counter()
        perf_instrumentation.log_event(
            'stream_scan_split', user=key, rows=count, table_fetch_ms=round(fetch_ms),
            **{f'sink_{name}_ms': round(ms) for name, ms in sink_ms.items()},
        )
        for sink in sinks:
            with perf_instrumentation.step(f'index.stream.finish.{type(sink).__name__}', user=key):
                sink.finish()
    except Exception:
        _LOGGER.exception('Streaming library build failed for user %s', key)
        for sink in sinks:
            try:
                sink.abort()
            except Exception:
                pass
        return None
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    # Same manifest the full lexical refresh used to write: readiness, listing
    # freshness and the dirty flag all key off it.
    container_name = _lexical_index_container_name()
    if container_name:
        _clear_manifest_dirty_flag(key, 'lexical')
        manifest_client = _get_blob_client(container_name, _lexical_index_manifest_blob_name(key))
        if manifest_client is not None:
            manifest_client.upload_blob(
                json.dumps({
                    'userId': key, 'sourceVersion': version, 'schemaVersion': _LEXICAL_INDEX_SCHEMA_VERSION,
                    'rowCount': count, 'dirty': False, 'updatedAt': version,
                }, separators=(',', ':')).encode('utf-8'),
                overwrite=True, content_settings=BlobContentSettings(content_type='application/json'),
            )
    invalidate_user_lexical_index_cache(key)
    if dirty_before:
        _clear_dirty_search_index_filenames(key, 'lexical', dirty_before)
    perf_instrumentation.log_event('library_stream_built', user=key, rows=count)
    return count


SEARCH_DB_DELTA_CHUNK = int(os.getenv('SEARCH_DB_DELTA_CHUNK', '5000'))
# Bound one call's table reads and in-memory row map. Larger dirty sets return
# `more` and are consumed by another worker pass without forcing compaction.
SEARCH_DB_DELTA_MAX_NAMES = int(os.getenv('SEARCH_DB_DELTA_MAX_NAMES', '200000'))


def _fetch_rows_by_names(user_id: str, names: List[str], select: List[str]) -> Dict[str, Optional[Dict]]:
    """Rows for specific filenames: ``RowKey eq .. or ..`` queries of 15 names each (the Table
    Storage limit), several at a time -- ~N/15 round trips instead of N point reads."""
    table = _CTX.get('metadata_table_client')
    if table is None:
        raise RuntimeError('metadata table not configured')
    pk = _escape_odata(user_id)
    batches = [names[i:i + 15] for i in range(0, len(names), 15)]

    def _fetch(batch: List[str]) -> Dict[str, Optional[Dict]]:
        clause = ' or '.join(f"RowKey eq '{_escape_odata(name)}'" for name in batch)
        rows = {str(r.get('RowKey') or ''): dict(r)
                for r in _query_projected(table, f"PartitionKey eq '{pk}' and ({clause})", select)}
        return {name: rows.get(name) for name in batch}

    out: Dict[str, Optional[Dict]] = {}
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(batches)))) as executor:
        for part in executor.map(_fetch, batches):
            out.update(part)
    return out


@catalog_publisher
def refresh_user_search_db_incremental(user_id: str, *, max_names: Optional[int] = None) -> Dict[str, object]:
    """Bring the library's search database up to date by publishing small DELTAS for the photos
    whose rows changed, instead of re-scanning and rebuilding the whole library.

    Cost is proportional to what changed (a few round trips per 15 photos), not to the library, so
    it stays cheap at millions of photos. Replicas apply the deltas to their local copy in place
    (see search_db.sync_deltas). Returns a status:
      noop        nothing is dirty
      delta       one or more deltas were published (``published`` of them)
      no_base     the library has no database yet (a full build is needed first)
    more        this bounded pass made progress; call again without compacting
      needs_full  this pass filled the delta budget; compact, then call again
      unavailable the dirty-name table cannot be read (never treated as "nothing changed")
      conflict    a concurrent rebuild/publisher won; nothing is lost, the names stay dirty
        For truncated captures, remaining is a lower bound (at least one), not
        an exact partition-sized count. has_more identifies that lookahead.
    """
    import search_db
    key = str(user_id or '').strip()
    if not key:
        return {'status': 'unavailable'}
    search_db.invalidate_manifest_cache(key)
    manifest = search_db.load_manifest(key)
    if not manifest.get('sourceVersion') or manifest.get('schemaVersion') != search_db.SCHEMA_VERSION:
        return {'status': 'no_base'}
    capacity = search_db.available_delta_row_capacity(manifest, SEARCH_DB_DELTA_CHUNK)
    configured_limit = SEARCH_DB_DELTA_MAX_NAMES if max_names is None else max_names
    pass_limit = min(max(1, capacity), max(1, int(configured_limit)))
    from index_work import read_bounded_dirty
    dirty = read_bounded_dirty(_get_dirty_search_index_filenames, key, 'lexical', max_rows=pass_limit)
    if dirty is None:
        return {'status': 'unavailable'}
    if not dirty:
        return {'status': 'noop'}
    if capacity <= 0:
        return {'status': 'needs_full', 'dirty': len(dirty), 'remaining': len(dirty)}

    # Consume bounded progress even when the complete dirty set is too large
    # for one delta period. The worker compacts after this capacity is used and
    # calls us again, so a 100k import cannot remain permanently dirty merely
    # because it is larger than 25% of the current base.
    names = sorted(dirty)[:pass_limit]
    published = 0
    upserted = removed = 0
    with perf_instrumentation.step('searchdb.delta.build', user=key, dirty=len(names)):
        for start in range(0, len(names), SEARCH_DB_DELTA_CHUNK):
            chunk = names[start:start + SEARCH_DB_DELTA_CHUNK]
            rows = _fetch_rows_by_names(key, chunk, _STREAM_SELECT_FIELDS)
            upserts, deletes = [], []
            for name in chunk:
                row = rows.get(name)
                # Finalized photos are listed before processing completes;
                # row_record also drops unfinalized upload reservations.
                gone = row is None or str(row.get('processing_state') or '').strip().lower() == 'deleted'
                record = search_db.row_record(row) if not gone else None
                if record is not None:
                    upserts.append(record)
                else:
                    deletes.append(name)
            if search_db.publish_delta(key, upserts, deletes) is None:
                return {'status': 'conflict', 'published': published}
            _clear_dirty_search_index_filenames(key, 'lexical', dirty.subset(chunk))
            published += 1
            upserted += len(upserts)
            removed += len(deletes)
    has_more = bool(getattr(dirty, 'has_more', False))
    remaining = max(0, len(dirty) - len(names)) + int(has_more)
    if remaining:
        # Hitting capacity requires compaction. Hitting only the per-pass
        # safety cap can continue immediately against the same delta period.
        status = 'needs_full' if len(names) >= capacity else 'more'
        return {
            'status': status, 'published': published, 'upserts': upserted,
            'deletes': removed, 'dirty': len(dirty), 'remaining': remaining,
            'has_more': has_more,
        }
    return {'status': 'delta', 'published': published, 'upserts': upserted, 'deletes': removed, 'remaining': 0}


SEARCH_DB_RECONCILE_MIN_SECONDS = float(os.getenv('SEARCH_DB_RECONCILE_MIN_SECONDS', '600'))
SEARCH_DB_RECONCILE_MAX_NAMES = int(os.getenv('SEARCH_DB_RECONCILE_MAX_NAMES', '20000'))
_RECONCILE_LAST: Dict[str, float] = {}


@catalog_publisher
def reconcile_search_db(user_id: str, *, force: bool = False) -> Dict[str, object]:
    """Explicit repair scan: relay source outboxes and mark missing catalog rows.

    Projects only keys/state/outbox fields, but still scans library-sized
    state. Never invoke this scan as a dependency of an ordinary edit.
    """
    import search_db
    key = str(user_id or '').strip()
    table = _CTX.get('metadata_table_client')
    if not key or table is None:
        return {'status': 'unavailable'}
    now = time.monotonic()
    if not force and now - _RECONCILE_LAST.get(key, -1e9) < SEARCH_DB_RECONCILE_MIN_SECONDS:
        return {'status': 'skipped'}
    _RECONCILE_LAST[key] = now
    db = search_db.open_database(key)
    if db is None:
        return {'status': 'no_db'}
    try:
        known = db.all_filenames()
        missing: List[str] = []
        pending_failed = 0
        pk = _escape_odata(key)
        for row in table_scan.scan_partition(
                table.query_entities, f"PartitionKey eq '{pk}'", select=['RowKey', 'processing_state', 'indexPending']):
            name = str(row.get('RowKey') or '')
            if name and row.get('indexPending'):
                pending_failed += int(not publish_metadata_index_intent(key, name, row))
            if not name or name in known:
                continue
            if str(row.get('processing_state') or '').strip().lower() == 'deleted':
                continue
            missing.append(name)
            if len(missing) >= SEARCH_DB_RECONCILE_MAX_NAMES:
                break
    except Exception:
        _LOGGER.warning('Library reconcile failed for %s', key, exc_info=True)
        return {'status': 'unavailable'}
    if missing:
        _mark_search_index_dirty_filenames(key, missing, kinds=('lexical',))
        _flush_dirty_filename_buffer(key, 'lexical')
    if pending_failed:
        return {'status': 'unavailable', 'pendingFailed': pending_failed}
    perf_instrumentation.log_event('search_db_reconcile', user=key, missing=len(missing), known=len(known))
    return {'status': 'ok', 'missing': len(missing)}


@catalog_publisher
def refresh_user_lexical_artifacts(user_id: str, source_version: Optional[str] = None):
    """What the index primer runs for the 'lexical' kind: the app-level streaming
    build when registered, else the legacy full-snapshot refresh (tests only)."""
    hook = LEXICAL_BUILD_HOOK
    if hook is not None:
        return hook(user_id, source_version=source_version)
    return refresh_user_lexical_index(user_id, source_version=source_version)



def delete_user_lexical_index_data(user_id: str) -> None:
    """Delete a library's cached lexical-index blobs (data + manifest) and
    drop it from the in-memory cache. Best-effort: a missing blob is not an
    error. Mirrors delete_user_vector_index_data."""
    key = str(user_id or '').strip()
    if not key:
        return
    _purge_user_immutable_index_artifacts(key, 'lexical_artifact')
    _purge_user_immutable_index_artifacts(key, 'hash')
    for blob_name in (
        _lexical_index_json_blob_name(key), _lexical_index_manifest_blob_name(key),
        _listing_index_json_blob_name(key), _listing_index_manifest_blob_name(key),
    ):
        blob_client = _lexical_index_blob_client(blob_name)
        if blob_client is None:
            continue
        try:
            blob_client.delete_blob()
        except Exception:
            pass
    # The Explore summary is derived from the lexical index, so it's cleaned
    # on the same purge (defined below; safe to call regardless of order).
    delete_user_explore_summary_data(key)
    import search_db
    search_db.delete_for_user(key)
    _tl = _timeline_summary_blob_client(key)
    if _tl is not None:
        try:
            _tl.delete_blob()
        except Exception:
            pass
    invalidate_user_lexical_index_cache(key)
    invalidate_user_listing_index_cache(key)


_LEXICAL_TOUCH_ATTEMPTS = 4


def touch_user_lexical_index_state(user_id: str) -> str:
    key = str(user_id or '').strip()
    if not key:
        return ''
    if _defer_manifest_touch(key):
        return ''
    # Snapshot upgrades do not clear the shared dirty latch. Each touch must
    # still dirty/fence a newly upgraded snapshot, including repeated touches
    # during the SAME shared catalog dirty period.
    _manifest_already_marked_dirty(key, 'lexical')
    source_version = datetime.now(timezone.utc).isoformat()
    blob_client = _lexical_index_blob_client(_lexical_index_manifest_blob_name(key))
    if blob_client is not None:
        try:
            import lexical_incremental
            for attempt in range(_LEXICAL_TOUCH_ATTEMPTS):
                try:
                    manifest, props = lexical_incremental.capture_manifest(blob_client)
                    snapshot_version = lexical_incremental.effective_snapshot_version(manifest)
                    if not manifest.get('dirty'):
                        manifest['baseSourceVersion'] = manifest.get('sourceVersion', '')
                    manifest.update(userId=key, sourceVersion=source_version,
                                    schemaVersion=_LEXICAL_INDEX_SCHEMA_VERSION,
                                    dirty=True, updatedAt=source_version,
                                    lexicalSnapshotSourceVersion=snapshot_version or '',
                                    lexicalSnapshotDirty=True)
                    lexical_incremental.commit_manifest(
                        blob_client, manifest, props, BlobContentSettings(content_type='application/json'))
                    break
                except ResourceModifiedError:
                    # Another writer changed the manifest first. Losing the touch would
                    # leave a clean manifest over changed rows, so re-read and try again.
                    if attempt == _LEXICAL_TOUCH_ATTEMPTS - 1:
                        raise
                    time.sleep(random.uniform(0.02, 0.1) * (attempt + 1))
        except Exception:
            _clear_manifest_dirty_flag(key, 'lexical')
            _LOGGER.warning('Lexical dirty touch failed for %s', key, exc_info=True)
    else:
        _clear_manifest_dirty_flag(key, 'lexical')
    invalidate_user_lexical_index_cache(key)
    return source_version


# 'vector' is deliberately absent: its rebuild is always a full streaming pass (nothing merges just the
# changed photos), so a per-photo dirty row for it was a table write per photo that nothing ever used.
_SEARCH_INDEX_KINDS = ('lexical', 'sort', 'access')

# Crossover from the incremental merge (one point-read per dirty filename) to a
# single bulk partition scan. A merge is O(dirty) concurrent round trips; a
# scan is O(library) sequential paged rows -- so which is cheaper depends on
# both how much changed AND how big the library is, not on either one alone:
# a scan's own cost scales with library size, so "how much change justifies
# a scan" can't be decided from the change in isolation. Earlier versions of
# this used a fixed fraction-of-library constant (10%, then 50%) as a proxy
# for that tradeoff; replaced with a direct comparison of the two paths'
# actual projected costs (see _dirty_set_too_large_to_merge), using per-op
# rates measured on this deployment (2026-10-30, docs/benchmarks/index-dirty-
# merge-threshold-20261030.md): point-read ~10.6ms (clustering
# receipt_prefetch_point_ms), bulk scan ~0.65ms/row (index.sort.table_scan).
# Self-calibrating: if Azure's real per-op latency changes, the comparison
# adjusts automatically instead of needing a constant retuned by hand.
_INDEX_MERGE_MAX_DIRTY_ABS = int(os.getenv('INDEX_MERGE_MAX_DIRTY_ABS', '2000'))
_INDEX_MERGE_POINT_READ_MS = float(os.getenv('INDEX_MERGE_POINT_READ_MS', '10.6'))
_INDEX_MERGE_SCAN_MS_PER_ROW = float(os.getenv('INDEX_MERGE_SCAN_MS_PER_ROW', '0.65'))
_INDEX_MERGE_CONCURRENCY = int(os.getenv('INDEX_MERGE_CONCURRENCY', '16'))


def _search_index_dirty_partition_key(user_id: str, index_kind: str) -> str:
    # '#' (like '/' and '?') is rejected by Azure Table Storage as a key character: every mark written
    # under 'user#kind' failed with OutOfRangeInput, was swallowed, and no dirty set ever reached the worker.
    return f'{user_id}:{index_kind}'


# Azure Table Storage's own cap on operations per submit_transaction call --
# also doubles as this buffer's per-(user, kind) flush threshold below.
_DIRTY_FILENAME_BATCH_SIZE = 100
_DIRTY_FILENAME_BUFFER: Dict[Tuple[str, str], Set[str]] = {}
_DIRTY_FILENAME_BUFFER_LOCK = threading.Lock()
# Marks are written by one process (upload, ipworker, backend) and consumed by ANOTHER (the worker that builds
# the indexes), so they must reach the table on their own. Waiting for 100 filenames meant a library that adds
# fewer than 100 photos at a time (a new library, a phone upload) never published a mark: the worker saw
# nothing dirty and never put the photos in the library database. A short timer flushes whatever is buffered.
DIRTY_FLUSH_DELAY_SECONDS = float(os.getenv('DIRTY_FLUSH_DELAY_SECONDS', '3'))
_DIRTY_FLUSH_TIMER: Optional[threading.Timer] = None


def flush_all_dirty_filename_buffers() -> None:
    """Write every buffered dirty mark now (timer, and before a process exits)."""
    global _DIRTY_FLUSH_TIMER
    with _DIRTY_FILENAME_BUFFER_LOCK:
        _DIRTY_FLUSH_TIMER = None
        keys = list(_DIRTY_FILENAME_BUFFER.keys())
    for flush_user_id, flush_kind in keys:
        try:
            _flush_dirty_filename_buffer(flush_user_id, flush_kind)
        except Exception:
            _LOGGER.warning('Dirty-mark flush failed for %s/%s', flush_user_id, flush_kind, exc_info=True)


def _schedule_dirty_flush() -> None:
    global _DIRTY_FLUSH_TIMER
    if DIRTY_FLUSH_DELAY_SECONDS <= 0:
        return
    with _DIRTY_FILENAME_BUFFER_LOCK:
        if _DIRTY_FLUSH_TIMER is not None:
            return
        timer = threading.Timer(DIRTY_FLUSH_DELAY_SECONDS, flush_all_dirty_filename_buffers)
        timer.daemon = True
        _DIRTY_FLUSH_TIMER = timer
    timer.start()


def _flush_dirty_filename_buffer(user_id: str, index_kind: str) -> None:
    """Write out whatever _mark_search_index_dirty_filenames has accumulated
    in memory for this (user, kind) partition, as batched submit_transaction
    calls instead of one upsert per filename. Called both eagerly (once a
    partition's buffer hits _DIRTY_FILENAME_BATCH_SIZE) and defensively by
    _get_dirty_search_index_filenames before every read, so a rebuild can
    never miss a filename that's only sitting in this process's memory --
    the buffer is purely a write-side coalescing optimization, never a
    source of truth a reader relies on directly."""
    table = _CTX.get('search_index_dirty_table_client')
    if table is None and DURABLE_INDEX_UPDATES:
        raise RuntimeError('Index dirty storage unavailable')
    with _DIRTY_FILENAME_BUFFER_LOCK:
        pending = _DIRTY_FILENAME_BUFFER.pop((user_id, index_kind), None)
    if not pending or table is None:
        return
    partition_key = _search_index_dirty_partition_key(user_id, index_kind)
    now = datetime.now(timezone.utc).isoformat()
    submit_transaction = getattr(table, 'submit_transaction', None)
    pending_list = list(pending)
    for start in range(0, len(pending_list), _DIRTY_FILENAME_BATCH_SIZE):
        chunk = pending_list[start:start + _DIRTY_FILENAME_BATCH_SIZE]
        entities = [
            {'PartitionKey': partition_key, 'RowKey': filename, 'dirtyAt': now}
            for filename in chunk
        ]
        try:
            if submit_transaction is not None:
                submit_transaction([('upsert', entity) for entity in entities])
            else:
                for entity in entities:
                    table.upsert_entity(entity)
        except Exception:
            with _DIRTY_FILENAME_BUFFER_LOCK:
                _DIRTY_FILENAME_BUFFER.setdefault((user_id, index_kind), set()).update(pending_list[start:])
            _LOGGER.warning('Dirty-mark write failed partition=%s names=%d', partition_key, len(chunk), exc_info=True)
            _schedule_dirty_flush()
            raise


def _mark_search_index_dirty_filenames(user_id: str, filenames, kinds=None) -> None:
    """Buffer filenames as dirty for the vector/lexical/sort indexes'
    incremental rebuilds (kept in separate partitions per index kind so one
    index's rebuild consuming its dirty set doesn't blind the other to the
    same changes -- they refresh on independent schedules).

    Buffered in memory rather than written immediately: a large upload's
    per-step processing (OCR/face/vision/geo, each independently calling
    this for the same handful of photos in quick succession) used to mean
    one Table upsert per filename per kind per step -- up to ~3 kinds x 7
    steps x every photo in the batch, almost all of it re-marking filenames
    already known dirty. Deduped here (a Set, not a list) and flushed as a
    batch once a partition's buffer reaches _DIRTY_FILENAME_BATCH_SIZE (see
    _flush_dirty_filename_buffer), collapsing what could be tens of
    thousands of individual writes during one large upload into a much
    smaller number of batched transactions. A failed flush restores unsent
    names and raises so callers cannot acknowledge work that was not saved.
    """
    if not filenames:
        return
    to_flush: List[Tuple[str, str]] = []
    wanted = tuple(kinds) if kinds is not None else _SEARCH_INDEX_KINDS
    if 'sort' in wanted and sort_index_skipped(user_id):
        wanted = tuple(k for k in wanted if k != 'sort')
    with _DIRTY_FILENAME_BUFFER_LOCK:
        for filename in filenames:
            filename = str(filename or '').strip()
            if not filename:
                continue
            for kind in wanted:
                key = (user_id, kind)
                bucket = _DIRTY_FILENAME_BUFFER.setdefault(key, set())
                bucket.add(filename)
                if len(bucket) >= _DIRTY_FILENAME_BATCH_SIZE:
                    to_flush.append(key)
    for flush_user_id, flush_kind in to_flush:
        _flush_dirty_filename_buffer(flush_user_id, flush_kind)
    _schedule_dirty_flush()


def _get_dirty_search_index_filenames(user_id: str, index_kind: str, *, max_rows=None) -> Optional[Set[str]]:
    """Filenames marked dirty for this user's index_kind since its last
    successful rebuild, or None if the dirty table isn't usable (unconfigured,
    or the query failed). None never means "nothing changed". Dedicated
    Sort/Access maintenance retries rather than promoting failure to a scan;
    legacy builders can still fall back to a full rebuild.

    max_rows=None preserves the legacy complete capture; a cap returns at
    most that many captured row versions with has_more/truncated lookahead.

    Flushes the in-memory dirty-filename buffer for this (user, kind) first
    (see _mark_search_index_dirty_filenames) so a rebuild reading "what's
    dirty" always sees filenames that were marked dirty moments ago but
    hadn't hit the batch-size flush threshold yet."""
    _flush_dirty_filename_buffer(user_id, index_kind)
    table = _CTX.get('search_index_dirty_table_client')
    if table is None:
        return None
    partition_key = _search_index_dirty_partition_key(user_id, index_kind)
    from index_work import DirtySnapshot
    try:
        return DirtySnapshot(table.query_entities(f"PartitionKey eq '{_escape_odata(partition_key)}'"), max_rows=max_rows)
    except Exception:
        return None


def _clear_dirty_search_index_filenames(user_id: str, index_kind: str, filenames) -> None:
    """Acknowledge captured versions, leaving concurrent and buffered edits alone."""
    table = _CTX.get('search_index_dirty_table_client')
    if table is None or not filenames:
        return
    import index_publication
    from index_work import acknowledge_dirty
    index_publication.check()
    acknowledge_dirty(table, filenames)


# Past this many photos the sort index has no consumer: the browser pages from the server instead of
# downloading it (see routes/photos.py photos_sort_index) and nothing server-side reads it. So it is
# not built, not marked dirty, and not rewritten by every light build (a full streamed pass at 1M).
SORT_INDEX_MAX_ROWS = int(os.getenv('SORT_INDEX_CLIENT_MAX_ROWS', '200000'))


def _library_row_count(user_id: str, *, strict: bool = False) -> int:
    try:
        import search_db
        count = search_db.load_manifest(user_id).get('rowCount')
        if strict and (not isinstance(count, int) or isinstance(count, bool) or count < 0):
            raise ValueError('Photo artifact row count unavailable')
        return int(count or 0)
    except Exception:
        if strict:
            raise
        return 0


def _dirty_set_too_large_to_merge(user_id: str, dirty_count: int) -> bool:
    """True when the incremental merge's per-dirty-row point reads would cost
    more than just re-streaming the whole partition once, so the rows-index
    rebuild should take the full-scan branch instead (see
    _refresh_rows_index_on_disk). Cheap below the absolute floor: merge always
    wins there regardless of library size, so it's not worth paying for a
    manifest read just to confirm it. Above the floor, compares the two
    paths' actual projected costs directly -- not a fixed fraction of the
    library -- since a scan's cost is itself a function of library size."""
    if dirty_count < _INDEX_MERGE_MAX_DIRTY_ABS:
        return False
    rows = _library_row_count(user_id)
    if rows <= 0:
        # Library size unknown (no search DB yet) but the dirty set is already
        # past the floor -- a single bulk scan is the safer bet than thousands
        # of point reads against an unknown-but-clearly-non-trivial partition.
        return True
    merge_ms = math.ceil(dirty_count / _INDEX_MERGE_CONCURRENCY) * _INDEX_MERGE_POINT_READ_MS
    scan_ms = rows * _INDEX_MERGE_SCAN_MS_PER_ROW
    return merge_ms >= scan_ms


# Upload waves used to force a full table scan for the sort/access artifacts because wave-owned
# writes leave no dirty marks. With this on, the wave records its member filenames as dirty during
# prepare and publishes through the existing merge path (previous artifact streamed through, only
# the dirty rows re-read). Every WAVE_INCREMENTAL_MAX_STREAK-th publish is still a full scan, which
# bounds drift from any write a wave made without marking it (e.g. an abandoned earlier wave).
WAVE_INCREMENTAL_PUBLISH = os.getenv('WAVE_INCREMENTAL_PUBLISH', 'false').strip().lower() in ('1', 'true', 'yes')
WAVE_INCREMENTAL_MAX_STREAK = max(1, int(os.getenv('WAVE_INCREMENTAL_MAX_STREAK', '10')))


def wave_rows_index_force_full(user_id: str, kind: str) -> bool:
    """Whether a wave publish of the sort/access artifact must take the full scan.

    False only when incremental wave publishing is enabled, a compatible previous
    artifact exists, the dirty set is readable and non-empty (an empty set would commit
    nothing, which the wave guard rejects), and the streak of merges since the last full
    scan is below the cap. Size crossover and fetch failures still fall back to a scan
    inside _refresh_rows_index_on_disk."""
    if not WAVE_INCREMENTAL_PUBLISH or kind not in ('sort', 'access'):
        return True
    if kind == 'sort' and sort_index_skipped(user_id):
        return True
    schema = _SORT_INDEX_SCHEMA_VERSION if kind == 'sort' else _ACCESS_INDEX_SCHEMA_VERSION
    manifest = (_load_sort_index_manifest if kind == 'sort' else _load_access_index_manifest)(user_id)
    if not manifest.get('sourceVersion') or manifest.get('schemaVersion') != schema:
        return True
    try:
        streak = int(manifest.get('incrementalStreak') or 0)
    except (TypeError, ValueError):
        return True
    if streak >= WAVE_INCREMENTAL_MAX_STREAK:
        return True
    dirty = _get_dirty_search_index_filenames(user_id, kind)
    return not dirty


def mark_wave_members_dirty(user_id: str, filenames) -> None:
    """Durably record a wave's member filenames for the sort/access merge.

    Wave writes are exempt from the normal dirty marking, so the wave does it itself,
    once per page, and flushes so the marks survive a restart before the stage
    checkpoint advances. A no-op unless incremental wave publishing is enabled."""
    if not WAVE_INCREMENTAL_PUBLISH or not filenames:
        return
    kinds = ('lexical', 'sort', 'access') if not sort_index_skipped(user_id) else ('lexical', 'access')
    _mark_search_index_dirty_filenames(user_id, filenames, kinds=kinds)
    for kind in kinds:
        _flush_dirty_filename_buffer(user_id, kind)


# Registered by app.py: republishes the Explore/Timeline summaries from the search database.
SEARCH_SUMMARY_REFRESH_HOOK: Optional[Callable[..., object]] = None


def wave_search_delta_plan(user_id: str) -> Optional[Dict[str, object]]:
    """Plan an incremental (delta) search publish for a wave, or None for the full build.

    Incremental only when enabled, the library has a compatible, fully built search
    database, the wave's recorded dirty names fit ONE delta within the remaining delta
    capacity (compaction is the full build, which is the existing fallback), and the
    summary hook is registered. The plan declares every blob the publish may write so
    the wave's BuildGuard can enforce it: the next delta, the database manifest and the
    two summaries. The base database and the legacy listing are not touched."""
    if not WAVE_INCREMENTAL_PUBLISH or SEARCH_SUMMARY_REFRESH_HOOK is None:
        return None
    import search_db
    try:
        search_db.invalidate_manifest_cache(user_id)
        manifest = search_db.load_manifest(user_id)
    except Exception:
        return None
    if (not manifest.get('sourceVersion') or manifest.get('schemaVersion') != search_db.SCHEMA_VERSION
            or manifest.get('building')):
        return None
    from index_work import read_bounded_dirty
    dirty = read_bounded_dirty(_get_dirty_search_index_filenames, user_id, 'lexical',
                               max_rows=SEARCH_DB_DELTA_CHUNK)
    if not dirty or getattr(dirty, 'has_more', False) or getattr(dirty, 'truncated', False):
        return None
    if len(dirty) > search_db.available_delta_row_capacity(manifest, SEARCH_DB_DELTA_CHUNK):
        return None
    container = _lexical_index_container_name()
    key = _vector_index_blob_key(user_id)
    delta = search_db._delta_blob_name(user_id, int(manifest.get('deltaSeq') or 0) + 1)
    manifest_name = search_db._blob_names(user_id)[1]
    names = [delta, manifest_name, key + '-explore.json', key + '-timeline.json']
    return {'names': len(dirty), 'aliases': [(container, name) for name in names],
            'required': {(container, delta), (container, manifest_name)}}


def wave_search_delta_publish(user_id: str, plan: Dict[str, object]) -> Dict[str, object]:
    """Publish the planned delta, then refresh the summaries from the updated database."""
    outcome = refresh_user_search_db_incremental(user_id, max_names=SEARCH_DB_DELTA_CHUNK)
    if outcome.get('status') != 'delta' or int(outcome.get('published') or 0) != 1:
        raise RuntimeError(f"Incremental wave search publish did not produce one delta: {outcome.get('status')}")
    SEARCH_SUMMARY_REFRESH_HOOK(user_id)
    return outcome


def sort_index_skipped(user_id: str) -> bool:
    return SORT_INDEX_MAX_ROWS > 0 and _library_row_count(user_id) > SORT_INDEX_MAX_ROWS


def _publish_skipped_sort_manifest(user_id: str, version: str, row_count: int) -> None:
    """Record that the sort index is intentionally absent for a huge library (readiness still holds)."""
    container = _lexical_index_container_name()
    client = _get_blob_client(container, _sort_index_manifest_blob_name(user_id)) if container else None
    if client is None:
        return
    client.upload_blob(
        json.dumps({'userId': user_id, 'sourceVersion': version, 'schemaVersion': _SORT_INDEX_SCHEMA_VERSION,
                    'rowCount': row_count, 'dirty': False, 'skipped': True, 'updatedAt': version},
                   separators=(',', ':')).encode('utf-8'),
        overwrite=True, content_settings=BlobContentSettings(content_type='application/json'))


def touch_user_search_indexes_state(
    user_id: str, *, embedding_version: Optional[str] = None, filenames=None, touch_albums: bool = True,
) -> None:
    """Mark the vector, lexical, tag-embedding, and sort indexes stale for
    user_id, and (when filenames is given) record exactly which photos
    changed so the next rebuild of each index can merge in just those instead
    of re-scanning and re-embedding the user's entire library for a
    single-photo edit. All four touch_*_state calls are dirtied by the exact
    same condition today (metadata_updates_affect_search_indexes) -- call this
    instead of any of them directly so the triggers can't drift apart at a
    call site the way the old duplicated field lists already did. Edits that
    ONLY affect sort order (rating/likes) skip this entirely and call
    touch_user_sort_index_dirty instead -- see metadata_updates_affect_sort_index --
    so they don't pay for a vector/lexical/tag-embedding rebuild too.

    touch_albums: forwarded to touch_user_sort_index_state. Defaults to True
    to keep every pre-existing call site's behavior unchanged; pass False
    when the caller already knows (via metadata_updates_affect_album_covers)
    that none of the changed fields can affect which photo an album picks as
    its cover -- e.g. a person-only rename/merge/clustering update, which
    still needs the sort index touched for other reasons but shouldn't force
    an unrelated Albums index rebuild.

    Also touches the access index (blobName/thumbnailStatus/previewStatus --
    see that section below): every real write path that can change those
    fields (finalize, client-processing results, server-side EXIF fallback,
    trash/restore, a generic field edit affecting search) already calls this
    function, so hooking in here instead of at each call site individually
    is the same "can't drift apart" reasoning as the rest of this
    docstring."""
    from wave_policy import source_change_active
    if source_change_active() and _CTX.get('wave_owned') and _CTX['wave_owned'](user_id):
        # Wave publication covers these source changes after Vision/clustering.
        # Legacy dirty-manifest writes can poison the current stage's guard.
        return
    touch_user_vector_index_state(user_id, embedding_version=embedding_version)
    touch_user_lexical_index_state(user_id)
    touch_user_tag_embedding_index_state(user_id)
    if not sort_index_skipped(user_id):
        touch_user_sort_index_state(user_id, touch_albums=touch_albums)
    touch_user_access_index_state(user_id)
    if filenames:
        _mark_search_index_dirty_filenames(user_id, filenames if isinstance(filenames, (list, set, tuple)) else [filenames])


def _load_lexical_index_manifest(user_id: str) -> Dict[str, str]:
    blob_client = _lexical_index_blob_client(_lexical_index_manifest_blob_name(user_id))
    if blob_client is None:
        return {}
    try:
        payload = blob_client.download_blob().readall()
    except Exception:
        return {}
    try:
        parsed = json.loads(payload.decode('utf-8'))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _lexical_index_data_blob_name(user_id: str, manifest: Dict) -> Optional[str]:
    legacy_name = _lexical_index_json_blob_name(user_id)
    name = manifest.get('blobName', legacy_name)
    # A committed pointer is authoritative: no stale fixed-blob fallback.
    if (not isinstance(name, str) or not name.endswith('.json.gz') or
            (name != legacy_name and not name.startswith(legacy_name[:-len('.json.gz')] + '.'))):
        return None
    return name


def _load_lexical_index_blob(user_id: str) -> Optional[LexicalIndexSnapshot]:
    manifest = _load_lexical_index_manifest(user_id)
    name = _lexical_index_data_blob_name(user_id, manifest)
    if name is None:
        return None
    snapshot = _load_gz_json_index_blob('lexical', user_id, _lexical_index_blob_client(name))
    if manifest and snapshot is not None:
        import lexical_incremental
        if (manifest.get('userId') != user_id or
                snapshot.source_version != lexical_incremental.effective_snapshot_version(manifest) or
                snapshot.schema_version != manifest.get('schemaVersion') or
                len(snapshot.rows) != lexical_incremental.snapshot_row_count(manifest)):
            return None
    return snapshot


def _serialize_lexical_index(snapshot: LexicalIndexSnapshot) -> bytes:
    """Gzip JSON, encoded one row at a time.

    Never dump the whole payload in one call: Python stores a str at the width of its widest
    character, so one emoji makes every character 4 bytes -- a 600 MB index needed 4 GB and the
    index worker was OOM-killed (exit 137).
    """
    header = {
        'userId': snapshot.user_id,
        'sourceVersion': snapshot.source_version,
        'schemaVersion': snapshot.schema_version,
        'updatedAt': snapshot.updated_at,
        'rowCount': len(snapshot.rows),
    }
    buffer = io.BytesIO()
    with perf_instrumentation.span('index.serialize', rows=len(snapshot.rows)):
        with index_files.RowsWriter(buffer, header, compresslevel=6) as writer:
            for row in snapshot.rows:
                writer.add(row)
        out = buffer.getvalue()
    perf_instrumentation.log_event('index_serialized', rows=len(snapshot.rows), raw_mb=round(writer.raw_bytes / 1048576, 1), gz_mb=round(len(out) / 1048576, 1))
    return out


def _build_user_lexical_index_snapshot(user_id: str, source_version: str) -> Optional[LexicalIndexSnapshot]:
    metadata_table_client = _CTX.get('metadata_table_client')
    if metadata_table_client is None:
        return None
    try:
        # processing_complete eq true is a server-side filter (see
        # _photo_processing_complete/its write-time callers) -- a photo still
        # mid-upload/processing has no OCR text/tags/faces yet, so indexing it
        # here would just add an empty entry that gets marked dirty again (and
        # re-fetched) the moment each remaining step lands. Skipping it here
        # also means fewer entities come back over the wire during an active
        # upload burst, instead of paying to fetch-then-discard them below.
        with perf_instrumentation.span('index.lexical.table_scan', user=user_id):
            rows = list(table_scan.scan_partition(
                metadata_table_client.query_entities,
                f"PartitionKey eq '{_escape_odata(user_id)}' and processing_complete eq true"
            ))
    except Exception:
        # Unlike _build_user_vector_index_snapshot, a transient query failure
        # must not be treated as "empty library" -- refresh_user_lexical_index
        # persists whatever this returns as the new dirty:false state, and an
        # empty snapshot there would wipe out a previously-good index.
        return None

    trimmed_rows: List[Dict[str, object]] = []
    for row in rows:
        filename = str(row.get('RowKey') or '').strip()
        if not filename:
            continue
        if str(row.get('processing_state') or '').strip().lower() == 'deleted':
            continue
        trimmed_rows.append({k: v for k, v in dict(row).items() if k not in _LEXICAL_INDEX_EXCLUDED_FIELDS})

    return LexicalIndexSnapshot(
        user_id=str(user_id),
        source_version=source_version,
        schema_version=_LEXICAL_INDEX_SCHEMA_VERSION,
        updated_at=source_version,
        rows=trimmed_rows,
    )


def _merge_user_lexical_index_snapshot(
    user_id: str, existing: LexicalIndexSnapshot, dirty_filenames: Set[str], source_version: str,
) -> Optional[LexicalIndexSnapshot]:
    """Incremental counterpart to _build_user_lexical_index_snapshot: only
    re-fetch the filenames known to have changed (dirty_filenames) and merge
    them into the existing snapshot's rows, instead of re-scanning the whole
    partition. Point-reads instead of a partition scan since the dirty set is
    expected to be small relative to the library."""
    metadata_table_client = _CTX.get('metadata_table_client')
    if metadata_table_client is None:
        return None
    by_filename: Dict[str, Dict[str, object]] = {
        str(row.get('RowKey') or ''): row for row in existing.rows if row.get('RowKey')
    }

    def _refresh_one(filename: str) -> Tuple[str, Optional[Dict[str, object]]]:
        try:
            row = metadata_table_client.get_entity(partition_key=user_id, row_key=filename)
        except Exception:
            return filename, None
        if str(row.get('processing_state') or '').strip().lower() == 'deleted':
            return filename, None
        # Same gate as _build_user_lexical_index_snapshot's query filter -- a
        # point-read can't use the OData filter, so check the flag directly.
        # A dirty-but-still-processing photo is dropped from the index (like a
        # delete) rather than added half-empty; it gets marked dirty again the
        # moment the remaining steps land and processing_complete flips true.
        if not row.get('processing_complete'):
            return filename, None
        return filename, {k: v for k, v in dict(row).items() if k not in _LEXICAL_INDEX_EXCLUDED_FIELDS}

    if dirty_filenames:
        with ThreadPoolExecutor(max_workers=min(_INDEX_MERGE_CONCURRENCY, max(1, len(dirty_filenames)))) as executor:
            for filename, trimmed_row in executor.map(_refresh_one, dirty_filenames):
                if trimmed_row is None:
                    by_filename.pop(filename, None)
                else:
                    by_filename[filename] = trimmed_row

    return LexicalIndexSnapshot(
        user_id=str(user_id),
        source_version=source_version,
        schema_version=_LEXICAL_INDEX_SCHEMA_VERSION,
        updated_at=source_version,
        rows=list(by_filename.values()),
    )


from lexical_incremental import LexicalPublication


@catalog_publisher
def refresh_user_lexical_index(
    user_id: str, *, source_version: Optional[str] = None, force_full: bool = False,
    affected_filenames=None, previous_source_version: Optional[str] = None,
    incremental_only: bool = False,
) -> Optional[Union[LexicalIndexSnapshot, LexicalPublication]]:
    """Legacy snapshot API, or explicit bounded merge returning a receipt.

    Explicit callers certify the COMPLETE affected set since the required
    previous_source_version and serialize source writes. No implicit dirty
    capture, full fallback, cache hydration, or derived artifact refresh occurs
    on this path. Missing/incompatible bases and IO/CAS failures return None.

    The existing manifest holds TWO lineages: sourceVersion/dirty remain the
    shared catalog token; lexicalSnapshotSourceVersion/lexicalSnapshotDirty
    describe the immutable JSON pointer. Explicit commits update ONLY snapshot
    fields, retaining shared baseSourceVersion, rowCount, updatedAt and latch.
    Legacy manifests derive snapshot provenance from sourceVersion (clean) or
    baseSourceVersion (dirty). Default refresh keeps the full/legacy merge
    algorithm and snapshot return, but acknowledges the shared catalog only
    after durable listing + SQLite coverage and immutable upload/manifest CAS.
    """
    key = str(user_id or '').strip()
    if not key:
        return None
    source_version = str(source_version or datetime.now(timezone.utc).isoformat())

    if incremental_only or affected_filenames is not None:
        import lexical_incremental
        try:
            if force_full:
                raise lexical_incremental.Deferred('force_full conflicts with explicit incremental merge')
            ids = lexical_incremental.bounded_ids(affected_filenames)
            receipt = lexical_incremental.merge_and_publish(
                user=key, ids=ids, source=source_version, expected=previous_source_version,
                schema=_LEXICAL_INDEX_SCHEMA_VERSION,
                metadata_table=_CTX.get('metadata_table_client'),
                manifest_client=_lexical_index_blob_client(_lexical_index_manifest_blob_name(key)),
                blob_client=_lexical_index_blob_client, legacy_name=_lexical_index_json_blob_name(key),
                excluded=_LEXICAL_INDEX_EXCLUDED_FIELDS,
                content_settings=lambda compressed: BlobContentSettings(
                    content_type='application/json', content_encoding='gzip' if compressed else None),
            )
        except Exception:
            _LOGGER.warning('Explicit lexical incremental merge deferred for %s', key, exc_info=True)
            return None
        invalidate_user_lexical_index_cache(key)
        return receipt

    import lexical_incremental
    import index_publication
    # Capture before any source reads. Every lexical touch changes this ETag;
    # a race must fail publication rather than acknowledge unseen mutations.
    try:
        manifest_client = _lexical_index_blob_client(_lexical_index_manifest_blob_name(key))
        previous_manifest, manifest_props = lexical_incremental.capture_manifest(manifest_client)
        index_publication.check()
    except Exception as error:
        index_publication.propagate_build_failure(error)
        return None
    snapshot = None
    dirty_before = _get_dirty_search_index_filenames(key, 'lexical')
    dirty_to_clear: Optional[Set[str]] = None
    if not force_full:
        existing = _load_lexical_index_blob(key)
        if existing is not None and existing.schema_version == _LEXICAL_INDEX_SCHEMA_VERSION:
            dirty = dirty_before
            if dirty is not None and not _dirty_set_too_large_to_merge(key, len(dirty)):
                snapshot = _merge_user_lexical_index_snapshot(key, existing, dirty, source_version)
                if snapshot is not None:
                    dirty_to_clear = dirty
            elif dirty is not None:
                # Too many changed rows to point-read one at a time -- fall
                # through to the full rebuild below (see _dirty_set_too_large_to_merge).
                perf_instrumentation.log_event('index_merge_crossover', kind='lexical', user=key,
                                               dirty=len(dirty), rows=_library_row_count(key))
    if snapshot is None:
        snapshot = _build_user_lexical_index_snapshot(key, source_version)
        if snapshot is not None:
            dirty_to_clear = dirty_before
    if snapshot is None:
        return None
    try:
        blob_name = (_lexical_index_json_blob_name(key)[:-len('.json.gz')] +
                     '.' + uuid.uuid4().hex + '.json.gz')
        blob_client = _lexical_index_blob_client(blob_name)
        if blob_client is None:
            raise RuntimeError('Lexical data storage unavailable')
        index_publication.check()
        blob_client.upload_blob(
            _serialize_lexical_index(snapshot), overwrite=False,
            content_settings=BlobContentSettings(content_type='application/json', content_encoding='gzip'))
        # Shared lineage can advance only with dependent build coverage. The
        # legacy listing helper swallows errors, so verify its durable payload.
        _write_user_listing_index(key, snapshot)
        listing = _listing_index_published(key)
        listing_manifest_client = _listing_index_blob_client(_listing_index_manifest_blob_name(key))
        if listing_manifest_client is None:
            raise RuntimeError('Lexical dependent listing manifest storage unavailable')
        listing_manifest = json.loads(listing_manifest_client.download_blob().readall())
        import search_db
        if (listing != (snapshot.source_version, len(snapshot.rows)) or
            not isinstance(listing_manifest, dict) or
            listing_manifest.get('sourceVersion') != snapshot.source_version or
            listing_manifest.get('rowCount') != len(snapshot.rows) or
                not search_db.write_for_snapshot(key, snapshot)):
            raise RuntimeError('Lexical dependent listing/search publication failed')
        manifest = {
            **previous_manifest,
            'userId': key,
            'sourceVersion': snapshot.source_version,
            'schemaVersion': snapshot.schema_version,
            'rowCount': len(snapshot.rows),
            'dirty': False,
            'updatedAt': snapshot.updated_at,
            'baseSourceVersion': snapshot.source_version,
            'lexicalSnapshotSourceVersion': snapshot.source_version,
            'lexicalSnapshotDirty': False,
            'lexicalSnapshotRowCount': len(snapshot.rows),
            'lexicalSnapshotUpdatedAt': snapshot.updated_at,
            'blobName': blob_name,
        }
        index_publication.check()
        # Re-arm before CAS, not afterwards (a post-commit touch owns its latch).
        _clear_manifest_dirty_flag(key, 'lexical')
        lexical_incremental.commit_manifest(
            manifest_client, manifest, manifest_props, BlobContentSettings(content_type='application/json'))
    except Exception as error:
        _LOGGER.exception('Lexical full publication failed for user %s', key)
        index_publication.propagate_build_failure(error)
        return None
    with _LEXICAL_INDEX_CACHE_LOCK:
        _LEXICAL_INDEX_CACHE[key] = {
            'source_version': snapshot.source_version,
            'schema_version': snapshot.schema_version,
            'updated_at': snapshot.updated_at,
            'rows': snapshot.rows,
        }
    if dirty_to_clear:
        _clear_dirty_search_index_filenames(key, 'lexical', dirty_to_clear)
    return snapshot


def _lexical_index_fresh_cache_entry(key: str, manifest: Dict[str, str]) -> Optional[Dict[str, object]]:
    """Fresh in-memory-or-blob snapshot dict for key if one matches manifest
    and isn't dirty, else None. Factored out so get_user_lexical_index can
    run the identical check both before and after taking the rebuild lock."""
    import lexical_incremental
    manifest_source_version = str(lexical_incremental.effective_snapshot_version(manifest) or '').strip()
    manifest_dirty = bool(manifest.get('lexicalSnapshotDirty', manifest.get('dirty')))

    with _LEXICAL_INDEX_CACHE_LOCK:
        cached = _LEXICAL_INDEX_CACHE.get(key)
        if (
            cached
            and cached.get('source_version') == manifest_source_version
            and cached.get('schema_version') == _LEXICAL_INDEX_SCHEMA_VERSION
            and not manifest_dirty
        ):
            return cached

    snapshot = _load_lexical_index_blob(key)
    if (
        snapshot
        and snapshot.source_version == manifest_source_version
        and snapshot.schema_version == _LEXICAL_INDEX_SCHEMA_VERSION
        and not manifest_dirty
    ):
        data = {
            'source_version': snapshot.source_version,
            'schema_version': snapshot.schema_version,
            'updated_at': snapshot.updated_at,
            'rows': snapshot.rows,
        }
        with _LEXICAL_INDEX_CACHE_LOCK:
            _LEXICAL_INDEX_CACHE[key] = data
        return data
    return None


@_builds_only_where_allowed
def _rebuild_lexical_index_in_background(key: str, manifest: Dict[str, str]) -> None:
    """Kicks off a rebuild off the request thread if one isn't already running
    for this user; no-ops otherwise (the in-flight rebuild will refresh the
    cache when it finishes). Non-blocking acquire -- this is only ever called
    when we already have a stale snapshot to serve in the meantime, so a
    caller never needs to wait on this lock. Also gated by
    _index_rebuild_in_cooldown: see that function's comment -- without it,
    frequent reads during a sustained upload could otherwise start a fresh
    background rebuild the instant each prior one finishes."""
    if _index_rebuild_in_cooldown(key, 'lexical'):
        return

    with _LEXICAL_INDEX_REBUILD_LOCKS.acquire_and_track(key) as acquired:
        if not acquired:
            return

        def _worker() -> None:
            try:
                source_version = str(manifest.get('sourceVersion') or '') or datetime.now(timezone.utc).isoformat()
                refresh_user_lexical_index(key, source_version=source_version)
                _mark_index_rebuild_completed(key, 'lexical')
            except Exception:
                _LOGGER.exception('Background lexical index rebuild failed for user %s', key)

        threading.Thread(target=_worker, name='lexical-index-rebuild', daemon=True).start()


def get_user_lexical_index(
    user_id: str, *, allow_refresh: bool = True, allow_sync_build: bool = True,
) -> Optional[Dict[str, object]]:
    """allow_sync_build=False (mirrors get_user_sort_index) skips the
    synchronous cold-build branch below: a user with no snapshot ever built
    gets None back immediately (with a background build kicked off) instead
    of blocking ~60-75s on a full Table scan. photos_search_index passes this
    -- it only ever hands out a SAS URL, and the frontend
    (runLocalSemanticSearch) already degrades to server-side /photos/search
    when the local index isn't ready, so there's nothing to gain by blocking
    that request on a build nobody's waiting synchronously for. search_photos
    keeps the default (True): it needs real rows to answer the query *now*,
    and a synchronous build here produces a durable, reusable index instead of
    just falling through to its own equally-expensive raw-scan fallback."""
    key = str(user_id or '').strip()
    if not key:
        return None

    manifest = _load_lexical_index_manifest(key)
    fresh = _lexical_index_fresh_cache_entry(key, manifest)
    if fresh is None and allow_refresh:
        # A full rebuild is a full unprojected Table scan -- 60-75s+ on a
        # large library (the exact cost this index exists to avoid on the
        # read side). Doing that synchronously in the request thread just
        # relocated the blocking scan from search_photos into this function,
        # and calls from /api/photos/search and /api/photos/search-index were
        # 504ing whenever a concurrent write had marked the index dirty. If a
        # snapshot already exists (even stale/dirty), serve it immediately
        # and rebuild off-thread; only a true cold start (no snapshot has
        # ever been built) pays the synchronous cost, since there's nothing
        # else to serve -- unless allow_sync_build=False, see above.
        stale = _load_lexical_index_blob(key)
        if stale is not None:
            fresh = {
                'source_version': stale.source_version,
                'schema_version': stale.schema_version,
                'updated_at': stale.updated_at,
                'rows': stale.rows,
            }
            _rebuild_lexical_index_in_background(key, manifest)
        elif allow_sync_build and index_build_allowed():
            with _LEXICAL_INDEX_REBUILD_LOCKS.lock_for(key):
                # Re-check after acquiring: another thread may have just
                # finished rebuilding while this one waited for the lock.
                fresh = _lexical_index_fresh_cache_entry(key, _load_lexical_index_manifest(key))
                if fresh is None:
                    source_version = str(manifest.get('sourceVersion') or '') or datetime.now(timezone.utc).isoformat()
                    refreshed = refresh_user_lexical_index(key, source_version=source_version)
                    if refreshed is not None:
                        fresh = {
                            'source_version': refreshed.source_version,
                            'schema_version': refreshed.schema_version,
                            'updated_at': refreshed.updated_at,
                            'rows': refreshed.rows,
                        }
        else:
            _rebuild_lexical_index_in_background(key, manifest)
    if fresh is None:
        return None
    # Fresh per-call copy of the shared cached rows list -- multiple concurrent
    # /photos/search requests read this same cache entry, and callers (e.g.
    # _metadata_with_people_names) mutate rows in place.
    return {**fresh, 'rows': [dict(row) for row in fresh.get('rows', [])]}


# --- Sort index ---------------------------------------------------------------
# A third, deliberately independent index alongside vector/lexical: just
# {RowKey, captureDate, rating, likes, uploadDate} for every photo, small
# enough (a few hundred KB gzipped even for tens of thousands of photos) for
# the browser to download once per session and do its own local sort/paginate
# over, instead of every /photos page request materializing and sorting the
# user's entire library server-side (see routes/photos.py:list_photos and
# app.py's _cached_sorted_metadata_list_rows_for_user, the O(library size)
# per-request cost this index exists to let the client route around).
#
# Own blob pair + own manifest + own 'sort' dirty-index-kind partition --
# NOT built as a side effect of the lexical index the way the "listing"
# projection above is (_write_user_listing_index only ever refreshes when the
# *lexical* manifest goes dirty, which rating/likes edits never do -- see
# _VECTOR_INDEX_RELEVANT_FIELDS/_SORT_INDEX_RELEVANT_FIELDS above). A rating
# tap needs to cheaply re-sort a number, not pay for a full OCR/tag/embedding
# lexical rebuild -- so this index tracks its own staleness end to end.
_SORT_INDEX_SCHEMA_VERSION = 'v8'  # v8: undated photos have no captureDate (not upload time); v7: versioned-derivative rows carry `preview`/`original`; v6: captureDate keeps its EXIF offset (none when unknown); filename dates
_SORT_INDEX_CACHE_LOCK = threading.RLock()
_SORT_INDEX_CACHE: Dict[str, Dict[str, object]] = _serve_only_cache()
_SORT_INDEX_REBUILD_LOCKS = _KeyedLockRegistry()
# Stream only the columns needed for chronology and compact tiles. EXIF and
# processing JSON are reduced per row, never stored in the browser index.
_SORT_INDEX_SOURCE_FIELDS = sorted(set(CATALOG_ADMISSION_FIELDS) | {
    'PartitionKey', 'RowKey', 'processing_state',
    'rating', 'likes', 'uploadDate',
    'exifData', 'clientLastModified', 'userCaptureDate', 'upload_started_at', 'last_processing_update',
    'anonymousImageId', 'thumbnail_status', 'thumbnailArtifact', 'previewArtifact',
    'likedBy', 'rotation', 'tags', 'tagMetadata', 'peopleIds', 'processing_metadata',
    'preview_status', 'exif_status', 'ocr_status', 'face_status',
    'ai_vision_status', 'map_detection_status',
    'latitude', 'longitude', 'address', 'locationCity', 'locationCountry', 'locationRegion',
    'livePhotoClip',
})


def _sort_index_json_blob_name(user_id: str) -> str:
    return f'{_vector_index_blob_key(user_id)}-sort.json.gz'


def _sort_index_manifest_blob_name(user_id: str) -> str:
    return f'{_vector_index_blob_key(user_id)}-sort.json'


def _sort_index_delta_blob_name(user_id: str, seq: int) -> str:
    return f'{_vector_index_blob_key(user_id)}-sortdelta-{int(seq):06d}.json.gz'


def sort_index_deltas_present(user_id: str, delta_seq: int) -> bool:
    """True unless the manifest lists correction slips (1..delta_seq) that are
    no longer in storage. A rebuild deletes the old chain, so a manifest that
    outlives its slips would otherwise hand the browser URLs that 404. Fails
    open: when storage can't be listed, assume they are there."""
    key = str(user_id or '').strip()
    if not key or int(delta_seq or 0) <= 0:
        return True
    try:
        service = _CTX.get('blob_service_client')
        container_name = _lexical_index_container_name()
        if service is None or not container_name:
            return True
        container = service.get_container_client(container_name)
        prefix = f'{_vector_index_blob_key(key)}-sortdelta-'
        present = {item.name for item in container.list_blobs(name_starts_with=prefix)}
        return all(_sort_index_delta_blob_name(key, seq) in present for seq in range(1, int(delta_seq) + 1))
    except Exception:
        return True


def get_sort_index_blob_location(user_id: str) -> Tuple[str, str]:
    """(container_name, blob_name) for user_id's sort index data blob -- the
    pair a caller needs to mint its own SAS URL (see
    routes/photos.py:photos_sort_index, which hands this blob straight to the
    browser instead of proxying it through a backend request, same pattern as
    get_lexical_index_blob_location)."""
    return _lexical_index_container_name(), _sort_index_json_blob_name(user_id)


def _sort_index_blob_client(blob_name: str):
    container_name = _lexical_index_container_name()
    return _get_blob_client(container_name, blob_name) if container_name else None


def invalidate_user_sort_index_cache(user_id: str) -> None:
    key = str(user_id or '').strip()
    if not key:
        return
    with _SORT_INDEX_CACHE_LOCK:
        _SORT_INDEX_CACHE.pop(key, None)


def delete_user_sort_index_data(user_id: str) -> None:
    """Delete a library's cached sort-index blobs (data + manifest) and drop
    it from the in-memory cache. Best-effort: a missing blob is not an error.
    Mirrors delete_user_lexical_index_data."""
    key = str(user_id or '').strip()
    if not key:
        return
    for blob_name in (_sort_index_json_blob_name(key), _sort_index_manifest_blob_name(key)):
        blob_client = _sort_index_blob_client(blob_name)
        if blob_client is None:
            continue
        try:
            blob_client.delete_blob()
        except Exception:
            pass
    # Correction slips are separate immutable blobs; remove them with the base
    # artifact so a deleted library cannot leave an orphaned delta chain.
    try:
        service = _CTX.get('blob_service_client')
        container_name = _lexical_index_container_name()
        if service is not None and container_name:
            container = service.get_container_client(container_name)
            prefix = f'{_vector_index_blob_key(key)}-sortdelta-'
            for item in container.list_blobs(name_starts_with=prefix):
                container.delete_blob(item.name)
    except Exception:
        pass
    invalidate_user_sort_index_cache(key)


def touch_user_sort_index_state(user_id: str, *, touch_albums: bool = True) -> str:
    """Mark the sort index's own manifest dirty with a fresh sourceVersion --
    mirrors touch_user_lexical_index_state, but writes the sort index's own
    manifest blob, independent of the lexical one."""
    key = str(user_id or '').strip()
    if not key:
        return ''
    if _defer_manifest_touch(key):
        return ''
    if _manifest_already_marked_dirty(key, 'sort'):
        return ''
    current = _load_sort_index_manifest(key)
    # A dirty mark describes pending rows; it must not move the base lineage.
    # Delta readers continue using the existing base while the worker drains
    # the dirty set. Full builds still publish a new sourceVersion.
    source_version = str(current.get('sourceVersion') or datetime.now(timezone.utc).isoformat())
    manifest = {
        'userId': key,
        'sourceVersion': source_version,
        'schemaVersion': _SORT_INDEX_SCHEMA_VERSION,
        'dirty': True,
        'updatedAt': datetime.now(timezone.utc).isoformat(),
        **({k: current[k] for k in ('deltaSeq', 'deltaRows') if k in current}),
    }
    blob_client = _sort_index_blob_client(_sort_index_manifest_blob_name(key))
    if blob_client is not None:
        try:
            blob_client.upload_blob(
                json.dumps(manifest, ensure_ascii=False, separators=(',', ':')).encode('utf-8'),
                overwrite=True,
                content_settings=BlobContentSettings(content_type='application/json'),
            )
        except Exception:
            pass
    invalidate_user_sort_index_cache(key)
    # Album covers are picked from the sort index's rating/likes/captureDate
    # (see _pick_album_cover_filename) -- anything that dirties the sort
    # index (rating, likes, or an EXIF/captureDate change via
    # touch_user_search_indexes_state's fan-out) can change which photo an
    # album's cover should be, so keep the albums index in lockstep here
    # rather than duplicating this trigger at every photo-mutation call site.
    if touch_albums:
        touch_user_albums_index_state(key)
    return source_version


def touch_user_sort_index_dirty(user_id: str, filenames) -> None:
    """Mark specific filenames dirty for the sort index's incremental rebuild,
    WITHOUT touching the vector/lexical/tag-embedding indexes -- the whole
    point of keeping this index independent (see the module comment above).
    Call this instead of touch_user_search_indexes_state for edits (rating,
    likes) that only ever affect sort order, never search content."""
    key = str(user_id or '').strip()
    if not key or not filenames:
        return
    from wave_policy import source_change_active
    if source_change_active() and _CTX.get('wave_owned') and _CTX['wave_owned'](key):
        # Upload waves publish the complete source-derived catalog after their
        # processing stages. Do not create legacy Search/Sort dirty work or
        # inline wakeups while a wave owns this library.
        return
    # The search database stores rating/likes too (filter and gallery order), so the change must
    # reach it as a delta even though no search *text* changed.
    _mark_search_index_dirty_filenames(key, [str(f) for f in filenames], kinds=('lexical', 'sort'))
    # Processing-status writes use this narrow helper directly rather than the
    # metadata-intent outbox. Wake the Search correction-slip scope separately
    # so core can drain the cheap delta path without waiting for the broader
    # light (sort/access) maintenance job. Sort itself remains on its existing
    # durable path until it has a reader-compatible correction format.
    if DURABLE_INDEX_UPDATES and METADATA_INDEX_REQUEST_HOOK is not None:
        try:
            METADATA_INDEX_REQUEST_HOOK(key, 'search')
        except Exception:
            _LOGGER.warning('Search delta scheduling failed for %s', key, exc_info=True)
    if sort_index_skipped(key):
        return
    touch_user_sort_index_state(key)


def _load_sort_index_manifest(user_id: str) -> Dict[str, str]:
    blob_client = _sort_index_blob_client(_sort_index_manifest_blob_name(user_id))
    if blob_client is None:
        return {}
    try:
        payload = blob_client.download_blob().readall()
    except Exception:
        return {}
    try:
        parsed = json.loads(payload.decode('utf-8'))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _load_sort_index_blob(user_id: str) -> Optional[LexicalIndexSnapshot]:
    return _load_gz_json_index_blob('sort', user_id, _sort_index_blob_client(_sort_index_json_blob_name(user_id)))


def _serialize_sort_index(snapshot: LexicalIndexSnapshot) -> bytes:
    payload = {
        'userId': snapshot.user_id,
        'sourceVersion': snapshot.source_version,
        'schemaVersion': snapshot.schema_version,
        'updatedAt': snapshot.updated_at,
        'rowCount': len(snapshot.rows),
        'rows': snapshot.rows,
    }
    with perf_instrumentation.span('index.serialize', rows=len(snapshot.rows)):
        raw = json.dumps(payload, ensure_ascii=False, separators=(',', ':'), default=str).encode('utf-8')
        out = gzip.compress(raw, compresslevel=6)
    perf_instrumentation.log_event('index_serialized', rows=len(snapshot.rows), raw_mb=round(len(raw) / 1048576, 1), gz_mb=round(len(out) / 1048576, 1))
    return out


def _catalog_derivative_receipt(entity: Dict, kind: str):
    """Omit invalid serving hints without dropping a photo from the catalog.

    Previous revisions for the same photo may remain visible during processing;
    cross-photo/library or malformed receipts must never enter serving indexes.
    Source-completion qualification still requires exact current-revision proof.
    """
    from processing_artifacts import validate_receipt
    if not entity.get(kind + 'Artifact'):
        return None
    try:
        return validate_receipt(entity, kind, current_revision=False)
    except (ValueError, KeyError, TypeError):
        _LOGGER.warning('Ignoring invalid %s derivative pointer in catalog photo=%s',
                        kind, entity.get('anonymousImageId') or '')
        return None


def _sort_index_media_names(entity: Dict, thumb_receipt) -> Dict[str, str]:
    """Preview and original blob names the browser can't derive from `thumb`.

    A legacy `thumb` is the physical name, and the browser adds `preview/` or
    switches container to reach the other tiers. A versioned derivative
    (derived/v1/<scope>/<key>/thumbnail/<sha>.jpg) names only the thumbnail:
    the preview has its own content hash and the original keeps the physical
    name. Without these the browser asked /api/photos/access-batch to sign
    each preview and original separately instead of using its media token.

    `preview` is just the content hash when the preview sits beside the
    thumbnail (derived/v1/<scope>/<key>/preview/<sha>.jpg, the usual case),
    which keeps the index small; otherwise the full blob name.
    """
    names: Dict[str, str] = {}
    if thumb_receipt:
        names['original'] = str(entity.get('anonymousImageId') or entity.get('RowKey') or '')
    preview = _catalog_derivative_receipt(entity, 'preview')
    if preview:
        beside = thumb_receipt and preview['blob'] == '{}/preview/{}.jpg'.format(
            thumb_receipt['blob'].rsplit('/', 2)[0], preview['sha256'])
        names['preview'] = preview['sha256'] if beside else preview['blob']
    return names


def _sort_index_row(entity: Dict) -> Optional[Dict[str, object]]:
    filename = str(entity.get('RowKey') or '').strip()
    if not filename or is_upload_reservation_only(entity) or is_live_photo_clip(entity):
        return None
    capture_dt, date_source = metadata_capture_source(entity)
    processing = _safe_json_load(entity.get('processing_metadata'))
    thumbnail = processing.get('client_thumbnail') if isinstance(processing, dict) else None
    receipt = _catalog_derivative_receipt(entity, 'thumbnail')

    def rotation(value):
        try:
            return int(value or 0) % 360
        except (ValueError, TypeError):
            return 0

    return {
        'RowKey': filename,
        'captureDate': capture_iso(capture_dt),
        'dateSource': date_source,
        'rating': entity.get('rating') or 0,
        'likes': entity.get('likes') or 0,
        'uploadDate': entity.get('uploadDate') or None,
        # Physical blob name -- lets the browser build thumbnail/preview/full-res
        # URLs itself from the media token with no backend call (see GET
        # /api/photos/media-token). Always present (assigned at finalization,
        # before any processing step runs) rather than gated on
        # thumbnail_status/preview_status=='done': the client attempts the
        # blob directly and treats a 404 as "still generating" instead of
        # asking this index whether it's ready first.
        'thumb': receipt['blob'] if receipt else str(entity.get('anonymousImageId') or filename),
        # The other tiers' names when `thumb` is a versioned derivative.
        **_sort_index_media_names(entity, receipt),
        'gallery': {
            'liked': str(entity.get('PartitionKey') or '') in _json_list(entity.get('likedBy')),
            'rotation': rotation(entity.get('rotation')),
            'thumbnailRotation': rotation(thumbnail.get('rotationDegrees')) if isinstance(thumbnail, dict) else 0,
            'personIds': _json_list(entity.get('peopleIds')),
            'tags': visible_tags(entity),
            'processing': {
                'preview': entity.get('preview_status'),
                'thumbnail': entity.get('thumbnail_status'),
                'exif': entity.get('exif_status'),
                'ocr': entity.get('ocr_status'),
                'face': entity.get('face_status'),
                'aiVision': entity.get('ai_vision_status'),
                'mapDetection': entity.get('map_detection_status'),
            },
            # A Live Photo: the attached motion clip's filename (see live_photos.py).
            **({'liveClip': str(entity['livePhotoClip'])} if entity.get('livePhotoClip') else {}),
        },
    }


SORT_INDEX_DELTA_CHUNK = int(os.getenv('SORT_INDEX_DELTA_CHUNK', '5000'))
SORT_INDEX_DELTA_MAX_NAMES = int(os.getenv('SORT_INDEX_DELTA_MAX_NAMES', '5000'))


def _sort_delta_capacity(manifest: Dict[str, object]) -> int:
    base_rows = max(1, int(manifest.get('rowCount') or 0))
    remaining = max(0, 200 - int(manifest.get('deltaSeq') or 0))
    row_limit = max(5000, int(0.25 * base_rows))
    return max(0, min(row_limit - int(manifest.get('deltaRows') or 0), remaining * SORT_INDEX_DELTA_CHUNK))


def _sort_publish_delta(user_id: str, upserts: List[Dict], deletes: List[str]) -> Optional[int]:
    key = str(user_id or '').strip()
    manifest = _load_sort_index_manifest(key)
    lineage = str(manifest.get('sourceVersion') or '')
    if not lineage or manifest.get('schemaVersion') != _SORT_INDEX_SCHEMA_VERSION:
        return None
    seq = int(manifest.get('deltaSeq') or 0) + 1
    client = _sort_index_blob_client(_sort_index_delta_blob_name(key, seq))
    manifest_client = _sort_index_blob_client(_sort_index_manifest_blob_name(key))
    if client is None or manifest_client is None:
        return None
    payload = gzip.compress(json.dumps(
        {'lineage': lineage, 'seq': seq, 'upserts': upserts, 'deletes': deletes},
        ensure_ascii=False, separators=(',', ':')).encode('utf-8'), compresslevel=5)
    try:
        client.upload_blob(payload, overwrite=True, content_settings=BlobContentSettings(content_type='application/gzip'))
        props = manifest_client.get_blob_properties()
        current = json.loads(manifest_client.download_blob().readall().decode('utf-8'))
        if (str(current.get('sourceVersion') or '') != lineage
                or int(current.get('deltaSeq') or 0) != seq - 1):
            return None
        current.update(deltaSeq=seq, deltaRows=int(current.get('deltaRows') or 0) + len(upserts) + len(deletes),
                       updatedAt=datetime.now(timezone.utc).isoformat())
        manifest_client.upload_blob(json.dumps(current, separators=(',', ':')).encode('utf-8'), overwrite=True,
                                    content_settings=BlobContentSettings(content_type='application/json'),
                                    etag=props.etag, match_condition=MatchConditions.IfNotModified)
        return seq
    except Exception:
        _LOGGER.warning('Sort delta publication failed for %s', key, exc_info=True)
        return None


@catalog_publisher
def refresh_user_sort_index_incremental(user_id: str) -> Dict[str, object]:
    key = str(user_id or '').strip()
    manifest = _load_sort_index_manifest(key)
    if (not manifest.get('sourceVersion') or manifest.get('schemaVersion') != _SORT_INDEX_SCHEMA_VERSION):
        return {'status': 'no_base'}
    capacity = _sort_delta_capacity(manifest)
    if capacity <= 0:
        return {'status': 'needs_full'}
    from index_work import read_bounded_dirty
    dirty = read_bounded_dirty(_get_dirty_search_index_filenames, key, 'sort', max_rows=min(capacity, SORT_INDEX_DELTA_MAX_NAMES))
    if dirty is None:
        return {'status': 'unavailable'}
    if not dirty:
        return {'status': 'noop'}
    if getattr(dirty, 'has_more', False) or getattr(dirty, 'truncated', False):
        return {'status': 'more'}
    names = sorted(dirty)
    rows = _fetch_rows_by_names(key, names, _SORT_INDEX_SOURCE_FIELDS)
    upserts, deletes = [], []
    for name in names:
        entity = rows.get(name)
        if entity is None or str(entity.get('processing_state') or '').lower() == 'deleted':
            deletes.append(name)
        else:
            row = _sort_index_row(entity)
            (upserts if row is not None else deletes).append(row if row is not None else name)
    for start in range(0, len(upserts) + len(deletes), SORT_INDEX_DELTA_CHUNK):
        part_upserts = upserts[start:start + SORT_INDEX_DELTA_CHUNK]
        part_deletes = deletes[start:start + SORT_INDEX_DELTA_CHUNK]
        if _sort_publish_delta(key, part_upserts, part_deletes) is None:
            return {'status': 'conflict'}
    _clear_dirty_search_index_filenames(key, 'sort', dirty)
    try:
        manifest_client = _sort_index_blob_client(_sort_index_manifest_blob_name(key))
        props = manifest_client.get_blob_properties()
        current = json.loads(manifest_client.download_blob().readall().decode('utf-8'))
        current['dirty'] = False
        manifest_client.upload_blob(json.dumps(current, separators=(',', ':')).encode('utf-8'), overwrite=True,
                                    content_settings=BlobContentSettings(content_type='application/json'),
                                    etag=props.etag, match_condition=MatchConditions.IfNotModified)
    except Exception:
        return {'status': 'conflict'}
    return {'status': 'delta', 'published': len(upserts) + len(deletes)}


def _build_user_sort_index_snapshot(user_id: str, source_version: str) -> Optional[LexicalIndexSnapshot]:
    metadata_table_client = _CTX.get('metadata_table_client')
    if metadata_table_client is None:
        return None
    try:
        # select= keeps this full-library scan from pulling the large
        # embedding/OCR/tag columns it never uses -- see _SORT_INDEX_SOURCE_FIELDS.
        with perf_instrumentation.span('index.sort.table_scan', user=user_id):
            trimmed_rows: List[Dict[str, object]] = []
            # lazily paged and trimmed row by row -- never list()ed: the raw rows
            # carry whole EXIF JSON strings, which add up at 130k photos.
            for row in table_scan.scan_partition(
                metadata_table_client.query_entities,
                f"PartitionKey eq '{_escape_odata(user_id)}'",
                select=_SORT_INDEX_SOURCE_FIELDS,
            ):
                if str(row.get('processing_state') or '').strip().lower() == 'deleted':
                    continue
                trimmed = _sort_index_row(dict(row))
                if trimmed is not None:
                    trimmed_rows.append(trimmed)
    except Exception:
        # A transient query failure must not be treated as "empty library" --
        # refresh_user_sort_index persists whatever this returns as the new
        # dirty:false state (see refresh_user_lexical_index's identical note).
        return None

    return LexicalIndexSnapshot(
        user_id=str(user_id),
        source_version=source_version,
        schema_version=_SORT_INDEX_SCHEMA_VERSION,
        updated_at=source_version,
        rows=trimmed_rows,
    )



def _upload_file_to_blob(client, path: str, **kwargs):
    """Publish a finished local file. Share-backed/real clients stream it from
    disk; anything else (small compressed files) gets the bytes."""
    if hasattr(client, 'upload_file'):
        return client.upload_file(path, **kwargs)
    if type(client).__module__.startswith('azure'):
        with open(path, 'rb') as fh:
            return client.upload_blob(fh, **kwargs)
    with open(path, 'rb') as fh:
        return client.upload_blob(fh.read(), **kwargs)


def _fetch_blob_to_file(client, dest: str) -> bool:
    try:
        if hasattr(client, 'fetch_to'):
            client.fetch_to(dest)
        else:
            downloader = client.download_blob()
            if type(client).__module__.startswith('azure') and hasattr(downloader, 'readinto'):
                with open(dest, 'wb') as fh:
                    downloader.readinto(fh)
            else:
                with open(dest, 'wb') as fh:
                    fh.write(downloader.readall())
        return True
    except Exception:
        return False


def _timed_fetch(kind: str, client, dest: str) -> bool:
    with perf_instrumentation.step(f'index.{kind}.fetch_previous'):
        return _fetch_blob_to_file(client, dest)


_STRICT_INCREMENTAL_MAX_ROWS = int(os.getenv('INLINE_INDEX_MERGE_MAX_ROWS', '5000'))
_STRICT_INCREMENTAL_MAX_IDS = 100
_STRICT_INCREMENTAL_MAX_MEMBERS = int(os.getenv('INLINE_INDEX_MERGE_MAX_MEMBERS', '2000'))


def _strict_capture_publication(user_id, kind):
    """Capture both mutable artifacts BEFORE reading the merge base.

    Late ETag reads protect only the upload, not the base used to build it.
    Without conditional storage support strict publication must defer.
    """
    from azure.core import MatchConditions
    names = (globals()[f'_{kind}_index_json_blob_name'](user_id),
             globals()[f'_{kind}_index_manifest_blob_name'](user_id))
    clients = [_get_blob_client(_lexical_index_container_name(), name) for name in names]
    try:
        versions = [client.get_blob_properties().etag for client in clients]
        if not all(versions):
            return index_merge_diagnostics.record(kind, 'publication_etag_unavailable')
    except ResourceNotFoundError:
        return index_merge_diagnostics.record(kind, 'publication_base_missing')
    except Exception as error:
        return index_merge_diagnostics.record(kind, 'publication_base_read_failed', error=error)
    return [(client, {'etag': version, 'match_condition': MatchConditions.IfNotModified})
            for client, version in zip(clients, versions)]


def _strict_check_publication(capture):
    import index_publication
    index_publication.check()
    for client, condition in capture:
        if client.get_blob_properties().etag != condition['etag']:
            raise RuntimeError('Incremental publication base changed')


def _incremental_manifest_within_limit(manifest, schema_version, max_rows):
    """Fail closed before downloading a whole JSON snapshot."""
    count = manifest.get('rowCount')
    return (bool(manifest.get('sourceVersion')) and manifest.get('schemaVersion') == schema_version
            and isinstance(count, int) and not isinstance(count, bool) and 0 <= count <= max_rows)


def _inline_artifact_within_limit(user_id: str, kind: str, max_rows: int) -> bool:
    if kind not in ('people', 'albums', 'sort', 'access'):
        return False
    if kind in ('people', 'albums'):
        loader, schema = ((_load_people_index_manifest, _PEOPLE_INDEX_SCHEMA_VERSION) if kind == 'people'
                          else (_load_albums_index_manifest, _ALBUMS_INDEX_SCHEMA_VERSION))
        return _incremental_manifest_within_limit(loader(user_id), schema, max_rows)
    # Per-photo artifacts retain the photo-library ceiling too.
    loader, schema = ((_load_sort_index_manifest, _SORT_INDEX_SCHEMA_VERSION) if kind == 'sort'
                      else (_load_access_index_manifest, _ACCESS_INDEX_SCHEMA_VERSION))
    manifest = loader(user_id)
    try:
        count = _library_row_count(user_id, strict=True)
    except Exception:
        return False
    return (count <= max_rows
            and bool(manifest.get('sourceVersion')) and manifest.get('schemaVersion') == schema)


def _rows_merge_eligible(user_id: str, kind: str) -> bool:
    """Cheap, read-only check mirroring _refresh_rows_index_on_disk's
    merge-vs-full-scan decision for sort/access -- shared with
    inline_index_merge's pre-submission check. Unlike people/albums this
    doesn't fetch the previous DATA blob (that's the one part of the real
    merge path that isn't cheap) -- it only checks the dirty-filename set's
    cost model and the manifest's schema/base-version, both inexpensive
    manifest-only reads. A false positive here just means a wasted inline
    attempt: strict refresh revalidates the actual blob and defers without
    a scan; the normal worker retains its legacy full fallback."""
    key = str(user_id or '').strip()
    if kind not in ('sort', 'access'):
        return False
    from index_work import read_bounded_dirty
    dirty = read_bounded_dirty(_get_dirty_search_index_filenames, key, kind, max_rows=_STRICT_INCREMENTAL_MAX_MEMBERS)
    if not dirty or getattr(dirty, 'has_more', False) or getattr(dirty, 'truncated', False) or len(dirty) > _STRICT_INCREMENTAL_MAX_MEMBERS or _dirty_set_too_large_to_merge(key, len(dirty)):
        return False
    manifest = (_load_sort_index_manifest if kind == 'sort' else _load_access_index_manifest)(key)
    schema_version = _SORT_INDEX_SCHEMA_VERSION if kind == 'sort' else _ACCESS_INDEX_SCHEMA_VERSION
    return bool(manifest.get('sourceVersion') and manifest.get('schemaVersion') == schema_version)


def _refresh_rows_index_on_disk(
    kind: str,
    key: str,
    source_version: str,
    *,
    schema_version: str,
    blob_name: str,
    manifest_blob_name: str,
    source_fields,
    row_fn,
    keep_entity,
    force_full: bool,
    incremental_only: bool = False,
    cache_lock,
    cache: Dict,
) -> Optional['LexicalIndexSnapshot']:
    """Build or incrementally merge a per-photo rows index (sort/access) with
    O(1) rows in memory: rows stream table -> gzip file on disk (the share when
    INDEX_BUILD_WORK_DIR points there) -> blob, and a merge streams the previous
    file through, swapping the dirty rows. Returns a snapshot with NO rows (the
    file is the artifact); callers needing rows reload from the blob."""
    metadata_table_client = _CTX.get('metadata_table_client')
    container_name = _lexical_index_container_name()
    if metadata_table_client is None:
        return None
    blob_client = _get_blob_client(container_name, blob_name) if container_name else None
    publication_capture = _strict_capture_publication(key, kind) if incremental_only else None
    if incremental_only and publication_capture is None:
        return None
    if incremental_only and (blob_client is None or _get_blob_client(container_name, manifest_blob_name) is None):
        return None
    from index_work import read_bounded_dirty
    dirty_before = (read_bounded_dirty(_get_dirty_search_index_filenames, key, kind,
                                     max_rows=_STRICT_INCREMENTAL_MAX_MEMBERS) if incremental_only
                    else _get_dirty_search_index_filenames(key, kind))
    if incremental_only and (force_full or dirty_before is None
            or getattr(dirty_before, 'has_more', False) or getattr(dirty_before, 'truncated', False) or len(dirty_before) > _STRICT_INCREMENTAL_MAX_MEMBERS
            or not _inline_artifact_within_limit(key, kind, _STRICT_INCREMENTAL_MAX_ROWS)):
        return None
    if DURABLE_INDEX_UPDATES and dirty_before is None:
        raise RuntimeError('Index dirty state unavailable')
    dirty = None if force_full else dirty_before
    if dirty is not None and not dirty and blob_client is not None:
        # Nothing changed since the last build and the manifest is clean: rewriting the whole file
        # (a full streamed pass) would only refresh its timestamp.
        current = (_load_sort_index_manifest if kind == 'sort' else _load_access_index_manifest)(key)
        if current.get('schemaVersion') == schema_version and current.get('sourceVersion') and not current.get('dirty'):
            return LexicalIndexSnapshot(
                user_id=key, source_version=str(current['sourceVersion']), schema_version=schema_version,
                updated_at=str(current.get('updatedAt') or current['sourceVersion']), rows=[])
    with index_files.workspace() as workdir:
        out_path = os.path.join(workdir, f'{kind}.json.gz')
        header = {'userId': key, 'sourceVersion': source_version, 'schemaVersion': schema_version, 'updatedAt': source_version}
        previous = os.path.join(workdir, f'{kind}-previous.json.gz')
        merge = False
        previous_streak = 0
        if dirty is not None and _dirty_set_too_large_to_merge(key, len(dirty)):
            # More rows changed than it's worth point-reading one at a time:
            # a single bulk re-scan is cheaper (see _dirty_set_too_large_to_merge).
            # Skip fetching the previous artifact entirely -- it's only needed
            # for the merge path -- and fall through to the full-scan branch.
            perf_instrumentation.log_event('index_merge_crossover', kind=kind, user=key,
                                           dirty=len(dirty), rows=_library_row_count(key))
        elif dirty is not None and blob_client is not None and _timed_fetch(kind, blob_client, previous):
            try:
                previous_header = index_files.read_header(previous)
                merge = previous_header.get('schemaVersion') == schema_version
                if merge:
                    try:
                        previous_streak = int((_load_sort_index_manifest if kind == 'sort'
                                               else _load_access_index_manifest)(key).get('incrementalStreak') or 0)
                    except (TypeError, ValueError):
                        previous_streak = 0
                if incremental_only:
                    current = (_load_sort_index_manifest if kind == 'sort' else _load_access_index_manifest)(key)
                    # Legacy sort/access touches advance sourceVersion and
                    # replace rowCount. A dirty manifest's version is NOT the
                    # previous blob's lineage; the photo ceiling bounds it.
                    merge = merge and (current.get('dirty') or previous_header.get('sourceVersion') == current.get('sourceVersion'))
            except Exception:
                merge = False
        if incremental_only and not merge:
            return None  # Never promote missing/schema/cost/read failures to a scan.
        try:
            writer = index_files.RowsWriter(out_path, header)
            try:
                if merge:
                    refreshed: Dict[str, Optional[Dict]] = {}

                    def _one(filename: str):
                        try:
                            entity = metadata_table_client.get_entity(partition_key=key, row_key=filename)
                        except ResourceNotFoundError:
                            return filename, None
                        if not keep_entity(entity):
                            return filename, None
                        return filename, row_fn(dict(entity))

                    if dirty:
                        with ThreadPoolExecutor(max_workers=min(_INDEX_MERGE_CONCURRENCY, max(1, len(dirty)))) as executor:
                            refreshed = dict(executor.map(_one, list(dirty)))
                    written: Set[str] = set()
                    for row in index_files.iter_rows(previous):
                        name = str(row.get('RowKey') or '')
                        if not name:
                            continue
                        if name in refreshed:
                            new_row = refreshed[name]
                            if new_row is not None and name not in written:
                                writer.add(new_row)
                                written.add(name)
                        else:
                            writer.add(row)
                    for name, new_row in refreshed.items():
                        if new_row is not None and name not in written:
                            writer.add(new_row)
                    dirty_to_clear = dirty
                else:
                    with perf_instrumentation.step(f'index.{kind}.table_scan', user=key):
                        for entity in table_scan.scan_partition(
                            metadata_table_client.query_entities,
                            f"PartitionKey eq '{_escape_odata(key)}'", select=source_fields,
                        ):
                            if not keep_entity(entity):
                                continue
                            row = row_fn(dict(entity))
                            if row is not None:
                                writer.add(row)
                    dirty_to_clear = dirty_before
                count = writer.close()
                if incremental_only and count > _STRICT_INCREMENTAL_MAX_ROWS:
                    return None
            except BaseException:
                writer.abort()
                raise
        except Exception as error:
            # A failed scan must never be persisted as an empty, clean index.
            _LOGGER.exception('Streaming %s index build failed user=%s', kind, key)
            from index_publication import propagate_build_failure
            if incremental_only:
                raise
            propagate_build_failure(error)
            return None
        if blob_client is not None:
            try:
                if incremental_only:
                    _strict_check_publication(publication_capture)
                with perf_instrumentation.step(f'index.{kind}.upload', user=key, mb=round(os.path.getsize(out_path) / 1048576, 1)):
                    _upload_file_to_blob(
                        blob_client, out_path, overwrite=True,
                        content_settings=BlobContentSettings(content_type='application/json', content_encoding='gzip'),
                        **(publication_capture[0][1] if incremental_only else {}),
                    )
            except Exception as error:
                _LOGGER.warning('Uploading %s index failed user=%s', kind, key, exc_info=True)
                from index_publication import propagate_build_failure
                if incremental_only:
                    raise
                propagate_build_failure(error)
                return None
    if container_name:
        if not incremental_only:
            _clear_manifest_dirty_flag(key, kind)
        manifest = {
            'userId': key, 'sourceVersion': source_version, 'schemaVersion': schema_version,
            'rowCount': count, 'dirty': False, 'updatedAt': source_version,
        }
        if merge:
            manifest['incrementalStreak'] = previous_streak + 1
        manifest_client = _get_blob_client(container_name, manifest_blob_name)
        if manifest_client is not None:
            try:
                manifest_client.upload_blob(
                    json.dumps(manifest, ensure_ascii=False, separators=(',', ':')).encode('utf-8'),
                    overwrite=True,
                    content_settings=BlobContentSettings(content_type='application/json'),
                    **(publication_capture[1][1] if incremental_only else {}),
                )
            except Exception as error:
                from index_publication import propagate_build_failure
                if incremental_only:
                    raise
                propagate_build_failure(error)
                pass
            if incremental_only:
                _clear_manifest_dirty_flag(key, kind)
    with cache_lock:
        cache.pop(key, None)  # the rows are on disk/blob, not held here
    if dirty_to_clear:
        _clear_dirty_search_index_filenames(key, kind, dirty_to_clear)
    perf_instrumentation.log_event('index_streamed', kind=kind, user=key, rows=count, merged=merge)
    return LexicalIndexSnapshot(
        user_id=key, source_version=source_version, schema_version=schema_version,
        updated_at=source_version, rows=[],
    )



@catalog_publisher
def refresh_user_sort_index(
    user_id: str, *, source_version: Optional[str] = None, force_full: bool = False, incremental_only: bool = False,
) -> Optional[LexicalIndexSnapshot]:
    key = str(user_id or '').strip()
    if not key:
        return None
    if sort_index_skipped(key):
        if incremental_only:
            return None
        version = str(source_version or datetime.now(timezone.utc).isoformat())
        _publish_skipped_sort_manifest(key, version, _library_row_count(key))
        return LexicalIndexSnapshot(user_id=key, source_version=version, schema_version=_SORT_INDEX_SCHEMA_VERSION,
                                    updated_at=version, rows=[])
    previous_delta_seq = int(_load_sort_index_manifest(key).get('deltaSeq') or 0)
    result = _refresh_rows_index_on_disk(
        'sort', key, str(source_version or datetime.now(timezone.utc).isoformat()),
        schema_version=_SORT_INDEX_SCHEMA_VERSION,
        blob_name=_sort_index_json_blob_name(key),
        manifest_blob_name=_sort_index_manifest_blob_name(key),
        source_fields=_SORT_INDEX_SOURCE_FIELDS,
        row_fn=_sort_index_row,
        keep_entity=lambda e: str(e.get('processing_state') or '').strip().lower() != 'deleted',
        force_full=force_full,
        incremental_only=incremental_only,
        cache_lock=_SORT_INDEX_CACHE_LOCK, cache=_SORT_INDEX_CACHE,
    )
    if result is not None and not incremental_only and previous_delta_seq:
        for seq in range(1, previous_delta_seq + 1):
            client = _sort_index_blob_client(_sort_index_delta_blob_name(key, seq))
            if client is not None:
                try:
                    client.delete_blob()
                except Exception:
                    pass
    return result


def ensure_user_sort_index_current(user_id: str) -> bool:
    """Full-rebuild the sort index if its stored schema predates this deploy
    (v2 added per-photo thumbnail blob names; v3 made that field unconditional
    -- previously gated on thumbnail_status=='done', so a library whose
    snapshot was built before this still has `thumb` missing on any row whose
    thumbnail wasn't done at build time, forcing the client to fall back to
    /api/photos/access-batch for those rows instead of resolving directly).
    v4 adds the compact tile metadata previously fetched from Table Storage.
    v5 excludes upload reservations that have not finalized.
    True if a rebuild ran."""
    key = str(user_id or '').strip()
    manifest = _load_sort_index_manifest(key) if key else {}
    if not manifest.get('sourceVersion') or manifest.get('schemaVersion') == _SORT_INDEX_SCHEMA_VERSION:
        return False
    refresh_user_sort_index(key, force_full=True)
    return True


def _sort_index_fresh_cache_entry(key: str, manifest: Dict[str, str]) -> Optional[Dict[str, object]]:
    """Mirrors _lexical_index_fresh_cache_entry: fresh in-memory-or-blob
    snapshot dict for key if one matches manifest and isn't dirty, else
    None."""
    manifest_source_version = str(manifest.get('sourceVersion') or '').strip()
    manifest_dirty = bool(manifest.get('dirty'))

    with _SORT_INDEX_CACHE_LOCK:
        cached = _SORT_INDEX_CACHE.get(key)
        if (
            cached
            and cached.get('source_version') == manifest_source_version
            and cached.get('schema_version') == _SORT_INDEX_SCHEMA_VERSION
            and not manifest_dirty
        ):
            return cached

    snapshot = _load_sort_index_blob(key)
    if (
        snapshot
        and snapshot.source_version == manifest_source_version
        and snapshot.schema_version == _SORT_INDEX_SCHEMA_VERSION
        and not manifest_dirty
    ):
        data = {
            'source_version': snapshot.source_version,
            'schema_version': snapshot.schema_version,
            'updated_at': snapshot.updated_at,
            'rows': snapshot.rows,
        }
        with _SORT_INDEX_CACHE_LOCK:
            _SORT_INDEX_CACHE[key] = data
        return data
    return None


@_builds_only_where_allowed
def _rebuild_sort_index_in_background(key: str, manifest: Dict[str, str]) -> None:
    """Mirrors _rebuild_lexical_index_in_background: kicks off a rebuild off
    the request thread if one isn't already running for this user, gated by
    the same _index_rebuild_in_cooldown check."""
    if _index_rebuild_in_cooldown(key, 'sort'):
        return

    with _SORT_INDEX_REBUILD_LOCKS.acquire_and_track(key) as acquired:
        if not acquired:
            return

        def _worker() -> None:
            try:
                source_version = str(manifest.get('sourceVersion') or '') or datetime.now(timezone.utc).isoformat()
                refresh_user_sort_index(key, source_version=source_version)
                _mark_index_rebuild_completed(key, 'sort')
            except Exception:
                _LOGGER.exception('Background sort index rebuild failed for user %s', key)

        threading.Thread(target=_worker, name='sort-index-rebuild', daemon=True).start()


def get_user_sort_index(
    user_id: str, *, allow_refresh: bool = True, allow_sync_build: bool = True,
) -> Optional[Dict[str, object]]:
    """Mirrors get_user_lexical_index's "serve stale immediately, rebuild
    off-thread" read path -- a sort-index rebuild should almost never hit the
    cold/full-scan branch once warm, since edits dirty it far more often
    (every rating/like tap) than a full-library reprocessing event would.

    allow_sync_build=False makes the cold path (no snapshot ever built)
    non-blocking: it kicks the first build off-thread and returns None instead
    of running the full-library scan inline. The gallery's
    /api/photos/sort-index request passes this, so a brand-new (or just-cleaned,
    or first-load-after-deploy) library falls back to the legacy endpoint for
    that one load rather than hanging ~a minute on a full scan -- which would
    also re-create the exact O(library-size) memory spike this index exists to
    eliminate. The next load picks up the background-built blob. Internal /
    warming callers keep the default (True) to force a synchronous build when
    they need the result in hand."""
    key = str(user_id or '').strip()
    if not key:
        return None

    manifest = _load_sort_index_manifest(key)
    fresh = _sort_index_fresh_cache_entry(key, manifest)
    if fresh is None and allow_refresh:
        stale = _load_sort_index_blob(key)
        if stale is not None:
            fresh = {
                'source_version': stale.source_version,
                'schema_version': stale.schema_version,
                'updated_at': stale.updated_at,
                'rows': stale.rows,
            }
            _rebuild_sort_index_in_background(key, manifest)
        elif allow_sync_build and index_build_allowed():
            with _SORT_INDEX_REBUILD_LOCKS.lock_for(key):
                fresh = _sort_index_fresh_cache_entry(key, _load_sort_index_manifest(key))
                if fresh is None:
                    source_version = str(manifest.get('sourceVersion') or '') or datetime.now(timezone.utc).isoformat()
                    if refresh_user_sort_index(key, source_version=source_version) is not None:
                        fresh = _sort_index_fresh_cache_entry(key, _load_sort_index_manifest(key))
        else:
            # Cold + caller must not block (the gallery's initial load): build
            # off-thread so the next request is fast, and report "not ready"
            # now so the caller falls back rather than waiting on a full scan.
            _rebuild_sort_index_in_background(key, manifest)
    if fresh is None:
        return None
    return {**fresh, 'rows': [dict(row) for row in fresh.get('rows', [])]}


# --- Access index ---------------------------------------------------------------
# Server-side-only projection of just what /api/photos/access-batch needs to
# turn a filename into a media URL: {RowKey, blobName, thumbnailStatus,
# previewStatus}. Fixes a real crash loop (2026-10-01, microsvcpoc-dev):
# access-batch's cache-miss fallback did one live Table Storage get_entity
# per filename not covered by the listing index -- and the listing index
# deliberately EXCLUDES trashed rows (processing_state == 'deleted'), so every
# Recently Deleted page request was guaranteed to hit that per-filename path,
# tying up the backend's thin GUNICORN_THREADS=2 pool long enough to starve
# the liveness probe ("connection refused" -> ContainerBackOff).
#
# Deliberately NOT reusing the sort/listing index for this: both are
# downloaded by the BROWSER each session (small today, but blobName is a
# near-incompressible UUID that would meaningfully bloat that download for
# data the client never uses), both exclude trashed rows for their own
# legitimate reasons (sorting/listing the visible library, not trash), and
# both dirty on a narrower field set than this index needs (anonymousImageId/
# thumbnail_status/preview_status aren't sort-relevant). This index is never
# downloaded by the browser -- access-batch is the only reader -- so none of
# those constraints apply, and importantly it NEVER filters by
# processing_state: a soft-deleted row stays in this index (refreshed, not
# dropped) so trash no longer forces the slow per-filename fallback. Only a
# hard-deleted row (the physical Table entity gone) drops out.
_ACCESS_INDEX_SCHEMA_VERSION = 'v1'
_ACCESS_INDEX_CACHE_LOCK = threading.RLock()
_ACCESS_INDEX_CACHE: Dict[str, Dict[str, object]] = _serve_only_cache()
_ACCESS_INDEX_REBUILD_LOCKS = _KeyedLockRegistry()
# Deliberately narrow -- no photoEmbedding/ocrText/tagMetadata/etc., same
# reasoning as _SORT_INDEX_SOURCE_FIELDS. No processing_state: unlike every
# other derived index here, this one never filters on it, so there's nothing
# to select it for.
_ACCESS_INDEX_SOURCE_FIELDS = sorted(set(CATALOG_ADMISSION_FIELDS) | {
    'PartitionKey', 'RowKey', 'anonymousImageId', 'thumbnail_status', 'preview_status', 'thumbnailArtifact', 'previewArtifact',
})


def _access_index_json_blob_name(user_id: str) -> str:
    return f'{_vector_index_blob_key(user_id)}-access.json.gz'


def _access_index_manifest_blob_name(user_id: str) -> str:
    return f'{_vector_index_blob_key(user_id)}-access.json'


def _access_index_blob_client(blob_name: str):
    container_name = _lexical_index_container_name()
    return _get_blob_client(container_name, blob_name) if container_name else None


def invalidate_user_access_index_cache(user_id: str) -> None:
    key = str(user_id or '').strip()
    if not key:
        return
    with _ACCESS_INDEX_CACHE_LOCK:
        _ACCESS_INDEX_CACHE.pop(key, None)


def delete_user_access_index_data(user_id: str) -> None:
    """Delete a library's cached access-index blobs (data + manifest) and drop
    it from the in-memory cache. Best-effort: a missing blob is not an error.
    Mirrors delete_user_sort_index_data."""
    key = str(user_id or '').strip()
    if not key:
        return
    for blob_name in (_access_index_json_blob_name(key), _access_index_manifest_blob_name(key)):
        blob_client = _access_index_blob_client(blob_name)
        if blob_client is None:
            continue
        try:
            blob_client.delete_blob()
        except Exception:
            pass
    invalidate_user_access_index_cache(key)


def touch_user_access_index_state(user_id: str) -> str:
    """Mark the access index's own manifest dirty with a fresh sourceVersion --
    mirrors touch_user_sort_index_state, but writes the access index's own
    manifest blob, independent of the others. Called from
    touch_user_search_indexes_state (not duplicated at individual call sites)
    so this can't drift out of sync the way per-call-site triggers already
    proved they can -- see that function's own docstring."""
    key = str(user_id or '').strip()
    if not key:
        return ''
    if _defer_manifest_touch(key):
        return ''
    if _manifest_already_marked_dirty(key, 'access'):
        return ''
    source_version = datetime.now(timezone.utc).isoformat()
    manifest = {
        'userId': key,
        'sourceVersion': source_version,
        'schemaVersion': _ACCESS_INDEX_SCHEMA_VERSION,
        'dirty': True,
        'updatedAt': source_version,
    }
    blob_client = _access_index_blob_client(_access_index_manifest_blob_name(key))
    if blob_client is not None:
        try:
            blob_client.upload_blob(
                json.dumps(manifest, ensure_ascii=False, separators=(',', ':')).encode('utf-8'),
                overwrite=True,
                content_settings=BlobContentSettings(content_type='application/json'),
            )
        except Exception:
            pass
    invalidate_user_access_index_cache(key)
    return source_version


def _load_access_index_manifest(user_id: str) -> Dict[str, str]:
    blob_client = _access_index_blob_client(_access_index_manifest_blob_name(user_id))
    if blob_client is None:
        return {}
    try:
        payload = blob_client.download_blob().readall()
    except Exception:
        return {}
    try:
        parsed = json.loads(payload.decode('utf-8'))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _load_access_index_blob(user_id: str) -> Optional[LexicalIndexSnapshot]:
    blob_client = _access_index_blob_client(_access_index_json_blob_name(user_id))
    if blob_client is None:
        return None
    try:
        payload = blob_client.download_blob().readall()
    except Exception:
        return None
    try:
        parsed = json.loads(gzip.decompress(payload).decode('utf-8'))
        rows = parsed.get('rows')
        if not isinstance(rows, list):
            return None
        return LexicalIndexSnapshot(
            user_id=str(user_id),
            source_version=str(parsed.get('sourceVersion') or ''),
            schema_version=str(parsed.get('schemaVersion') or ''),
            updated_at=str(parsed.get('updatedAt') or ''),
            rows=rows,
        )
    except Exception:
        return None



def _access_index_row(entity: Dict) -> Optional[Dict[str, object]]:
    filename = str(entity.get('RowKey') or '').strip()
    if not filename or is_upload_reservation_only(entity):
        return None
    return {
        'RowKey': filename,
        'blobName': str(entity.get('anonymousImageId') or '').strip(),
        'thumbnailStatus': str(entity.get('thumbnail_status') or '').strip(),
        'previewStatus': str(entity.get('preview_status') or '').strip(),
        **{kind + 'Artifact': entity[kind + 'Artifact'] for kind in ('thumbnail', 'preview')
           if _catalog_derivative_receipt(entity, kind) is not None},
    }


def _build_user_access_index_snapshot(user_id: str, source_version: str) -> Optional[LexicalIndexSnapshot]:
    metadata_table_client = _CTX.get('metadata_table_client')
    if metadata_table_client is None:
        return None
    try:
        # select= keeps this full-library scan narrow -- see
        # _ACCESS_INDEX_SOURCE_FIELDS. Deliberately no processing_state filter:
        # trashed rows belong in this index same as active ones, see the
        # module comment above.
        rows = metadata_table_client.query_entities(  # lazily paged -- not list()ed
            f"PartitionKey eq '{_escape_odata(user_id)}'",
            select=_ACCESS_INDEX_SOURCE_FIELDS,
        )
        trimmed_rows: List[Dict[str, object]] = []
        for row in rows:
            trimmed = _access_index_row(dict(row))
            if trimmed is not None:
                trimmed_rows.append(trimmed)
    except Exception:
        # A transient query failure must not be treated as "empty library" --
        # refresh_user_access_index persists whatever this returns as the new
        # dirty:false state (see refresh_user_sort_index's identical note).
        return None

    return LexicalIndexSnapshot(
        user_id=str(user_id),
        source_version=source_version,
        schema_version=_ACCESS_INDEX_SCHEMA_VERSION,
        updated_at=source_version,
        rows=trimmed_rows,
    )



@catalog_publisher
def refresh_user_access_index(
    user_id: str, *, source_version: Optional[str] = None, force_full: bool = False, incremental_only: bool = False,
) -> Optional[LexicalIndexSnapshot]:
    # Trashed rows stay in this index (see the module comment above).
    key = str(user_id or '').strip()
    if not key:
        return None
    return _refresh_rows_index_on_disk(
        'access', key, str(source_version or datetime.now(timezone.utc).isoformat()),
        schema_version=_ACCESS_INDEX_SCHEMA_VERSION,
        blob_name=_access_index_json_blob_name(key),
        manifest_blob_name=_access_index_manifest_blob_name(key),
        source_fields=_ACCESS_INDEX_SOURCE_FIELDS,
        row_fn=_access_index_row,
        keep_entity=lambda e: True,
        force_full=force_full,
        incremental_only=incremental_only,
        cache_lock=_ACCESS_INDEX_CACHE_LOCK, cache=_ACCESS_INDEX_CACHE,
    )


def _access_index_fresh_cache_entry(key: str, manifest: Dict[str, str]) -> Optional[Dict[str, object]]:
    """Mirrors _sort_index_fresh_cache_entry: fresh in-memory-or-blob snapshot
    dict for key if one matches manifest and isn't dirty, else None."""
    manifest_source_version = str(manifest.get('sourceVersion') or '').strip()
    manifest_dirty = bool(manifest.get('dirty'))

    with _ACCESS_INDEX_CACHE_LOCK:
        cached = _ACCESS_INDEX_CACHE.get(key)
        if (
            cached
            and cached.get('source_version') == manifest_source_version
            and cached.get('schema_version') == _ACCESS_INDEX_SCHEMA_VERSION
            and not manifest_dirty
        ):
            return cached

    snapshot = _load_access_index_blob(key)
    if (
        snapshot
        and snapshot.source_version == manifest_source_version
        and snapshot.schema_version == _ACCESS_INDEX_SCHEMA_VERSION
        and not manifest_dirty
    ):
        data = {
            'source_version': snapshot.source_version,
            'schema_version': snapshot.schema_version,
            'updated_at': snapshot.updated_at,
            'rows': snapshot.rows,
        }
        with _ACCESS_INDEX_CACHE_LOCK:
            _ACCESS_INDEX_CACHE[key] = data
        return data
    return None


@_builds_only_where_allowed
def _rebuild_access_index_in_background(key: str, manifest: Dict[str, str]) -> None:
    """Mirrors _rebuild_sort_index_in_background: kicks off a rebuild off the
    request thread if one isn't already running for this user, gated by the
    same _index_rebuild_in_cooldown check."""
    if _index_rebuild_in_cooldown(key, 'access'):
        return

    with _ACCESS_INDEX_REBUILD_LOCKS.acquire_and_track(key) as acquired:
        if not acquired:
            return

        def _worker() -> None:
            try:
                source_version = str(manifest.get('sourceVersion') or '') or datetime.now(timezone.utc).isoformat()
                refresh_user_access_index(key, source_version=source_version)
                _mark_index_rebuild_completed(key, 'access')
            except Exception:
                _LOGGER.exception('Background access index rebuild failed for user %s', key)

        threading.Thread(target=_worker, name='access-index-rebuild', daemon=True).start()


def get_user_access_index(
    user_id: str, *, allow_refresh: bool = True, allow_sync_build: bool = True,
) -> Optional[Dict[str, object]]:
    """Mirrors get_user_sort_index's "serve stale immediately, rebuild
    off-thread" read path. access-batch passes allow_sync_build=False (like
    /photos/timeline does for the listing index) so a cold account doesn't
    block the request on a full-library scan -- it falls back to the
    existing per-filename Table lookup for that one request instead, and the
    next request picks up the background-built blob."""
    key = str(user_id or '').strip()
    if not key:
        return None

    manifest = _load_access_index_manifest(key)
    fresh = _access_index_fresh_cache_entry(key, manifest)
    if fresh is None and allow_refresh:
        stale = _load_access_index_blob(key)
        if stale is not None:
            fresh = {
                'source_version': stale.source_version,
                'schema_version': stale.schema_version,
                'updated_at': stale.updated_at,
                'rows': stale.rows,
            }
            _rebuild_access_index_in_background(key, manifest)
        elif allow_sync_build and index_build_allowed():
            with _ACCESS_INDEX_REBUILD_LOCKS.lock_for(key):
                fresh = _access_index_fresh_cache_entry(key, _load_access_index_manifest(key))
                if fresh is None:
                    source_version = str(manifest.get('sourceVersion') or '') or datetime.now(timezone.utc).isoformat()
                    if refresh_user_access_index(key, source_version=source_version) is not None:
                        fresh = _access_index_fresh_cache_entry(key, _load_access_index_manifest(key))
        else:
            # Cold + caller must not block (access-batch): build off-thread so
            # the next request is fast, and report "not ready" now so the
            # caller falls back rather than waiting on a full scan.
            _rebuild_access_index_in_background(key, manifest)
    if fresh is None:
        return None
    return {**fresh, 'rows': [dict(row) for row in fresh.get('rows', [])]}


# --- Access lookup (what access-batch actually needs) -----------------------------
# access-batch resolves at most 2000 filenames per call, but used to fetch the
# whole access index, copy all ~130k rows, and build a 130k-entry dict -- on every
# grid page. Now: one compact filename -> (blob, thumbnail status, preview status)
# map per index version (cached, never copied), and each call only reads the
# names it was asked about. The backend never builds this index (the worker does).
_ACCESS_LOOKUP_CACHE_LOCK = threading.Lock()
_ACCESS_LOOKUP_CACHE: Dict[str, Tuple[str, Dict[str, Tuple[str, str, str]]]] = _serve_only_cache()


def lookup_access_entries(user_id: str, filenames) -> Optional[Dict[str, Dict[str, object]]]:
    """{filename: {anonymousImageId, thumbnail_status, preview_status}} for the
    requested filenames the access index knows about, or None when no access
    index exists yet (callers fall back to point reads). A dirty/stale index is
    still served -- same as before -- and ``None`` never triggers a backend build."""
    key = str(user_id or '').strip()
    if not key:
        return None
    manifest = _load_access_index_manifest(key)
    version = str(manifest.get('sourceVersion') or '')
    if not version:
        return None
    with _ACCESS_LOOKUP_CACHE_LOCK:
        cached = _ACCESS_LOOKUP_CACHE.get(key)
    if cached is None or cached[0] != version:
        snapshot = _load_access_index_blob(key)
        if snapshot is None:
            return None
        compact = {
            str(row['RowKey']): (str(row.get('blobName') or ''), str(row.get('thumbnailStatus') or ''), str(row.get('previewStatus') or ''), row.get('thumbnailArtifact'), row.get('previewArtifact'))
            for row in snapshot.rows if row.get('RowKey')
        }
        del snapshot
        cached = (version, compact)
        with _ACCESS_LOOKUP_CACHE_LOCK:
            _ACCESS_LOOKUP_CACHE[key] = cached
    table = cached[1]
    out: Dict[str, Dict[str, object]] = {}
    for name in filenames:
        entry = table.get(name)
        if entry is not None:
            out[name] = {'anonymousImageId': entry[0], 'thumbnail_status': entry[1], 'preview_status': entry[2],
                         **({'thumbnailArtifact': entry[3]} if entry[3] else {}),
                         **({'previewArtifact': entry[4]} if entry[4] else {})}
    return out


def access_index_is_dirty(user_id: str) -> bool:
    return bool(_load_access_index_manifest(str(user_id or '').strip()).get('dirty'))


# --- Albums index --------------------------------------------------------------
# Same "own blob + own manifest, downloaded once per session" architecture as
# the sort index above, applied to Albums: {albumId, name, photoCount,
# coverFilename, updatedAt, filenames} for every album, so the frontend can
# render the Albums list AND open an album's full photo set without either of
# the two real inefficiencies this replaces:
#   - list_albums's per-album cover computation (_album_cover_thumbnail_url,
#     app.py) rides the whole-library rating/likes/date sorted scan; this
#     index instead looks each album's cover up against the already-built
#     sort index's rows (get_user_sort_index) -- no fresh library scan.
#   - get_album's _load_photos_for_filenames (app.py) does a sequential,
#     non-batched, non-concurrent Table point-read per photo in the album.
#     The index carries each album's filenames directly (already stored on
#     the album entity, see _album_filenames) so the frontend can skip
#     GET /albums/<id> entirely and resolve full photo data via the existing
#     batched /api/photos/lookup-batch instead.
#
# Deliberately NO incremental-merge machinery (unlike the sort/lexical
# indexes): album count is small relative to library size -- the whole reason
# those indexes need point-read-only incremental rebuilds -- so a full
# rebuild (re-scan the small album partition + look up cover data from the
# already-resident sort index) is cheap enough to just always do. Own dirty
# flag only (no per-album dirty-filenames partition).
_ALBUMS_INDEX_SCHEMA_VERSION = 'v2'  # v2: no per-album filename lists (the browser opens albums from the server)
_ALBUMS_INDEX_CACHE_LOCK = threading.RLock()
_ALBUMS_INDEX_CACHE: Dict[str, Dict[str, object]] = _serve_only_cache()
_ALBUMS_INDEX_REBUILD_LOCKS = _KeyedLockRegistry()


def _albums_index_json_blob_name(user_id: str) -> str:
    return f'{_vector_index_blob_key(user_id)}-albums.json.gz'


def _albums_index_manifest_blob_name(user_id: str) -> str:
    return f'{_vector_index_blob_key(user_id)}-albums.json'


def get_albums_index_blob_location(user_id: str) -> Tuple[str, str]:
    """(container_name, blob_name) for user_id's albums index data blob --
    mirrors get_sort_index_blob_location/get_lexical_index_blob_location."""
    return _lexical_index_container_name(), _albums_index_json_blob_name(user_id)


def _albums_index_blob_client(blob_name: str):
    container_name = _lexical_index_container_name()
    return _get_blob_client(container_name, blob_name) if container_name else None


def invalidate_user_albums_index_cache(user_id: str) -> None:
    key = str(user_id or '').strip()
    if not key:
        return
    with _ALBUMS_INDEX_CACHE_LOCK:
        _ALBUMS_INDEX_CACHE.pop(key, None)


def delete_user_albums_index_data(user_id: str) -> None:
    """Delete a library's cached albums-index blobs (data + manifest) and
    drop it from the in-memory cache. Best-effort: a missing blob is not an
    error. Mirrors delete_user_sort_index_data."""
    key = str(user_id or '').strip()
    if not key:
        return
    for blob_name in (_albums_index_json_blob_name(key), _albums_index_manifest_blob_name(key)):
        blob_client = _albums_index_blob_client(blob_name)
        if blob_client is None:
            continue
        try:
            blob_client.delete_blob()
        except Exception:
            pass
    invalidate_user_albums_index_cache(key)


def touch_user_albums_index_state(user_id: str) -> str:
    """Mark albums dirty while preserving the published merge base's
    sourceVersion and rowCount, as the people index does. No per-album dirty-filenames
    partition (see module comment above): a full rebuild is cheap enough that
    incremental tracking isn't worth the complexity here. Still gated by
    _manifest_already_marked_dirty (see that function's comment) -- a rapid
    run of album mutations (e.g. a bulk add-to-album) shouldn't rewrite this
    manifest once per mutation any more than an upload burst should rewrite
    the search manifests once per processing step."""
    key = str(user_id or '').strip()
    if not key:
        return ''
    if _defer_manifest_touch(key):
        return ''
    if _manifest_already_marked_dirty(key, 'albums'):
        return ''
    previous = _load_albums_index_manifest(key)
    source_version = str(previous.get('sourceVersion') or '') or datetime.now(timezone.utc).isoformat()
    manifest = {
        **previous,
        'userId': key,
        'sourceVersion': source_version,
        'schemaVersion': _ALBUMS_INDEX_SCHEMA_VERSION,
        'dirty': True,
        'updatedAt': datetime.now(timezone.utc).isoformat(),
    }
    blob_client = _albums_index_blob_client(_albums_index_manifest_blob_name(key))
    if blob_client is not None:
        try:
            blob_client.upload_blob(
                json.dumps(manifest, ensure_ascii=False, separators=(',', ':')).encode('utf-8'),
                overwrite=True,
                content_settings=BlobContentSettings(content_type='application/json'),
            )
        except Exception:
            pass
    invalidate_user_albums_index_cache(key)
    return source_version


def _load_albums_index_manifest(user_id: str) -> Dict[str, str]:
    blob_client = _albums_index_blob_client(_albums_index_manifest_blob_name(user_id))
    if blob_client is None:
        index_merge_diagnostics.record('albums', 'albums_manifest_storage_unavailable')
        return {}
    try:
        payload = blob_client.download_blob().readall()
    except ResourceNotFoundError:
        index_merge_diagnostics.record('albums', 'albums_manifest_missing')
        return {}
    except Exception as error:
        index_merge_diagnostics.record('albums', 'albums_manifest_read_failed', error=error)
        return {}
    try:
        parsed = json.loads(payload.decode('utf-8'))
        if not isinstance(parsed, dict):
            raise ValueError('Albums manifest must be an object')
        return parsed
    except Exception as error:
        index_merge_diagnostics.record('albums', 'albums_manifest_decode_failed', error=error)
        return {}


def _load_albums_index_blob(user_id: str) -> Optional[LexicalIndexSnapshot]:
    blob_client = _albums_index_blob_client(_albums_index_json_blob_name(user_id))
    if blob_client is None:
        return index_merge_diagnostics.record('albums', 'albums_data_storage_unavailable')
    try:
        payload = blob_client.download_blob().readall()
    except ResourceNotFoundError:
        return index_merge_diagnostics.record('albums', 'albums_data_missing')
    except Exception as error:
        _LOGGER.warning('Albums index data download failed user=%s', user_id, exc_info=True)
        return index_merge_diagnostics.record('albums', 'albums_data_read_failed', error=error)
    try:
        # Blob SDK reads may already decode Content-Encoding:gzip, whereas
        # shared write-through files can still contain the original gzip bytes.
        raw = gzip.decompress(payload) if payload.startswith(b'\x1f\x8b') else payload
        parsed = json.loads(raw.decode('utf-8'))
        rows = parsed.get('rows')
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError('Albums index rows must be a list of objects')
        return LexicalIndexSnapshot(
            user_id=str(user_id),
            source_version=str(parsed.get('sourceVersion') or ''),
            schema_version=str(parsed.get('schemaVersion') or ''),
            updated_at=str(parsed.get('updatedAt') or ''),
            rows=rows,
        )
    except Exception as error:
        _LOGGER.warning('Albums index data decode failed user=%s', user_id, exc_info=True)
        return index_merge_diagnostics.record('albums', 'albums_data_decode_failed', error=error)


def _serialize_albums_index(snapshot: LexicalIndexSnapshot) -> bytes:
    payload = {
        'userId': snapshot.user_id,
        'sourceVersion': snapshot.source_version,
        'schemaVersion': snapshot.schema_version,
        'updatedAt': snapshot.updated_at,
        'rowCount': len(snapshot.rows),
        'rows': snapshot.rows,
    }
    with perf_instrumentation.span('index.serialize', rows=len(snapshot.rows)):
        raw = json.dumps(payload, ensure_ascii=False, separators=(',', ':'), default=str).encode('utf-8')
        out = gzip.compress(raw, compresslevel=6)
    perf_instrumentation.log_event('index_serialized', rows=len(snapshot.rows), raw_mb=round(len(raw) / 1048576, 1), gz_mb=round(len(out) / 1048576, 1))
    return out


def _pick_album_cover_filename(filenames: List[str], sort_rows_by_filename: Dict[str, Dict[str, object]]) -> str:
    """Highest rating -> most likes -> most recent capture -> filename,
    matching _album_cover_thumbnail_url's existing selection rule -- sourced
    from the sort index's already-resident rows instead of a fresh
    whole-library scan. A filename the sort index doesn't have (index still
    cold/rebuilding) is treated as lowest-priority, never crashes: falls back
    to the first filename in album order if none are found in the sort index
    at all."""
    if not filenames:
        return ''
    best_filename = ''
    best_key: Optional[Tuple[int, int, str]] = None
    for filename in filenames:
        row = sort_rows_by_filename.get(filename)
        if row is None:
            continue
        key = (int(row.get('rating') or 0), int(row.get('likes') or 0), str(row.get('captureDate') or ''))
        if best_key is None or key > best_key:
            best_key = key
            best_filename = filename
    return best_filename or filenames[0]


def _index_coerce_bool(value: object) -> bool:
    """General-purpose Table-Storage boolean coercion (handles real bools,
    numeric 0/1, and 'true'/'1'/'yes' strings) -- shared by the albums and
    people index builders, mirrors app.py's _coerce_bool."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value).strip().lower() in ('1', 'true', 'yes')


def _album_share_fields(row: Dict) -> Dict[str, object]:
    """Mirrors app.py's _album_entity_to_payload's share-status fields
    (isPublic/publicUrl/publicExpiresAt/hasAccessCode/isExpired) -- these are
    cheap, O(1)-per-album fields already stored directly on the entity (not
    something the sort-index-backed cover lookup helps with), so the index
    carries them too rather than dropping them and regressing the Albums
    page's sharing UI (AlbumsPage.tsx reads album.isPublic/publicUrl/
    hasAccessCode directly).

    Deliberately reimplemented here (not calling _album_entity_to_payload
    directly) rather than importing across the app.py/storage_utils.py
    boundary -- app.py imports FROM storage_utils.py, not the reverse, so a
    reverse import would be circular. Also deliberately does NOT fall back to
    request.host_url the way _album_entity_to_payload does: this can run on a
    background rebuild thread (see _rebuild_albums_index_in_background) with
    no active Flask request context at all. ARCHIVE_PUBLIC_BASE_URL is read
    directly from the environment (same variable, independently) -- a
    publicUrl is only ever omitted if that's unset in a real deployment,
    which the live SPA_BASE_URL/ARCHIVE_PUBLIC_BASE_URL convention treats as a
    misconfiguration anyway, not an expected runtime state.
    """
    is_public = _index_coerce_bool(row.get('isPublic', False))
    token = str(row.get('publicToken') or '')
    expires_at_raw = str(row.get('publicExpiresAt') or '')
    expires_dt = parse_iso_date(expires_at_raw) if expires_at_raw else None
    is_expired = bool(expires_dt and datetime.now(timezone.utc) > expires_dt)
    public_url = ''
    if is_public and token and not is_expired:
        public_url = share_snapshot.public_url(row, token)
        base = os.getenv('ARCHIVE_PUBLIC_BASE_URL', '').strip()
        if not public_url and base:
            public_url = f"{base.rstrip('/')}/public/album/{token}"
    return {
        'isPublic': is_public and not is_expired,
        'publicUrl': public_url,
        'publicExpiresAt': expires_at_raw,
        'hasAccessCode': bool(str(row.get('accessCode', '')).strip()),
        'isExpired': is_expired,
    }


def _album_cover_for_index(row: Dict, names: List[str], albums_table_client, *, strict: bool = False) -> str:
    """The album's stored cover. Covers are chosen once (album_store) and never recomputed here, so
    an index rebuild cannot change them. A row with none yet (created before covers were stored) gets
    one chosen from its photos and persisted -- once. Nothing is persisted when no choice can be made
    (library database not ready): the first photo stands in, and the choice is made on a later build."""
    stored = album_store.cover_of(row)
    if stored:
        return stored
    if not names:
        return ''
    album_store.choose_cover(row, names)
    picked = album_store.cover_of(row)
    if not picked:
        if strict:
            raise RuntimeError('Album cover search produced no result')
        return names[0]
    try:
        albums_table_client.update_entity(
            {'PartitionKey': row['PartitionKey'], 'RowKey': row['RowKey'], 'coverFilename': picked}, mode='merge')
    except Exception:
        _LOGGER.warning('Could not persist album cover for %s', row.get('RowKey'), exc_info=True)
    return picked


def _build_user_albums_index_snapshot(user_id: str, source_version: str) -> Optional[LexicalIndexSnapshot]:
    albums_table_client = _CTX.get('albums_table_client')
    if albums_table_client is None:
        return None
    try:
        rows = list(albums_table_client.query_entities(f"PartitionKey eq '{_escape_odata(user_id)}'"))
    except Exception:
        # A transient query failure must not be treated as "no albums" --
        # refresh_user_albums_index persists whatever this returns as the new
        # dirty:false state (see refresh_user_sort_index's identical note).
        return None

    trimmed_rows: List[Dict[str, object]] = []
    for row in rows:
        album_id = str(row.get('RowKey') or '').strip()
        if not album_id:
            continue
        if str(row.get('deleted') or '').strip().lower() in ('true', '1'):
            continue
        # Names are only read for an album that has no stored cover yet.
        filenames = [] if album_store.cover_of(row) else (
            album_store.sample(row) if album_store.is_table_backed(row) else album_store.read_filenames(row))
        trimmed_rows.append({
            'albumId': album_id,
            'name': str(row.get('name') or ''),
            'photoCount': album_store.count(row),
            'coverFilename': _album_cover_for_index(row, filenames, albums_table_client),
            'updatedAt': str(row.get('updatedAt') or ''),
            **_album_share_fields(row),
        })

    return LexicalIndexSnapshot(
        user_id=str(user_id),
        source_version=source_version,
        schema_version=_ALBUMS_INDEX_SCHEMA_VERSION,
        updated_at=source_version,
        rows=trimmed_rows,
    )


def _incremental_albums_index_snapshot(
    user_id: str, source_version: str, affected_album_ids: set, prev_rows: List[Dict[str, object]],
    *, incremental_only: bool = False,
) -> Optional[LexicalIndexSnapshot]:
    """Rebuild only the specified albums and merge with previous snapshot.
    Much faster than full rebuild for bulk operations (e.g., moving 100 photos to one album)."""
    albums_table_client = _CTX.get('albums_table_client')
    if albums_table_client is None:
        return index_merge_diagnostics.record('albums', 'albums_table_unavailable')

    import search_db
    try:
        library_db = search_db.open_database(user_id)
    except Exception:
        if incremental_only:
            raise
        library_db = None
    if incremental_only and (library_db is None or not _strict_album_search_ready(user_id, library_db, ())):
        if library_db is None:
            return index_merge_diagnostics.record('albums', 'search_database_unavailable')
        return None  # Readiness check recorded the precise reason.

    # Fetch only affected albums
    try:
        affected_rows = {}
        for album_id in affected_album_ids:
            try:
                row = albums_table_client.get_entity(partition_key=user_id, row_key=str(album_id))
                affected_rows[str(album_id)] = row
            except ResourceNotFoundError:
                # Album deleted, will be filtered out below
                pass
    except Exception as error:
        return index_merge_diagnostics.record('albums', 'album_source_read_failed', error=error)

    # Build updated rows for affected albums
    updated_rows: Dict[str, Dict[str, object]] = {}
    member_count = 0
    for album_id, row in affected_rows.items():
        if str(row.get('deleted') or '').strip().lower() in ('true', '1'):
            # Album was deleted, skip it
            continue
        if incremental_only and album_store.is_table_backed(row) and not album_store.members_available():
            return index_merge_diagnostics.record('albums', 'album_members_unavailable')
        filenames = album_store.sample(row) if album_store.is_table_backed(row) else album_store.read_filenames(row)
        member_count += len(filenames)
        if incremental_only and member_count > _STRICT_INCREMENTAL_MAX_MEMBERS:
            return index_merge_diagnostics.record('albums', 'album_member_limit')
        if incremental_only and not _strict_album_search_ready(user_id, library_db, filenames):
            return None
        updated_rows[album_id] = {
            'albumId': album_id,
            'name': str(row.get('name') or ''),
            'photoCount': album_store.count(row),
            'coverFilename': _album_cover_for_index(row, filenames, albums_table_client, strict=incremental_only),
            'updatedAt': str(row.get('updatedAt') or ''),
            **_album_share_fields(row),
        }

    # Merge with previous rows (everything except affected albums)
    merged_rows = []

    # Keep all non-affected rows
    for row in prev_rows:
        if isinstance(row, dict):
            album_id = str(row.get('albumId', ''))
            if album_id and album_id not in affected_album_ids:
                merged_rows.append(row)

    # Add updated rows
    merged_rows.extend(updated_rows.values())

    return LexicalIndexSnapshot(
        user_id=str(user_id),
        source_version=source_version,
        schema_version=_ALBUMS_INDEX_SCHEMA_VERSION,
        updated_at=source_version,
        rows=merged_rows,
    )


def _strict_album_search_ready(user_id, db, filenames):
    """Validate this database's coverage and only the bounded dependencies.

    Do not read a whole dirty partition to infer readiness from one row.
    Unavailable tracking, pending member metadata, or a stale local DB defer.
    """
    import search_db
    try:
        manifest = search_db.load_manifest(user_id)
        lexical = _load_lexical_index_manifest(user_id)
        reason = None
        if not manifest.get('sourceVersion'):
            reason = 'search_manifest_missing'
        elif manifest.get('schemaVersion') != search_db.SCHEMA_VERSION:
            reason = 'search_schema_mismatch'
        elif manifest.get('building'):
            reason = 'search_building'
        elif lexical.get('dirty'):
            reason = 'search_source_dirty'
        elif not lexical.get('sourceVersion'):
            reason = 'search_source_missing'
        elif search_db._lineage(manifest) != str(lexical['sourceVersion']):
            reason = 'search_lineage_mismatch'
        elif db.path != search_db._local_path(user_id, str(manifest['sourceVersion'])):
            reason = 'search_database_stale'
        elif db.applied_seq() != int(manifest.get('deltaSeq') or manifest.get('baseSeq') or 0):
            reason = 'search_delta_not_applied'
        if reason:
            index_merge_diagnostics.record('albums', reason)
            return False
        _flush_dirty_filename_buffer(user_id, 'lexical')
        table = _CTX.get('search_index_dirty_table_client')
        if table is None:
            index_merge_diagnostics.record('albums', 'search_dirty_tracking_unavailable')
            return False
        partition = _search_index_dirty_partition_key(user_id, 'lexical')
        for filename in filenames:
            try:
                table.get_entity(partition_key=partition, row_key=filename)
                index_merge_diagnostics.record('albums', 'album_member_metadata_pending')
                return False
            except ResourceNotFoundError:
                pass
        return True
    except Exception as error:
        index_merge_diagnostics.record('albums', 'album_search_read_failed', error=error)
        return False


def _albums_merge_eligible(user_id: str, affected_album_ids: Optional[set], *, max_rows=None) -> Optional[LexicalIndexSnapshot]:
    """Cheap, read-only check mirroring refresh_user_albums_index's
    ID-targeted merge precondition -- shared with inline_index_merge's
    pre-submission check so the two conditions can never drift apart.
    Deliberately NOT @catalog_publisher-gated: this must be callable from
    `core` to decide eligibility BEFORE entering allow_inline_merge.

    Returns the validated previous snapshot (not just a bool) so the caller
    merges against the EXACT blob this check validated instead of a second,
    independent fetch -- see _people_merge_eligible's docstring for why a
    second fetch is a real TOCTOU risk (_rebuild_albums_index_in_background
    publishes to the same blob guarded only by an in-process lock)."""
    key = str(user_id or '').strip()
    if not key or not affected_album_ids or len(affected_album_ids) > _STRICT_INCREMENTAL_MAX_IDS or getattr(affected_album_ids, 'has_more', False) or getattr(affected_album_ids, 'truncated', False):
        return index_merge_diagnostics.record('albums', 'album_id_capture_ineligible')
    prev_manifest = _load_albums_index_manifest(key)
    if not prev_manifest:
        return None  # Loader recorded missing storage, data or a read failure.
    if max_rows is not None and not _incremental_manifest_within_limit(prev_manifest, _ALBUMS_INDEX_SCHEMA_VERSION, max_rows):
        return index_merge_diagnostics.record('albums', 'albums_manifest_ineligible')
    prev_snapshot = _load_albums_index_blob(key) if prev_manifest else None
    if (prev_snapshot and prev_snapshot.schema_version == _ALBUMS_INDEX_SCHEMA_VERSION
            and prev_snapshot.source_version == str(prev_manifest.get('sourceVersion') or '')
            and (max_rows is None or len(prev_snapshot.rows) == prev_manifest['rowCount'] <= max_rows)):
        return prev_snapshot
    if prev_snapshot is None:
        return None  # Loader recorded the reason.
    return index_merge_diagnostics.record('albums', 'albums_snapshot_mismatch')


@catalog_publisher
def refresh_user_albums_index(user_id: str, *, source_version: Optional[str] = None, affected_album_ids: Optional[set] = None, incremental_only: bool = False) -> Optional[LexicalIndexSnapshot]:
    """Refresh albums index, optionally incrementally for specific albums.

    If affected_album_ids is provided, only those albums are recomputed and merged
    with the previous snapshot, avoiding a full library scan. Falls back to full
    rebuild if affected set is too large or previous snapshot missing, unless
    incremental_only=True: that path returns None without a full scan."""
    key = str(user_id or '').strip()
    if not key:
        return None
    source_version = str(source_version or datetime.now(timezone.utc).isoformat())

    publication_capture = _strict_capture_publication(key, 'albums') if incremental_only else None
    if incremental_only and publication_capture is None:
        return None
    if incremental_only:
        prev_snapshot = _albums_merge_eligible(key, affected_album_ids, max_rows=_STRICT_INCREMENTAL_MAX_ROWS)
        if prev_snapshot is None:
            return None  # Eligibility/loader recorded the precise reason.
        snapshot = _incremental_albums_index_snapshot(key, source_version, affected_album_ids, prev_snapshot.rows,
                                                     incremental_only=True)
    # Try incremental if affected IDs provided
    elif affected_album_ids:
        prev_snapshot = _albums_merge_eligible(key, affected_album_ids)
        if prev_snapshot is not None:
            snapshot = _incremental_albums_index_snapshot(key, source_version, affected_album_ids, prev_snapshot.rows)
            if snapshot is not None:
                perf_instrumentation.log_event('albums_index_incremental', user=key, ok=True, albums=len(affected_album_ids))
            else:
                snapshot = _build_user_albums_index_snapshot(key, source_version)
        else:
            snapshot = _build_user_albums_index_snapshot(key, source_version)
    else:
        snapshot = _build_user_albums_index_snapshot(key, source_version)
    if snapshot is None:
        return None
    if incremental_only and len(snapshot.rows) > _STRICT_INCREMENTAL_MAX_ROWS:
        return index_merge_diagnostics.record('albums', 'album_row_limit')
    container_name = _lexical_index_container_name()
    if not container_name or _get_blob_client(container_name, _albums_index_json_blob_name(key)) is None or _get_blob_client(container_name, _albums_index_manifest_blob_name(key)) is None:
        raise RuntimeError('Albums index blob storage is unavailable')
    if container_name:
        blob_client = _get_blob_client(container_name, _albums_index_json_blob_name(key))
        if blob_client is not None:
            try:
                if incremental_only:
                    _strict_check_publication(publication_capture)
                blob_client.upload_blob(
                    _serialize_albums_index(snapshot),
                    overwrite=True,
                    content_settings=BlobContentSettings(content_type='application/json', content_encoding='gzip'),
                    **(publication_capture[0][1] if incremental_only else {}),
                )
            except Exception:
                _LOGGER.exception('Failed to upload albums index data blob for user %s', key)
                raise
        if not incremental_only:
            _clear_manifest_dirty_flag(key, 'albums')
        manifest = {
            'userId': key,
            'sourceVersion': snapshot.source_version,
            'schemaVersion': snapshot.schema_version,
            'rowCount': len(snapshot.rows),
            'dirty': False,
            'updatedAt': snapshot.updated_at,
        }
        manifest_client = _get_blob_client(container_name, _albums_index_manifest_blob_name(key))
        if manifest_client is not None:
            try:
                manifest_client.upload_blob(
                    json.dumps(manifest, ensure_ascii=False, separators=(',', ':')).encode('utf-8'),
                    overwrite=True,
                    content_settings=BlobContentSettings(content_type='application/json'),
                    **(publication_capture[1][1] if incremental_only else {}),
                )
            except Exception:
                _LOGGER.exception('Failed to upload albums index manifest blob for user %s', key)
                raise
            if incremental_only:
                _clear_manifest_dirty_flag(key, 'albums')
    with _ALBUMS_INDEX_CACHE_LOCK:
        _ALBUMS_INDEX_CACHE[key] = {
            'source_version': snapshot.source_version,
            'schema_version': snapshot.schema_version,
            'updated_at': snapshot.updated_at,
            'rows': snapshot.rows,
        }
    return snapshot


def _albums_index_fresh_cache_entry(key: str, manifest: Dict[str, str]) -> Optional[Dict[str, object]]:
    """Mirrors _sort_index_fresh_cache_entry: fresh in-memory-or-blob
    snapshot dict for key if one matches manifest and isn't dirty, else
    None."""
    manifest_source_version = str(manifest.get('sourceVersion') or '').strip()
    manifest_dirty = bool(manifest.get('dirty'))

    with _ALBUMS_INDEX_CACHE_LOCK:
        cached = _ALBUMS_INDEX_CACHE.get(key)
        if (
            cached
            and cached.get('source_version') == manifest_source_version
            and cached.get('schema_version') == _ALBUMS_INDEX_SCHEMA_VERSION
            and not manifest_dirty
        ):
            return cached

    snapshot = _load_albums_index_blob(key)
    if (
        snapshot
        and snapshot.source_version == manifest_source_version
        and snapshot.schema_version == _ALBUMS_INDEX_SCHEMA_VERSION
        and not manifest_dirty
    ):
        data = {
            'source_version': snapshot.source_version,
            'schema_version': snapshot.schema_version,
            'updated_at': snapshot.updated_at,
            'rows': snapshot.rows,
        }
        with _ALBUMS_INDEX_CACHE_LOCK:
            _ALBUMS_INDEX_CACHE[key] = data
        return data
    return None


@_builds_only_where_allowed
def _rebuild_albums_index_in_background(key: str, manifest: Dict[str, str]) -> None:
    """Mirrors _rebuild_sort_index_in_background: kicks off a rebuild off the
    request thread if one isn't already running for this user, gated by the
    same _index_rebuild_in_cooldown check."""
    if _index_rebuild_in_cooldown(key, 'albums'):
        return

    with _ALBUMS_INDEX_REBUILD_LOCKS.acquire_and_track(key) as acquired:
        if not acquired:
            return

        def _worker() -> None:
            try:
                source_version = str(manifest.get('sourceVersion') or '') or datetime.now(timezone.utc).isoformat()
                refresh_user_albums_index(key, source_version=source_version)
                _mark_index_rebuild_completed(key, 'albums')
            except Exception:
                _LOGGER.exception('Background albums index rebuild failed for user %s', key)

        threading.Thread(target=_worker, name='albums-index-rebuild', daemon=True).start()


def get_user_albums_index(
    user_id: str, *, allow_refresh: bool = True, allow_sync_build: bool = True,
) -> Optional[Dict[str, object]]:
    """Mirrors get_user_sort_index's "serve stale immediately, rebuild
    off-thread" read path, including allow_sync_build=False for the
    gallery-load-gating route (GET /api/albums/index) so a cold library
    returns available:false immediately instead of blocking on a build."""
    key = str(user_id or '').strip()
    if not key:
        return None

    manifest = _load_albums_index_manifest(key)
    fresh = _albums_index_fresh_cache_entry(key, manifest)
    if fresh is None and allow_refresh:
        stale = _load_albums_index_blob(key)
        if stale is not None:
            fresh = {
                'source_version': stale.source_version,
                'schema_version': stale.schema_version,
                'updated_at': stale.updated_at,
                'rows': stale.rows,
            }
            _rebuild_albums_index_in_background(key, manifest)
        elif allow_sync_build and index_build_allowed():
            with _ALBUMS_INDEX_REBUILD_LOCKS.lock_for(key):
                fresh = _albums_index_fresh_cache_entry(key, _load_albums_index_manifest(key))
                if fresh is None:
                    source_version = str(manifest.get('sourceVersion') or '') or datetime.now(timezone.utc).isoformat()
                    refreshed = refresh_user_albums_index(key, source_version=source_version)
                    if refreshed is not None:
                        fresh = {
                            'source_version': refreshed.source_version,
                            'schema_version': refreshed.schema_version,
                            'updated_at': refreshed.updated_at,
                            'rows': refreshed.rows,
                        }
        else:
            _rebuild_albums_index_in_background(key, manifest)
    if fresh is None:
        return None
    return {**fresh, 'rows': [dict(row) for row in fresh.get('rows', [])]}


# --- People index ---------------------------------------------------------------
# Same "own blob + own manifest, downloaded once per session" architecture as
# the albums index above, applied to People: {personId, name, isNamed,
# faceCount, coverFaceId, coverFilename, coverBbox, updatedAt} for every
# person, so the People grid can render the whole list client-side instead of
# routes/people.py:list_persons's hardcoded single page (the live frontend
# calls faceService.listPersons(undefined, 0, 200) -- a person beyond the
# 200th is silently never shown, not real pagination).
#
# Dirty-marking piggybacks on _invalidate_people_scan_cache (see
# _InvalidatingTableClient) rather than being wired into individual routes:
# person/face rows are written from dozens of call sites across app.py AND
# the background clustering worker, all funnelled through the SAME wrapped
# person_table_client/face_table_client, so hooking the ONE existing
# choke-point invalidation function gives complete coverage for free --
# mirrors how the albums index hooks touch_user_sort_index_state instead of
# scattering calls across every album-mutation route.
#
# Deliberately NO incremental-merge machinery, same reasoning as the albums
# index: the full build's cost here (comparable to list_persons's existing
# Phase A/B full face-table scan, already run today on every People page
# load behind a 20s TTL cache) doesn't get materially cheaper by tracking
# per-person dirty filenames, and the existing serve-stale/coalesced
# background-rebuild machinery already ensures a burst of writes (e.g. a
# clustering run reassigning hundreds of faces) triggers at most one real
# rebuild per idle period, not one per write.
_PEOPLE_INDEX_SCHEMA_VERSION = 'v2'   # v2: rows carry autoName so incremental refresh can renumber "Unnamed N"
_PEOPLE_INCREMENTAL_MAX_CHANGED = int(os.getenv('PEOPLE_INDEX_INCREMENTAL_MAX_CHANGED', '3000'))
_PEOPLE_INCREMENTAL_SKEW_SECONDS = 180
# Finding faces changed since the last build means filtering the face table on Timestamp, which Table
# Storage cannot index: every page of results rescans the partition (measured 55-77 s when clustering had
# just rewritten ~13k faces). Person rows change whenever a face is rejected, moved, merged or labelled, so
# by default only the (small) person table is consulted; the daily full rebuild bounds anything missed.
_PEOPLE_INCREMENTAL_SCAN_FACES = os.getenv('PEOPLE_INDEX_SCAN_FACE_CHANGES', '0').strip().lower() in ('1', 'true')
_PEOPLE_FULL_REBUILD_HOURS = float(os.getenv('PEOPLE_INDEX_FULL_REBUILD_HOURS', '24'))   # bounds any drift the incremental path could miss
_PEOPLE_INDEX_CACHE_LOCK = threading.RLock()
_PEOPLE_INDEX_CACHE: Dict[str, Dict[str, object]] = _serve_only_cache()
_PEOPLE_INDEX_REBUILD_LOCKS = _KeyedLockRegistry()
_PEOPLE_INDEX_FACE_LOOKUP_CONCURRENCY = 16


def _sort_people_rows(rows: List[Dict[str, object]]) -> None:
    """Named clusters first (RowKey order), then unnamed clusters by photo count, largest first, so the
    biggest unlabelled groups -- the ones worth naming -- lead. The sort is stable: ties keep RowKey order."""
    rows.sort(key=lambda r: (0, 0) if r.get('isNamed') else (1, -int(r.get('faceCount') or 0)))


def _people_index_json_blob_name(user_id: str) -> str:
    return f'{_vector_index_blob_key(user_id)}-people.json.gz'


def _people_index_manifest_blob_name(user_id: str) -> str:
    return f'{_vector_index_blob_key(user_id)}-people.json'


def get_people_index_blob_location(user_id: str) -> Tuple[str, str]:
    """(container_name, blob_name) for user_id's people index data blob --
    mirrors get_albums_index_blob_location/get_sort_index_blob_location."""
    return _lexical_index_container_name(), _people_index_json_blob_name(user_id)


def _people_index_blob_client(blob_name: str):
    container_name = _lexical_index_container_name()
    return _get_blob_client(container_name, blob_name) if container_name else None


def invalidate_user_people_index_cache(user_id: str) -> None:
    key = str(user_id or '').strip()
    if not key:
        return
    with _PEOPLE_INDEX_CACHE_LOCK:
        _PEOPLE_INDEX_CACHE.pop(key, None)


def delete_user_people_index_data(user_id: str) -> None:
    """Delete a library's cached people-index blobs (data + manifest) and
    drop it from the in-memory cache. Best-effort: a missing blob is not an
    error. Mirrors delete_user_albums_index_data."""
    key = str(user_id or '').strip()
    if not key:
        return
    for blob_name in (_people_index_json_blob_name(key), _people_index_manifest_blob_name(key)):
        blob_client = _people_index_blob_client(blob_name)
        if blob_client is None:
            continue
        try:
            blob_client.delete_blob()
        except Exception:
            pass
    invalidate_user_people_index_cache(key)


def touch_user_people_index_state(user_id: str) -> str:
    """Mark the people index's manifest dirty, preserving the fields the
    ID-targeted incremental rebuild (refresh_user_people_index's
    affected_person_ids path) needs to trust the previously-published blob as
    a safe merge base -- sourceVersion/builtThrough/fullBuiltAt/rowCount.
    Unlike touch_user_albums_index_state (which has no per-ID incremental path
    to protect), replacing the whole manifest here with a brand-new
    sourceVersion made every later prev.source_version==manifest.sourceVersion
    check fail unconditionally -- this runs on every write via
    _invalidate_people_scan_cache, including the very mutation that enqueues
    the rebuild job, so the ID-targeted path was unreachable in practice. See
    docs/benchmarks/people-index-incremental-guard-20261030.md.

    Gated by _manifest_already_marked_dirty: this is called from
    _invalidate_people_scan_cache, the one choke point hit on EVERY write to
    person_table_client/face_table_client -- during upload face detection
    that's once per detected FACE, not once per photo, so this gate matters
    even more here than on the search-index manifests."""
    key = str(user_id or '').strip()
    if not key:
        return ''
    if _manifest_already_marked_dirty(key, 'people'):
        return ''
    previous = _load_people_index_manifest(key)
    source_version = str(previous.get('sourceVersion') or '') or datetime.now(timezone.utc).isoformat()
    manifest = {
        **previous,
        'userId': key,
        'sourceVersion': source_version,
        'schemaVersion': _PEOPLE_INDEX_SCHEMA_VERSION,
        'dirty': True,
        'updatedAt': datetime.now(timezone.utc).isoformat(),
    }
    blob_client = _people_index_blob_client(_people_index_manifest_blob_name(key))
    if blob_client is not None:
        try:
            blob_client.upload_blob(
                json.dumps(manifest, ensure_ascii=False, separators=(',', ':')).encode('utf-8'),
                overwrite=True,
                content_settings=BlobContentSettings(content_type='application/json'),
            )
        except Exception:
            pass
    invalidate_user_people_index_cache(key)
    return source_version


def _load_people_index_manifest(user_id: str) -> Dict[str, str]:
    blob_client = _people_index_blob_client(_people_index_manifest_blob_name(user_id))
    if blob_client is None:
        return {}
    try:
        payload = blob_client.download_blob().readall()
    except Exception:
        return {}
    try:
        parsed = json.loads(payload.decode('utf-8'))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _load_people_index_blob(user_id: str) -> Optional[LexicalIndexSnapshot]:
    blob_client = _people_index_blob_client(_people_index_json_blob_name(user_id))
    if blob_client is None:
        return None
    try:
        payload = blob_client.download_blob().readall()
    except Exception:
        _LOGGER.warning('People index data download failed user=%s', user_id, exc_info=True)
        return None
    try:
        # Azure SDK decompresses Content-Encoding:gzip by default. Shared
        # write-through files contain the original gzip bytes instead. Both
        # representations are valid; never decompress already-decoded JSON.
        raw = gzip.decompress(payload) if payload.startswith(b'\x1f\x8b') else payload
        parsed = json.loads(raw.decode('utf-8'))
        rows = parsed.get('rows')
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError('People index rows must be a list of objects')
        return LexicalIndexSnapshot(
            user_id=str(user_id),
            source_version=str(parsed.get('sourceVersion') or ''),
            schema_version=str(parsed.get('schemaVersion') or ''),
            updated_at=str(parsed.get('updatedAt') or ''),
            rows=rows,
        )
    except Exception:
        _LOGGER.warning('People index data decode failed user=%s', user_id, exc_info=True)
        return None


def _serialize_people_index(snapshot: LexicalIndexSnapshot) -> bytes:
    payload = {
        'userId': snapshot.user_id,
        'sourceVersion': snapshot.source_version,
        'schemaVersion': snapshot.schema_version,
        'updatedAt': snapshot.updated_at,
        'rowCount': len(snapshot.rows),
        'rows': snapshot.rows,
    }
    with perf_instrumentation.span('index.serialize', rows=len(snapshot.rows)):
        raw = json.dumps(payload, ensure_ascii=False, separators=(',', ':'), default=str).encode('utf-8')
        out = gzip.compress(raw, compresslevel=6)
    perf_instrumentation.log_event('index_serialized', rows=len(snapshot.rows), raw_mb=round(len(raw) / 1048576, 1), gz_mb=round(len(out) / 1048576, 1))
    return out


def _people_index_is_unnamed_name(name: str) -> bool:
    return bool(re.match(r'^unnamed\s*\d*$', (name or '').strip(), re.IGNORECASE))


def _people_index_person_is_named(person: Dict) -> bool:
    """Mirrors app.py's _person_entity_is_named -- reimplemented here (not
    imported) for the same cross-module reason as _album_share_fields:
    app.py imports FROM storage_utils.py, not the reverse."""
    name = str((person or {}).get('name') or '').strip()
    return bool(name) and not _people_index_is_unnamed_name(name)


def _people_index_face_is_rejected(face: Dict) -> bool:
    return _index_coerce_bool(face.get('rejected', False)) or str(face.get('reviewStatus') or '').lower() == 'rejected'


def _people_index_face_source_deleted(face: Dict) -> bool:
    return _index_coerce_bool(face.get('sourceDeleted', False))


def _people_index_face_is_owned_by_person(face: Optional[Dict], person_id: str) -> bool:
    if not face or not person_id:
        return False
    return str(face.get('personId') or '') == str(person_id)


def _people_index_face_preview_priority(face: Dict) -> Tuple[int, float, int]:
    """Mirrors app.py's _face_preview_priority: confirmed faces first, then
    higher confidence, then non-rejected -- used to pick each person's
    representative/cover face."""
    try:
        confidence = float(face.get('confidence', 0.0) or 0.0)
    except Exception:
        confidence = 0.0
    confirmed = 1 if (
        _index_coerce_bool(face.get('confirmedByUser', False)) or str(face.get('reviewStatus') or '').lower() == 'confirmed'
    ) else 0
    rejected = 1 if _people_index_face_is_rejected(face) else 0
    return (confirmed, confidence, -rejected)


def _people_index_face_bbox(face: Dict) -> Dict[str, object]:
    bbox_value = face.get('bbox', {})
    if isinstance(bbox_value, str):
        try:
            bbox_value = json.loads(bbox_value or '{}')
        except Exception:
            bbox_value = {}
    return bbox_value if isinstance(bbox_value, dict) else {}


# Columns the people index actually reads. Selecting them server-side is the
# difference between ~100 bytes and ~8KB per row: a person's repEmbedding and a
# face's embedding are 512-float JSON strings, and downloading them for every
# cluster/face (tens of thousands / hundreds of thousands) is what OOM-ed the
# 1Gi replica running this build.
_PEOPLE_INDEX_PERSON_COLUMNS = ['PartitionKey', 'RowKey', 'name', 'faceIds', 'groupId', 'shardIds']
_PEOPLE_INDEX_FACE_COLUMNS = [
    'PartitionKey', 'RowKey', 'personId', 'rejected', 'reviewStatus', 'confidence',
    'confirmedByUser', 'filename', 'bbox', 'sourceDeleted',
]


def _build_user_people_index_snapshot(user_id: str, source_version: str) -> Optional[LexicalIndexSnapshot]:
    person_table_client = _CTX.get('person_table_client')
    face_table_client = _CTX.get('face_table_client')
    if person_table_client is None or face_table_client is None:
        return None
    try:
        # Streamed + projected: only light person columns are ever held.
        person_rows = [
            {k: row.get(k) for k in _PEOPLE_INDEX_PERSON_COLUMNS if k in row}
            for row in person_table_client.query_entities(
                f"PartitionKey eq '{_escape_odata(user_id)}'", select=_PEOPLE_INDEX_PERSON_COLUMNS,
            )
        ]
    except Exception:
        # A transient query failure must not be treated as "no people" --
        # refresh_user_people_index persists whatever this returns as the new
        # dirty:false state (see refresh_user_sort_index's identical note).
        return None
    # Clustering creates overflow rows through its own writer; record them on the first person's row so
    # opening a grouped person is a point read (person_groups.py). Best effort: the build must not fail on it.
    try:
        import person_groups
        for root_id, shard_ids in person_groups.missing_pointers(person_rows).items():
            person_table_client.upsert_entity(
                {'PartitionKey': user_id, 'RowKey': root_id, 'shardIds': shard_ids}, mode='merge')
    except Exception:
        _LOGGER.warning('Could not record overflow rows for %s', user_id, exc_info=True)
    # The bulk face table lives in a local SQLite file, not a 150k-entry Python
    # dict: this build is bounded by disk, and each person's faces are fetched
    # with one batched lookup.
    with index_files.workspace(sqlite=True) as scratch:
        face_kv = index_files.DiskKV(scratch, 'faces.sqlite')
        try:
            try:
                for row in _query_projected(
                    face_table_client, f"PartitionKey eq '{_escape_odata(user_id)}'", _PEOPLE_INDEX_FACE_COLUMNS,
                ):
                    row_key = str(row.get('RowKey') or '')
                    if row_key:
                        face_kv.put(row_key, {k: row.get(k) for k in _PEOPLE_INDEX_FACE_COLUMNS if k in row})
                face_kv.flush()
            except Exception:
                return None
            return _people_index_rows_from_scan(
                user_id, source_version, person_rows, face_kv, person_table_client, face_table_client)
        finally:
            face_kv.close()


def _collapse_people_groups(rows: List[Dict[str, object]], unnamed_counter: int) -> List[Dict[str, object]]:
    """Fold person rows that share a groupId into one entry. A person whose membership list filled its
    table column spills new faces into shard rows tagged with its id; the People list shows them as one
    person (the first person's id and name, summed face count, best cover). Rows without a group pass
    through untouched. Grouped entries carry ``groupMembers`` so incremental refreshes know to rebuild fully."""
    groups: Dict[str, List[Dict[str, object]]] = {}
    for row in rows:
        groups.setdefault(str(row.pop('_group')), []).append(row)
    result: List[Dict[str, object]] = []
    for key, members in groups.items():
        if len(members) == 1 and members[0]['personId'] == key:
            members[0].pop('_score', None)
            result.append(members[0])
            continue
        primary = next((m for m in members if m['personId'] == key), members[0])
        named = primary if primary['isNamed'] else next((m for m in members if m['isNamed']), primary)
        best = max((m for m in members if m.get('_score') is not None), key=lambda m: m['_score'], default=primary)
        merged = dict(primary)
        merged.update(
            faceCount=sum(int(m['faceCount']) for m in members),
            isNamed=named['isNamed'], autoName=named['autoName'],
            coverFaceId=best['coverFaceId'], coverFilename=best['coverFilename'], coverBbox=best['coverBbox'],
            groupMembers=sorted(str(m['personId']) for m in members),
        )
        if named['autoName'] and not primary['name']:
            merged['name'] = f'Unnamed {unnamed_counter}'
            unnamed_counter += 1
        else:
            merged['name'] = named['name'] if named is not primary and named['name'] else primary['name']
        merged.pop('_score', None)
        result.append(merged)
    return result


def _people_index_rows_from_scan(
    user_id: str, source_version: str, person_rows: List[Dict], face_kv, person_table_client, face_table_client,
    *, incremental_only: bool = False,
) -> LexicalIndexSnapshot:
    def _resolve_missing_face(face_id: str) -> Tuple[str, Optional[Dict[str, object]]]:
        try:
            return face_id, face_table_client.get_entity(partition_key=user_id, row_key=face_id)
        except ResourceNotFoundError:
            return face_id, None
        except Exception:
            if incremental_only:
                raise
            return face_id, None

    trimmed_rows: List[Dict[str, object]] = []
    unnamed_counter = 1
    for row in person_rows:
        person_id = str(row.get('RowKey') or '').strip()
        if not person_id:
            continue
        try:
            face_ids = [str(fid) for fid in json.loads(row.get('faceIds', '[]') or '[]')]
        except Exception:
            face_ids = []
        is_named = _people_index_person_is_named(row)
        raw_name = str(row.get('name', '') or '').strip()
        group_id = str(row.get('groupId') or '')
        is_shard = bool(group_id) and group_id != person_id
        if raw_name:
            name = raw_name
        elif is_shard:
            name = ''           # takes its group's name below
        else:
            name = f'Unnamed {unnamed_counter}'
            unnamed_counter += 1

        active_face_ids: List[str] = []
        active_photo_keys = set()
        cover_face_id = ''
        cover_filename = ''
        cover_bbox: Dict[str, object] = {}
        cover_score: Optional[Tuple[int, float, int]] = None
        indeterminate = False
        source_deleted_seen = False

        if face_ids:
            # Known faces resolve from the bulk map with no pool at all; only the
            # (rare) misses need point reads -- creating a thread pool per person
            # for dict lookups was pure overhead at tens of thousands of clusters.
            resolved = face_kv.get_many(face_ids)
            missing = [fid for fid in face_ids if fid not in resolved]
            if missing:
                with ThreadPoolExecutor(max_workers=min(_PEOPLE_INDEX_FACE_LOOKUP_CONCURRENCY, len(missing))) as executor:
                    resolved.update(dict(executor.map(_resolve_missing_face, missing)))
            for face_id in face_ids:
                face = resolved.get(face_id)
                if face is None:
                    # Missing from both the bulk map and a direct point-read --
                    # could be a genuinely deleted face or a transient error;
                    # conservatively don't count it as delete-eligible (same
                    # "indeterminate" guard list_persons uses).
                    indeterminate = True
                    continue
                if _people_index_face_is_rejected(face) or not _people_index_face_is_owned_by_person(face, person_id):
                    continue
                if _people_index_face_source_deleted(face):
                    source_deleted_seen = True
                    continue
                active_face_ids.append(face_id)
                active_photo_keys.add(str(face.get('filename') or '') or face_id)
                score = _people_index_face_preview_priority(face)
                if cover_score is None or score > cover_score:
                    cover_score = score
                    cover_face_id = face_id
                    cover_filename = str(face.get('filename') or '')
                    cover_bbox = _people_index_face_bbox(face)

        # Auto-remove empty clusters so they stop cluttering the People page
        # -- but never a cluster the user explicitly named (see
        # _people_index_person_is_named's docstring). Mirrors list_persons's
        # Phase B cleanup exactly, just run for every person instead of only
        # the requested page slice.
        if not active_face_ids and not indeterminate and not is_named:
            if source_deleted_seen:
                continue
            try:
                person_table_client.delete_entity(partition_key=user_id, row_key=person_id)
            except ResourceNotFoundError:
                pass
            except Exception:
                if incremental_only:
                    raise
                pass
            continue

        trimmed_rows.append({
            'personId': person_id,
            'autoName': not raw_name,
            'name': name,
            'isNamed': is_named,
            # The tile says "N photos" and the person page lists distinct photos, so count photos
            # (two faces of one person in the same photo are one photo), not faces.
            'faceCount': len(active_photo_keys),
            'coverFaceId': cover_face_id,
            'coverFilename': cover_filename,
            'coverBbox': cover_bbox,
            'updatedAt': source_version,
            '_group': group_id or person_id,
            '_score': cover_score,
        })

    trimmed_rows = _collapse_people_groups(trimmed_rows, unnamed_counter)
    _sort_people_rows(trimmed_rows)

    return LexicalIndexSnapshot(
        user_id=str(user_id),
        source_version=source_version,
        schema_version=_PEOPLE_INDEX_SCHEMA_VERSION,
        updated_at=source_version,
        rows=trimmed_rows,
    )


class _PointReadFaces:
    """face_kv stand-in for the incremental path: nothing is bulk-loaded, so every face
    is a miss and _people_index_rows_from_scan point-reads just the changed persons' faces."""

    def get_many(self, ids):
        return {}


def _odata_utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _people_groups_involved(person_rows, prev_rows) -> bool:
    """True when a refresh touches a person that belongs to a shard group (see _collapse_people_groups).
    The grouped entry is derived from every member, so such refreshes rebuild from scratch."""
    grouped = set()
    for row in prev_rows:
        if isinstance(row, dict):
            grouped.update(str(member) for member in row.get('groupMembers') or [])
    for row in person_rows:
        if str(row.get('groupId') or '') or str(row.get('RowKey') or row.get('personId') or '') in grouped:
            return True
    return False


def _incremental_people_index_snapshot(
    user_id: str, source_version: str, since: str, prev_rows: List[Dict[str, object]],
) -> Optional[LexicalIndexSnapshot]:
    """Re-derive only the clusters touched since ``since`` (person rows or face rows written
    after it) and carry every other row over from the previous snapshot. Costs one key-only
    pass over the person table plus point reads for the changed clusters, instead of reading
    every face. Returns None to ask the caller for a full build."""
    person_table_client = _CTX.get('person_table_client')
    face_table_client = _CTX.get('face_table_client')
    if person_table_client is None or face_table_client is None:
        return None
    base = f"PartitionKey eq '{_escape_odata(user_id)}'"
    stamp = f"Timestamp ge datetime'{since}'"
    try:
        changed: Dict[str, Dict] = {}
        for row in _query_projected(person_table_client, f"{base} and {stamp}", _PEOPLE_INDEX_PERSON_COLUMNS):
            rk = str(row.get('RowKey') or '')
            if rk:
                changed[rk] = {k: row.get(k) for k in _PEOPLE_INDEX_PERSON_COLUMNS if k in row}
        touched: set = set()
        touched_faces: set = set()
        face_rows = (
            _query_projected(face_table_client, f"{base} and {stamp}", ['PartitionKey', 'RowKey', 'personId'])
            if _PEOPLE_INCREMENTAL_SCAN_FACES else []
        )
        for row in face_rows:
            pid = str(row.get('personId') or '')
            if pid:
                touched.add(pid)
            touched_faces.add(str(row.get('RowKey') or ''))
            if len(touched) + len(changed) > _PEOPLE_INCREMENTAL_MAX_CHANGED:
                return None
        existing = {
            str(row.get('RowKey') or '')
            for row in _query_projected(person_table_client, base, ['PartitionKey', 'RowKey'])
        }
    except Exception:
        return None
    existing.discard('')
    # A face that moved or was rejected may have left a cluster whose own row was not rewritten:
    # re-derive any cluster using a touched face as its cover.
    for row in prev_rows:
        if isinstance(row, dict) and str(row.get('coverFaceId') or '') in touched_faces:
            touched.add(str(row.get('personId') or ''))
    for pid in touched:
        if pid in existing and pid not in changed:
            try:
                changed[pid] = person_table_client.get_entity(partition_key=user_id, row_key=pid)
            except Exception:
                return None
    if len(changed) > _PEOPLE_INCREMENTAL_MAX_CHANGED:
        return None
    if _people_groups_involved(changed.values(), prev_rows):
        return None
    by_id = {str(r.get('personId')): r for r in prev_rows if isinstance(r, dict)}
    for pid in list(by_id):
        if pid not in existing:
            del by_id[pid]          # deleted or merged away
    fresh = _people_index_rows_from_scan(
        user_id, source_version,
        [changed[k] for k in sorted(changed) if k in existing],
        _PointReadFaces(), person_table_client, face_table_client,
    )
    for pid in changed:
        by_id.pop(pid, None)        # re-derived below, or dropped if now empty
    for row in fresh.rows:
        by_id[str(row['personId'])] = row
    rows = [by_id[k] for k in sorted(by_id)]
    counter = 1
    for row in rows:                # "Unnamed N" is positional, so renumber over the merged list
        if row.get('autoName'):
            row['name'] = f'Unnamed {counter}'
            counter += 1
    _sort_people_rows(rows)
    return LexicalIndexSnapshot(
        user_id=str(user_id), source_version=source_version, schema_version=_PEOPLE_INDEX_SCHEMA_VERSION,
        updated_at=source_version, rows=rows,
    )


def _incremental_people_index_snapshot_by_ids(
    user_id: str, source_version: str, affected_person_ids: set, prev_rows: List[Dict[str, object]],
    *, incremental_only: bool = False,
) -> Optional[LexicalIndexSnapshot]:
    """Rebuild only the specified people and merge with previous snapshot.
    Faster than timestamp-based incremental for bulk operations."""
    person_table_client = _CTX.get('person_table_client')
    face_table_client = _CTX.get('face_table_client')
    if person_table_client is None or face_table_client is None:
        return None

    try:
        # Fetch only affected people
        affected_people = {}
        for person_id in affected_person_ids:
            try:
                person = person_table_client.get_entity(partition_key=user_id, row_key=str(person_id))
                affected_people[str(person_id)] = person
            except ResourceNotFoundError:
                # Only a confirmed deletion removes the previous projection.
                pass
            except Exception:
                return None
    except Exception:
        return None

    if _people_groups_involved(affected_people.values(), prev_rows):
        return None

    # Rebuild only affected people
    try:
        if incremental_only:
            member_count = 0
            for person in affected_people.values():
                ids = json.loads(person.get('faceIds') or '[]')
                if not isinstance(ids, list):
                    return None
                member_count += len(ids)
                if member_count > _STRICT_INCREMENTAL_MAX_MEMBERS:
                    return None
        fresh_rows = _people_index_rows_from_scan(
            user_id, source_version,
            list(affected_people.values()),
            _PointReadFaces(), person_table_client, face_table_client,
            **({'incremental_only': True} if incremental_only else {}),
        )
        if fresh_rows is None:
            return None
    except Exception:
        return None

    # Merge with previous rows (everything except affected people)
    merged_rows = []
    affected_ids = {str(pid) for pid in affected_person_ids}

    # Keep all non-affected rows
    for row in prev_rows:
        if isinstance(row, dict):
            person_id = str(row.get('personId', ''))
            if person_id and person_id not in affected_ids:
                merged_rows.append(row)

    # The scan returns a snapshot, not an iterable of rows.
    merged_rows.extend(fresh_rows.rows)
    merged_rows.sort(key=lambda row: str(row.get('personId') or ''))
    counter = 1
    for index, row in enumerate(merged_rows):
        if row.get('autoName'):
            row = {**row, 'name': f'Unnamed {counter}'}
            merged_rows[index] = row
            counter += 1
    _sort_people_rows(merged_rows)

    return LexicalIndexSnapshot(
        user_id=str(user_id),
        source_version=source_version,
        schema_version=_PEOPLE_INDEX_SCHEMA_VERSION,
        updated_at=source_version,
        rows=merged_rows,
    )


def _people_merge_eligible(user_id: str, affected_person_ids: Optional[set], *, max_rows=None) -> Optional[LexicalIndexSnapshot]:
    """Cheap, read-only check: would refresh_user_people_index's ID-targeted
    merge path accept this affected set right now? Shared by the real
    refresh function (below) and inline_index_merge's pre-submission check
    so the two conditions can never drift apart. Deliberately NOT
    @catalog_publisher-gated: this must be callable from `core` to decide
    eligibility BEFORE entering allow_inline_merge.

    Returns the validated previous snapshot (not just a bool) so the caller
    merges against the EXACT blob this check validated, instead of a second,
    independent fetch -- a second fetch reopened a TOCTOU window a prior
    version of this code had closed: _rebuild_people_index_in_background
    publishes to the same blob guarded only by an in-process lock (not the
    index_work.WorkStore claim the ID-targeted path relies on), so a second
    fetch could silently pick up a blob of a different schema/source version
    than the one just validated."""
    key = str(user_id or '').strip()
    if not key or not affected_person_ids or len(affected_person_ids) > _STRICT_INCREMENTAL_MAX_IDS or getattr(affected_person_ids, 'has_more', False) or getattr(affected_person_ids, 'truncated', False):
        return None
    previous_manifest = _load_people_index_manifest(key)
    if max_rows is not None and not _incremental_manifest_within_limit(previous_manifest, _PEOPLE_INDEX_SCHEMA_VERSION, max_rows):
        return None
    prev = _load_people_index_blob(key)
    if (prev is not None and prev.schema_version == _PEOPLE_INDEX_SCHEMA_VERSION
            and prev.source_version == str(previous_manifest.get('sourceVersion') or '')
            and (max_rows is None or len(prev.rows) == previous_manifest['rowCount'] <= max_rows)):
        return prev
    return None


@catalog_publisher
def refresh_user_people_index(user_id: str, *, source_version: Optional[str] = None, affected_person_ids: Optional[set] = None, force_full: bool = False, incremental_only: bool = False) -> Optional[LexicalIndexSnapshot]:
    """Refresh people index, optionally incrementally for specific people.

    If affected_person_ids is provided, only those people are recomputed and merged
    with the previous snapshot, avoiding a full library scan. Falls back to full
    rebuild if affected set is too large or previous snapshot missing, unless
    incremental_only=True: no timestamp or full scan is then permitted."""
    key = str(user_id or '').strip()
    if not key:
        return None
    source_version = str(source_version or datetime.now(timezone.utc).isoformat())
    started = datetime.now(timezone.utc)

    publication_capture = _strict_capture_publication(key, 'people') if incremental_only else None
    if incremental_only and publication_capture is None:
        return None
    snapshot = None
    previous_manifest = {} if force_full else _load_people_index_manifest(key)

    # Try incremental with affected IDs first. Deliberately NOT gated on
    # `previous_manifest.get('dirty')`: that blanket flag is set by
    # _InvalidatingTableClient on every write to person_table_client/
    # face_table_client, including the very mutation that produced
    # affected_person_ids and enqueued this job -- so it was always true
    # here, forcing a full rebuild on every call regardless of how complete
    # affected_person_ids was. affected_person_ids (the caller's
    # get_dirty_people() read) is trustworthy on its own now that every
    # writer -- including the soft-delete/restore visibility path,
    # _set_faces_source_deleted_for_filenames -- calls mark_people_dirty()
    # with its touched IDs. See
    # docs/benchmarks/people-index-incremental-guard-20261030.md.
    if incremental_only and force_full:
        return None
    prev = None if force_full else _people_merge_eligible(key, affected_person_ids,
        **({'max_rows': _STRICT_INCREMENTAL_MAX_ROWS} if incremental_only else {}))
    if prev is not None:
        snapshot = _incremental_people_index_snapshot_by_ids(key, source_version, affected_person_ids, prev.rows,
            **({'incremental_only': True} if incremental_only else {}))
        if snapshot is not None:
            perf_instrumentation.log_event(
                'people_index_incremental_by_ids', user=key, ok=True,
                people=len(affected_person_ids))

    if incremental_only and snapshot is None:
        return None
    if incremental_only and len(snapshot.rows) > _STRICT_INCREMENTAL_MAX_ROWS:
        return None
    # Fall back to timestamp-based incremental if ID-based didn't work
    if snapshot is None:
        since = str(previous_manifest.get('builtThrough') or '')
        full_at = str(previous_manifest.get('fullBuiltAt') or '')
        try:
            full_age_hours = (started - datetime.fromisoformat(full_at)).total_seconds() / 3600 if full_at else None
        except ValueError:
            full_age_hours = None
        incremental_ok = full_age_hours is not None and 0 <= full_age_hours < _PEOPLE_FULL_REBUILD_HOURS
        if (not previous_manifest.get('dirty') and since and incremental_ok
                and previous_manifest.get('schemaVersion') == _PEOPLE_INDEX_SCHEMA_VERSION):
            prev = _load_people_index_blob(key)
            if (prev is not None and prev.schema_version == _PEOPLE_INDEX_SCHEMA_VERSION
                    and prev.source_version == str(previous_manifest.get('sourceVersion') or '')):
                snapshot = _incremental_people_index_snapshot(key, source_version, since, prev.rows)
                perf_instrumentation.log_event(
                    'people_index_incremental', user=key, ok=snapshot is not None,
                    rows=len(snapshot.rows) if snapshot else 0)
    full_built_at = str(previous_manifest.get('fullBuiltAt') or '') if snapshot is not None else started.isoformat()
    if snapshot is None:
        snapshot = _build_user_people_index_snapshot(key, source_version)
    if snapshot is None:
        return None
    container_name = _lexical_index_container_name()
    blob_client = _get_blob_client(container_name, _people_index_json_blob_name(key))
    manifest_client = _get_blob_client(container_name, _people_index_manifest_blob_name(key))
    if blob_client is None or manifest_client is None:
        raise RuntimeError('People index blob storage is unavailable')
    try:
        # Publish data before advertising readiness. Failures must reach the
        # queue worker; a process-local cache cannot make other roles ready.
        if incremental_only:
            _strict_check_publication(publication_capture)
        blob_client.upload_blob(
            _serialize_people_index(snapshot),
            overwrite=True,
            content_settings=BlobContentSettings(content_type='application/json', content_encoding='gzip'),
            **(publication_capture[0][1] if incremental_only else {}),
        )
        if not incremental_only:
            _clear_manifest_dirty_flag(key, 'people')
        manifest = {
            'userId': key,
            'sourceVersion': snapshot.source_version,
            'schemaVersion': snapshot.schema_version,
            'rowCount': len(snapshot.rows),
            'dirty': False,
            'updatedAt': snapshot.updated_at,
            'fullBuiltAt': full_built_at,
            'builtThrough': _odata_utc(started - timedelta(seconds=_PEOPLE_INCREMENTAL_SKEW_SECONDS)),
        }
        manifest_client.upload_blob(
            json.dumps(manifest, ensure_ascii=False, separators=(',', ':')).encode('utf-8'),
            overwrite=True,
            content_settings=BlobContentSettings(content_type='application/json'),
            **(publication_capture[1][1] if incremental_only else {}),
        )
    except Exception:
        _LOGGER.exception('Failed to publish people index for user %s', key)
        raise
    if incremental_only:
        _clear_manifest_dirty_flag(key, 'people')
    with _PEOPLE_INDEX_CACHE_LOCK:
        _PEOPLE_INDEX_CACHE[key] = {
            'source_version': snapshot.source_version,
            'schema_version': snapshot.schema_version,
            'updated_at': snapshot.updated_at,
            'rows': snapshot.rows,
        }
    return snapshot


def _people_index_fresh_cache_entry(key: str, manifest: Dict[str, str]) -> Optional[Dict[str, object]]:
    """Mirrors _albums_index_fresh_cache_entry."""
    manifest_source_version = str(manifest.get('sourceVersion') or '').strip()
    manifest_dirty = bool(manifest.get('dirty'))

    with _PEOPLE_INDEX_CACHE_LOCK:
        cached = _PEOPLE_INDEX_CACHE.get(key)
        if (
            cached
            and cached.get('source_version') == manifest_source_version
            and cached.get('schema_version') == _PEOPLE_INDEX_SCHEMA_VERSION
            and not manifest_dirty
        ):
            return cached

    snapshot = _load_people_index_blob(key)
    if (
        snapshot
        and snapshot.source_version == manifest_source_version
        and snapshot.schema_version == _PEOPLE_INDEX_SCHEMA_VERSION
        and not manifest_dirty
    ):
        data = {
            'source_version': snapshot.source_version,
            'schema_version': snapshot.schema_version,
            'updated_at': snapshot.updated_at,
            'rows': snapshot.rows,
        }
        with _PEOPLE_INDEX_CACHE_LOCK:
            _PEOPLE_INDEX_CACHE[key] = data
        return data
    return None


@_builds_only_where_allowed
def _rebuild_people_index_in_background(key: str, manifest: Dict[str, str]) -> None:
    """Mirrors _rebuild_albums_index_in_background: kicks off a rebuild off
    the request thread if one isn't already running for this user, gated by
    the same _index_rebuild_in_cooldown check."""
    if _index_rebuild_in_cooldown(key, 'people'):
        return

    with _PEOPLE_INDEX_REBUILD_LOCKS.acquire_and_track(key) as acquired:
        if not acquired:
            return

        def _worker() -> None:
            try:
                source_version = str(manifest.get('sourceVersion') or '') or datetime.now(timezone.utc).isoformat()
                refresh_user_people_index(key, source_version=source_version)
                _mark_index_rebuild_completed(key, 'people')
            except Exception:
                _LOGGER.exception('Background people index rebuild failed for user %s', key)

        threading.Thread(target=_worker, name='people-index-rebuild', daemon=True).start()


def get_user_people_index(
    user_id: str, *, allow_refresh: bool = True, allow_sync_build: bool = True, copy_rows: bool = True,
) -> Optional[Dict[str, object]]:
    """Mirrors get_user_albums_index's "serve stale immediately, rebuild
    off-thread" read path, including allow_sync_build=False for the
    gallery-load-gating route (GET /api/persons/index) so a cold library
    returns available:false immediately instead of blocking on a build."""
    key = str(user_id or '').strip()
    if not key:
        return None

    manifest = _load_people_index_manifest(key)
    fresh = _people_index_fresh_cache_entry(key, manifest)
    if fresh is None and allow_refresh:
        stale = _load_people_index_blob(key)
        if stale is not None:
            fresh = {
                'source_version': stale.source_version,
                'schema_version': stale.schema_version,
                'updated_at': stale.updated_at,
                'rows': stale.rows,
            }
            _rebuild_people_index_in_background(key, manifest)
        elif allow_sync_build and index_build_allowed():
            with _PEOPLE_INDEX_REBUILD_LOCKS.lock_for(key):
                fresh = _people_index_fresh_cache_entry(key, _load_people_index_manifest(key))
                if fresh is None:
                    source_version = str(manifest.get('sourceVersion') or '') or datetime.now(timezone.utc).isoformat()
                    refreshed = refresh_user_people_index(key, source_version=source_version)
                    if refreshed is not None:
                        fresh = {
                            'source_version': refreshed.source_version,
                            'schema_version': refreshed.schema_version,
                            'updated_at': refreshed.updated_at,
                            'rows': refreshed.rows,
                        }
        else:
            _rebuild_people_index_in_background(key, manifest)
    if fresh is None:
        return None
    if not copy_rows:
        return dict(fresh)      # read-only callers (paging) must not mutate the shared rows
    return {**fresh, 'rows': [dict(row) for row in fresh.get('rows', [])]}


# ---------------------------------------------------------------------------
# Sequential index priming
#
# get_user_sort_index/get_user_lexical_index/get_user_albums_index/
# get_user_people_index each independently kick their own background rebuild
# thread the first time a cold account's GET route is hit. On a genuinely
# cold account, session start can fire all four of those routes within the
# same few seconds (prime-indexes, sort-index, search-index, /explore,
# albums/index, persons/index), landing four full-account Table scans on the
# backend concurrently -- observed live to be a major contributor to a
# ContainerBackOff crash loop on a small container (2026-09-30 microsvcpoc-dev
# HAR investigation). prime_all_user_indexes_sequentially instead builds all
# four, one at a time, in a single background thread, so a cold account pays
# this cost as one bounded, serialized pass rather than a concurrent pile-up.
# Composes safely with the per-kind locks/cooldowns above: if a page-level
# request independently triggers one of these mid-priming, it just no-ops
# against the held lock exactly like today.
_INDEX_PRIME_LOCKS = _KeyedLockRegistry()


@catalog_publisher
def prime_all_user_indexes_sequentially(
    user_id: str,
    *,
    on_progress: Optional[Callable[[Dict[str, bool], bool], None]] = None,
    wait: bool = False,
    kinds: Optional[Sequence[str]] = None,
    affected_person_ids: Optional[set] = None,
    affected_album_ids: Optional[set] = None,
    incremental_only: bool = False,
) -> List[str]:
    """Returns (wait=True) the kinds whose build raised or produced nothing, else [].

    Build all four derived indexes for a user, one at a time (``kinds``
    restricts it to a subset, e.g. the cheap sort/access pair after uploads).

    on_progress (optional) is invoked with (readiness_dict, building) at the
    start, after each index, and once at the end (building=False). The
    readiness_dict is a fresh get_user_index_readiness snapshot each time, so
    a caller (see routes/tools.py's index-build route) can mirror live
    progress into an `index_build` jobs-table row without this module needing
    to import app.py's job helpers (which would be a circular import --
    storage_utils is imported BY app). Kept fully best-effort: a raising
    callback is logged and swallowed, never failing the build itself.

    wait=False (default) runs the build on a daemon thread and returns
    immediately -- the original fire-and-forget shape. wait=True runs it on
    the calling thread instead, so the build only finishes once this call
    returns. The tools role's /api/tools/indexes/build route uses wait=True:
    on a scale-to-zero container, "return immediately, keep building in the
    background" meant the HTTP request that triggered the build no longer
    held the replica open, so Container Apps' request-concurrency autoscaler
    would scale the replica back to 0 mid-build (confirmed live on
    microsvcpoc-dev 2026-10-01 -- a build kicked at 11:58:28 was killed by a
    routine scale-down at 12:00:43, orphaning the job row, which the
    /api/jobs/status staleness sweep then reported as "Job did not finish
    (worker restarted or timed out)"). Blocking the request for the build's
    duration keeps the replica alive via that same concurrency count instead.
    Gunicorn's gthread worker class means one request thread blocking here
    doesn't stall the others (--threads 4), and the liveness probe runs on an
    independent sidecar port, so this doesn't reintroduce the thread-
    starvation issue --timeout 600 / the frontend's 600s client timeout were
    already sized to cover a full cold-account build.

    affected_person_ids / affected_album_ids (optional): passed straight
    through to refresh_user_people_index / refresh_user_albums_index so a
    caller that already knows exactly which rows changed (e.g. a dirty-set
    from a bulk merge/delete) gets an incremental rebuild instead of a full
    scan. Passed as explicit arguments rather than through module-level
    state, since this function's caller may run concurrently with another
    user's (or another job's) build in the same process."""
    key = str(user_id or '').strip()
    failed: List[str] = []
    if not key:
        return failed
    if incremental_only and kinds is not None and any(kind not in ('sort', 'access', 'albums', 'people') for kind in kinds):
        return list(kinds)
    if incremental_only and not wait:
        # ContextVar publication guards do not transfer to daemon threads.
        return list(kinds or ('sort', 'access', 'albums', 'people'))
    lock = _INDEX_PRIME_LOCKS.lock_for(key)
    if not lock.acquire(blocking=False):
        if wait:
            # A different scope may own the lock. Waiting for it is not
            # evidence that this caller's requested indexes were updated.
            lock.acquire(blocking=True)
        else:
            return failed

    # Fetched once (when anyone's actually listening) instead of inside _emit
    # -- that used to call get_user_index_readiness fresh on every call (once
    # before the loop, once after each of up to 4 kinds, once at the end: up
    # to 6 calls x 4 manifest blobs each). Each kind's own loop iteration
    # already knows whether it just succeeded or failed, so it can update
    # this in-memory snapshot directly instead of re-reading from blob
    # storage to "discover" what this exact call just did. Measured live
    # (forenkladev, 2026-10-08): 6-8 real network reads of the same manifest
    # blob per build, accounting for the bulk of a light build's io_calls.
    readiness: Dict[str, bool] = get_user_index_readiness(key) if on_progress is not None else {}

    def _emit(building: bool) -> None:
        if on_progress is None:
            return
        try:
            snapshot = dict(readiness)
            # Old manifests may still exist after a failed refresh. They must
            # not turn this failed build's final progress into a ready event.
            snapshot.update({kind: False for kind in failed})
            on_progress(snapshot, building)
        except Exception:
            _LOGGER.exception('Index prime progress callback failed user=%s', key)

    def _worker() -> None:
        try:
            _emit(True)
            source_version = datetime.now(timezone.utc).isoformat()
            for kind, refresh_fn, kind_locks in (
                ('sort', refresh_user_sort_index, _SORT_INDEX_REBUILD_LOCKS),
                ('access', refresh_user_access_index, _ACCESS_INDEX_REBUILD_LOCKS),
                ('lexical', lambda key, source_version=None: refresh_user_lexical_artifacts(key, source_version), _LEXICAL_INDEX_REBUILD_LOCKS),
                ('albums', refresh_user_albums_index, _ALBUMS_INDEX_REBUILD_LOCKS),
                ('people', refresh_user_people_index, _PEOPLE_INDEX_REBUILD_LOCKS),
            ):
                if kinds is not None and kind not in kinds:
                    continue
                kind_lock = kind_locks.lock_for(key)
                if not kind_lock.acquire(blocking=wait):
                    continue
                try:
                    extra_kwargs: Dict[str, object] = {}
                    if incremental_only:
                        if kind not in ('sort', 'access', 'people', 'albums'):
                            raise ValueError('Strict incremental priming only supports bounded lexical indexes')
                        extra_kwargs['incremental_only'] = True
                    if kind == 'people' and affected_person_ids:
                        extra_kwargs['affected_person_ids'] = affected_person_ids
                    elif kind == 'albums' and affected_album_ids:
                        extra_kwargs['affected_album_ids'] = affected_album_ids
                    with perf_instrumentation.step(f'index.prime.{kind}', user=key):
                        result = refresh_fn(key, source_version=source_version, **extra_kwargs)
                    if result is None:
                        failed.append(kind)
                        if incremental_only and index_merge_diagnostics.was_deferred(kind):
                            _LOGGER.info('Inline index deferred kind=%s user=%s; durable work retained', kind, key)
                        else:
                            _LOGGER.error('Index priming produced no %s index user=%s', kind, key)
                    else:
                        _mark_index_rebuild_completed(key, kind)
                        if kind in readiness:
                            readiness[kind] = True
                except Exception as error:
                    failed.append(kind)
                    if incremental_only:
                        index_merge_diagnostics.record(kind, 'refresh_failed', error=error)
                    _LOGGER.exception('Sequential index priming failed kind=%s user=%s', kind, key)
                finally:
                    kind_lock.release()
                _emit(True)
        finally:
            lock.release()
            _emit(False)

    if wait:
        _worker()
    else:
        threading.Thread(target=_worker, name='index-prime-sequential', daemon=True).start()
    return failed


def index_prime_in_progress(user_id: str) -> bool:
    """True if a sequential prime is currently running for this user in THIS
    process (the _INDEX_PRIME_LOCKS lock is held). Per-process only -- for a
    cross-replica 'building' signal, callers use the index_build jobs-table
    row instead (see routes/tools.py). Cheap, non-blocking probe."""
    key = str(user_id or '').strip()
    if not key:
        return False
    lock = _INDEX_PRIME_LOCKS.lock_for(key)
    if lock.acquire(blocking=False):
        lock.release()
        return False
    return True


def get_user_index_readiness(user_id: str) -> Dict[str, bool]:
    """Cheap, side-effect-free readiness snapshot: has each of the four
    per-user derived indexes (sort/lexical/albums/people) ever been built at
    least once? Reads only the small manifest blob per kind (never the data
    blob, never kicks a rebuild) -- unlike calling get_user_*_index directly,
    which on a cold miss kicks that index's own background rebuild thread as
    a side effect. Used by /api/photos/prime-indexes and /api/photos/
    index-status so checking readiness never itself triggers the four
    concurrent rebuild kicks prime_all_user_indexes_sequentially exists to
    avoid."""
    key = str(user_id or '').strip()
    if not key:
        return {'sort': False, 'lexical': False, 'albums': False, 'people': False}
    return {
        kind: bool(str(loader(key).get('sourceVersion') or '').strip())
        for kind, loader in _index_manifest_loaders().items()
    }


def _index_manifest_loaders() -> Dict[str, Callable[[str], Dict[str, str]]]:
    """The four per-kind manifest loaders, resolved fresh on each call so a
    monkeypatched loader (tests) is picked up -- a module-level dict would
    capture the original function objects at import time and silently ignore
    the patch. Kept in one place so get_user_index_readiness /
    get_index_manifest_summary / get_user_index_build_state stay in sync."""
    return {
        'sort': _load_sort_index_manifest,
        'lexical': _load_lexical_index_manifest,
        'albums': _load_albums_index_manifest,
        'people': _load_people_index_manifest,
    }


def get_index_manifest_summary(user_id: str, kind: str) -> Optional[Dict[str, object]]:
    """Manifest-only summary for one derived index: {source_version,
    updated_at, dirty} if it's ever been built, else None. Reads ONLY the
    small manifest blob -- never the (potentially hundreds-of-MB, OCR/tags/
    faces-per-row) data blob.

    This is what the SAS-minting routes (routes/photos.py's search-index /
    sort-index) use instead of get_user_*_index: they only need the version
    fields to build the response and a yes/no on existence to mint the URL,
    but get_user_*_index *loads the whole data blob into this process's
    memory* to serve it -- which, polled every ~15s by the frontend's
    search-index warm-up on a large library, pinned the 1Gi backend's working
    set over its cap and OOM-crash-looped it (2026-09-30 microsvcpoc-dev).
    The browser downloads the actual blob straight from storage via the SAS
    URL; the backend never needs it in memory just to hand out that URL."""
    key = str(user_id or '').strip()
    loader = _index_manifest_loaders().get(kind)
    if not key or loader is None:
        return None
    manifest = loader(key)
    source_version = str(manifest.get('sourceVersion') or '').strip()
    if not source_version:
        return None
    try:
        row_count = int(manifest.get('rowCount') or 0)
    except (TypeError, ValueError):
        row_count = 0
    summary = {
        'source_version': source_version,
        'updated_at': manifest.get('updatedAt') or source_version,
        'dirty': bool(manifest.get('dirty')),
        'row_count': row_count,
        'schema_version': str(manifest.get('schemaVersion') or ''),
    }
    if 'deltaSeq' in manifest:
        summary['delta_seq'] = int(manifest.get('deltaSeq') or 0)
    return summary


def get_user_index_build_state(user_id: str) -> Dict[str, object]:
    """One manifest read per kind, summarized for the tools build/status
    routes: {ready, needs_rebuild, indexes}.

    - ready: every index has been built at least once (what the frontend gate
      waits on -- a built-but-slightly-stale index is still usable, so dirty
      does NOT hold the gate).
    - needs_rebuild: any index is missing OR built-but-dirty (what the build
      trigger acts on -- this is the "should tools run a (re)build" signal,
      replacing the per-GET-route background rebuild backend used to kick
      before that was moved off the 1Gi container).
    - indexes: per-kind built bool (the readiness map the frontend renders as
      'N of 4 ready')."""
    key = str(user_id or '').strip()
    indexes: Dict[str, bool] = {}
    needs_rebuild = False
    for kind, loader in _index_manifest_loaders().items():
        manifest = loader(key) if key else {}
        built = bool(str(manifest.get('sourceVersion') or '').strip())
        indexes[kind] = built
        if not built or bool(manifest.get('dirty')):
            needs_rebuild = True
    return {'ready': all(indexes.values()), 'needs_rebuild': needs_rebuild, 'indexes': indexes}


def get_user_index_status_detailed(user_id: str) -> Dict[str, object]:
    """Enhanced index status with per-index details: {ready, indexes, needs_rebuild}.
    Each index entry includes: {ready, dirty, updated_at, schema_version}."""
    key = str(user_id or '').strip()
    indexes_detail: Dict[str, Dict[str, object]] = {}
    ready_all = True
    needs_rebuild = False

    for kind, loader in _index_manifest_loaders().items():
        manifest = loader(key) if key else {}
        if kind == 'lexical' and key and DURABLE_INDEX_UPDATES:
            import search_db
            manifest = search_db.load_manifest(key)
            table = _CTX.get('search_index_dirty_table_client')
            dirty = True
            if table is not None:
                try:
                    partition = _search_index_dirty_partition_key(key, 'lexical')
                    dirty = next(iter(table.query_entities(
                        f"PartitionKey eq '{_escape_odata(partition)}'", select=['RowKey'])), None) is not None
                except Exception:
                    pass
            manifest = dict(manifest, dirty=dirty)
        built = bool(str(manifest.get('sourceVersion') or '').strip())
        dirty = bool(manifest.get('dirty')) if manifest else False
        updated_at = manifest.get('updatedAt') or manifest.get('sourceVersion') if manifest else None

        indexes_detail[kind] = {
            'ready': built,
            'dirty': dirty,
            'updated_at': updated_at,
        }

        if not built:
            ready_all = False
        if not built or dirty:
            needs_rebuild = True

    return {
        'ready': ready_all,
        'needs_rebuild': needs_rebuild,
        'indexes': indexes_detail,
    }


# ---------------------------------------------------------------------------
# Explore summary (Places + Things for the Explore page)
#
# The Explore grouping is a full-library groupBy over the lexical index rows
# (tags/objects/geo per photo) -- computing it on the `backend` role meant
# loading the whole lexical blob into its 1Gi memory, one of the paths that
# OOM-ed it (2026-09-30). Instead the `tools` role (4Gi) computes the tiny
# finalized result (<=24 Places + <=24 Things, each a label/count/one photo
# summary) right after it (re)builds the lexical index and stores it here as a
# small JSON blob; the backend's /explore route just serves this blob, never
# touching the big lexical one. The stored photo summaries use stable proxy
# URLs (/api/photos/thumbnail/<name>), not expiring SAS, so a cached summary
# never goes stale-linked -- only its data ages, refreshed on the next build.
def _explore_summary_blob_name(user_id: str) -> str:
    return f'{_vector_index_blob_key(user_id)}-explore.json'


def _explore_summary_blob_client(user_id: str):
    container_name = _lexical_index_container_name()
    if not container_name:
        return None
    return _get_blob_client(container_name, _explore_summary_blob_name(user_id))


@catalog_publisher
def store_explore_summary(user_id: str, payload: Dict[str, object]) -> None:
    """Persist the precomputed {sourceVersion, updatedAt, places, things}
    Explore summary. Best-effort: a storage hiccup just means /explore serves
    stale/empty until the next build re-stores it."""
    key = str(user_id or '').strip()
    if not key:
        return
    blob_client = _explore_summary_blob_client(key)
    if blob_client is None:
        return
    try:
        blob_client.upload_blob(
            json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8'),
            overwrite=True,
            content_settings=BlobContentSettings(content_type='application/json'),
        )
    except Exception:
        _LOGGER.exception('Failed to store explore summary for user %s', key)


def load_explore_summary(user_id: str) -> Optional[Dict[str, object]]:
    """Return the precomputed Explore summary dict, or None if never built.
    A pure, cheap blob read -- this is what the backend /explore route serves
    instead of scanning the lexical index into memory."""
    key = str(user_id or '').strip()
    if not key:
        return None
    blob_client = _explore_summary_blob_client(key)
    if blob_client is None:
        return None
    try:
        payload = blob_client.download_blob().readall()
    except Exception:
        return None
    try:
        parsed = json.loads(payload.decode('utf-8'))
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


# --- Precomputed timeline summary --------------------------------------------
# /photos/timeline only needs per-day counts, but it used to get them by loading
# the whole listing index (every photo row) into the 1Gi backend -- at ~130k
# photos that is the largest single allocation on a gallery load. The tools role
# computes the tiny summary right after it rebuilds the indexes (same pattern as
# the Explore summary above) and the backend just serves this blob.
def _timeline_summary_blob_client(user_id: str):
    container_name = _lexical_index_container_name()
    if not container_name:
        return None
    return _get_blob_client(container_name, f'{_vector_index_blob_key(user_id)}-timeline.json')


@catalog_publisher
def store_timeline_summary(user_id: str, payload: Dict[str, object]) -> None:
    key = str(user_id or '').strip()
    client = _timeline_summary_blob_client(key) if key else None
    if client is None:
        return
    try:
        client.upload_blob(
            json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8'),
            overwrite=True,
            content_settings=BlobContentSettings(content_type='application/json'),
        )
    except Exception:
        _LOGGER.exception('Failed to store timeline summary for user %s', key)


def load_timeline_summary(user_id: str) -> Optional[Dict[str, object]]:
    key = str(user_id or '').strip()
    client = _timeline_summary_blob_client(key) if key else None
    if client is None:
        return None
    try:
        parsed = json.loads(client.download_blob().readall().decode('utf-8'))
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def delete_user_explore_summary_data(user_id: str) -> None:
    """Best-effort delete of the Explore summary blob (account purge / library
    clean). Mirrors delete_user_albums_index_data."""
    key = str(user_id or '').strip()
    if not key:
        return
    blob_client = _explore_summary_blob_client(key)
    if blob_client is None:
        return
    try:
        blob_client.delete_blob()
    except Exception:
        pass


def _vector_index_container_client():
    blob_service_client = _CTX.get('blob_service_client')
    container_name = _vector_index_container_name()
    if not blob_service_client or not container_name or not hasattr(blob_service_client, 'get_container_client'):
        return None
    try:
        return blob_service_client.get_container_client(container_name)
    except Exception:
        return None


def list_vector_index_users_from_storage(*, limit: int = 200) -> List[str]:
    limit = max(0, int(limit))
    if limit <= 0:
        return []
    container_client = _vector_index_container_client()
    if container_client is None:
        return []
    users: List[str] = []
    seen = set()
    try:
        blobs = container_client.list_blobs()
    except Exception:
        return []
    for blob in blobs:
        name = str(getattr(blob, 'name', '') or '')
        if not name.endswith('.json'):
            continue
        blob_client = _vector_index_blob_client(name)
        if blob_client is None:
            continue
        try:
            payload = blob_client.download_blob().readall()
            parsed = json.loads(payload.decode('utf-8'))
        except Exception:
            continue
        user_id = str(parsed.get('userId') or '').strip() if isinstance(parsed, dict) else ''
        if not user_id or user_id in seen:
            continue
        users.append(user_id)
        seen.add(user_id)
        if len(users) >= limit:
            break
    return users


def prime_available_vector_indexes(*, max_users: int = 200) -> Dict[str, int]:
    loaded = 0
    skipped = 0
    failed = 0
    for user_id in list_vector_index_users_from_storage(limit=max_users):
        try:
            index = get_user_vector_index(user_id, allow_refresh=False)
            if index:
                loaded += 1
            else:
                skipped += 1
        except Exception:
            failed += 1
    return {'loaded': loaded, 'skipped': skipped, 'failed': failed}


def vector_search_candidates(user_id: str, query_embedding: List[float], top_k: int = 200, *, allow_refresh: bool = True) -> List[Tuple[str, float]]:
    if not query_embedding or top_k <= 0:
        return []
    index = get_user_vector_index(user_id, allow_refresh=allow_refresh)
    if not index:
        return []
    embeddings = index.get('embeddings')
    row_keys = index.get('row_keys')
    if not isinstance(embeddings, np.ndarray) or not isinstance(row_keys, list):
        return []
    if embeddings.ndim != 2 or embeddings.shape[0] == 0 or embeddings.shape[1] == 0:
        return []

    query = np.asarray([float(value) for value in query_embedding if isinstance(value, (int, float))], dtype=np.float32)
    if query.ndim != 1 or query.size == 0 or query.size != embeddings.shape[1]:
        return []
    query_norm = float(np.linalg.norm(query))
    if query_norm <= 0:
        return []
    query = query / query_norm

    scores = embeddings @ query
    if scores.size == 0:
        return []
    candidate_count = min(int(top_k), int(scores.size))
    if candidate_count <= 0:
        return []
    if candidate_count == int(scores.size):
        ranked_indices = np.arange(scores.size)
    else:
        ranked_indices = np.argpartition(scores, scores.size - candidate_count)[-candidate_count:]
    ranked_indices = ranked_indices[np.argsort(scores[ranked_indices])[::-1]]
    results: List[Tuple[str, float]] = []
    for idx in ranked_indices:
        row_key = row_keys[int(idx)] if int(idx) < len(row_keys) else ''
        if not row_key:
            continue
        results.append((row_key, float(scores[int(idx)])))
    return results



def get_or_create_metadata(user_id: str, filename: str) -> Dict:
    _require_context()
    metadata_table_client = _CTX['metadata_table_client']
    try:
        return metadata_table_client.get_entity(partition_key=user_id, row_key=filename)
    except Exception:
        return {
            'PartitionKey': user_id,
            'RowKey': filename,
            'uploadDate': datetime.now(timezone.utc).isoformat(),
            'rating': 0,
            'likes': 0,
            'likedBy': json.dumps([]),
            'tags': json.dumps([]),
            'objects': json.dumps([]),
            'subjectTags': json.dumps([]),
            'backgroundTags': json.dumps([]),
            'weakTags': json.dumps([]),
            'tagBuckets': json.dumps({}),
            'tagMetadata': json.dumps([]),
            'ocrText': '',
            'caption': '',
            'latitude': '',
            'longitude': '',
            'address': '',
            'locationCity': '',
            'locationCountry': '',
            'locationRegion': '',
            'fileHash': '',
            'perceptualHash': '',
            'faces': json.dumps([]),
            'faceCount': 0,
            'peopleIds': json.dumps([]),
            'semanticText': '',
            'semanticEmbedding': json.dumps([]),
            'semanticEmbeddingVersion': '',
            'photoEmbedding': json.dumps([]),
            'photoEmbeddingVersion': '',
        }


def apply_upload_hash_result(metadata: Dict, file_hash: str) -> None:
    expected_hash = str(metadata.get('upload_sha256_expected') or '')
    if not expected_hash:
        return

    metadata['upload_sha256_actual'] = file_hash
    metadata['upload_sha256_match'] = expected_hash == file_hash
    if expected_hash != file_hash:
        metadata['corrupted'] = True
        metadata['verification_error'] = 'upload_sha256_mismatch'
        metadata['corrupted_at'] = datetime.now(timezone.utc).isoformat()
        return

    if metadata.get('verification_error') == 'upload_sha256_mismatch':
        metadata.pop('verification_error', None)
    metadata['corrupted'] = False
    metadata.pop('corrupted_at', None)


def hamming_distance(hash1: str, hash2: str) -> int:
    if len(hash1) != len(hash2):
        return max(len(hash1), len(hash2))
    return sum(c1 != c2 for c1, c2 in zip(hash1, hash2))


def detect_duplicates(user_id: str, file_hash: str, perceptual_hash: Optional[str] = None) -> List[Dict]:
    """Detect duplicates. Exact-hash check is an O(1) point lookup against the
    hash index (see _store_hash_index) rather than a scan of the user's whole
    partition -- that scan cost grew with library size, so early uploads in a
    batch were fast and later ones in the same batch got progressively slower
    as the partition filled up. If perceptual_hash is None, only the exact
    check runs (fast path)."""
    _require_context()
    metadata_table_client = _CTX['metadata_table_client']
    hash_index_table_client = _CTX.get('hash_index_table_client')

    duplicates = []
    try:
        matched_filename = None
        if hash_index_table_client is not None:
            try:
                index_row = hash_index_table_client.get_entity(partition_key=user_id, row_key=file_hash)
                candidate = str(index_row.get('filename') or '')
            except Exception:
                candidate = ''
            if candidate:
                # Self-heal: confirm the photo the index points at still exists
                # before reporting a duplicate, so a stale index row (left behind
                # by a delete path that hasn't caught up) can never cause a real
                # upload to be wrongly skipped as "already have it".
                try:
                    existing = metadata_table_client.get_entity(partition_key=user_id, row_key=candidate)
                    if (existing.get('fileHash') == file_hash
                            and existing.get('processing_state') != 'deleted'):
                        matched_filename = candidate
                    else:
                        delete_hash_index_entry(user_id, file_hash)
                except Exception:
                    try:
                        delete_hash_index_entry(user_id, file_hash)
                    except Exception:
                        pass
        else:
            # No hash index configured (e.g. older deploy) -- fall back to the
            # original partition scan so dedup still works, just not O(1).
            query = f"PartitionKey eq '{_escape_odata(user_id)}' and fileHash eq '{_escape_odata(file_hash)}'"
            exact_matches = list(metadata_table_client.query_entities(query, select=['PartitionKey', 'RowKey']))
            if exact_matches:
                matched_filename = str(exact_matches[0]['RowKey'])

        if matched_filename:
            duplicates.append({
                'filename': matched_filename,
                'type': 'exact',
                'hash': file_hash,
            })

        # Only perform perceptual hash matching if explicitly provided
        if perceptual_hash:
            query = f"PartitionKey eq '{user_id}'"
            all_photos = list(metadata_table_client.query_entities(
                query, select=['PartitionKey', 'RowKey', 'perceptualHash'],
            ))
            for photo in all_photos:
                other_phash = photo.get('perceptualHash', '')
                if other_phash and other_phash != perceptual_hash:
                    dist = hamming_distance(perceptual_hash, other_phash)
                    if dist <= 5:
                        duplicates.append({
                            'filename': photo['RowKey'],
                            'type': 'perceptual',
                            'similarity': 100 - (dist * 5),
                        })
    except Exception:
        pass

    return duplicates


def list_known_file_hashes(user_id: str) -> Dict[str, str]:
    """Return {fileHash: filename} for every indexed photo in this library.

    Meant to be fetched ONCE per upload batch by the frontend (not per file --
    that would just reintroduce the scan-per-upload problem this index was
    built to fix) so the browser can skip re-uploading a file it can already
    tell is a duplicate, before spending any transfer bandwidth on it. The
    backend's own point-lookup in detect_duplicates() stays authoritative at
    finalize time regardless -- this is a bandwidth-saving prefetch, not a
    replacement for server-side validation (two tabs/devices could otherwise
    race past a client-side-only check).
    """
    _require_context()
    hash_index_table_client = _CTX.get('hash_index_table_client')
    if hash_index_table_client is None:
        return {}
    try:
        rows = hash_index_table_client.query_entities(f"PartitionKey eq '{_escape_odata(user_id)}'")
        from upload_hash_snapshot import CONTROL_ROWS
        return {str(row.get('RowKey') or ''): str(row.get('filename') or '') for row in rows
                if row.get('RowKey') and row.get('RowKey') not in CONTROL_ROWS}
    except Exception:
        return {}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sanitize_client_exif(exif_value) -> Dict[str, str]:
    if not isinstance(exif_value, dict):
        return {}
    cleaned: Dict[str, str] = {}
    for key, value in list(exif_value.items())[:CLIENT_PROCESSING_MAX_EXIF_KEYS]:
        safe_key = str(key).strip()[:128]
        if not safe_key:
            continue
        if isinstance(value, (dict, list, tuple)):
            safe_value = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
        else:
            safe_value = str(value)
        cleaned[safe_key] = safe_value[:CLIENT_PROCESSING_MAX_EXIF_VALUE_LENGTH]
    return cleaned


def _valid_decimal(value, minimum: float, maximum: float) -> str:
    try:
        parsed = float(value)
    except Exception:
        return ''
    if not math.isfinite(parsed) or isinstance(value, bool) or parsed < minimum or parsed > maximum:
        return ''
    return str(round(parsed, 7))


def _reverse_geocode_fallback(latitude: str, longitude: str) -> Dict[str, str]:
    try:
        return maps_utils.reverse_geocode(latitude, longitude) or {}
    except Exception:
        return {}


def _normalize_client_report(client_asset_id: str, report_value) -> List[Dict]:
    if not isinstance(report_value, list):
        return []
    normalized = []
    for item in report_value[:20]:
        if not isinstance(item, dict):
            continue
        step = str(item.get('step') or '').strip()
        status = str(item.get('status') or '').strip()
        reason = str(item.get('reason') or 'unknown_error').strip()
        if step not in CLIENT_PROCESSING_ALLOWED_STEPS or status not in CLIENT_PROCESSING_ALLOWED_STATUSES:
            continue
        if reason not in CLIENT_PROCESSING_ALLOWED_REASONS:
            reason = 'unknown_error'
        try:
            duration_ms = max(0, min(int(item.get('durationMs') or 0), 24 * 60 * 60 * 1000))
        except Exception:
            duration_ms = 0
        normalized_item = {
            'clientAssetId': str(item.get('clientAssetId') or client_asset_id or '')[:128],
            'step': step,
            'status': status,
            'reason': reason,
            'durationMs': duration_ms,
            'model': str(item.get('model') or '')[:100],
            'modelVersion': str(item.get('modelVersion') or '')[:100],
            'modelTaxonomyVersion': str(item.get('modelTaxonomyVersion') or '')[:100],
            'runtime': str(item.get('runtime') or '')[:100],
        }
        detail = str(item.get('detail') or '').strip()
        if detail:
            normalized_item['detail'] = detail[:500]
        browser_exif_reason = str(item.get('browserExifReason') or '').strip()
        if browser_exif_reason:
            normalized_item['browserExifReason'] = browser_exif_reason[:64]
        if isinstance(item.get('browserExifMs'), (int, float)):
            normalized_item['browserExifMs'] = max(0, min(int(item['browserExifMs']), 10 * 60 * 1000))
        model_availability = str(item.get('modelAvailability') or '').strip()
        if model_availability in CLIENT_PROCESSING_ALLOWED_MODEL_AVAILABILITY:
            normalized_item['modelAvailability'] = model_availability
        model_cache_status = str(item.get('modelCacheStatus') or '').strip()
        if model_cache_status in CLIENT_PROCESSING_ALLOWED_MODEL_CACHE_STATUS:
            normalized_item['modelCacheStatus'] = model_cache_status
        model_manifest_version = str(item.get('modelManifestVersion') or '').strip()
        if model_manifest_version:
            normalized_item['modelManifestVersion'] = model_manifest_version[:100]
        try:
            model_acquisition_ms = max(0, min(int(item.get('modelAcquisitionMs') or 0), 24 * 60 * 60 * 1000))
        except Exception:
            model_acquisition_ms = 0
        if model_acquisition_ms > 0:
            normalized_item['modelAcquisitionMs'] = model_acquisition_ms
        source_kind = str(item.get('sourceKind') or '').strip()
        if source_kind in CLIENT_PROCESSING_ALLOWED_SOURCE_KINDS:
            normalized_item['sourceKind'] = source_kind
        source_format = str(item.get('sourceFormat') or '').strip().lower()
        if source_format:
            normalized_item['sourceFormat'] = source_format[:40]
        raw_parser_version = str(item.get('rawParserVersion') or '').strip()
        if raw_parser_version:
            normalized_item['rawParserVersion'] = raw_parser_version[:100]
        for field in ('previewWidth', 'previewHeight', 'originalBytes', 'sourceBytes'):
            try:
                value = int(item.get(field) or 0)
            except Exception:
                value = 0
            if value > 0:
                normalized_item[field] = min(value, 10 * 1024 * 1024 * 1024 if field.endswith('Bytes') else 100000)
        normalized.append(normalized_item)
    return normalized


def _status_from_client_report(item: Dict) -> Optional[str]:
    step = str(item.get('step') or '').strip()
    status = str(item.get('status') or '').strip()
    reason = str(item.get('reason') or '').strip()
    if status == 'done':
        return 'done'
    if status in {'failed', 'timeout'}:
        if step == 'ai_vision' and reason in AI_VISION_RETRYABLE_REASONS:
            return 'pending'
        return 'failed'
    if status == 'unsupported':
        return 'unsupported'
    if status == 'skipped':
        if step == 'face' and reason == 'background_throttled':
            return 'pending'
        if step == 'ai_vision' and reason in AI_VISION_RETRYABLE_REASONS:
            return 'pending'
        if reason in {'upstream_incomplete', 'raw_container_unsupported', 'raw_preview_missing', 'raw_exif_only'}:
            return 'no_data'
        return 'skipped'
    return None


def _apply_client_report_statuses(metadata: Dict, report: List[Dict], claimed_steps: Optional[List[str]] = None) -> None:
    reported_steps = set()
    for item in report:
        step = str(item.get('step') or '').strip()
        status = _status_from_client_report(item)
        if step in CLIENT_PROCESSING_ALLOWED_STEPS and status:
            reported_steps.add(step)
            field = f'{step}_status'
            current = str(metadata.get(field) or '').strip().lower()
            if current not in {'done', 'no_data'}:
                # Guard: never overwrite a thumbnail that was previously generated
                # successfully (recorded in processing_metadata.client_thumbnail)
                # with a transient failure or unsupported report. This prevents a
                # backfill run — which resets thumbnail_status from 'done' to
                # 'running' via claim_processing_lease — from permanently marking a
                # working thumbnail as failed when the browser hits memory pressure
                # or a canvas API hiccup during the heavier reprocessing pipeline.
                if step == 'thumbnail' and status in {'failed', 'unsupported', 'timeout'}:
                    prior_meta = _safe_json_load(metadata.get('processing_metadata'))
                    if isinstance(prior_meta, dict) and isinstance(prior_meta.get('client_thumbnail'), dict):
                        continue
                metadata[field] = status
    if reported_steps:
        # Only steps this submission actually claimed responsibility for are
        # eligible to be defaulted to 'no_data' here -- this cleanup exists to
        # unstick a step whose evaluation silently vanished (e.g. an exception
        # mid-function) during what was meant to be a full sweep, NOT to
        # penalize a step that was never part of this call's job in the first
        # place. Without claimed_steps (e.g. a full-sweep caller that doesn't
        # know/care about scoping), fall back to the old "every browser step"
        # behavior. See kickOffThumbnailForFile (AppServicesProvider.tsx),
        # which claims and reports only 'thumbnail' -- treating every other
        # still-'running' step as silently abandoned used to permanently lock
        # them at 'no_data' before the real, later full pipeline pass ever got
        # a chance to run (2026-09 stcontainerapp-dv OCR incident).
        cleanup_candidates = claimed_steps if claimed_steps is not None else BROWSER_PROCESSING_STEPS
        for step in cleanup_candidates:
            if step not in BROWSER_PROCESSING_STEPS:
                continue
            field = f'{step}_status'
            if step not in reported_steps and str(metadata.get(field) or '').strip().lower() == 'running':
                metadata[field] = 'no_data'


def _client_source_provenance(value) -> Dict:
    if not isinstance(value, dict):
        return {}
    provenance = {}
    source_kind = str(value.get('sourceKind') or '').strip()
    if source_kind in CLIENT_PROCESSING_ALLOWED_SOURCE_KINDS:
        provenance['sourceKind'] = source_kind
    source_format = str(value.get('sourceFormat') or '').strip().lower()
    if source_format:
        provenance['sourceFormat'] = source_format[:40]
    raw_parser_version = str(value.get('rawParserVersion') or '').strip()
    if raw_parser_version:
        provenance['rawParserVersion'] = raw_parser_version[:100]
    for field in ('previewWidth', 'previewHeight', 'originalBytes', 'sourceBytes'):
        try:
            parsed = int(value.get(field) or 0)
        except Exception:
            parsed = 0
        if parsed > 0:
            provenance[field] = min(parsed, 10 * 1024 * 1024 * 1024 if field.endswith('Bytes') else 100000)
    return provenance



def _filename_extension(filename: str) -> str:
    return filename.rsplit('.', 1)[-1].lower() if filename and '.' in filename else ''


def _looks_like_jpeg_bytes(data: bytes) -> bool:
    return bool(data) and data.startswith(b'\xff\xd8')


def _create_server_thumbnail_for_upload(image_bytes: bytes, filename: str) -> Optional[bytes]:
    if is_video_file(filename):
        return None
    ext = _filename_extension(filename)
    if ext in HEIF_EXTENSIONS:
        preview_bytes = convert_image_to_jpeg(image_bytes, filename)
        if not _looks_like_jpeg_bytes(preview_bytes):
            return None
        return create_thumbnail_data(preview_bytes)
    if ext in RAW_EXTENSIONS_RAWPY or ext in RAW_EXTENSIONS_CINEMA or ext in RAW_EXTENSIONS_TIFF_CONTAINER:
        # RAW thumbnails are normally produced in-browser, but the browser cannot
        # decode every RAW (e.g. DNG that stores its raw data as a lossless JPEG),
        # so generate one server-side too. extract_raw_preview_bytes tries the
        # embedded JPEG, then rawpy/exiftool, yielding a decodable preview.
        # .tif/.tiff included here too -- see RAW_EXTENSIONS_TIFF_CONTAINER.
        preview_bytes = extract_raw_preview_bytes(image_bytes, filename)
        if not preview_bytes or not _looks_like_jpeg_bytes(preview_bytes):
            return None
        return create_thumbnail_data(preview_bytes)
    # Ordinary photos land here -- used when the reactive fallback below runs
    # for a format that normally never needs the backend (the browser thumbnail
    # failed for some other reason, e.g. a canvas API hiccup under memory
    # pressure). create_thumbnail_data handles arbitrary PIL-openable bytes.
    return create_thumbnail_data(image_bytes)


def _parse_json_list(value) -> List[str]:
    try:
        parsed = json.loads(value or '[]') if isinstance(value, str) else value
    except Exception:
        parsed = []
    if not isinstance(parsed, list):
        return []
    return [str(item).strip() for item in parsed if str(item).strip()]


def _normalize_tag_list(values, limit: int = CLIENT_PROCESSING_MAX_AI_TAGS) -> List[str]:
    if not isinstance(values, list):
        return []
    normalized: List[str] = []
    seen = set()
    for value in values:
        tag = str(value or '').strip().lower()
        tag = ''.join(ch for ch in tag if ch.isalnum() or ch in (' ', '-', '_')).strip()
        if not tag or len(tag) > 80 or tag in seen:
            continue
        seen.add(tag)
        normalized.append(tag)
        if len(normalized) >= limit:
            break
    return normalized


def _sanitize_client_text(value, limit: int = CLIENT_PROCESSING_MAX_AI_TEXT_LENGTH) -> str:
    text = str(value or '').replace('\x00', ' ').strip()
    return text[:limit]


def _sanitize_client_predictions(value) -> List[Dict]:
    if not isinstance(value, list):
        return []
    predictions = []
    for item in value[:400]:
        if not isinstance(item, dict):
            continue
        label = _normalize_tag_list([item.get('label')], limit=1)
        if not label:
            continue
        if is_sensitive_auto_tag_label(label[0]):
            continue
        try:
            score = float(item.get('score') or 0)
        except Exception:
            score = 0
        predictions.append({'label': label[0], 'score': round(max(0, min(score, 1)), 4)})
    return predictions


def _sanitize_client_image_embedding(value) -> List[float]:
    if not isinstance(value, list) or len(value) != PHOTO_EMBEDDING_DIMENSION:
        return []
    try:
        vector = [float(item) for item in value]
    except Exception:
        return []
    if not all(np.isfinite(v) for v in vector):
        return []
    norm = float(np.linalg.norm(np.asarray(vector, dtype=np.float32)))
    if norm <= 0:
        return []
    return [v / norm for v in vector]


def _json_compact(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def _tag_provenance(source: str, model_provenance: Dict, source_provenance: Dict, client_asset_id: str) -> Dict:
    provenance = {
        'source': source,
        'clientAssetId': client_asset_id,
        **(source_provenance or {}),
    }
    for key in ('model', 'modelVersion', 'modelTaxonomyVersion', 'modelManifestVersion', 'runtime'):
        if model_provenance.get(key):
            provenance[key] = model_provenance[key]
    return provenance


def _build_curated_ai_tag_payload(
    existing_tags: List[str],
    ai_tags: List[str],
    ai_objects: List[str],
    predictions: List[Dict],
    person_label: List[str],
    person_score: float,
    ai_source_provenance: Dict,
    ai_model_provenance: Dict,
    client_asset_id: str,
) -> Dict[str, object]:
    # Real per-label confidence from the classifier, keyed by its raw label, so
    # ai_tag/ai_object records reflect the model's actual score instead of a flat
    # per-source default (which previously let low-confidence guesses through at
    # full weight and made the AI_TAG_MIN_CONFIDENCE/GENERIC_TAG_MIN_CONFIDENCE
    # thresholds in curate_tag_records ineffective for these sources).
    score_by_label: Dict[str, float] = {}
    for item in predictions:
        label = str(item.get('label') or '').strip()
        if label and label not in score_by_label:
            try:
                score_by_label[label] = float(item.get('score'))
            except Exception:
                pass

    records: List[Dict] = []
    for tag in normalize_tags(existing_tags):
        records.append({
            'label': tag,
            'source': 'stored',
            'confidence': 0.95,
            'provenance': {'source': 'existing_metadata'},
        })
    for tag in ai_tags:
        records.append({
            'label': tag,
            'source': 'ai_tag',
            'confidence': score_by_label.get(tag),
            'provenance': _tag_provenance('browser_ai_tag', ai_model_provenance, ai_source_provenance, client_asset_id),
        })
    for tag in ai_objects:
        records.append({
            'label': tag,
            'source': 'ai_object',
            'confidence': score_by_label.get(tag),
            'provenance': _tag_provenance('browser_ai_object', ai_model_provenance, ai_source_provenance, client_asset_id),
        })
    for item in predictions:
        records.append({
            'label': item.get('label'),
            'source': 'ai_prediction',
            'confidence': item.get('score'),
            'provenance': _tag_provenance('browser_ai_prediction', ai_model_provenance, ai_source_provenance, client_asset_id),
        })
    for tag in person_label:
        records.append({
            'label': tag,
            'source': 'ai_person',
            'confidence': person_score,
            'provenance': _tag_provenance('browser_ai_person', ai_model_provenance, ai_source_provenance, client_asset_id),
        })
    return curate_tag_records(records)


def _apply_exif_metadata(metadata: Dict, exif_data: Dict[str, str]) -> Tuple[str, str]:
    lat, lon = extract_gps_decimal_from_exif(exif_data)
    if not _valid_decimal(lat, -90, 90) or not _valid_decimal(lon, -180, 180):
        lat, lon = '', ''
    if lat and lon:
        exif_data['GPS.LatitudeDecimal'] = lat
        exif_data['GPS.LongitudeDecimal'] = lon
        metadata['latitude'] = lat
        metadata['longitude'] = lon
    metadata['exifData'] = json.dumps(exif_data, ensure_ascii=False, separators=(',', ':'))
    metadata['exifCount'] = len(exif_data)
    return lat, lon


def _extract_server_exif_for_processing(image_bytes: bytes, filename: str) -> Dict[str, str]:
    if is_video_file(filename):
        return {}
    return extract_exif_from_bytes(image_bytes, filename)


def _exif_error_code(value) -> str:
    allowed = {'exif_unavailable', 'exif_unsupported', 'exif_timeout', 'exif_parser_error', 'exif_invalid_output', 'exif_storage_limit',
               'exif_execution_failed', 'exif_read_failed'}
    return value if isinstance(value, str) and value in allowed else 'exif_processing_failed'


def _client_model_provenance(value) -> Dict:
    if not isinstance(value, dict):
        return {}
    provenance = {}
    model_availability = str(value.get('modelAvailability') or '').strip()
    if model_availability in CLIENT_PROCESSING_ALLOWED_MODEL_AVAILABILITY:
        provenance['modelAvailability'] = model_availability
    model_cache_status = str(value.get('modelCacheStatus') or '').strip()
    if model_cache_status in CLIENT_PROCESSING_ALLOWED_MODEL_CACHE_STATUS:
        provenance['modelCacheStatus'] = model_cache_status
    for source, target in (
        ('model', 'model'),
        ('modelVersion', 'modelVersion'),
        ('modelTaxonomyVersion', 'modelTaxonomyVersion'),
        ('modelManifestVersion', 'modelManifestVersion'),
        ('runtime', 'runtime'),
    ):
        cleaned = str(value.get(source) or '').strip()
        if cleaned:
            provenance[target] = cleaned[:100]
    try:
        acquisition_ms = int(value.get('modelAcquisitionMs') or 0)
    except Exception:
        acquisition_ms = 0
    if acquisition_ms > 0:
        provenance['modelAcquisitionMs'] = max(0, min(acquisition_ms, 24 * 60 * 60 * 1000))
    return provenance


def _is_local_vision_fallback_provenance(value: Dict) -> bool:
    if not isinstance(value, dict):
        return False
    model = str(value.get('model') or '').strip()
    taxonomy = str(value.get('modelTaxonomyVersion') or '').strip()
    runtime = str(value.get('runtime') or '').strip()
    return (
        model == LOCAL_VISION_FALLBACK_MODEL
        or taxonomy == LOCAL_VISION_FALLBACK_TAXONOMY_VERSION
        or runtime == LOCAL_VISION_FALLBACK_RUNTIME
    )


def _remove_tags_from_json_list(raw_value, tags_to_remove: List[str]) -> str:
    remove_set = set(_normalize_tag_list(tags_to_remove, limit=CLIENT_PROCESSING_MAX_AI_TAGS))
    existing = _normalize_tag_list(_parse_json_list(raw_value), limit=CLIENT_PROCESSING_MAX_AI_TAGS)
    if not remove_set:
        return json.dumps(existing, ensure_ascii=False, separators=(',', ':'))
    return json.dumps([tag for tag in existing if tag not in remove_set], ensure_ascii=False, separators=(',', ':'))


def _clear_previous_local_vision_fallback_metadata(metadata: Dict) -> None:
    try:
        processing = json.loads(metadata.get('processing_metadata') or '{}')
    except Exception:
        processing = {}
    previous_ai = processing.get('client_ai_vision') if isinstance(processing, dict) else None
    if not isinstance(previous_ai, dict) or not _is_local_vision_fallback_provenance(previous_ai):
        return

    fallback_tags = _normalize_tag_list(previous_ai.get('tags'), limit=CLIENT_PROCESSING_MAX_AI_TAGS)
    fallback_objects = _normalize_tag_list(previous_ai.get('objects') or fallback_tags, limit=CLIENT_PROCESSING_MAX_AI_TAGS)
    if fallback_tags:
        metadata['tags'] = _remove_tags_from_json_list(metadata.get('tags', '[]'), fallback_tags)
    if fallback_objects:
        metadata['objects'] = _remove_tags_from_json_list(metadata.get('objects', '[]'), fallback_objects)

    caption = str(metadata.get('caption') or '').strip()
    caption_lower = caption.lower()
    if caption and (
        caption_lower.startswith('photo with ')
        or caption_lower.startswith('photo containing ')
    ):
        metadata['caption'] = ''


def _client_report_has_retryable_ai_vision_failure(report: List[Dict]) -> bool:
    for item in report:
        if str(item.get('step') or '').strip() != 'ai_vision':
            continue
        status = str(item.get('status') or '').strip().lower()
        reason = str(item.get('reason') or '').strip().lower()
        if status in {'failed', 'skipped', 'timeout'} and reason in AI_VISION_RETRYABLE_REASONS:
            return True
    return False


def _client_report_needs_server_exif_fallback(report: List[Dict]) -> bool:
    for item in report:
        if str(item.get('step') or '').strip() != 'exif':
            continue
        status = str(item.get('status') or '').strip().lower()
        if status in {'unsupported', 'failed', 'timeout', 'skipped'}:
            return True
    return False


def _client_report_needs_server_preview_fallback(report: List[Dict]) -> bool:
    # Mirrors _client_report_needs_server_thumbnail_fallback below exactly,
    # for the 'preview' step -- an explicit failed/timeout/unsupported report
    # for preview (not just "no preview field in this payload") is what
    # triggers the synchronous server-side retry.
    for item in report:
        if str(item.get('step') or '').strip() != 'preview':
            continue
        status = str(item.get('status') or '').strip().lower()
        if status in {'unsupported', 'failed', 'timeout'}:
            return True
    return False


def _client_report_needs_server_thumbnail_fallback(report: List[Dict]) -> bool:
    # Deliberately excludes 'skipped': that status is only ever reported for
    # RAW/video (see rawFallback / createVideoBrowserThumbnail in
    # PhotoGallery.tsx), formats that never attempt a client-side thumbnail at
    # all and instead rely on ipworker's queued 'thumbnail' step (video also
    # still gets an eager one at finalize time -- see finalize_uploaded_file).
    # Re-triggering here would just redo work ipworker already has queued.
    for item in report:
        if str(item.get('step') or '').strip() != 'thumbnail':
            continue
        status = str(item.get('status') or '').strip().lower()
        if status in {'unsupported', 'failed', 'timeout'}:
            return True
    return False


def _build_client_semantic_text(filename: str, metadata: Dict) -> str:
    return build_semantic_text(filename, metadata)


def _reusable_semantic_vector(row, text_digest, version, dimension):
    if row.get('semanticTextDigest') != text_digest or row.get('semanticEmbeddingVersion') != version:
        return None
    try:
        vector = json.loads(row.get('semanticEmbedding') or '[]')
        if (not isinstance(vector, list) or len(vector) != dimension or not any(vector)
                or any(type(v) not in (int, float) or not math.isfinite(v) for v in vector)):
            return None
        return vector
    except (TypeError, ValueError):
        return None


def _refresh_semantic_fields(filename: str, metadata: Dict) -> None:
    import processing_metrics as metrics
    semantic_text = _build_client_semantic_text(filename, metadata)
    metadata['semanticText'] = semantic_text
    metadata['semanticLayers'] = _json_compact(build_semantic_layers(filename, metadata))
    if not SEMANTIC_TEXT_EMBEDDING_ENABLED:
        # Search ranks on the photo's image vector and the index rebuilds a text vector itself for photos
        # without one; the stored text vector is only a cold-start fallback. Skip the model call.
        for field in ('semanticEmbedding', 'semanticEmbeddingVersion', 'semanticTextDigest'):
            metadata.pop(field, None)
        return
    text_digest = hashlib.sha256(semantic_text.encode('utf-8')).hexdigest()
    version = vision_utils.get_text_embedding_version()
    dimension = vision_utils.get_text_embedding_dimension()
    vector = None
    if metadata.get('semanticText') == semantic_text:
        # Embeddings are stored separately. A metadata flag alone cannot prove
        # their write succeeded: require the digest/version beside the vector.
        table, library = _CTX.get('embeddings_table_client'), metadata.get('PartitionKey')
        prior = metadata if table is None else {}
        if table is not None and library:
            try:
                prior = table.get_entity(library, filename)
            except ResourceNotFoundError:
                pass
            except Exception:
                metrics.add(semantic_embedding_reuse_read_errors=1)
        vector = _reusable_semantic_vector(prior, text_digest, version, dimension)
    if vector is None:
        metrics.add(semantic_embedding_encodes=1)
        vector = vision_utils.encode_text_embedding(semantic_text)
        version = vision_utils.get_text_embedding_version()
        dimension = vision_utils.get_text_embedding_dimension()
    else:
        metrics.add(semantic_embedding_reuses=1)
    metadata['semanticEmbedding'] = json.dumps(vector, ensure_ascii=False, separators=(',', ':'))
    metadata['semanticEmbeddingVersion'] = version
    # A fallback or invalid vector must never become a reusable model result.
    candidate = dict(semanticTextDigest=text_digest, semanticEmbeddingVersion=version,
                     semanticEmbedding=metadata['semanticEmbedding'])
    metadata['semanticTextDigest'] = text_digest if _reusable_semantic_vector(
        candidate, text_digest, version, dimension) is not None else ''


def _merge_processing_metadata(entity: Dict, key: str, value) -> None:
    processing = _safe_json_load(entity.get('processing_metadata'))
    processing[key] = value
    entity['processing_metadata'] = json.dumps(processing, ensure_ascii=False, separators=(',', ':'))


def _apply_server_exif_fallback(
    user_id: str,
    filename: str,
    metadata: Dict,
    image_bytes: bytes,
    *,
    fallback_for: str,
    apply_geo: bool = True,
) -> Dict[str, object]:
    status_updates: Dict[str, object] = {}
    apply_geo = apply_geo and not _step_locked_done(metadata, 'map_detection')
    try:
        server_exif = _extract_server_exif_for_processing(image_bytes, filename)
        from exif_utils import ExifExtractionError, _exif_failure_category
        failure = _exif_failure_category(server_exif)
        if failure:
            raise ExifExtractionError(failure)
        if 'EXIF.Truncated' in server_exif:
            raise ExifExtractionError('storage_limit')
    except Exception as error:
        code = _exif_error_code('exif_' + str(getattr(error, 'category', 'processing_failed')))
        _merge_processing_metadata(metadata, 'server_exif', {
            'source': 'server', 'acceptedAt': _utc_now(), 'fallbackFor': fallback_for,
            'errorCode': code,
        })
        status_updates['exif_status'] = 'failed'
        if apply_geo and not _step_locked_done(metadata, 'map_detection'):
            status_updates['map_detection_status'] = 'failed'
        return status_updates
    if server_exif:
        lat, lon = _apply_exif_metadata(metadata, server_exif)
        _merge_processing_metadata(metadata, 'server_exif', {
            'source': 'server',
            'acceptedAt': _utc_now(),
            'fallbackFor': fallback_for,
            'hasGps': bool(lat and lon),
        })
        status_updates['exif_status'] = 'done'
        if apply_geo and lat and lon and not _CTX.get('queue_map_on_upload'):
            place = _reverse_geocode_fallback(lat, lon)
            if place:
                if place.get('address'):
                    metadata['address'] = place['address']
                metadata['locationCity'] = place.get('city', '')
                metadata['locationRegion'] = place.get('region', '')
                metadata['locationCountry'] = place.get('country', '')
                metadata['semanticText'] = _build_client_semantic_text(filename, metadata)
                metadata['semanticLayers'] = _json_compact(build_semantic_layers(filename, metadata))
            mark_step_done(user_id, filename, 'map_detection', result={
                'source': 'server',
                'latitude': lat,
                'longitude': lon,
            })
            status_updates['map_detection_status'] = 'done'
        elif apply_geo and (not lat or not lon):
            mark_step_no_data(user_id, filename, 'map_detection')
            status_updates['map_detection_status'] = 'no_data'
    else:
        metadata['exifData'] = json.dumps({}, ensure_ascii=False, separators=(',', ':'))
        metadata['exifCount'] = 0
        # Found via a real end-to-end test (ipworker + Azurite): a photo with
        # truly no extractable EXIF via any path (client report said no data,
        # and server-side exiftool/PIL re-extraction also found nothing) left
        # exif_status stuck at whatever it was before this call ('running',
        # if a lease claim had just set it) -- this branch never resolved it
        # to a terminal status. Pre-existing gap, not specific to ipworker
        # (the browser's own fallback-trigger path hits the same code).
        status_updates['exif_status'] = 'no_data'
        if apply_geo:
            mark_step_no_data(user_id, filename, 'map_detection')
            status_updates['map_detection_status'] = 'no_data'
    return status_updates


def _apply_browser_exiftool_result(
    user_id: str,
    filename: str,
    metadata: Dict,
    exif_result: Dict,
    client_asset_id: str,
    *,
    apply_geo: bool = True,
) -> Dict[str, object]:
    """Apply an authoritative in-browser ExifTool verdict without ever fetching
    the original.

    The browser ran the SAME ExifTool (same pinned version) on the full file, so
    re-running server-side would yield identical results -- there is nothing to
    gain from downloading the original. Normalization, GPS and reverse-geocoding
    reuse the server's own paths, so stored fields match a native server
    extraction byte-for-byte. Outcomes:
      - unsupported format   -> exif_status 'unsupported' (shown in Additional Info)
      - genuine parser error -> 'failed' (terminal; no re-fetch, same tool/result)
      - no EXIF present       -> 'no_data' (verified absence)
      - EXIF present          -> 'done' (+ reverse-geocode, as the server fallback does)
    """
    from exif_utils import classify_browser_exiftool, browser_exiftool_fields
    status_updates: Dict[str, object] = {}
    apply_geo = apply_geo and not _step_locked_done(metadata, 'map_detection')
    provenance = _client_source_provenance(exif_result)
    raw = exif_result.get('exifToolJson')
    category = classify_browser_exiftool(raw)

    if category == 'unsupported':
        _merge_processing_metadata(metadata, 'client_exif', {
            'source': 'browser_exiftool', 'acceptedAt': _utc_now(),
            'clientAssetId': client_asset_id, 'errorCode': 'exif_unsupported_format',
            'unsupportedFormat': True, **provenance,
        })
        status_updates['exif_status'] = 'unsupported'
        if apply_geo:
            mark_step_no_data(user_id, filename, 'map_detection')
            status_updates['map_detection_status'] = 'no_data'
        return status_updates
    if category:
        _merge_processing_metadata(metadata, 'client_exif', {
            'source': 'browser_exiftool', 'acceptedAt': _utc_now(),
            'clientAssetId': client_asset_id, 'errorCode': _exif_error_code('exif_' + category),
            **provenance,
        })
        status_updates['exif_status'] = 'failed'
        if apply_geo:
            status_updates['map_detection_status'] = 'failed'
        return status_updates

    exif_data = browser_exiftool_fields(raw)
    if not exif_data:
        _apply_exif_metadata(metadata, {})
        _merge_processing_metadata(metadata, 'client_exif', {
            'source': 'browser_exiftool', 'acceptedAt': _utc_now(),
            'clientAssetId': client_asset_id, 'verifiedNoExif': True, 'hasGps': False,
            **provenance,
        })
        status_updates['exif_status'] = 'no_data'
        if apply_geo:
            mark_step_no_data(user_id, filename, 'map_detection')
            status_updates['map_detection_status'] = 'no_data'
        return status_updates

    lat, lon = _apply_exif_metadata(metadata, exif_data)
    _merge_processing_metadata(metadata, 'client_exif', {
        'source': 'browser_exiftool', 'acceptedAt': _utc_now(),
        'clientAssetId': client_asset_id, 'hasGps': bool(lat and lon), **provenance,
    })
    status_updates['exif_status'] = 'done'
    if apply_geo and lat and lon and not _CTX.get('queue_map_on_upload'):
        place = _reverse_geocode_fallback(lat, lon)
        if place:
            if place.get('address'):
                metadata['address'] = place['address']
            metadata['locationCity'] = place.get('city', '')
            metadata['locationRegion'] = place.get('region', '')
            metadata['locationCountry'] = place.get('country', '')
            metadata['semanticText'] = _build_client_semantic_text(filename, metadata)
            metadata['semanticLayers'] = _json_compact(build_semantic_layers(filename, metadata))
        mark_step_done(user_id, filename, 'map_detection', result={
            'source': 'browser_exiftool', 'latitude': lat, 'longitude': lon,
        })
        status_updates['map_detection_status'] = 'done'
    elif apply_geo and (not lat or not lon):
        mark_step_no_data(user_id, filename, 'map_detection')
        status_updates['map_detection_status'] = 'no_data'
    return status_updates


def _client_derivative_id(metadata, payload):
    """The browser's echo of its photo's direct-derivative id (processing_artifacts.direct_id), else ''.

    Only the exact derived id counts: it names blobs under this library and photo, never another's."""
    from processing_artifacts import direct_id
    physical = str(metadata.get('anonymousImageId') or '').strip()
    value = payload.get('derivativeId') if isinstance(payload, dict) else None
    library = metadata.get('PartitionKey')
    return value if value and physical and library and value == direct_id(library, physical) else ''


def _verify_direct_derivative(metadata, kind, derivative_id, byte_cap, edge_cap):
    """Check a browser-written final derivative: receipt under a fence, otherwise a bounded verify."""
    import sys
    from processing_fence import current_fence
    if current_fence():
        current_fence(metadata['PartitionKey'], metadata['RowKey'])
        from processing_artifacts import publish_direct
        return publish_direct(sys.modules[__name__], metadata, kind, derivative_id)
    from benchmark_upload import verify_jpeg
    from processing_artifacts import direct_name
    physical = str(metadata.get('anonymousImageId') or '').strip() or metadata['RowKey']
    return verify_jpeg(sys.modules[__name__], direct_name(metadata['PartitionKey'], physical, kind, derivative_id),
                       byte_cap=byte_cap, edge_cap=edge_cap)


def _publish_processing_derivative(metadata, kind, data=None, *, staged=False, filename=None, content_type=None):
    import sys
    from processing_fence import current_fence
    if current_fence():
        current_fence(metadata['PartitionKey'], metadata['RowKey'])
        from processing_artifacts import publish
        return publish(sys.modules[__name__], metadata, kind, data=data, staged=staged)
    physical = str(metadata.get('anonymousImageId') or '').strip() or metadata.get('RowKey') or filename
    name = physical if kind == 'thumbnail' else f'preview/{physical}.jpg'
    if data is not None:
        upload_media_file('thumbnail', name, data, content_type or 'image/jpeg')
    return None


def _apply_server_thumbnail_fallback(
    user_id: str,
    filename: str,
    metadata: Dict,
    image_bytes: bytes,
    *,
    fallback_for: str,
) -> Dict[str, object]:
    status_updates: Dict[str, object] = {}
    try:
        thumbnail_bytes = _create_server_thumbnail_for_upload(image_bytes, filename)
    except Exception:
        thumbnail_bytes = None
    if not thumbnail_bytes:
        # Same class of gap as _apply_server_exif_fallback below: a RAW file
        # whose embedded preview genuinely can't be extracted (unsupported
        # compression variant, corrupt container, ...) is deterministic on
        # this file's bytes -- retrying hits the exact same failure every
        # time. Terminal immediately ('unrecoverable', not 'failed') so it
        # settles on the first attempt and surfaces in Tools for a manual
        # retry, instead of waiting out the source's retry budget.
        status_updates['thumbnail_status'] = 'unrecoverable'
        _merge_processing_metadata(metadata, 'client_thumbnail_rejected', {
            'source': 'server', 'rejectedAt': _utc_now(), 'reason': 'raw_preview_extraction_failed',
        })
        return status_updates
    thumbnail_blob_name = str(metadata.get('anonymousImageId') or '').strip() or filename
    _publish_processing_derivative(metadata, 'thumbnail', thumbnail_bytes, filename=filename)
    mark_step_done(user_id, filename, 'thumbnail', result={
        'source': 'server',
        'reason': fallback_for,
    })
    status_updates['thumbnail_status'] = 'done'
    _merge_processing_metadata(metadata, 'server_thumbnail', {
        'source': 'server',
        'acceptedAt': _utc_now(),
        'fallbackFor': fallback_for,
    })
    return status_updates


def _apply_server_preview_fallback(
    user_id: str,
    filename: str,
    metadata: Dict,
    image_bytes: bytes,
    *,
    fallback_for: str,
) -> Dict[str, object]:
    # Mirrors _apply_server_thumbnail_fallback above -- same self-heal shape,
    # convert_image_to_jpeg does the actual resize/quality-ladder work
    # (image_utils.py), reused as-is from the RAW/HEIC-only preview route.
    from processing_artifacts import validate_derivative_bytes
    status_updates: Dict[str, object] = {}
    try:
        preview_bytes = convert_image_to_jpeg(image_bytes, filename)
        # Conversion can return the original RAW bytes when decoding fails --
        # deterministic on this file's bytes, so re-running it later reaches
        # the same verdict. Terminal immediately, not retried; surfaced to
        # the user as 'unrecoverable' rather than silently retried forever.
        validate_derivative_bytes(preview_bytes, 'preview')
    except Exception:
        status_updates['preview_status'] = 'unrecoverable'
        _merge_processing_metadata(metadata, 'client_preview_rejected', {
            'source': 'server', 'rejectedAt': _utc_now(), 'reason': 'preview_conversion_failed',
        })
        return status_updates
    _publish_processing_derivative(metadata, 'preview', preview_bytes, filename=filename)
    mark_step_done(user_id, filename, 'preview', result={
        'source': 'server',
        'reason': fallback_for,
    })
    status_updates['preview_status'] = 'done'
    _merge_processing_metadata(metadata, 'server_preview', {
        'source': 'server',
        'acceptedAt': _utc_now(),
        'fallbackFor': fallback_for,
    })
    return status_updates


def _step_locked_done(metadata: Dict, step: str) -> bool:
    """True for a completed step, including backend-verified EXIF absence.

    Guards against two writers racing on the same photo (browser + a
    server-side ipworker both processing the same upload in "both" mode) --
    whichever result lands first wins, and the second is discarded rather than
    clobbering it. Safe against legitimate forced re-runs (Tools > Backfill all
    photos) because those reset `{step}_status` away from 'done' via
    _enqueue_processing_steps *before* the new result is submitted, so a
    forced resubmission never actually observes 'done' here.
    """
    status = str(metadata.get(f'{step}_status') or '').strip().lower()
    if status == 'done':
        return True
    if step == 'exif' and status == 'no_data':
        try:
            provenance = json.loads(metadata.get('processing_metadata') or '{}').get('client_exif') or {}
            return provenance.get('source') == 'ipworker' and provenance.get('verifiedNoExif') is True
        except (TypeError, ValueError, AttributeError):
            pass
    return False


def _try_get_image_bytes(get_image_bytes: Callable[[], bytes]) -> Optional[bytes]:
    """Best-effort source-image fetch for the server-side fallback paths below.

    The source blob can genuinely be gone (e.g. a lost upload reservation) --
    in that case every server-side fallback (thumbnail/exif regeneration) is
    equally unable to help, so callers should resolve the step to 'failed'
    instead of calling into a fallback with unusable bytes. Without this, the
    download's ResourceNotFoundError propagated straight out of
    _apply_client_processing_results uncaught, turning "the source is missing"
    into a 500 on the whole /upload/client-processing request instead of a
    normal terminal step failure.
    """
    try:
        return get_image_bytes()
    except Exception:
        return None


def _bounded_face_count(value, default=0):
    try:
        return max(0, min(int(value), 1000000))
    except (TypeError, ValueError, OverflowError):
        return default


def _bounded_face_diagnostics(value):
    """Persist only bounded aggregate metrics, never arbitrary client payloads."""
    if not isinstance(value, dict):
        return {}
    result = {}
    for key in ('anchorCount', 'scorePassedCount', 'validBoxCount', 'invalidBoxCount',
                'nmsKeptCount', 'nmsRemovedCount', 'failureCount', 'qualityRejectedCount',
                'landmarkCount', 'alignedCount', 'embeddedCount', 'imageWidth', 'imageHeight', 'detectorInputSize',
                'primaryRawFaceCount', 'primaryFilteredFaceCount'):
        if key in value:
            result[key] = _bounded_face_count(value[key])
    for key in ('detectorMaxScore', 'detectorScoreThreshold', 'primaryDetectorMaxScore'):
        try:
            score = float(value[key])
            if np.isfinite(score) and 0 <= score <= 1:
                result[key] = round(score, 6)
        except (KeyError, TypeError, ValueError, OverflowError):
            pass
    for key in ('detectorModelReady', 'landmarkModelReady', 'embeddingModelReady',
                'recoveryAttempted', 'recoverySucceeded', 'recoveryDetectorReady'):
        if isinstance(value.get(key), bool):
            result[key] = value[key]
    for key in ('detectorOutputShape', 'embeddingOutputShape'):
        shape = value.get(key)
        if isinstance(shape, list):
            result[key] = [_bounded_face_count(v) for v in shape[:4]]
    reasons = value.get('reasonCounts')
    if isinstance(reasons, dict):
        allowed = ('landmark_exception', 'landmark_detection_failed', 'landmark_invalid',
                   'alignment_exception', 'alignment_transform_rejected',
                   'embedding_exception', 'embedding_computation_failed', 'invalid_detection_boxes')
        result['reasonCounts'] = {key: _bounded_face_count(reasons[key]) for key in allowed if key in reasons}
    timings = value.get('stageTimingsMs')
    if isinstance(timings, dict):
        result['stageTimingsMs'] = {}
        for key in ('decode', 'detect', 'landmarkWait', 'landmark', 'align', 'embed', 'total'):
            try:
                number = float(timings[key])
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            if np.isfinite(number):
                result['stageTimingsMs'][key] = round(max(0, min(number, 86400000)), 3)
    return result


def _apply_client_processing_results(
    user_id: str,
    filename: str,
    metadata: Dict,
    get_image_bytes: Callable[[], bytes],
    client_processing: Optional[Dict],
    client_processing_report: Optional[List[Dict]],
    client_asset_id: str,
    thumbnail_already_uploaded: bool = False,
    origin: str = 'browser',
    claimed_steps: Optional[List[str]] = None,
    persist_result: bool = True,
    include_semantic_embedding: bool = True,
) -> None:
    metadata_table_client = _CTX['metadata_table_client']
    payload = client_processing if isinstance(client_processing, dict) else {}
    if is_video_file(filename):
        def get_image_bytes():
            raise ValueError('Video processing is browser-only')
    report = _normalize_client_report(client_asset_id, client_processing_report)
    if metadata.get('processingIsolated') is True:
        import sys
        from benchmark_upload import apply_isolated_derivatives
        apply_isolated_derivatives(sys.modules[__name__], metadata, payload, report)
        _update_metadata_fields(user_id, filename, {key: metadata[key] for key in ['preview_status', 'thumbnail_status', 'processing_metadata'] if key in metadata})
        return
    status_updates: Dict[str, object] = {}
    # Captured before _apply_client_report_statuses below can overwrite
    # thumbnail_status from this call's report, so the fallback trigger further
    # down reflects whether a thumbnail already existed BEFORE this call, not
    # after -- otherwise a report of this call's own failure would always look
    # like "no existing thumbnail" even when a prior successful one exists.
    had_thumbnail_before = str(metadata.get('thumbnail_status') or '').strip().lower() == 'done'
    had_preview_before = str(metadata.get('preview_status') or '').strip().lower() == 'done'
    # The report's own exif 'done' item must not count as an earlier result.
    exif_done_before = _step_locked_done(metadata, 'exif')
    face_report_background_throttled = any(
        str(item.get('step') or '').strip() == 'face'
        and str(item.get('reason') or '').strip().lower() == 'background_throttled'
        for item in report
    )
    if report:
        _merge_processing_metadata(metadata, 'clientProcessingReport', {
            'schemaVersion': CLIENT_PROCESSING_SCHEMA_VERSION,
            'clientAssetId': client_asset_id,
            'receivedAt': _utc_now(),
            'items': report,
        })
        _apply_client_report_statuses(metadata, report, claimed_steps)
        if _client_report_has_retryable_ai_vision_failure(report):
            processing = _safe_json_load(metadata.get('processing_metadata'))
            previous_ai = processing.get('client_ai_vision') if isinstance(processing, dict) else None
            if isinstance(previous_ai, dict) and _is_local_vision_fallback_provenance(previous_ai):
                _clear_previous_local_vision_fallback_metadata(metadata)
                status_updates['ai_vision_status'] = 'pending'
    # Anonymized photos keep their thumbnail under the same anonymous blob name as
    # the image; fall back to the original filename for pre-anonymization photos.
    thumbnail_blob_name = str(metadata.get('anonymousImageId') or '').strip() or filename
    thumbnail_payload = payload.get('thumbnail')
    from processing_fence import current_fence
    fenced_derivatives = current_fence(user_id, filename) is not None
    if fenced_derivatives and thumbnail_already_uploaded and not had_thumbnail_before:
        _publish_processing_derivative(metadata, 'thumbnail', staged=True)
    thumbnail_verification_failed = False
    if isinstance(thumbnail_payload, dict) and thumbnail_payload.get('alreadyUploaded') and not had_thumbnail_before:
        import sys
        from benchmark_upload import verify_jpeg
        try:
            thumbnail_direct_id = _client_derivative_id(metadata, thumbnail_payload)
            if thumbnail_direct_id:
                _verify_direct_derivative(metadata, 'thumbnail', thumbnail_direct_id, 512_000, 800)
                metadata['derivativeId'] = thumbnail_direct_id
            elif fenced_derivatives:
                _publish_processing_derivative(metadata, 'thumbnail', staged=True)
            else:
                verify_jpeg(sys.modules[__name__], thumbnail_blob_name, byte_cap=512_000, edge_cap=800)
            thumbnail_already_uploaded = True
        except Exception as exc:
            from upload_preparation_diagnostics import rejection_reason
            _merge_processing_metadata(metadata, 'client_thumbnail_rejected', {
                'source': origin, 'clientAssetId': client_asset_id, 'rejectedAt': _utc_now(),
                'reason': rejection_reason(exc, domain='processing'),
            })
            # Reject only this claim; keep finalization free of original reads.
            thumbnail_payload = {}
            thumbnail_verification_failed = True
            status_updates['thumbnail_status'] = 'failed' if is_video_file(filename) else 'pending'
    if (
        not thumbnail_already_uploaded
        and thumbnail_payload is None
        and not had_thumbnail_before
        and any(
            str(item.get('step') or '').strip() == 'thumbnail'
            and str(item.get('status') or '').strip().lower() == 'done'
            for item in report
        )
    ):
        # _apply_client_report_statuses above already trusted this report and
        # set metadata['thumbnail_status'] = 'done' -- but a report saying
        # "done" only proves the client-side render succeeded, not that the
        # bytes actually reached blob storage (that's a separate direct-PUT
        # step, tracked by thumbnail_already_uploaded/thumbnail_payload, which
        # are both absent here). A dropped upload after a successful render
        # left exactly this combination and permanently orphaned
        # thumbnail_status at 'done' with no blob behind it (2026-08-13
        # incident). Verify before trusting it; self-heal via the same
        # fallback path used for an explicit failure report if it's missing.
        try:
            if fenced_derivatives:
                _publish_processing_derivative(metadata, 'thumbnail', staged=True)
            else:
                get_media_properties('thumbnail', thumbnail_blob_name)
        except Exception:
            source_bytes = _try_get_image_bytes(get_image_bytes)
            if source_bytes is not None:
                status_updates.update(_apply_server_thumbnail_fallback(
                    user_id,
                    filename,
                    metadata,
                    source_bytes,
                    fallback_for='report_claimed_done_but_blob_missing',
                ))
            else:
                status_updates['thumbnail_status'] = 'failed'
    if thumbnail_payload is not None and had_thumbnail_before:
        # Race guard, same as ocr/map_detection/face/ai_vision below: now that
        # ipworker can also generate thumbnails (ipwork_thumbnail.py), 'both'
        # mode can have the browser's kickOffThumbnailForFile and ipworker
        # both racing to write this photo's thumbnail. had_thumbnail_before
        # was captured above, before this call's own report could touch
        # thumbnail_status, so it reflects genuinely prior state -- whichever
        # side lands first wins and this second write is discarded.
        pass
    elif thumbnail_payload is not None:
        thumbnail_provenance = _client_source_provenance(thumbnail_payload)
        thumbnail_data = str(thumbnail_payload.get('data') or '').strip()
        if thumbnail_data and not thumbnail_already_uploaded:
            try:
                thumbnail_bytes = base64.b64decode(thumbnail_data)
                if thumbnail_bytes:
                    _publish_processing_derivative(metadata, 'thumbnail', thumbnail_bytes, filename=filename,
                                                   content_type=str(thumbnail_payload.get('contentType') or 'image/jpeg'))
                    thumbnail_already_uploaded = True
            except Exception:
                pass
        if thumbnail_already_uploaded:
            _merge_processing_metadata(metadata, 'client_thumbnail_rejected', None)
            mark_step_done(user_id, filename, 'thumbnail', result={
                'source': origin,
                'clientAssetId': client_asset_id,
                **thumbnail_provenance,
            })
            status_updates['thumbnail_status'] = 'done'
            _merge_processing_metadata(metadata, 'client_thumbnail', {
                'source': origin,
                'acceptedAt': _utc_now(),
                'clientAssetId': client_asset_id,
                **({'rotationDegrees': thumbnail_payload.get('rotationDegrees')} if thumbnail_payload.get('rotationDegrees') is not None else {}),
                **thumbnail_provenance,
            })
    if (
        not thumbnail_already_uploaded
        and not had_thumbnail_before
        and not thumbnail_verification_failed
        and (
            _client_report_needs_server_thumbnail_fallback(report)
            # ipworker reports failure inline via clientProcessing.thumbnail's
            # hasData (it never populates the separate clientProcessingReport
            # array _client_report_needs_server_thumbnail_fallback inspects --
            # see _run_ipwork_steps in app.py). Without this, an ipworker
            # thumbnail failure left thumbnail_status stuck at 'running'
            # forever instead of resolving to a terminal state.
            or (isinstance(thumbnail_payload, dict) and thumbnail_payload.get('hasData') is False)
        )
    ):
        source_bytes = _try_get_image_bytes(get_image_bytes)
        if source_bytes is not None:
            status_updates.update(_apply_server_thumbnail_fallback(
                user_id,
                filename,
                metadata,
                source_bytes,
                fallback_for='browser_thumbnail_failed',
            ))
        else:
            status_updates['thumbnail_status'] = 'failed'

    # 'preview' mirrors the thumbnail block above exactly -- same race guard,
    # same accept-and-upload shape, same fallback trigger -- just producing
    # the ~2048px/~1MB shrunk JPEG (image_utils.convert_image_to_jpeg) that's
    # now the default lightbox image for every photo, not only RAW/HEIC.
    preview_blob_name = f'preview/{thumbnail_blob_name}.jpg'
    preview_payload = payload.get('preview')
    preview_already_uploaded = False
    preview_verification_failed = False
    if isinstance(preview_payload, dict) and preview_payload.get('alreadyUploaded') is True:
        from benchmark_upload import verify_jpeg
        import sys
        try:
            preview_direct_id = _client_derivative_id(metadata, preview_payload)
            if preview_direct_id:
                _verify_direct_derivative(metadata, 'preview', preview_direct_id, 1_500_000, 2048)
                metadata['derivativeId'] = preview_direct_id
            elif fenced_derivatives:
                _publish_processing_derivative(metadata, 'preview', staged=True)
            else:
                verify_jpeg(sys.modules[__name__], preview_blob_name, byte_cap=1_500_000, edge_cap=2048)
            preview_already_uploaded = True
        except Exception as exc:
            from upload_preparation_diagnostics import rejection_reason
            _merge_processing_metadata(metadata, 'client_preview_rejected', {
                'source': origin, 'clientAssetId': client_asset_id, 'rejectedAt': _utc_now(),
                'reason': rejection_reason(exc, domain='processing'),
            })
            preview_payload = {}
            preview_verification_failed = True
            if not had_preview_before:
                status_updates['preview_status'] = 'pending'
    if preview_payload is not None and had_preview_before:
        pass
    elif preview_payload is not None:
        preview_provenance = _client_source_provenance(preview_payload)
        preview_data = str(preview_payload.get('data') or '').strip()
        if preview_data and not preview_already_uploaded:
            try:
                preview_bytes = base64.b64decode(preview_data)
                if preview_bytes:
                    _publish_processing_derivative(metadata, 'preview', preview_bytes, filename=filename,
                                                   content_type=str(preview_payload.get('contentType') or 'image/jpeg'))
                    preview_already_uploaded = True
            except Exception:
                pass
        if preview_already_uploaded:
            _merge_processing_metadata(metadata, 'client_preview_rejected', None)
            mark_step_done(user_id, filename, 'preview', result={
                'source': origin,
                'clientAssetId': client_asset_id,
                **preview_provenance,
            })
            status_updates['preview_status'] = 'done'
            _merge_processing_metadata(metadata, 'client_preview', {
                'source': origin,
                'acceptedAt': _utc_now(),
                'clientAssetId': client_asset_id,
                **preview_provenance,
            })
    if (
        not preview_already_uploaded
        and not had_preview_before
        and not preview_verification_failed
        and not is_video_file(filename)
        and (
            _client_report_needs_server_preview_fallback(report)
            # ipworker/browser report failure inline via clientProcessing.preview's
            # hasData, same as thumbnail above.
            or (isinstance(preview_payload, dict) and preview_payload.get('hasData') is False)
        )
    ):
        source_bytes = _try_get_image_bytes(get_image_bytes)
        if source_bytes is not None:
            status_updates.update(_apply_server_preview_fallback(
                user_id,
                filename,
                metadata,
                source_bytes,
                fallback_for='client_preview_failed',
            ))
        else:
            status_updates['preview_status'] = 'failed'

    map_result = payload.get('map_detection')
    exif_result = payload.get('exif')
    browser_exif_item = next((item for item in report if item.get('step') == 'exif'), {})
    _LOGGER.info(
        'exif gate user=%s file=%s origin=%s authoritative=%s browser_status=%s browser_reason=%s browser_ms=%s server_fallback=%s',
        user_id, filename, origin,
        isinstance(exif_result, dict) and exif_result.get('source') == 'browser_exiftool'
        and exif_result.get('verifiedComplete') is True,
        browser_exif_item.get('status'), browser_exif_item.get('browserExifReason'),
        browser_exif_item.get('browserExifMs'), _client_report_needs_server_exif_fallback(report),
    )
    if isinstance(exif_result, dict) and exif_done_before:
        # Race guard, same as ocr/map_detection/face/ai_vision/thumbnail: the
        # browser's hand-rolled EXIF parser and the server's exiftool-based one
        # (exif_utils.py) are genuinely different implementations and can
        # disagree at the margins (e.g. one finds GPS, the other doesn't), so
        # 'both' mode needs first-result-wins here too, not just for steps
        # with an obviously model-dependent result.
        pass
    elif isinstance(exif_result, dict):
        exif_provenance = _client_source_provenance(exif_result)
        if exif_result.get('source') == 'browser_exiftool' and exif_result.get('verifiedComplete') is True:
            # Authoritative in-browser ExifTool verdict: trust it and never fetch
            # the original (re-running the same ExifTool server-side is identical).
            # Covers data / verified-no-EXIF / unsupported-format / parser-error,
            # all terminal without a download. The server fallback below still runs
            # for clients that could NOT run the browser tool (no such result here).
            status_updates.update(_apply_browser_exiftool_result(
                user_id, filename, metadata, exif_result, client_asset_id,
                apply_geo=map_result is None))
        elif ((origin == 'ipworker' or exif_result.get('hasData') is True)
                and (exif_result.get('error') or exif_result.get('errorCode'))):
            status_updates['exif_status'] = 'failed'
            _merge_processing_metadata(metadata, 'client_exif', {
                'source': origin, 'acceptedAt': _utc_now(), 'clientAssetId': client_asset_id,
                'errorCode': _exif_error_code(exif_result.get('errorCode')),
            })
            if map_result is None and not _step_locked_done(metadata, 'map_detection'):
                status_updates['map_detection_status'] = 'failed'
        elif (origin == 'ipworker' and exif_result.get('hasData') is False
              and exif_result.get('verifiedNoExif') is True and exif_result.get('source') == 'server_metadata'):
            _apply_exif_metadata(metadata, {})
            _merge_processing_metadata(metadata, 'client_exif', {
                'source': origin, 'acceptedAt': _utc_now(), 'clientAssetId': client_asset_id,
                'verifiedNoExif': True, 'hasGps': False,
            })
            status_updates['exif_status'] = 'no_data'
            if map_result is None and not _step_locked_done(metadata, 'map_detection'):
                status_updates['map_detection_status'] = 'no_data'
        elif exif_result.get('hasData') is False:
            source_bytes = _try_get_image_bytes(get_image_bytes)
            if source_bytes is not None:
                status_updates.update(_apply_server_exif_fallback(
                    user_id,
                    filename,
                    metadata,
                    source_bytes,
                    fallback_for='browser_no_data',
                    apply_geo=map_result is None,
                ))
            else:
                status_updates['exif_status'] = 'failed'
        elif exif_result.get('hasData') is True:
            if (origin == 'ipworker'
                    or (origin == 'browser_video_metadata' and exif_result.get('source') == 'browser_video_metadata')):
                from exif_utils import _trim_exif_for_storage, _stringify_exif_value
                exif_data = _trim_exif_for_storage({str(key): _stringify_exif_value(value)
                    for key, value in (exif_result.get('data') or {}).items()})
            else:
                exif_data = _sanitize_client_exif(exif_result.get('data') or {})
            lat = _valid_decimal(exif_result.get('latitude') or exif_data.get('GPS.LatitudeDecimal'), -90.0, 90.0)
            lon = _valid_decimal(exif_result.get('longitude') or exif_data.get('GPS.LongitudeDecimal'), -180.0, 180.0)
            if lat and lon:
                exif_data['GPS.LatitudeDecimal'] = lat
                exif_data['GPS.LongitudeDecimal'] = lon
                metadata['latitude'] = lat
                metadata['longitude'] = lon
            _apply_exif_metadata(metadata, exif_data)
            verified_absent = (origin == 'ipworker' and exif_result.get('source') == 'browser_metadata_packet'
                               and exif_result.get('verifiedNoExif') is True and not lat and not lon)
            _merge_processing_metadata(metadata, 'client_exif', {
                'source': origin,
                'acceptedAt': _utc_now(),
                'hasGps': bool(lat and lon),
                'clientAssetId': client_asset_id,
                'verifiedNoExif': verified_absent,
                **exif_provenance,
            })
            # An explicit geo result is applied below. Do not geocode twice or
            # queue an EXIF-derived status that would overwrite it on batch flush.
            if map_result is None and lat and lon and not _CTX.get('queue_map_on_upload'):
                # Reverse geocode the EXIF GPS coordinates to populate location names
                place = _reverse_geocode_fallback(lat, lon)
                if place:
                    if place.get('address'):
                        metadata['address'] = place['address']
                    metadata['locationCity'] = place.get('city', '')
                    metadata['locationCountry'] = place.get('country', '')
                mark_step_done(user_id, filename, 'map_detection', result={
                    'source': origin,
                    'latitude': lat,
                    'longitude': lon,
                    'clientAssetId': client_asset_id,
                    **exif_provenance,
                })
                status_updates['map_detection_status'] = 'done'
            elif map_result is None and (not lat or not lon):
                mark_step_no_data(user_id, filename, 'map_detection')
                status_updates['map_detection_status'] = 'no_data'
            status_updates['exif_status'] = 'no_data' if verified_absent else 'done'
    elif exif_result is not None:
        status_updates['exif_status'] = 'failed'
    elif _client_report_needs_server_exif_fallback(report):
        source_bytes = _try_get_image_bytes(get_image_bytes)
        if source_bytes is not None:
            status_updates.update(_apply_server_exif_fallback(
                user_id,
                filename,
                metadata,
                source_bytes,
                fallback_for='browser_unsupported',
                apply_geo=map_result is None,
            ))
        else:
            status_updates['exif_status'] = 'failed'

    ocr_result = payload.get('ocr')
    if isinstance(ocr_result, dict) and _step_locked_done(metadata, 'ocr'):
        pass
    elif isinstance(ocr_result, dict):
        ocr_text = _sanitize_client_text(ocr_result.get('text'), 2048)
        if ocr_result.get('error') or ocr_result.get('errorCode'):
            code = ocr_result.get('errorCode')
            # 'ocr_decode_failed' means the image itself couldn't be decoded --
            # deterministic on these bytes, so it's terminal on the first
            # attempt. 'tesserocr_unavailable' (deploy/environment) and
            # 'ocr_engine_failed' (ambiguous libtesseract/thread-state failure,
            # not proven deterministic) keep retrying as 'failed'.
            status_updates['ocr_status'] = 'unrecoverable' if code == 'ocr_decode_failed' else 'failed'
            if not isinstance(code, str) or code not in {'tesserocr_unavailable', 'ocr_decode_failed', 'ocr_engine_failed',
                                                       'ocr_timeout', 'ocr_capacity_exhausted'}:
                code = 'ocr_processing_failed'
            _merge_processing_metadata(metadata, 'client_ocr', {
                'source': origin, 'acceptedAt': _utc_now(),
                'clientAssetId': client_asset_id, 'errorCode': code,
            })
        elif ocr_text:
            metadata['ocrText'] = ocr_text
            status_updates['ocr_status'] = 'done'
            _merge_processing_metadata(metadata, 'client_ocr', {
                'source': origin,
                'acceptedAt': _utc_now(),
                'clientAssetId': client_asset_id,
                'textLength': len(ocr_text),
                'errorCode': '',
            })
        elif ocr_result.get('hasData') is False:
            status_updates['ocr_status'] = 'no_data'
            _merge_processing_metadata(metadata, 'client_ocr', {
                'source': origin, 'acceptedAt': _utc_now(),
                'clientAssetId': client_asset_id, 'textLength': 0, 'errorCode': '',
            })
        else:
            status_updates['ocr_status'] = 'failed'
    elif ocr_result is not None:
        metadata['ocr_status'] = 'failed'

    if map_result is not None and _step_locked_done(metadata, 'map_detection'):
        pass
    elif isinstance(map_result, dict):
        lat = _valid_decimal(map_result.get('latitude'), -90.0, 90.0)
        lon = _valid_decimal(map_result.get('longitude'), -180.0, 180.0)
        geo_error_code = ''
        if map_result.get('error') or map_result.get('errorCode'):
            # An explicit failure is not evidence of absent GPS, even when a
            # partial result also supplies coordinates. Never persist raw errors.
            status_updates['map_detection_status'] = 'failed'
            geo_error_code = 'geo_processing_failed'
        elif (lat and lon and np.isfinite(float(lat)) and np.isfinite(float(lon))
                and not any(isinstance(map_result.get(key), bool) for key in ('latitude', 'longitude'))):
            metadata['latitude'] = lat
            metadata['longitude'] = lon
            metadata['address'] = _sanitize_client_text(map_result.get('address'), 512)
            metadata['locationCity'] = _sanitize_client_text(map_result.get('city'), 256)
            metadata['locationRegion'] = _sanitize_client_text(map_result.get('region'), 256)
            metadata['locationCountry'] = _sanitize_client_text(map_result.get('country'), 256)
            # The browser's reverse-geocode call is a single best-effort request to a
            # public third-party API (rate-limited, no SLA); when it fails or comes
            # back without a city/country, fall back to the server-side geocoder
            # (which has its own provider config/retries) so location search doesn't
            # silently lose coverage whenever the client-side call has a bad day.
            if not metadata['locationCity'] and not metadata['locationCountry']:
                place = _reverse_geocode_fallback(lat, lon)
                if place:
                    if place.get('address'):
                        metadata['address'] = place['address']
                    metadata['locationCity'] = place.get('city', '')
                    metadata['locationRegion'] = place.get('region', '')
                    metadata['locationCountry'] = place.get('country', '')
            status_updates['map_detection_status'] = 'done'
        elif (map_result.get('hasData') is False
                and all(map_result.get(key) is None or map_result.get(key) == '' for key in ('latitude', 'longitude'))):
            status_updates['map_detection_status'] = 'no_data'
        else:
            status_updates['map_detection_status'] = 'failed'
            geo_error_code = 'geo_invalid_result'
        _merge_processing_metadata(metadata, 'client_map_detection', {
            'source': origin,
            'acceptedAt': _utc_now(),
            'clientAssetId': client_asset_id,
            'errorCode': geo_error_code,
            **_client_source_provenance(map_result),
        })
    elif map_result is not None:
        status_updates['map_detection_status'] = 'failed'
        _merge_processing_metadata(metadata, 'client_map_detection', {
            'source': origin, 'acceptedAt': _utc_now(),
            'clientAssetId': client_asset_id, 'errorCode': 'geo_invalid_result',
        })

    face_result = payload.get('face')
    face_result_version = str(face_result.get('modelTaxonomyVersion') or '').strip() if isinstance(face_result, dict) else ''
    face_reembed_new_version = False
    if face_result_version:
        prior_processing_peek = _safe_json_load(metadata.get('processing_metadata'))
        prior_client_face_peek = prior_processing_peek.get('client_face') if isinstance(prior_processing_peek, dict) else None
        stored_face_version = str(prior_client_face_peek.get('modelTaxonomyVersion') or '').strip() if isinstance(prior_client_face_peek, dict) else ''
        # A genuine re-embed under a different model (e.g. the stale-embedding-
        # version sweep/poll re-offering an already-'done' photo) must be
        # allowed to overwrite even though _step_locked_done sees 'done' --
        # unlike the forced-backfill path, that re-offer never resets
        # face_status away from 'done' first (see _ipwork_sweep_eligible_steps/
        # _browser_processing_pending_item in app.py), so without this check
        # the first-result-wins guard below silently discarded every re-embed:
        # real inference ran, but the stored embedding/version never changed,
        # and the photo stayed flagged stale forever.
        face_reembed_new_version = face_result_version != stored_face_version
    if isinstance(face_result, dict) and _step_locked_done(metadata, 'face') and not face_reembed_new_version:
        pass
    elif isinstance(face_result, dict):
        # Set by _enqueue_processing_steps at queue time (force=True) and
        # untouched since -- nothing above this point writes the 'face' key of
        # processing_metadata. Distinguishes an explicit forced re-run (Tools >
        # Backfill all photos) from ordinary/opportunistic re-processing, so
        # only the former is allowed to clean up rows the new pass superseded.
        prior_processing = _safe_json_load(metadata.get('processing_metadata'))
        prior_face_meta = prior_processing.get('face') if isinstance(prior_processing, dict) else None
        face_was_forced = isinstance(prior_face_meta, dict) and bool(prior_face_meta.get('forced'))
        prior_faces = _safe_json_load(metadata.get('faces'), [])
        prior_faces = [f for f in prior_faces if isinstance(f, dict)] if isinstance(prior_faces, list) else []
        faces = face_result.get('faces')
        face_count = len(faces) if isinstance(faces, list) else 0
        reported_raw_face_count = _bounded_face_count(
            face_result.get('rawFaceCount', face_result.get('detectedFaceCount', face_count)), face_count)
        face_diagnostics = _bounded_face_diagnostics(face_result.get('faceDiagnostics'))
        face_deferred_reason = str(face_result.get('deferredReason') or '').strip().lower()
        face_failure_stage = str(face_result.get('faceFailureStage') or '').strip().lower()
        if not isinstance(faces, list):
            faces = []
            face_failure_stage = face_failure_stage or 'postprocessing_failed'
        if face_result.get('faceModelReady') is False and not face_failure_stage:
            face_failure_stage = 'detection_failed'
        face_background_throttled = face_deferred_reason == 'background_throttled' or face_report_background_throttled
        face_model_provenance = _client_model_provenance(face_result)
        faces_with_embeddings = []
        # The frontend can report a face as fully successful (status='done', its
        # own embedding validated) and this backend-side re-validation still drops
        # it to no_data with zero visibility into why (observed 2026-08-01: a
        # batch where every one of the 7 affected photos' client report showed
        # status/reason 'done' with a real confidence/bbox, yet stored_face_ids
        # ended up empty). Capture *why* the first rejection happened so the next
        # occurrence is diagnosable from stored data instead of a guess.
        face_reject_diagnostic = None
        backend_quality_rejected = 0
        backend_invalid = 0
        if isinstance(faces, list):
            for face in faces:
                if not isinstance(face, dict):
                    backend_invalid += 1
                    if face_reject_diagnostic is None:
                        face_reject_diagnostic = f'not_a_dict: type={type(face).__name__}'
                    continue
                if not _client_face_passes_quality_gate(face):
                    backend_quality_rejected += 1
                    if face_reject_diagnostic is None:
                        bbox = _normalize_face_bbox(face)
                        try:
                            conf = float(face.get('confidence', 0.0) or 0.0)
                        except Exception:
                            conf = 0.0
                        face_reject_diagnostic = (
                            f'quality_gate_rejected: confidence={conf}_bbox={bbox}_'
                            f'imageWidth={face.get("imageWidth")}_imageHeight={face.get("imageHeight")}'
                        )
                    continue
                embedding = face.get('embedding', [])
                if (isinstance(embedding, list) and embedding
                    and all(isinstance(v, (int, float)) and not isinstance(v, bool) and np.isfinite(v) for v in embedding)
                    and any(v != 0 for v in embedding)):
                    face_payload = dict(face)
                    for key in ('model', 'modelVersion', 'modelTaxonomyVersion', 'runtime'):
                        if face_model_provenance.get(key) and not face_payload.get(key):
                            face_payload[key] = face_model_provenance[key]
                    if face_payload.get('modelTaxonomyVersion') and not face_payload.get('embeddingVersion'):
                        face_payload['embeddingVersion'] = face_payload['modelTaxonomyVersion']
                    faces_with_embeddings.append(face_payload)
                else:
                    backend_invalid += 1
                    if face_reject_diagnostic is None:
                        is_list = isinstance(embedding, list)
                        face_reject_diagnostic = (
                            f'embedding_invalid: type={type(embedding).__name__}_isList={is_list}_'
                            f'length={len(embedding) if is_list else None}'
                        )
        if isinstance(faces, list):
            face_diagnostics.update(backendQualityRejectedCount=_bounded_face_count(backend_quality_rejected),
                                    backendInvalidCount=_bounded_face_count(backend_invalid),
                                    backendAcceptedCount=_bounded_face_count(len(faces_with_embeddings)))
            # Detected-but-lost candidates (including quality-only rejections)
            # are not a genuine zero and are not a complete replacement set.
            incomplete_candidates = (
                reported_raw_face_count > len(faces_with_embeddings)
                or face_count > len(faces_with_embeddings)
                or _bounded_face_count(face_result.get('filteredFaceCount')) > 0
                or face_diagnostics.get('failureCount', 0) > 0
                or face_diagnostics.get('qualityRejectedCount', 0) > 0
                or bool(face_result.get('filteredReason'))
            )
            if incomplete_candidates and not face_failure_stage:
                quality_only = not backend_invalid and not face_diagnostics.get('failureCount', 0) and (
                    str(face_result.get('filteredReason') or '') in {
                        'quality_filter_rejected', 'alignment_transform_rejected', 'invalid_detection_boxes',
                        # A candidate MediaPipe found no face mesh in is a
                        # non-face/quality rejection, not a processing error --
                        # mirrors ipwork_face.py's quality-class reject() for
                        # the same reason so browser reports agree with ipworker.
                        'landmark_detection_failed',
                    } or (backend_quality_rejected > 0 and reported_raw_face_count <= face_count
                          and not _bounded_face_count(face_result.get('filteredFaceCount'))))
                face_failure_stage = 'quality_filter_rejected' if quality_only else 'postprocessing_failed'
            # A forced backfill's reconcile step (_store_client_face_entities,
            # force_reconcile=True) deletes any previously-stored face for this
            # photo that this pass didn't re-detect -- correct when detection
            # genuinely ran and found nothing (or found a different set), but
            # not when it didn't really run at all: throttled, deferred for a
            # not-yet-ready model, or a real failure (e.g. an ipworker step
            # crashing -- see ipwork_face.py's/​_run_ipwork_steps' failure
            # shapes). Without this, one bad pass during Tools > Backfill could
            # silently wipe out previously-detected/curated faces for a photo
            # that the detector never actually got to examine this time.
            detection_genuinely_ran = not (
                face_background_throttled
                or face_deferred_reason
                or face_failure_stage
                or incomplete_candidates
                or face_result.get('faceModelReady') is False
            )
            # A pass is only worth *retrying* when it was cut short by a
            # genuinely transient condition (throttled, model not warm yet,
            # inference timeout). A pass that ran the models and merely
            # filtered some candidates (e.g. a YOLO false positive MediaPipe
            # rejected) is complete for what the image contains -- retrying is
            # deterministic waste. Used below so a photo that embedded >=1 real
            # face isn't buried as 'failed' by a losing secondary candidate.
            transient_incomplete = bool(
                face_background_throttled
                or face_deferred_reason == 'inference_timeout'
                or face_failure_stage in _TRANSIENT_FACE_FAILURE_STAGES
                or face_result.get('faceModelReady') is False
            )
            # Empty failures have nothing to publish and must not acquire a
            # filename-write lease or enumerate old rows just to preserve them.
            with processing_diagnostics.apply_phase(user_id, filename, 'face_persistence'):
                stored_face_ids = _store_client_face_entities(
                    user_id, filename, faces_with_embeddings,
                    force_reconcile=face_was_forced and detection_genuinely_ran,
                ) if faces_with_embeddings or detection_genuinely_ran else []
            if stored_face_ids:
                rotation = int(metadata.get('rotation', 0) or 0) % 360
                from ipwork_image import crop_preview
                preview = crop_preview(user_id, filename, metadata) if origin == 'ipworker' else None
                # The immutable callable outlives inference's image/context.
                crop_bytes = preview if preview is not None else get_image_bytes
                _start_face_crop_warming(user_id, filename, list(stored_face_ids), crop_bytes, rotation)
            if faces_with_embeddings:
                faces_for_metadata = [{k: v for k, v in f.items() if k != 'embedding'} for f in faces_with_embeddings]
                if not detection_genuinely_ran:
                    matches = _match_faces_by_iou(
                        [_normalize_face_bbox(f) for f in faces_for_metadata],
                        [_normalize_face_bbox(f) for f in prior_faces])
                    for new_idx, old_idx in matches.items():
                        faces_for_metadata[new_idx] = {**prior_faces[old_idx], **faces_for_metadata[new_idx]}
                    matched_indices = set(matches.values())
                    faces_for_metadata.extend(f for i, f in enumerate(prior_faces) if i not in matched_indices)
                metadata['faces'] = json.dumps(faces_for_metadata, ensure_ascii=False, separators=(',', ':'))
                status_updates['faceCount'] = max(len(faces_for_metadata), _bounded_face_count(metadata.get('faceCount'))) if not detection_genuinely_ran else len(faces_with_embeddings)
                # >=1 real face was embedded, so the step met its primary
                # purpose. A secondary candidate that failed postprocessing or
                # was quality-rejected is a partial loss, not a photo-level
                # 'failed' (that previously dragged a photo with a perfectly
                # good stored face to 'failed' whenever one extra YOLO box
                # didn't pan out). Only a genuinely transient shortfall stays
                # retryable ('pending'); the partial-failure detail is still
                # recorded in client_face below for diagnosis.
                if detection_genuinely_ran or not transient_incomplete:
                    status_updates['face_status'] = 'done'
                else:
                    status_updates['face_status'] = 'pending'
            elif face_background_throttled:
                status_updates['face_status'] = 'pending'
            elif face_deferred_reason == 'inference_timeout' or face_failure_stage in _TRANSIENT_FACE_FAILURE_STAGES:
                # The detector/embedder model was not ready in time (cold-cache load
                # timeout, model still downloading) — a transient condition, not a
                # real failure. Leave the step retryable ('pending') so it re-runs
                # once the models are warm, instead of a hard 'failed' that forces
                # the user to manually re-run face detection. Mirrors the
                # background-throttled handling above.
                status_updates['face_status'] = 'pending'
            elif face_failure_stage == 'quality_filter_rejected' and not prior_faces:
                # Candidates were detected but none were a confirmable/usable
                # face (e.g. YOLO boxes MediaPipe found no landmarks in, or
                # alignment/geometry rejections) -- and there are no prior
                # faces to contradict it. That is honestly "we looked and found
                # no usable face" == no_data, not a retryable-looking 'failed'
                # that conflates it with real embed/landmark crashes. When
                # prior curated faces DO exist we fall through to the
                # preserve-and-flag 'failed' path below instead of claiming the
                # photo has no faces. Genuine runtime failures
                # (postprocessing_failed) also still fall through to 'failed'.
                if fenced_derivatives:
                    # This terminal empty result still needs an attempt-bound
                    # lookup for the source receipt. The init-time empty lookup
                    # cannot prove what this processing generation examined.
                    _store_client_face_entities(user_id, filename, [], force_reconcile=False)
                metadata['faces'] = '[]'
                status_updates['faceCount'] = 0
                status_updates['face_status'] = 'no_data'
            elif face_failure_stage == 'image_undecodable':
                # Deterministic on these bytes (ipwork_face.py's own decode
                # step raised) -- terminal on the first attempt, not retried.
                status_updates['face_status'] = 'unrecoverable'
            elif face_failure_stage:
                status_updates['face_status'] = 'failed'
            elif not detection_genuinely_ran:
                status_updates['face_status'] = 'failed'
            else:
                metadata['faces'] = '[]'
                status_updates['faceCount'] = 0
                status_updates['face_status'] = 'no_data'
            if 'faceCount' not in status_updates and 'faceCount' not in metadata:
                status_updates['faceCount'] = len(prior_faces)
            _merge_processing_metadata(metadata, 'client_face', {
                'source': origin,
                'acceptedAt': _utc_now(),
                'clientAssetId': client_asset_id,
                'faceCount': len(faces_with_embeddings),
                'hasData': bool(faces_with_embeddings),
                'embeddingsReady': bool(faces_with_embeddings),
                'faceModelReady': bool(face_result.get('faceModelReady')) or bool(faces) or reported_raw_face_count > 0,
                'embeddingMissing': (bool(faces) or reported_raw_face_count > 0) and not bool(faces_with_embeddings),
                'storedFaceIds': stored_face_ids,
                'rawFaceCount': reported_raw_face_count,
                **{key: _bounded_face_count(face_result[key]) for key in ('detectedFaceCount', 'candidateFaceCount', 'filteredFaceCount') if key in face_result},
                **({'filteredReason': _sanitize_client_text(face_result.get('filteredReason'), 100)} if face_result.get('filteredReason') else {}),
                **({'faceDiagnostics': face_diagnostics} if face_diagnostics else {}),
                **({'noDetectionReason': _sanitize_client_text(face_result.get('noDetectionReason'), 100)} if face_result.get('noDetectionReason') else {}),
                **({'debugStages': [_sanitize_client_text(v, 64) for v in face_result['debugStages'][:16] if isinstance(v, str)]} if isinstance(face_result.get('debugStages'), list) else {}),
                **({'deferredReason': 'background_throttled'} if face_background_throttled else ({'deferredReason': face_deferred_reason} if face_deferred_reason else {})),
                **({'faceFailureStage': face_failure_stage[:100]} if face_failure_stage else {}),
                **({'faceFailureDetail': _sanitize_client_text(face_result.get('faceFailureDetail'), 512)} if face_result.get('faceFailureDetail') is not None else {}),
                **({'backendRejectDiagnostic': _sanitize_client_text(face_reject_diagnostic, 512)} if face_reject_diagnostic else {}),
                **_client_source_provenance(face_result),
                **_client_model_provenance(face_result),
            })
    elif face_result is not None:
        status_updates['face_status'] = 'failed'

    if str(status_updates.get('face_status') or '').strip().lower() in {'done', 'no_data', 'failed', 'unsupported', 'unrecoverable'}:
        metadata['processing_lease_owner'] = ''
        metadata['processing_lease'] = ''
        metadata['processing_lease_expires_at'] = ''

    ai_result = payload.get('ai_vision')
    if isinstance(ai_result, dict) and _step_locked_done(metadata, 'ai_vision'):
        pass
    elif isinstance(ai_result, dict):
        ai_source_provenance = _client_source_provenance(ai_result)
        ai_model_provenance = _client_model_provenance(ai_result)
        model_ready = (
            ai_model_provenance.get('modelAvailability') in {'available', 'cached', 'downloaded'}
            and ai_model_provenance.get('modelVersion')
            and ai_model_provenance.get('modelTaxonomyVersion')
            and ai_model_provenance.get('runtime')
        )
        local_vision_fallback = _is_local_vision_fallback_provenance(ai_model_provenance)
        if (ai_result.get('hasData') is False or local_vision_fallback) and model_ready:
            _clear_previous_local_vision_fallback_metadata(metadata)
            mark_step_no_data(user_id, filename, 'ai_vision')
            status_updates['ai_vision_status'] = 'no_data'
            _merge_processing_metadata(metadata, 'client_ai_vision', {
                'source': origin,
                'acceptedAt': _utc_now(),
                'hasData': False,
                'clientAssetId': client_asset_id,
                **({'rejectedReason': 'local_vision_fallback_non_authoritative'} if local_vision_fallback else {}),
                **ai_source_provenance,
                **ai_model_provenance,
            })
        elif ai_result.get('hasData') is True and model_ready:
            tags = [tag for tag in _normalize_tag_list(ai_result.get('tags')) if not is_sensitive_auto_tag_label(tag)]
            objects = [tag for tag in _normalize_tag_list(ai_result.get('objects') or tags) if not is_sensitive_auto_tag_label(tag)]
            caption = _sanitize_client_text(ai_result.get('caption'), 512)
            ocr_text = _sanitize_client_text(ai_result.get('ocrText'), 2048)
            predictions = _sanitize_client_predictions(ai_result.get('predictions'))
            person_label = [
                tag for tag in _normalize_tag_list([ai_result.get('aiPersonLabel')], limit=1)
                if not is_sensitive_auto_tag_label(tag)
            ]
            try:
                person_score = float(ai_result.get('aiPersonScore') or 0)
            except Exception:
                person_score = 0
            person_score = round(max(0, min(person_score, 1)), 4)
            curated_tags = _build_curated_ai_tag_payload(
                _parse_json_list(metadata.get('tags', '[]')),
                tags,
                objects,
                predictions,
                person_label,
                person_score,
                ai_source_provenance,
                ai_model_provenance,
                client_asset_id,
            )
            metadata['tags'] = _json_compact(curated_tags.get('tags', []))
            metadata['subjectTags'] = _json_compact(curated_tags.get('subjectTags', []))
            metadata['backgroundTags'] = _json_compact(curated_tags.get('backgroundTags', []))
            metadata['weakTags'] = _json_compact(curated_tags.get('weakTags', []))
            metadata['tagBuckets'] = _json_compact(curated_tags.get('tagBuckets', {}))
            metadata['tagMetadata'] = _json_compact(curated_tags.get('tagMetadata', []))
            bucket_payload = curated_tags.get('tagBuckets') if isinstance(curated_tags.get('tagBuckets'), dict) else {}
            object_bucket_tags = bucket_payload.get('object', [])
            person_bucket_tags = bucket_payload.get('person', [])
            if not isinstance(object_bucket_tags, list):
                object_bucket_tags = []
            if not isinstance(person_bucket_tags, list):
                person_bucket_tags = []
            metadata['objects'] = _json_compact(normalize_tags(object_bucket_tags + person_bucket_tags))
            if caption:
                metadata['caption'] = caption
            if ocr_text:
                metadata['ocrText'] = ocr_text
            if person_label:
                metadata['aiPersonLabel'] = person_label[0]
                metadata['aiPersonScore'] = person_score
                metadata['aiPersonCandidate'] = bool(ai_result.get('aiPersonCandidate')) and person_score >= PERSON_SCORE_THRESHOLD
            image_embedding = _sanitize_client_image_embedding(ai_result.get('imageEmbedding'))
            if image_embedding:
                metadata['photoEmbedding'] = _json_compact(image_embedding)
                metadata['photoEmbeddingVersion'] = PHOTO_EMBEDDING_MODEL_VERSION
                metadata['photoEmbeddingDimension'] = len(image_embedding)
            mark_step_done(user_id, filename, 'ai_vision', result={
                'source': origin,
                'tags': tags,
                'ocrText': ocr_text,
                'clientAssetId': client_asset_id,
                **ai_source_provenance,
                **ai_model_provenance,
            })
            status_updates['ai_vision_status'] = 'done'
            _merge_processing_metadata(metadata, 'client_ai_vision', {
                'source': origin,
                'acceptedAt': _utc_now(),
                'tags': tags,
                'objects': objects,
                'predictions': predictions,
                'tagQuality': {
                    'storedTagCount': len(curated_tags.get('tags', [])),
                    'subjectTagCount': len(curated_tags.get('subjectTags', [])),
                    'backgroundTagCount': len(curated_tags.get('backgroundTags', [])),
                    'weakTagCount': len(curated_tags.get('weakTags', [])),
                    'maxStoredTags': MAX_TAGS_STORED,
                },
                'hasPersonCandidate': bool(metadata.get('aiPersonCandidate')),
                'clientAssetId': client_asset_id,
                **ai_source_provenance,
                **ai_model_provenance,
            })
        elif ai_result is not None:
            # Was previously a silent no-op on ai_vision_status: neither
            # "hasData is False" nor "hasData is True" was paired with
            # model_ready, so this branch wrote only a diagnostic breadcrumb
            # and left the step stuck at whatever it was before (e.g.
            # 'running' from a lease claim) forever. Genuinely reachable --
            # every one of ipwork_vision.py's own failure paths (CLIP model
            # unavailable, vocabulary missing, embedding failed, an unhandled
            # exception via _run_ipwork_steps) omits modelAvailability/
            # modelVersion/modelTaxonomyVersion/runtime entirely, so
            # model_ready is always False for them, same as a browser
            # payload with genuinely invalid/missing provenance. 'failed'
            # (not 'no_data') so it's retryable and visible on the Tools page
            # instead of looking like a confirmed "nothing to see here".
            _merge_processing_metadata(metadata, 'client_ai_vision_rejected', {
                'source': origin,
                'rejectedAt': _utc_now(),
                'reason': 'invalid_or_missing_model_provenance',
                'clientAssetId': client_asset_id,
                **ai_source_provenance,
                **ai_model_provenance,
            })
            # 'image_undecodable' means the image itself couldn't be decoded --
            # deterministic on these bytes, terminal on the first attempt.
            # Every other path here (model/vocabulary unavailable, embedding
            # produced nothing usable, an unhandled exception) stays 'failed'
            # and retryable -- none of those are proven deterministic on the
            # file's data.
            status_updates['ai_vision_status'] = (
                'unrecoverable' if ai_result.get('error') == 'image_undecodable' else 'failed')

    derivatives_only = bool(payload) and not report and set(payload) <= {'preview', 'thumbnail'} and all(
        isinstance(value, dict) and value.get('alreadyUploaded') is True for value in payload.values())
    if not derivatives_only:
        with processing_diagnostics.apply_phase(user_id, filename, 'semantic_refresh'):
            _refresh_semantic_fields(filename, metadata)
            if not include_semantic_embedding:
                # Browser uploads already supply a real CLIP image vector when
                # vision succeeds. EXIF/derivative-only reports do not persist
                # a redundant text vector; search computes it on demand when
                # no image vector exists. Keep the refresh call itself stable
                # for instrumentation and existing extension hooks.
                for field in ('semanticEmbedding', 'semanticEmbeddingVersion', 'semanticTextDigest'):
                    metadata.pop(field, None)

    if status_updates:
        metadata.update(status_updates)
    metadata['processing_complete'] = _photo_processing_complete(metadata)
    with processing_diagnostics.apply_phase(user_id, filename, 'embedding_write'):
        _extract_and_store_embeddings(user_id, filename, metadata)
    # The worker commits this aggregate together with collected step statuses
    # and lease release. Legacy/direct callers retain their existing upsert:
    # immediate mark_step_* calls may already have invalidated their ETag.
    if not persist_result:
        return
    metadata_table_client.upsert_entity(metadata)
    # An eager refresh here would rescan the user's whole library on every
    # single photo. Just mark both search indexes stale for this one filename;
    # their lazy get_user_*_index paths rebuild on demand, incrementally
    # merging just the dirty filenames instead of re-embedding everything.
    touch_user_search_indexes_state(user_id, filenames=filename)


def _unstick_claimed_steps_still_running(
    user_id: str, filename: str, claimed_steps: Optional[List[str]], error: str,
) -> None:
    """Safety net for a crashed processing attempt.

    _apply_client_processing_results persists per-step status via ONE final
    upsert at the end of that function; if anything raises before reaching
    it, every step claim_processing_lease marked 'running' for this call is
    left wedged there forever -- release_processing_lease (called from the
    caller's own except/finally) only clears lease ownership fields, never
    resets step statuses. Nothing else ever revisits a 'running' step whose
    lease is already released, so without this it never retries (confirmed
    live 2026-09-14: 3 uploads stuck 'running' on every step for 2+ days,
    with real exif/ai_vision/geocode data already computed and written via
    mark_step_done's own immediate upserts, but the status fields themselves
    never resolved). Re-reads fresh so this doesn't clobber any such
    immediate writes the crashed attempt already made for other steps.
    """
    metadata_table_client = _CTX.get('metadata_table_client')
    if metadata_table_client is None:
        return
    try:
        entity = metadata_table_client.get_entity(partition_key=user_id, row_key=filename)
    except Exception:
        return
    if str(entity.get('processing_state') or '').strip().lower() == 'deleted':
        return
    steps = claimed_steps if claimed_steps is not None else list(BROWSER_PROCESSING_STEPS)
    changed = False
    for step in steps:
        if step not in BROWSER_PROCESSING_STEPS:
            continue
        field = f'{step}_status'
        if str(entity.get(field) or '').strip().lower() == 'running':
            entity[field] = 'failed'
            changed = True
    if not changed:
        return
    entity['last_error'] = f'processing_failed_before_status_commit: {error}'[:1000]
    entity['processing_lease_owner'] = ''
    entity['processing_lease'] = ''
    entity['processing_lease_expires_at'] = ''
    entity['last_processing_update'] = datetime.now(timezone.utc).isoformat()
    try:
        metadata_table_client.upsert_entity(entity)
    except Exception:
        pass


_EXIF_RESULT_FIELDS = (
    'exifData', 'exifCount', 'latitude', 'longitude', 'address', 'locationCity',
    'locationRegion', 'locationCountry', 'semanticText', 'semanticLayers',
)


from wave_policy import source_change

@source_change
def apply_client_processing_results_for_file(
    user_id: str,
    filename: str,
    *,
    client_processing: Optional[Dict] = None,
    client_processing_report: Optional[List[Dict]] = None,
    client_asset_id: str = '',
    thumbnail_already_uploaded: bool = False,
    origin: str = 'browser',
    claimed_steps: Optional[List[str]] = None,
    lease_owner: Optional[str] = None,
    expected_processing_revision: Optional[str] = None,
    expected_processing_fence: Optional[str] = None,
    initial_entity: Optional[Dict] = None,
) -> Dict:
    """Validate and apply late processing results to an existing asset.

    `initial_entity`: the row exactly as the caller last wrote it, with that write's ETag (see
    ``row_after_write``). Used in place of the opening read; the result commit is conditional on that
    ETag, so a change made by anyone else in between fails it and the commit re-reads, as it always did.

    `origin` identifies who computed these results ('browser' or 'ipworker')
    and is stamped into each step's provenance; it does not change which
    fields get written.

    `claimed_steps`: the steps this specific call was actually responsible
    for (e.g. a thumbnail-only kickoff pass). Steps outside that set are left
    untouched even if this report doesn't mention them -- see
    _apply_client_report_statuses. None means "assume a full sweep", the
    historical behavior, for callers that don't track scoping.
    """
    _require_context()
    metadata_table_client = _CTX['metadata_table_client']
    if (initial_entity is not None and getattr(initial_entity, 'metadata', {}).get('etag')
            and initial_entity.get('PartitionKey') == user_id and initial_entity.get('RowKey') == filename):
        # Same object kind a read returns: this function mutates it.
        metadata = copy.deepcopy(initial_entity)
    else:
        metadata = timed_call('metadata_read', metadata_table_client.get_entity, partition_key=user_id, row_key=filename)
    if str(metadata.get('processing_state') or '').strip().lower() == 'deleted':
        raise RuntimeError('Photo has been deleted.')
    from processing_completion import check_revision, StaleProcessingResult
    check_revision(metadata, expected_processing_revision)
    if expected_processing_fence is not None and (
            not expected_processing_revision or not expected_processing_fence
            or metadata.get('processingFence') != expected_processing_fence):
        raise StaleProcessingResult('Processing artifact attempt token changed or missing.')
    if expected_processing_revision is not None:
        from processing_completion import StaleProcessingResult
        if not lease_owner or _metadata_lease_owner(metadata) != lease_owner or _processing_is_expired(metadata):
            raise StaleProcessingResult('Processing result lease is no longer owned.')
    from processing_fence import ResultFence, result_fence, immutable_artifact_checks
    from processing_completion import completion_capture_enabled
    artifact_fence = None
    if expected_processing_revision is not None and completion_capture_enabled():
        if not expected_processing_fence or metadata.get('processingFence') != expected_processing_fence:
            raise StaleProcessingResult('Processing artifact attempt token changed or missing.')
        artifact_fence = ResultFence(metadata_table_client, user_id, filename,
            expected_processing_revision, expected_processing_fence, lease_owner,
            str(metadata.get('anonymousImageId') or ''),
            generation=str(metadata.get('processingGeneration') or ''))
    consolidated = origin == 'ipworker' or expected_processing_revision is not None
    browser_consolidated = origin.startswith('browser') and not consolidated
    baseline = metadata
    if consolidated:
        if lease_owner is None:
            lease_owner = _metadata_lease_owner(baseline)
        _check_result_lease(baseline, lease_owner)
        metadata = dict(baseline)
    elif browser_consolidated:
        # The browser commit diffs the result against the baseline, so the
        # baseline must stay untouched while the result is edited; otherwise
        # the diff is empty and a lost write race drops the browser results.
        baseline = copy.deepcopy(metadata)
    # Anonymized photos are stored under the anonymous UUID; resolve it from the
    # metadata row we just loaded so the byte read hits the real blob.
    source_blob = str(metadata.get('anonymousImageId') or '').strip() or filename
    # Most upload reports need no server-side fallback at all, so don't pay for
    # a download unless _apply_client_processing_results actually reaches a
    # fallback path (EXIF or thumbnail) that needs the bytes.
    image_bytes_cache: List[bytes] = []
    from ipwork_image import original_input
    # Resolve against the fresh apply row before handing the getter to any
    # background crop thread; that thread does not inherit the job context.
    reusable_original = original_input(user_id, filename, metadata) if consolidated else None

    def get_image_bytes() -> bytes:
        if is_video_file(filename):
            raise ValueError('Video processing is browser-only')
        if not image_bytes_cache:
            purpose = ('face_cover' if processing_diagnostics.media_download_context().get('purpose') == 'face_cover'
                       else 'result_fallback')
            with processing_diagnostics.media_download_scope(purpose, user=user_id, filename=filename):
                if reusable_original is not None:
                    image_bytes_cache.append(reusable_original)
                    processing_diagnostics.emit('media_reuse', **processing_diagnostics.media_download_context(),
                        role='vision', source='image', bytes=len(reusable_original))
                else:
                    image_bytes_cache.append(download_media_bytes('image', source_blob))
        return image_bytes_cache[0]

    exif_baseline = {key: metadata.get(key) for key in _EXIF_RESULT_FIELDS}
    batch = []
    apply_completed = False
    if artifact_fence:
        metadata['artifactReceipt'] = ''
    try:
        # Worker and browser aggregate commits own the final status flush.
        # Other legacy callers retain the separate on-exit flush; browser
        # exceptions explicitly preserve partial statuses below.
        with result_fence(artifact_fence), batched_processing_status_updates(
                user_id, filename, flush=not (consolidated or browser_consolidated)) as batch:
            options = {'persist_result': False} if (consolidated or browser_consolidated) else {}
            if browser_consolidated:
                options['include_semantic_embedding'] = False
            _apply_client_processing_results(
                user_id,
                filename,
                metadata,
                get_image_bytes,
                client_processing,
                client_processing_report,
                client_asset_id,
                thumbnail_already_uploaded=thumbnail_already_uploaded,
                origin=origin,
                claimed_steps=claimed_steps,
                **options,
            )
            apply_completed = True
            if artifact_fence and _CTX.get('source_artifact_receipt_capture'):
                from processing_artifacts import promote_prepared
                with immutable_artifact_checks(artifact_fence):
                    with processing_diagnostics.apply_phase(user_id, filename, 'derivative_promotion'):
                        promote_prepared(sys.modules[__name__], metadata)
                    candidate = dict(metadata)
                    _apply_processing_status_updates(candidate, batch)
                    with processing_diagnostics.apply_phase(user_id, filename, 'artifact_capture'):
                        receipt = _CTX['source_artifact_receipt_capture'](user_id, candidate)
                    if receipt:
                        # Normalize the video contract and invalid old intents
                        # under the same final source check and metadata CAS.
                        for key in ('faceCount', 'processingCompletionOutbox'):
                            if key in candidate:
                                metadata[key] = candidate[key]
                        metadata['artifactReceipt'] = json.dumps(receipt, sort_keys=True, separators=(',', ':'))
    except Exception as exc:
        if consolidated:
            partial_updates = batch
            if artifact_fence and not apply_completed:
                # Aggregate result fields were not completed. Do not publish
                # done statuses without their corresponding output fields.
                incomplete = set(claimed_steps if claimed_steps is not None else BROWSER_PROCESSING_STEPS)
                partial_updates = [update for update in batch if update['step'] not in incomplete]
            try:
                timed_call('persistence', _commit_worker_processing_results,
                           user_id, filename, baseline, metadata if apply_completed else dict(baseline), partial_updates, lease_owner,
                           failed_steps=claimed_steps, error=str(exc),
                           require_unexpired=expected_processing_revision is not None)
            except Exception:
                _LOGGER.warning('Worker partial-status commit failed')
        elif browser_consolidated:
            if batch:
                # Preserve terminal statuses already produced before a later
                # browser step failed, matching the former on-exit batch flush.
                timed_call('persistence', _flush_processing_status_batch,
                           user_id, filename, batch)
            _unstick_claimed_steps_still_running(user_id, filename, claimed_steps, str(exc))
        else:
            _unstick_claimed_steps_still_running(user_id, filename, claimed_steps, str(exc))
        raise
    if consolidated:
        result = timed_call('persistence', _commit_worker_processing_results,
                            user_id, filename, baseline, metadata, batch, lease_owner,
                            require_unexpired=expected_processing_revision is not None)
    elif browser_consolidated:
        result = timed_call('persistence', _commit_browser_processing_results,
                            user_id, filename, baseline, metadata, batch)
    else:
        exif_updates = {key: metadata.get(key) for key in _EXIF_RESULT_FIELDS
                        if metadata.get(key) != exif_baseline[key]}
        timed_call('persistence', refresh_metadata_entity, user_id, filename, {
            **exif_updates,
            'processing_lease_owner': '',
            'processing_lease': '',
            'processing_lease_expires_at': '',
        })
        result = metadata
    _pair_live_photo_after_exif(user_id, filename, exif_baseline['exifData'], result)
    return result


def _pair_live_photo_after_exif(user_id, filename, exif_before, row):
    """A Live Photo's still whose EXIF was just read. When it finalized after its clip, before its EXIF was read
    (always so when processing runs in the worker), only the exact name and modified time could pair it; Apple's
    content identifier can now. Only the first read showing the identifier looks; never fails the result."""
    def content_id(raw):
        exif = _safe_json_load(raw)
        return exif.get('ContentIdentifier') if isinstance(exif, dict) else None

    hook = LIVE_PHOTO_EXIF_HOOK
    if hook is None or not isinstance(row, dict) or not content_id(row.get('exifData')) or content_id(exif_before):
        return
    try:
        hook(user_id, filename, row)
    except Exception:
        _LOGGER.warning('Live Photo pairing after EXIF failed for %s', filename, exc_info=True)


def qualify_completed_processing(user_id, filename, lease):
    """Retry artifact capture/delivery for terminal results without rerunning models."""
    from processing_fence import ResultFence, result_fence, immutable_artifact_checks
    from processing_completion import check_revision, StaleProcessingResult
    current = _CTX['metadata_table_client'].get_entity(user_id, filename)
    claimed = lease['entity']
    check_revision(current, claimed['processingRevision'])
    if current.get('processingFence') != claimed.get('processingFence'):
        raise StaleProcessingResult('Processing artifact attempt changed')
    fence = ResultFence(_CTX['metadata_table_client'], user_id, filename, claimed['processingRevision'],
        claimed['processingFence'], lease['ownerId'], claimed['anonymousImageId'],
        generation=str(claimed.get('processingGeneration') or ''))
    with result_fence(fence):
        fence.check()
        from processing_artifacts import promote_prepared
        result = dict(current)
        with immutable_artifact_checks(fence):
            promote_prepared(sys.modules[__name__], result)
            reference = _CTX['source_artifact_receipt_capture'](user_id, result)
            if reference is None:
                raise ValueError('Processing outputs are not terminal')
            result['artifactReceipt'] = json.dumps(reference, sort_keys=True, separators=(',', ':'))
        return _commit_worker_processing_results(user_id, filename, current, result, [], lease['ownerId'], require_unexpired=True)


def _metadata_lease_owner(entity: Dict) -> str:
    return str(entity.get('processing_lease_owner') or entity.get('processing_lease') or '').strip()


def _check_result_lease(entity: Dict, owner: str) -> None:
    from processing_completion import StaleProcessingResult
    if str(entity.get('processing_state') or '').strip().lower() == 'deleted':
        raise StaleProcessingResult('Photo has been deleted.')
    if entity.get('processingIsolated') is True:
        raise StaleProcessingResult('Photo is isolated from processing.')
    if _metadata_lease_owner(entity) != owner:
        raise StaleProcessingResult('Processing result lease owner changed.')


@processing_metrics.purpose('browser_metadata_commit')
def _commit_browser_processing_results(user_id, filename, baseline, result, updates):
    """Merge one browser attempt with a generation-aware conditional write.

    Browser result application historically performed an aggregate upsert, a
    status-batch update, and a lease-release refresh. Besides extra I/O, every
    write independently entered automatic index coverage. Rebuild the attempt's
    delta against a fresh row on CAS conflicts and publish all metadata/status/
    lease changes through one source mutation instead.
    """
    table = _CTX['metadata_table_client']
    fields = {key: value for key, value in result.items()
              if key not in {'PartitionKey', 'RowKey', 'processing_metadata'}
              and (key not in baseline or value != baseline[key])}
    before = _safe_json_load(baseline.get('processing_metadata'))
    after = _safe_json_load(result.get('processing_metadata'))
    changed_keys = {key for key in before.keys() | after.keys()
                    if key not in before or key not in after or before[key] != after[key]}
    current = baseline
    for attempt in range(_METADATA_UPDATE_MAX_RETRIES):
        from processing_completion import StaleProcessingResult
        if str(current.get('processing_state') or '').strip().lower() == 'deleted':
            raise StaleProcessingResult('Photo has been deleted.')
        if any(current.get(key) != baseline.get(key)
               for key in ('anonymousImageId', 'fileHash', 'processingRevision',
                           'processingFence', 'processingGeneration')):
            raise StaleProcessingResult('Processing source changed during result application.')
        touched_steps = {key[:-7] for key in fields if key.endswith('_status')}
        touched_steps.update(update['step'] for update in updates)
        if any(_step_locked_done(current, step) and not _step_locked_done(baseline, step)
               for step in touched_steps):
            raise RuntimeError('Processing step completed during result application.')
        processing = _safe_json_load(current.get('processing_metadata'))
        for key in changed_keys:
            if key in after:
                processing[key] = after[key]
            else:
                processing.pop(key, None)
        entity = copy.copy(current)
        entity.update(fields)
        entity['processing_metadata'] = json.dumps(processing, ensure_ascii=False, separators=(',', ':'))
        _apply_processing_status_updates(entity, updates)
        entity.update(processing_lease_owner='', processing_lease='', processing_lease_expires_at='')
        entity['last_processing_update'] = datetime.now(timezone.utc).isoformat()
        entity['processing_complete'] = _photo_processing_complete(entity)
        try:
            written = table.update_entity(entity, mode=UpdateMode.MERGE,
                                          match_condition=MatchConditions.IfNotModified)
            touch_user_search_indexes_state(user_id, filenames=filename)
            return row_after_write(entity, written)
        except ResourceModifiedError:
            if attempt + 1 == _METADATA_UPDATE_MAX_RETRIES:
                raise
            time.sleep(_METADATA_UPDATE_RETRY_BASE_SECONDS * (2 ** attempt))
            current = table.get_entity(partition_key=user_id, row_key=filename)


@processing_metrics.purpose('metadata_commit')
def _commit_worker_processing_results(user_id, filename, baseline, result, updates, owner,
                                      *, failed_steps=None, error=None, require_unexpired=False):
    """CAS only this attempt's delta, statuses and release in one row write.

    External face/embedding/blob work is never replayed on conflict. The first
    attempt uses the fresh apply read's ETag, not the earlier claim snapshot.
    """
    table = _CTX['metadata_table_client']
    fields = {key: value for key, value in result.items()
              if key not in {'PartitionKey', 'RowKey', 'processing_metadata'}
              and (key not in baseline or value != baseline[key])}
    before = _safe_json_load(baseline.get('processing_metadata'))
    after = _safe_json_load(result.get('processing_metadata'))
    changed_keys = {key for key in before.keys() | after.keys()
                    if key not in before or key not in after or before[key] != after[key]}
    current = baseline
    reads = writes = conflicts = 0
    outcome = 'error'
    started = time.monotonic()
    try:
        for attempt in range(_METADATA_UPDATE_MAX_RETRIES):
            with processing_diagnostics.apply_phase(user_id, filename, 'lease_and_policy_check'):
                _check_result_lease(current, owner)
                if _CTX.get('source_policy_check'):
                    from processing_cleanup import source_policy_boundary
                    with source_policy_boundary():
                        _CTX['source_policy_check'](user_id)
                if require_unexpired and _processing_is_expired(current):
                    from processing_completion import StaleProcessingResult
                    raise StaleProcessingResult('Processing result lease expired before commit.')
                # processingRevision/processingGeneration are additive
                # (storage_utils.finalize_uploaded_file/claim_processing_lease
                # stamp them once, immutably per generation); rows written
                # before they existed read as None on both sides and this check
                # is a no-op for them. Folded into the same existing
                # source-changed guard rather than a new kwarg -- a real
                # reprocess/reupload or a forced-reprocess supersession changes
                # these fields exactly like anonymousImageId/fileHash do today.
                # processingGeneration specifically catches a result computed
                # under a now-superseded model/required-step contract (see
                # processing_generation.py) landing after that contract moved on.
                if any(current.get(key) != baseline.get(key)
                       for key in ('anonymousImageId', 'fileHash', 'processingRevision',
                                   'processingFence', 'processingGeneration')):
                    from processing_completion import StaleProcessingResult
                    raise StaleProcessingResult('Processing source changed during result application.')
                # The check above only catches a MUTATION of the row's own
                # generation between baseline and this attempt -- it cannot
                # catch a deployment-wide model/policy version bump that
                # happened before this claim/attempt even started (baseline
                # would already carry the same now-stale generation, so it
                # would match `current` and pass silently). Gated behind
                # enforcement_enabled(): an ordinary, routine model-version bump
                # already happens independently of this feature (see
                # FACE_CLUSTER_EMBEDDING_VERSION's own revision history in
                # app.py) and must not start rejecting unrelated in-flight
                # commits while live cutover is disabled. Only checked when the
                # row already carries a generation at all -- a legacy/
                # unmigrated row with none is unaffected (see processing_
                # generation.is_superseded's own "missing provenance" handling).
                if current.get('processingGeneration'):
                    import processing_generation
                    if (processing_generation.enforcement_enabled()
                            and processing_generation.is_superseded(current, is_video=is_video_file(filename))):
                        from processing_completion import StaleProcessingResult
                        raise StaleProcessingResult('Processing model/policy contract changed during result application.')
                touched_steps = {key[:-7] for key in fields if key.endswith('_status')}
                touched_steps.update(update['step'] for update in updates)
                if any(_step_locked_done(current, step) and not _step_locked_done(baseline, step)
                       for step in touched_steps):
                    raise RuntimeError('Processing step completed during result application.')
            with processing_diagnostics.apply_phase(user_id, filename, 'metadata_merge'):
                processing = _safe_json_load(current.get('processing_metadata'))
                for key in changed_keys:
                    if key in after:
                        processing[key] = after[key]
                    else:
                        processing.pop(key, None)
                # Preserve TableEntity's genuine ETag while rebuilding from fresh
                # values on every retry; do not mutate the baseline/result delta.
                entity = copy.copy(current)
                if ('processingCompletionOutbox' in fields
                        and current.get('processingCompletionOutbox') != baseline.get('processingCompletionOutbox')):
                    from processing_completion import StaleProcessingResult
                    raise StaleProcessingResult('Source completion outbox changed during artifact recovery.')
                entity.update(fields)
                entity['processing_metadata'] = json.dumps(processing, ensure_ascii=False, separators=(',', ':'))
                _apply_processing_status_updates(entity, updates)
                if error is not None:
                    for step in failed_steps if failed_steps is not None else BROWSER_PROCESSING_STEPS:
                        if step in BROWSER_PROCESSING_STEPS and entity.get(f'{step}_status') == 'running':
                            entity[f'{step}_status'] = 'failed'
                    entity['last_error'] = f'processing_failed_before_status_commit: {error}'[:1000]
                entity.update(processing_lease_owner='', processing_lease='', processing_lease_expires_at='')
                entity['last_processing_update'] = datetime.now(timezone.utc).isoformat()
            with processing_diagnostics.apply_phase(user_id, filename, 'completion_validation'):
                from processing_completion import completion_capture_enabled, prepare_completion
                if completion_capture_enabled():
                    from processing_artifacts import validate_receipt
                    for kind in ('thumbnail', 'preview'):
                        if entity.get(kind + '_status') == 'done':
                            if is_video_file(filename) and not entity.get(kind + 'Artifact'):
                                continue  # Browser-owned legacy video output has no worker receipt.
                            try:
                                validate_receipt(entity, kind)
                            except (ValueError, KeyError, TypeError):
                                entity[kind + '_status'] = 'failed'
                                entity['last_error'] = 'missing_or_invalid_' + kind + '_artifact_receipt'
                    prepare_completion(entity)
                entity['processing_complete'] = _photo_processing_complete(entity)
            try:
                writes += 1
                with processing_diagnostics.apply_phase(user_id, filename, 'metadata_cas'):
                    committed = table.update_entity(entity, mode=UpdateMode.MERGE, match_condition=MatchConditions.IfNotModified)
            except ResourceModifiedError:
                conflicts += 1
                if attempt + 1 == _METADATA_UPDATE_MAX_RETRIES:
                    raise
                time.sleep(_METADATA_UPDATE_RETRY_BASE_SECONDS * (2 ** attempt))
                reads += 1
                current = table.get_entity(partition_key=user_id, row_key=filename)
                continue
            with processing_diagnostics.apply_phase(user_id, filename, 'completion_delivery'):
                commit_etag = committed.get('etag') if isinstance(committed, dict) else None
                if isinstance(commit_etag, str) and commit_etag and commit_etag != '*':
                    publish_source_completion_intent(user_id, filename, entity, committed_etag=commit_etag)
                else:
                    publish_source_completion_intent(user_id, filename, entity)
            outcome = 'partial' if error is not None else 'success'
            with processing_diagnostics.apply_phase(user_id, filename, 'index_dirty'):
                touch_user_search_indexes_state(user_id, filenames=filename)
            return entity
    finally:
        processing_diagnostics.file_event('vision_metadata_commit', user_id, filename,
            outcome=outcome, retry_reads=reads, write_attempts=writes, conflicts=conflicts,
            status_updates=len(updates), milliseconds=(time.monotonic() - started) * 1000)


@source_change
def finalize_uploaded_file(
    user_id: str,
    filename: str,
    content_type: str,
    *,
    client_processing: Optional[Dict] = None,
    client_processing_report: Optional[List[Dict]] = None,
    client_asset_id: str = '',
    client_sha256: str = '',
    anonymous_blob_name: Optional[str] = None,
    row_out: Optional[List] = None,
    extra_fields: Optional[Dict] = None,
) -> Tuple[List[Dict], str]:
    """Finalize upload and initialize durable browser-only processing state.

    ``row_out``: when given, the row as written (with the ETag of that write) is appended, so the
    caller's next update of the same row can skip its read.

    ``extra_fields``: stored in this same write instead of in an update of the row right after it.

    The file has already been uploaded straight to blob storage by the browser, so
    this avoids moving the bytes again wherever possible:
      * ordinary photos (including HEIC/HEIF) never touch the backend here —
        dedup/integrity reuse the SHA-256 the browser computed and sent, and no
        re-upload happens (the blob is already in place); if the browser's own
        thumbnail attempt fails, the backend steps in reactively later, once
        the client's processing report actually says so (see
        _client_report_needs_server_thumbnail_fallback), not here;
      * videos require browser thumbnails/metadata and a client SHA-256;
        their originals are never downloaded for preparation fallback;
      * the blob is only (re)written under a new name in the rare event a
        cross-tenant filename clash forces a rename.
      * anonymized images use the anonymous_blob_name instead of filename for storage.
    """
    _require_context()
    metadata_table_client = _CTX['metadata_table_client']

    # Video preparation belongs to the browser even when generation fails.
    is_video = is_video_file(filename)
    blob_to_read = anonymous_blob_name or filename

    # The browser sends the file's hex SHA-256 (same algorithm and bytes as the
    # server would compute), so we can dedup and stamp fileHash without a download.
    # Fall back to reading the blob when there is no client hash to trust.
    image_bytes: Optional[bytes] = None
    client_hash = str(client_sha256 or '')
    if is_video and not re.fullmatch(r'[a-f0-9]{64}', client_hash):
        raise ValueError('Video uploads require a client SHA-256')
    if not client_hash:
        image_bytes = timed_call('source_read', download_media_bytes, 'image', blob_to_read)
        file_hash = hashlib.sha256(image_bytes).hexdigest()
    else:
        file_hash = client_hash

    duplicates = timed_call('dedup', detect_duplicates, user_id, file_hash, perceptual_hash=None)
    exact_duplicate = next((duplicate for duplicate in duplicates
                            if duplicate.get('type') == 'exact' and duplicate.get('filename')), None)
    if exact_duplicate:
        # The hash index points at the canonical, already-finalized source.
        # Do not create a filename alias, allocate a new processing revision,
        # reset completed steps, or enqueue the same bytes for Vision again.
        # The route returns this canonical filename and records the intake item
        # as a duplicate while leaving its source metadata completely intact.
        return duplicates, str(exact_duplicate['filename'])
    final_filename = timed_call('name_resolution', _resolve_filename_for_upload, user_id, filename, file_hash)

    if final_filename != filename and not anonymous_blob_name:
        if is_video:
            raise ValueError('Video filename collisions require anonymous storage')
        # Rare: a cross-tenant filename clash forced a unique name, so place the
        # bytes under it. (Non-renamed uploads are already stored in place, so the
        # common path moves no image data at all.)
        #
        # Anonymized uploads skip this entirely: the blob already lives under a
        # globally-unique UUID (anonymous_blob_name), so there's no storage-name
        # collision to resolve — only the metadata RowKey changes, and the
        # name-mapping below records final_filename -> anonymous_blob_name. Moving
        # the bytes to a plaintext `final_filename` would also defeat anonymization.
        if image_bytes is None:
            image_bytes = download_media_bytes('image', filename)
        try:
            upload_media_file('image', final_filename, image_bytes, content_type)
        except Exception:
            pass

    metadata = timed_call('metadata_read', get_or_create_metadata, user_id, final_filename)
    from wave_policy import finalization_active, finalization_check
    # Which write mode applies is known without reading the fence; the fence itself is checked once,
    # immediately before the write below, where it matters.
    live_finalization=finalization_active()
    if live_finalization and _is_deletion_tombstone(metadata):
        raise ValueError('Photo deletion is in progress; retry upload after deletion completes')
    finalize_etag=getattr(metadata,'metadata',{}).get('etag')
    from benchmark_upload import isolated
    benchmark_isolated = isolated(metadata)
    # The metadata row is usually pre-created at /upload/init (which records
    # upload_started_at but no uploadDate), so get_or_create_metadata returns it
    # without an uploadDate. Persist one here so the gallery has a stable
    # "recently uploaded" sort key instead of falling back to a volatile field.
    metadata.setdefault('uploadDate', datetime.now(timezone.utc).isoformat())
    previous_source = (metadata.get('fileHash'), metadata.get('anonymousImageId'))
    metadata['fileHash'] = file_hash
    metadata['mimeType'] = content_type
    # Keep finalize retries on the same generation, but fence results computed
    # for replaced bytes or a different physical photo at this filename.
    next_source = (file_hash, anonymous_blob_name or metadata.get('anonymousImageId'))
    if not metadata.get('processingRevision') or previous_source != next_source:
        from processing_generation import allocate_generation
        new_revision = uuid.uuid4().hex
        # Ordinary (non-anonymized) uploads have no anonymousImageId; the
        # filename itself is the physical photo identity then -- same
        # fallback used throughout this module (e.g. source_blob above).
        metadata.update(allocate_generation(new_revision, photo_id=next_source[1] or final_filename,
            file_hash=next_source[0], is_video=is_video))
        metadata['artifactReceipt'] = ''
        metadata['processingCompletionPending'] = ''
        # Receipts bind derivatives to an exact photo/revision. Explicit empty
        # values also clear stale columns when legacy persistence uses MERGE.
        # Same-source finalize retries retain their generation and receipts.
        metadata['thumbnailArtifact'] = ''
        metadata['previewArtifact'] = ''
        metadata['derivativeId'] = ''
    apply_upload_hash_result(metadata, file_hash)
    metadata.setdefault('peopleIds', json.dumps([]))

    # Record the mapping for an anonymized upload using the SAME id the blob was
    # actually uploaded under at /upload/init (anonymous_blob_name) — not a fresh
    # UUID — so the mapping resolves to the real blob. Stamp anonymousImageId onto
    # the metadata row so every read/serve/delete path can resolve it in one hop.
    if anonymous_blob_name:
        try:
            _store_image_name_mapping(
                user_id,
                final_filename,
                'image',
                _CTX.get('blob_image_container') or 'images',
                anonymous_id=anonymous_blob_name,
            )
        except Exception:
            pass
        metadata['anonymousImageId'] = anonymous_blob_name
        # The reservation has been promoted to the permanent anonymousImageId;
        # drop the transient pending marker so it can't be mistaken for an
        # in-flight upload later.
        metadata.pop(PENDING_ANONYMOUS_BLOB_FIELD, None)

    # Processing-status fields, folded directly into the same `metadata` dict
    # instead of a separate _init_processing_status_for_image() read-modify-write
    # after the upsert below -- that used to re-read the row this function had
    # just written two lines earlier, purely to set these fields and write it
    # right back. Same final state, one fewer read + write per file.
    file_is_video = is_video_file(final_filename)
    video_status_overrides = {'preview': 'skipped', 'ocr': 'skipped', 'ai_vision': 'skipped', 'face': 'skipped',
                              'thumbnail': 'failed', 'exif': 'failed', 'map_detection': 'skipped'}
    status_overrides = video_status_overrides if file_is_video else {}
    for step in PROCESSING_STEPS:
        metadata[f'{step}_status'] = 'skipped' if benchmark_isolated else status_overrides.get(step, 'pending')
    metadata['processing_metadata'] = json.dumps({})
    metadata.pop('uploadMetadataPacket', None)
    metadata['processing_state'] = 'active'
    if metadata.get('deletedAt'):
        metadata['deletedAt'] = ''  # reclaiming a Recently Deleted name: the row is live again
    metadata['processing_lease'] = ''
    metadata['processing_lease_expires_at'] = ''
    metadata['processing_lease_owner'] = ''
    metadata['retry_count'] = 0
    if benchmark_isolated:
        metadata['processing_complete'] = True
        metadata['processing_metadata'] = json.dumps({'isolation': {'reason': 'upload_only_benchmark', 'runId': metadata.get('benchmarkRunId')}})
    metadata['last_processing_update'] = datetime.now(timezone.utc).isoformat()
    if extra_fields:
        metadata.update(extra_fields)
    if file_is_video:
        metadata['videoBrowserOnly'] = True
        metadata['processing_complete'] = _photo_processing_complete(metadata)
        if not benchmark_isolated:
            metadata['processing_metadata'] = json.dumps({'video_preparation': {'source': 'browser',
                'reason': 'browser_assets_required', 'backendFallback': False}})

    with upload_phase('persistence'):
        if live_finalization:
            finalization_check()
            if finalize_etag:
                written = metadata_table_client.update_entity(metadata,mode=UpdateMode.REPLACE,etag=finalize_etag,
                    match_condition=MatchConditions.IfNotModified,timeout=30,retry_total=0)
            else:
                written = metadata_table_client.create_entity(metadata,timeout=30,retry_total=0)
        else:
            written = metadata_table_client.upsert_entity(metadata)
    if row_out is not None:
        row_out.append(row_after_write(metadata, written))
    # Mark the new row dirty for the search/listing indexes immediately --
    # without this, a brand-new photo is invisible to /api/photos (and
    # search) until something ELSE later writes one of the
    # _VECTOR_INDEX_RELEVANT_FIELDS for it (e.g. face/AI processing
    # finishing), since _merge_user_lexical_index_snapshot's incremental
    # rebuild only re-fetches filenames already recorded as dirty -- it never
    # discovers genuinely new rows on its own. If that downstream processing
    # is delayed or backlogged, the photo simply never appears in the
    # gallery. Same reasoning as the identical fix already applied to
    # _finalize_server_side_exif below (found live 2026-09-21: a video's
    # geocoded location never became searchable on its own either).
    timed_call('persistence', touch_user_search_indexes_state, user_id, filenames=final_filename)
    # Keep the O(1) dedup/collision indexes current for the next upload -- see
    # detect_duplicates() and _resolve_filename_for_upload().
    if not benchmark_isolated:
        timed_call('persistence', _store_hash_index, user_id, file_hash, final_filename)
    timed_call('persistence', _store_filename_owner, user_id, final_filename, file_hash)

    return duplicates, final_filename


def _finalize_server_side_exif(user_id: str, filename: str, image_bytes: bytes, *, fallback_for: str) -> None:
    """Extract EXIF (exiftool) server-side so capture-date sort/search works
    immediately for formats the browser can't reliably self-report (video,
    RAW), instead of waiting on client-side processing."""
    if is_video_file(filename):
        return
    metadata_table_client = _CTX['metadata_table_client']
    try:
        entity = metadata_table_client.get_entity(partition_key=user_id, row_key=filename)
    except ResourceNotFoundError:
        return
    status_updates = _apply_server_exif_fallback(user_id, filename, entity, image_bytes, fallback_for=fallback_for)
    for field, value in status_updates.items():
        entity[field] = value
    entity['exif_status'] = str(status_updates.get('exif_status') or 'no_data')
    try:
        _refresh_semantic_fields(filename, entity)
    except Exception:
        pass
    entity['last_processing_update'] = datetime.now(timezone.utc).isoformat()
    _extract_and_store_embeddings(user_id, filename, entity)
    # Deliberately NOT a conditional/etag-checked write -- _apply_server_exif_fallback
    # above calls mark_step_done/mark_step_no_data for 'map_detection' on every
    # code path, each of which does its OWN immediate upsert against this same
    # row (by design, so partial work survives a crash -- see
    # _unstick_claimed_steps_still_running's docstring). That write bumps the
    # row's real etag out from under `entity`'s captured one, so a conditional
    # write here would conflict with this function's OWN call to
    # _apply_server_exif_fallback on every single invocation, and retrying by
    # re-reading + re-calling _apply_server_exif_fallback again just re-triggers
    # the same self-conflict on every attempt until retries are exhausted and
    # the write is silently dropped entirely -- worse than the one-shot
    # unconditional overwrite this always used to be (confirmed live 2026-09-21
    # during an 8600-photo upload, same root cause as apply_client_processing_results_for_file's
    # identical revert).
    metadata_table_client.upsert_entity(entity)
    # Unlike apply_client_processing_results_for_file, this path writes location/
    # semantic fields directly and was the one caller that never marked the
    # cached search indexes stale -- a video's geocoded location silently never
    # became searchable until something unrelated dirtied the index.
    touch_user_search_indexes_state(user_id, filenames=filename)


PROCESSING_STEPS = (*BROWSER_PROCESSING_STEPS, 'verify')
CLIENT_PROCESSING_LEASE_SECONDS = int(os.getenv('CLIENT_PROCESSING_LEASE_SECONDS', '120'))


# apply_client_processing_results_for_file's single call processes several
# steps (ocr/face/ai_vision/map_detection/...) per photo, and each used to
# call update_processing_status separately -- one full Table Storage
# read-then-conditional-write round trip per step. Under a large ipworker
# backlog (many messages in flight concurrently against the same account)
# this was the dominant cost in that call's "apply" phase (confirmed live
# 2026-10-01: apply_ms running 11-23s per photo against a ~400-500/hr
# backlog, vs. sub-second actual inference time). A contextvar (not a plain
# parameter threaded through every mark_step_done call site) so none of
# _apply_client_processing_results's many existing call sites need to
# change -- batching is entirely opt-in from the two outer functions that
# wrap a single photo's worth of step updates. None (the default) preserves
# the original immediate-write behavior for every other caller.
_STEP_UPDATE_BATCH: 'contextvars.ContextVar[Optional[List[Dict]]]' = contextvars.ContextVar(
    '_photostore_step_update_batch', default=None,
)


@contextlib.contextmanager
def batched_processing_status_updates(user_id: str, filename: str, *, flush=True):
    """Collect every update_processing_status call made while this context is
    active and flush them as a single read + conditional-write on exit,
    instead of one round trip per call. With flush=False, the caller owns
    both successful and partial-failure persistence of the yielded list."""
    token = _STEP_UPDATE_BATCH.set([])
    try:
        yield _STEP_UPDATE_BATCH.get()
    finally:
        batch = _STEP_UPDATE_BATCH.get()
        _STEP_UPDATE_BATCH.reset(token)
        if batch and flush:
            timed_call('persistence', _flush_processing_status_batch, user_id, filename, batch)


def update_processing_status(
    user_id: str,
    filename: str,
    step: str,
    status: str,
    *,
    result: Optional[Dict] = None,
    error: Optional[str] = None,
    increment_retry: bool = False,
) -> None:
    batch = _STEP_UPDATE_BATCH.get()
    if batch is not None:
        batch.append({
            'step': step, 'status': status, 'result': result,
            'error': error, 'increment_retry': increment_retry,
        })
        return
    _require_context()
    metadata_table_client = _CTX['metadata_table_client']
    for attempt in range(_METADATA_UPDATE_MAX_RETRIES):
        try:
            entity = metadata_table_client.get_entity(partition_key=user_id, row_key=filename)
        except Exception:
            return
        if str(entity.get('processing_state') or '').strip().lower() == 'deleted':
            return

        status_field = f'{step}_status'
        entity[status_field] = status

        processing = _safe_json_load(entity.get('processing_metadata'))

        if result is not None:
            processing[step] = result
        elif status == 'no_data':
            processing[step] = None

        if error:
            entity['last_error'] = str(error)
            if increment_retry:
                entity['retry_count'] = int(entity.get('retry_count', 0) or 0) + 1

        entity['processing_metadata'] = json.dumps(processing, ensure_ascii=False, separators=(',', ':'))
        entity['last_processing_update'] = datetime.now(timezone.utc).isoformat()
        entity['processing_complete'] = _photo_processing_complete(entity)
        try:
            # Conditional on the etag just read -- see _update_metadata_fields's
            # identical comment. A concurrent writer (another ipwork step, a
            # user edit) between the read and this write loses this attempt
            # and retries against a fresh read instead of clobbering it.
            metadata_table_client.update_entity(entity, mode=UpdateMode.MERGE, match_condition=MatchConditions.IfNotModified)
            touch_user_sort_index_dirty(user_id, [filename])
            return
        except ResourceModifiedError:
            import time
            time.sleep(_METADATA_UPDATE_RETRY_BASE_SECONDS * (2 ** attempt))
            continue
        except ResourceNotFoundError:
            return  # deleted between our read and this write -- nothing left to update


def _flush_processing_status_batch(user_id: str, filename: str, updates: List[Dict]) -> None:
    """Applies every queued update_processing_status call from one
    batched_processing_status_updates context as a single read + conditional
    write. Mirrors update_processing_status's own single-step logic exactly,
    just folding N steps into one entity mutation instead of N."""
    _require_context()
    metadata_table_client = _CTX['metadata_table_client']
    for attempt in range(_METADATA_UPDATE_MAX_RETRIES):
        try:
            entity = metadata_table_client.get_entity(partition_key=user_id, row_key=filename)
        except Exception:
            return
        if str(entity.get('processing_state') or '').strip().lower() == 'deleted':
            return

        _apply_processing_status_updates(entity, updates)
        entity['last_processing_update'] = datetime.now(timezone.utc).isoformat()
        entity['processing_complete'] = _photo_processing_complete(entity)
        try:
            metadata_table_client.update_entity(entity, mode=UpdateMode.MERGE, match_condition=MatchConditions.IfNotModified)
            touch_user_sort_index_dirty(user_id, [filename])
            return
        except ResourceModifiedError:
            import time
            time.sleep(_METADATA_UPDATE_RETRY_BASE_SECONDS * (2 ** attempt))
            continue
        except ResourceNotFoundError:
            return  # deleted between our read and this write -- nothing left to update


def _apply_processing_status_updates(entity: Dict, updates: List[Dict]) -> None:
    processing = _safe_json_load(entity.get('processing_metadata'))
    for update in updates:
        step, status = update['step'], update['status']
        entity[f'{step}_status'] = status
        if update.get('result') is not None:
            processing[step] = update['result']
        elif status == 'no_data':
            processing[step] = None
        if update.get('error'):
            entity['last_error'] = str(update['error'])
            if update.get('increment_retry'):
                entity['retry_count'] = int(entity.get('retry_count', 0) or 0) + 1
    entity['processing_metadata'] = json.dumps(processing, ensure_ascii=False, separators=(',', ':'))


def _processing_is_expired(entity: Dict) -> bool:
    expires_at = str(entity.get('processing_lease_expires_at') or '').strip()
    if not expires_at:
        return True
    try:
        return datetime.fromisoformat(expires_at.replace('Z', '+00:00')) <= datetime.now(timezone.utc)
    except Exception:
        return True


class PhotoNotFoundError(RuntimeError):
    """Raised by claim_processing_lease when the photo is gone (row deleted
    or soft-deleted) rather than merely lease-contended -- callers that need
    to tell "nothing to do here, ever" apart from "busy, retry later" (e.g.
    ipworker deciding whether to redeliver a queue message) can catch this
    specifically; it still satisfies existing `except RuntimeError`/
    `except Exception` callers unchanged since it subclasses RuntimeError."""


@processing_metrics.purpose('claim')
def claim_processing_lease(
    user_id: str,
    filename: str,
    owner_id: str,
    *,
    lease_seconds: int = CLIENT_PROCESSING_LEASE_SECONDS,
    steps: Optional[List[str]] = None,
    mark_running: bool = True,
    expected_processing_fence: Optional[str] = None,
) -> Dict:
    """Claim (or renew) the processing lease on a photo.

    The ownership check and the write used to be two separate steps -- read,
    decide, then a differently-retried _update_metadata_fields call that
    blindly reapplied the same fields on conflict without re-checking
    ownership. Two concurrent claims could both pass the check before either
    wrote, and a losing retry would still stomp the winner's claim. Both the
    check and the write now happen inside the same retry-on-conflict loop,
    re-validated against a fresh read every attempt, so a losing racer's
    retry correctly sees the winner's claim and raises instead of overwriting
    it.
    """
    _require_context()
    if _CTX.get('source_policy_check'):
        from processing_cleanup import source_policy_boundary
        with source_policy_boundary():
            _CTX['source_policy_check'](user_id)
    metadata_table_client = _CTX['metadata_table_client']
    requested_steps = tuple(step for step in (steps or list(BROWSER_PROCESSING_STEPS)) if step in BROWSER_PROCESSING_STEPS)
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=max(30, int(lease_seconds or CLIENT_PROCESSING_LEASE_SECONDS)))

    for attempt in range(_METADATA_UPDATE_MAX_RETRIES):
        try:
            entity = metadata_table_client.get_entity(partition_key=user_id, row_key=filename)
        except Exception:
            raise PhotoNotFoundError('Photo not found.')
        if str(entity.get('processing_state') or '').strip().lower() == 'deleted':
            raise PhotoNotFoundError('Photo has been deleted.')
        if entity.get('processingIsolated') is True:
            raise PhotoNotFoundError('Photo is isolated for an upload-only benchmark.')

        lease_expired = _processing_is_expired(entity)
        current_owner = str(entity.get('processing_lease_owner') or '').strip()
        if expected_processing_fence is not None and (
                not expected_processing_fence or entity.get('processingFence') != expected_processing_fence
                or current_owner != owner_id or lease_expired):
            from processing_completion import StaleProcessingResult
            raise StaleProcessingResult('Processing heartbeat attempt expired or changed.')
        if current_owner and current_owner != owner_id and not lease_expired:
            raise RuntimeError('Processing lease is already held by another client.')

        if mark_running:
            for step in requested_steps:
                field = f'{step}_status'
                current_status = str(entity.get(field) or 'pending').strip().lower()
                if current_status == 'running' and lease_expired:
                    current_status = 'pending'
                if current_status not in {'done', 'no_data', 'deleted', 'skipped', 'unsupported', 'unrecoverable'}:
                    entity[field] = 'running'

        if lease_expired or current_owner != owner_id or not entity.get('processingFence'):
            # A fresh attempt token only -- the generation/contract below are
            # deliberately untouched by a renewal, retry or new attempt on
            # the SAME revision; only finalize's source-change branch (or an
            # explicit forced reprocess) may allocate a new one.
            entity['processingFence'] = uuid.uuid4().hex
        entity.setdefault('processingRevision', uuid.uuid4().hex)
        if not entity.get('processingGeneration') and entity.get('fileHash'):
            # Defensive backfill for a row that predates this field (mirrors
            # processingRevision's own setdefault above) -- never
            # overwrites an already-allocated generation. A row with no
            # fileHash yet (not finalized) has no source identity to bind;
            # finalize allocates the generation once that identity exists.
            from processing_generation import allocate_generation
            entity.update(allocate_generation(entity['processingRevision'],
                photo_id=str(entity.get('anonymousImageId') or '').strip() or filename,
                file_hash=entity['fileHash'], is_video=is_video_file(filename)))
        entity['processingCompletionPending'] = ''
        entity['processing_lease_owner'] = owner_id
        entity['processing_lease'] = owner_id
        entity['processing_lease_expires_at'] = expires_at.isoformat()
        entity['last_processing_update'] = datetime.now(timezone.utc).isoformat()
        try:
            written = metadata_table_client.update_entity(entity, mode=UpdateMode.MERGE, match_condition=MatchConditions.IfNotModified)
            # The merged row with this write's ETag: a caller that applies its result next can start from it
            # (see ``initial_entity``) instead of reading the row again.
            entity = row_after_write(entity, written)
            break
        except ResourceModifiedError:
            import time
            time.sleep(_METADATA_UPDATE_RETRY_BASE_SECONDS * (2 ** attempt))
            continue
        except ResourceNotFoundError as exc:
            raise PhotoNotFoundError('Photo has been deleted.') from exc
    else:
        raise RuntimeError(f'Concurrent modification claiming lease on {user_id}/{filename}')

    return {
        'filename': filename,
        'ownerId': owner_id,
        'processingRevision': entity.get('processingRevision', ''),
        'processingGeneration': entity.get('processingGeneration', ''),
        'processingFence': entity.get('processingFence', ''),
        'leaseExpiresAt': entity.get('processing_lease_expires_at', ''),
        'statuses': {f'{step}Status': entity.get(f'{step}_status', 'pending') for step in PROCESSING_STEPS},
        # The full row this call already paid for, exactly as left after the
        # update_entity merge above -- callers that need more than the
        # trimmed 'statuses' shape (e.g. ipworker's face-embedding-version
        # staleness recheck, app.py's run_ipworker) can reuse this instead of
        # a second get_entity on the same row they just caused to be written.
        # Safe to reuse as-is: nothing past this point in this function
        # mutates fields other than the lease/status ones already reflected
        # here.
        'entity': entity,
    }


def supersede_processing_generation(user_id: str, filename: str, *, record_supersession=False) -> Dict:
    """Explicit forced-reprocess entry point: allocates a fresh processing
    generation/contract for this exact photo/source and resets every
    required step for its media type to pending, clearing any in-flight
    lease/attempt/artifact-receipt pointer.

    An in-flight result already computed under the superseded generation is
    not actively cancelled -- it is safely rejected by
    _commit_worker_processing_results' source-changed fence (which includes
    processingGeneration) once this commits. Ordinary retry must never call
    this: see processing_generation.supersede's own contract.
    """
    _require_context()
    metadata_table_client = _CTX['metadata_table_client']
    from processing_generation import supersede
    for attempt in range(_METADATA_UPDATE_MAX_RETRIES):
        try:
            entity = metadata_table_client.get_entity(partition_key=user_id, row_key=filename)
        except Exception:
            raise PhotoNotFoundError('Photo not found.')
        if str(entity.get('processing_state') or '').strip().lower() == 'deleted':
            raise PhotoNotFoundError('Photo has been deleted.')
        if entity.get('processingIsolated') is True:
            raise PhotoNotFoundError('Photo is isolated for an upload-only benchmark.')
        if record_supersession:
            # Only a photo with a revision can have been frozen into a wave, so a
            # row without one (legacy/imported) has nothing to reconcile.
            old_revision=entity.get('processingRevision')
            if old_revision:
                backlog=json.loads(entity.get('waveSupersessionBacklog') or '[]')
                if len(backlog)>=16:raise RuntimeError('Supersession backlog requires recovery')
                backlog.append(old_revision)
                entity['waveSupersessionBacklog']=json.dumps(backlog)
        entity.update(supersede(entity, uuid.uuid4().hex, is_video=is_video_file(filename)))
        entity['processingFence'] = ''
        entity['processing_lease_owner'] = ''
        entity['processing_lease'] = ''
        entity['processing_lease_expires_at'] = ''
        entity['processingCompletionPending'] = ''
        entity['artifactReceipt'] = ''
        entity['last_processing_update'] = datetime.now(timezone.utc).isoformat()
        try:
            metadata_table_client.update_entity(entity, mode=UpdateMode.MERGE, match_condition=MatchConditions.IfNotModified)
            return entity
        except ResourceModifiedError:
            import time
            time.sleep(_METADATA_UPDATE_RETRY_BASE_SECONDS * (2 ** attempt))
            continue
        except ResourceNotFoundError as exc:
            raise PhotoNotFoundError('Photo has been deleted.') from exc
    raise RuntimeError(f'Concurrent modification superseding generation on {user_id}/{filename}')


def heartbeat_processing_lease(user_id: str, filename: str, owner_id: str, *, lease_seconds: int = CLIENT_PROCESSING_LEASE_SECONDS,
                               expected_processing_fence: Optional[str] = None) -> Dict:
    _require_context()
    metadata_table_client = _CTX['metadata_table_client']
    if expected_processing_fence is not None:
        return claim_processing_lease(user_id, filename, owner_id, lease_seconds=lease_seconds,
            mark_running=False, expected_processing_fence=expected_processing_fence)
    try:
        entity = metadata_table_client.get_entity(partition_key=user_id, row_key=filename)
    except Exception:
        raise RuntimeError('Photo not found.')
    if str(entity.get('processing_state') or '').strip().lower() == 'deleted':
        raise RuntimeError('Photo has been deleted.')
    current_owner = str(entity.get('processing_lease_owner') or entity.get('processing_lease') or '').strip()
    if current_owner and current_owner != owner_id and not _processing_is_expired(entity):
        raise RuntimeError('Processing lease is already held by another client.')
    return claim_processing_lease(user_id, filename, owner_id, lease_seconds=lease_seconds, mark_running=False)


@processing_metrics.purpose('source_release')
def release_processing_lease(user_id: str, filename: str, owner_id: str, *,
                             expected_processing_fence: Optional[str] = None) -> None:
    """Ownership re-checked against a fresh read on every retry attempt (see
    claim_processing_lease's docstring) -- otherwise a stale pre-check could
    release a lease someone else has since (re)claimed."""
    _require_context()
    metadata_table_client = _CTX['metadata_table_client']
    for attempt in range(_METADATA_UPDATE_MAX_RETRIES):
        try:
            entity = metadata_table_client.get_entity(partition_key=user_id, row_key=filename)
        except Exception:
            return
        if str(entity.get('processing_state') or '').strip().lower() == 'deleted':
            return
        current_owner = str(entity.get('processing_lease_owner') or entity.get('processing_lease') or '').strip()
        if current_owner and current_owner != owner_id:
            return
        if expected_processing_fence is not None and (
                not expected_processing_fence or entity.get('processingFence') != expected_processing_fence
                or current_owner != owner_id):
            return
        entity['processing_lease_owner'] = ''
        entity['processing_lease'] = ''
        entity['processing_lease_expires_at'] = ''
        entity['last_processing_update'] = datetime.now(timezone.utc).isoformat()
        try:
            metadata_table_client.update_entity(entity, mode=UpdateMode.MERGE, match_condition=MatchConditions.IfNotModified)
            return
        except ResourceModifiedError:
            import time
            time.sleep(_METADATA_UPDATE_RETRY_BASE_SECONDS * (2 ** attempt))
            continue
        except ResourceNotFoundError:
            return


def refresh_metadata_entity(user_id: str, filename: str, updates: Dict) -> None:
    if not updates:
        return
    _update_metadata_fields(user_id, filename, updates)


def mark_step_no_data(user_id: str, filename: str, step: str) -> None:
    update_processing_status(user_id, filename, step, 'no_data')


def mark_step_done(user_id: str, filename: str, step: str, result: Optional[Dict] = None) -> None:
    update_processing_status(user_id, filename, step, 'done', result=result)


def _query_filename_owners(filename: str) -> List[Dict[str, str]]:
    """Return owner rows for a filename as [{'owner': library_id, 'fileHash': ...}].

    Uses the filename-owners index (PartitionKey=filename) when configured --
    a query scoped to just this one filename. Falls back to a full metadata-
    table scan (RowKey eq filename, across every library) when the index isn't
    wired up yet, e.g. immediately after a deploy before the backfill runs.
    """
    filename_owners_table_client = _CTX.get('filename_owners_table_client')
    if filename_owners_table_client is not None:
        query = f"PartitionKey eq '{_escape_odata(filename)}'"
        rows = list(filename_owners_table_client.query_entities(query))
        return [{'owner': str(r.get('RowKey') or ''), 'fileHash': str(r.get('fileHash') or '')} for r in rows]

    metadata_table_client = _CTX['metadata_table_client']
    entities = list(metadata_table_client.query_entities(f"RowKey eq '{_escape_odata(filename)}'"))
    return [{'owner': str(e.get('PartitionKey') or ''), 'fileHash': str(e.get('fileHash') or '')} for e in entities]


def _claim_filename_owner(user_id: str, filename: str, file_hash: str) -> bool:
    """Atomically try to claim `filename` for (user_id, file_hash).

    Returns True if the caller may use this filename as-is: either it just
    claimed an unowned filename, or the filename is already owned by this
    SAME content (an idempotent retry/re-upload). Returns False if the
    filename is already owned by DIFFERENT content, so the caller must pick
    another candidate.

    Uses the table's atomic create_entity (fails if the row already exists)
    rather than a separate read-then-upsert, so two concurrent uploads racing
    on the identical filename can't both observe "unowned" and both proceed
    -- exactly one create_entity call wins, and the loser is told to rename.
    """
    filename_owners_table_client = _CTX.get('filename_owners_table_client')
    if filename_owners_table_client is None or not filename:
        return True
    try:
        filename_owners_table_client.create_entity({
            'PartitionKey': filename,
            'RowKey': user_id,
            'fileHash': file_hash,
        })
        # This create_entity winning means (user_id, filename) has never been
        # claimed before. That's an ASSERTION that no faces exist for it yet,
        # not a scan-verified fact -- real production has exactly one caller
        # that frees a filename (_hard_delete_photos_now, after its face
        # cascade tombstones this exact row first), so the assertion holds
        # today, but nothing stops a future write path from breaking that
        # link. Tagged trustedClaim=True (not a plain scan result) so Tools >
        # Verify/repair face index, or any future scheduled audit, can find
        # and re-verify specifically these asserted-not-scanned rows rather
        # than the whole library.
        #
        # Never blind-overwrite: if a real scan already published a validated
        # answer here (however that happened), preserve it exactly rather
        # than replacing content with an assumption just because THIS table
        # never saw the filename before -- the two tables are written by
        # different code paths and aren't guaranteed to agree on history.
        try:
            lookup_table = _CTX.get('face_by_filename_table_client')
            current = _face_filename_row(lookup_table, user_id, filename) if lookup_table is not None else None
            if current is None or _validated_face_filename_ids(current) is None:
                # The row just read leads the first attempt; the write is conditional on it.
                generation, prior_ids = _begin_face_filename_write(user_id, filename, first_read=(current,))
                try:
                    _finish_face_filename_write(
                        user_id, filename, generation,
                        prior_ids if prior_ids is not None else [],
                        extra=None if prior_ids is not None else {'trustedClaim': True},
                    )
                except Exception:
                    _release_failed_face_filename_write(user_id, filename, generation)
                    raise
        except Exception:
            _LOGGER.warning('Failed to pre-stamp empty face index for new claim %s/%s', user_id, filename)
        return True
    except ResourceExistsError:
        try:
            existing = filename_owners_table_client.get_entity(partition_key=filename, row_key=user_id)
        except Exception:
            return True
        if str(existing.get('fileHash') or '') == file_hash:
            return True
        # Different content claiming a name this same user already owns is
        # normally a real collision (caller suffix-renames). But if what's
        # sitting there is already in trash, its blob is about to be
        # overwritten by this upload anyway -- let it reclaim the original
        # name outright instead of getting silently renamed to "-<hex>".
        metadata_table_client = _CTX.get('metadata_table_client')
        if metadata_table_client is not None:
            try:
                existing_row = metadata_table_client.get_entity(partition_key=user_id, row_key=filename)
            except Exception:
                existing_row = None
            if existing_row is not None and existing_row.get('processing_state') == 'deleted':
                try:
                    filename_owners_table_client.upsert_entity({'PartitionKey': filename, 'RowKey': user_id, 'fileHash': file_hash})
                except Exception:
                    pass
                return True
        return False
    except Exception:
        return True


def _is_deletion_tombstone(row) -> bool:
    """A row a permanent delete is tearing down (processing_cleanup writes
    processingDeletedAttempt when it fences one). A merely trashed row is also
    processing_state 'deleted' but has no such key, and its name can be reclaimed
    by an upload, the same as _claim_filename_owner allows."""
    return row.get('processing_state') == 'deleted' and 'processingDeletedAttempt' in row


_INVALID_TABLE_KEY_CHARS = re.compile(r'[\x00-\x1f\x7f-\x9f/\\#?]')


def _is_table_key_name(filename: str) -> bool:
    """Whether ``filename`` can be an Azure Table key and a flat blob name as-is."""
    return (bool(filename) and filename not in ('.', '..') and len(filename.encode('utf-8')) <= 512
            and not _INVALID_TABLE_KEY_CHARS.search(filename))


def _stored_photo_has_other_content(user_id: str, filename: str, file_hash: str) -> bool:
    """A live photo already stored under this exact name with a different hash."""
    metadata_table_client = _CTX.get('metadata_table_client')
    if metadata_table_client is None:
        return False
    try:
        row = metadata_table_client.get_entity(partition_key=user_id, row_key=filename)
    except ResourceNotFoundError:
        return False
    except Exception:
        return False
    stored = str(row.get('fileHash') or '')
    return bool(stored) and stored != file_hash and row.get('processing_state') != 'deleted'


def _resolve_filename_for_upload(user_id: str, filename: str, file_hash: str) -> str:
    """Return a safe filename to use for storing this upload.

    If this exact filename is already owned by a different photo (a different
    fileHash) -- whether from another library (cross-tenant blob-name collision;
    blob storage names aren't partitioned per library) or from this SAME user's
    own earlier upload -- generate a unique candidate instead of colliding.
    Same-user collisions are common in practice: e.g. Apple Photos exports many
    distinct edited photos all under the generic name "FullSizeRender.heic", and
    the metadata table has exactly one row per (user_id, filename), so without
    this check a later same-named upload would silently overwrite an earlier
    photo's row.

    Claiming happens here, atomically, rather than later at write time --
    concurrent uploads (the frontend runs several upload lanes in parallel)
    can name-collide on the exact same filename before either has finalized,
    and a plain read-then-write check can't tell them apart in time.
    """
    _require_context()

    if not _is_table_key_name(filename):
        return filename
    # Names secure_filename would change ("IMG_0052 (1).HEIC", non-ASCII) used to skip this
    # whole function, so a different photo with the same name silently replaced the earlier
    # one. They never got a filename-owner row, so stored photos are checked directly below.
    legacy_unclaimed = secure_filename(filename) != filename

    try:
        if _CTX.get('filename_owners_table_client') is None:
            # Index not wired up yet (e.g. just after deploy, before backfill)
            # -- fall back to a best-effort scan check. Not race-safe, but
            # matches this codebase's existing degraded-mode behavior.
            for row in _query_filename_owners(filename):
                owner = row['owner']
                existing_hash = row['fileHash']
                if owner and existing_hash and existing_hash != file_hash:
                    name, ext = os.path.splitext(filename)
                    for _ in range(5):
                        candidate = f"{name}-{uuid.uuid4().hex[:8]}{ext}"
                        if not _query_filename_owners(candidate):
                            return candidate
                    return f"{name}-{uuid.uuid4().hex[:8]}{ext}"
            return filename

        # Cross-tenant check first: this is a read against every OTHER
        # owner's row for this filename (blob storage names aren't
        # partitioned per library, so any other owner's differing content is
        # already a real conflict). Two different users racing on the exact
        # same filename at the exact same instant is rare enough that this
        # non-atomic check is an acceptable holdover from the pre-fix
        # behavior -- the dangerous, common race is same-user concurrent
        # upload lanes, handled atomically below.
        for row in _query_filename_owners(filename):
            owner = row['owner']
            existing_hash = row['fileHash']
            if owner and owner != user_id and existing_hash and existing_hash != file_hash:
                name, ext = os.path.splitext(filename)
                for _ in range(5):
                    candidate = f"{name}-{uuid.uuid4().hex[:8]}{ext}"
                    if not _query_filename_owners(candidate):
                        return candidate
                return f"{name}-{uuid.uuid4().hex[:8]}{ext}"

        if not (legacy_unclaimed and _stored_photo_has_other_content(user_id, filename, file_hash)):
            if _claim_filename_owner(user_id, filename, file_hash):
                return filename

        # Same-user conflict: pick a unique filename and atomically claim
        # that instead.
        name, ext = os.path.splitext(filename)
        for _ in range(5):
            candidate = f"{name}-{uuid.uuid4().hex[:8]}{ext}"
            if _claim_filename_owner(user_id, candidate, file_hash):
                return candidate
        return f"{name}-{uuid.uuid4().hex[:8]}{ext}"
    except Exception:
        # On error, fall back to original filename to avoid blocking uploads.
        return filename


_EMBEDDING_FIELDS = ('photoEmbedding', 'photoEmbeddingVersion', 'semanticEmbedding', 'semanticEmbeddingVersion', 'semanticTextDigest')


def _extract_and_store_embeddings(user_id: str, filename: str, entity: Dict) -> None:
    """Pop the embedding columns off ``entity`` (in place) and persist them to
    EMBEDDINGS_TABLE instead, so they never land on the photometadata row.
    Call this immediately before every metadata_table_client.upsert_entity(entity)
    that might carry photoEmbedding/semanticEmbedding -- these are large JSON
    float-array columns read only by the vector-index rebuild and a rare
    cold-start fallback, never by gallery/lexical-search browsing, so keeping
    them on the display row only bloats every full-row read for no benefit."""
    embeddings_table_client = _CTX.get('embeddings_table_client')
    values = {field: entity.pop(field, None) for field in _EMBEDDING_FIELDS}
    if not any(v is not None for v in values.values()):
        return
    if embeddings_table_client is None:
        # No embeddings table configured (e.g. older deploy) -- put the fields
        # back rather than silently dropping real embedding data on the floor.
        entity.update({k: v for k, v in values.items() if v is not None})
        return
    try:
        embeddings_table_client.upsert_entity({
            'PartitionKey': user_id,
            'RowKey': filename,
            **{k: v for k, v in values.items() if v is not None},
        })
    except Exception:
        pass


def delete_embeddings_entry(user_id: str, filename: str) -> None:
    """Drop a deleted photo's row from EMBEDDINGS_TABLE. Mirrors
    delete_hash_index_entry/delete_filename_owner_entry."""
    embeddings_table_client = _CTX.get('embeddings_table_client')
    if embeddings_table_client is None or not filename:
        return
    try:
        embeddings_table_client.delete_entity(partition_key=user_id, row_key=filename)
    except Exception:
        pass


def get_photo_embeddings(user_id: str, filename: str) -> Dict[str, object]:
    """Point-read a single photo's embedding columns from EMBEDDINGS_TABLE.
    Used by the vector-index rebuild and app.py's cold-start search fallback,
    which used to read these straight off the photometadata row."""
    embeddings_table_client = _CTX.get('embeddings_table_client')
    if embeddings_table_client is None or not filename:
        return {}
    try:
        entity = embeddings_table_client.get_entity(partition_key=user_id, row_key=filename)
    except Exception:
        return {}
    return {field: entity.get(field) for field in _EMBEDDING_FIELDS}


# Mirrors _EMBEDDING_FIELDS/_extract_and_store_embeddings/get_photo_embeddings/
# delete_embeddings_entry above, for face-recognition embeddings instead of
# photo-level ones -- same row-bloat reasoning (a 512-float JSON array on
# every photofaces row shrinks Table Storage's effective page size well
# below its 1000-row cap, inflating round-trip counts for any scan over the
# partition; confirmed live 2026-10-01 on microsvcpoc-dev at 99k+ face rows).
# Deliberately just the embedding array itself, NOT embeddingVersion/
# modelTaxonomyVersion -- those are small scalar strings (not the source of
# row bloat) read directly off photofaces rows by clustering version-gating
# logic (_face_embedding_version, _face_embedding_allowed_for_clustering,
# app.py), which would all need updating to merge in a second table's data
# for fields that were never the actual problem. Only 'embedding' moves.
_FACE_EMBEDDING_FIELDS = ('embedding',)


def _extract_and_store_face_embedding(user_id: str, face_id: str, entity: Dict, *, strict: bool = False) -> None:
    """Pop the embedding array off a face ``entity`` (in place) and persist
    it to FACE_EMBEDDINGS_TABLE instead, so it never lands on the photofaces
    row. Call this immediately before every face_table_client.upsert_entity(entity)
    that might carry an embedding."""
    face_embeddings_table_client = _CTX.get('face_embeddings_table_client')
    values = {field: entity.pop(field, None) for field in _FACE_EMBEDDING_FIELDS}
    if not any(v is not None for v in values.values()):
        return
    if face_embeddings_table_client is None:
        # No face-embeddings table configured (e.g. older deploy) -- put the
        # fields back rather than silently dropping real embedding data.
        entity.update({k: v for k, v in values.items() if v is not None})
        return
    try:
        from processing_fence import write_artifact
        write_artifact(face_embeddings_table_client, {
            'PartitionKey': user_id,
            'RowKey': face_id,
            **{k: v for k, v in values.items() if v is not None},
        })
    except Exception:
        if strict:
            raise
        pass


def delete_face_embeddings_entry(user_id: str, face_id: str, *, strict: bool = False) -> None:
    """Drop a deleted/merged-away face's row from FACE_EMBEDDINGS_TABLE.
    Mirrors delete_embeddings_entry."""
    face_embeddings_table_client = _CTX.get('face_embeddings_table_client')
    if face_embeddings_table_client is None or not face_id:
        return
    try:
        face_embeddings_table_client.delete_entity(partition_key=user_id, row_key=face_id)
    except ResourceNotFoundError:
        pass
    except Exception:
        if strict:
            raise
        pass


def get_face_embedding(user_id: str, face_id: str) -> List[float]:
    """Point-read a single face's embedding from FACE_EMBEDDINGS_TABLE.
    Callers needing a fallback for rows migrated before this table existed
    (a still-present inline 'embedding' field on the photofaces row) do that
    merge themselves -- this function only ever reads the new table, mirroring
    get_photo_embeddings's shape exactly."""
    face_embeddings_table_client = _CTX.get('face_embeddings_table_client')
    if face_embeddings_table_client is None or not face_id:
        return []
    try:
        entity = face_embeddings_table_client.get_entity(partition_key=user_id, row_key=face_id)
    except Exception:
        return []
    try:
        return json.loads(entity.get('embedding', '[]') or '[]')
    except Exception:
        return []


# Photos at which embeddings are read as point reads instead of RowKey-OR queries (the same crossover as
# app.METADATA_POINT_READ_MIN_ROWS).
_EMBEDDING_POINT_READ_MIN_ROWS = 10000


def get_face_embeddings_batch(user_id: str, face_ids: List[str]) -> Dict[str, List[float]]:
    """Batch point-read for a BOUNDED list of face_ids (one person's faceIds,
    never a full-partition scan) -- avoids turning a per-person embedding
    refresh into one point-read per face on top of the existing per-face
    metadata point-read it's paired with (same N+1 shape already fixed
    elsewhere for face metadata; this prevents reintroducing it here for
    embeddings specifically). One OR-filtered query instead of len(face_ids)
    separate round trips."""
    face_embeddings_table_client = _CTX.get('face_embeddings_table_client')
    ids = [str(fid) for fid in (face_ids or []) if str(fid or '').strip()]
    if face_embeddings_table_client is None or not ids:
        return {}
    result: Dict[str, List[float]] = {}
    if len(ids) > 1 and _library_row_count(user_id) >= _EMBEDDING_POINT_READ_MIN_ROWS:
        # A RowKey-OR query walks the whole embeddings partition (about 600 ms at 17k photos), and the purge
        # of a few photos asks it once per affected person. Point reads always hit the row index.
        def _one(face_id: str):
            try:
                return face_id, face_embeddings_table_client.get_entity(user_id, face_id)
            except ResourceNotFoundError:
                return face_id, None
            except Exception:
                return face_id, None
        with ThreadPoolExecutor(max_workers=min(16, len(ids))) as pool:
            for face_id, row in pool.map(_one, ids):
                if row is None:
                    continue
                try:
                    result[face_id] = json.loads(row.get('embedding', '[]') or '[]')
                except Exception:
                    result[face_id] = []
        return result
    # Chunked, not one giant OR-filter -- a person with an unusually large
    # face count shouldn't produce an unbounded query string.
    chunk_size = 50
    for start in range(0, len(ids), chunk_size):
        chunk = ids[start:start + chunk_size]
        clauses = ' or '.join(f"RowKey eq '{_escape_odata(fid)}'" for fid in chunk)
        query = f"PartitionKey eq '{_escape_odata(user_id)}' and ({clauses})"
        try:
            rows = list(face_embeddings_table_client.query_entities(query))
        except Exception:
            continue
        for row in rows:
            face_id = str(row.get('RowKey') or '')
            if not face_id:
                continue
            try:
                result[face_id] = json.loads(row.get('embedding', '[]') or '[]')
            except Exception:
                result[face_id] = []
    return result


def _store_hash_index(user_id: str, file_hash: str, filename: str) -> None:
    """Record filename <- fileHash so a later detect_duplicates() call is an
    O(1) point lookup instead of a partition scan. Best-effort: dedup still
    works (just slower, via the fallback scan) if this write fails."""
    hash_index_table_client = _CTX.get('hash_index_table_client')
    if hash_index_table_client is None or not file_hash or not filename:
        return
    from upload_hash_snapshot import CONTROL_ROWS
    if file_hash in CONTROL_ROWS:
        return
    try:
        hash_index_table_client.upsert_entity({
            'PartitionKey': user_id,
            'RowKey': file_hash,
            'filename': filename,
        })
    except Exception:
        pass


def delete_hash_index_entry(user_id: str, file_hash: str) -> None:
    """Drop the dedup-index row for a deleted photo so its hash doesn't keep
    matching new uploads (detect_duplicates self-heals a stale row too, but
    proactive cleanup keeps the index from accreting dead rows)."""
    hash_index_table_client = _CTX.get('hash_index_table_client')
    if hash_index_table_client is None or not file_hash:
        return
    try:
        from upload_hash_snapshot import delete_hash
        delete_hash(hash_index_table_client, user_id, file_hash)
    except Exception:
        pass


def delete_hash_index_entries(user_id: str, file_hashes) -> None:
    """delete_hash_index_entry for a batch of photos (see upload_hash_snapshot.delete_hashes)."""
    hash_index_table_client = _CTX.get('hash_index_table_client')
    hashes = [h for h in file_hashes if h]
    if hash_index_table_client is None or not hashes:
        return
    try:
        from upload_hash_snapshot import delete_hashes
        delete_hashes(hash_index_table_client, user_id, hashes)
    except Exception:
        pass


def _store_filename_owner(user_id: str, filename: str, file_hash: str) -> None:
    """Record filename -> (owner library, fileHash) so a later
    _resolve_filename_for_upload() collision check is scoped to just this one
    filename instead of scanning the entire metadata table."""
    filename_owners_table_client = _CTX.get('filename_owners_table_client')
    if filename_owners_table_client is None or not filename:
        return
    try:
        filename_owners_table_client.upsert_entity({
            'PartitionKey': filename,
            'RowKey': user_id,
            'fileHash': file_hash,
        })
    except Exception:
        pass


def delete_filename_owner_entry(user_id: str, filename: str) -> None:
    """Drop this library's filename-ownership row for a deleted photo."""
    filename_owners_table_client = _CTX.get('filename_owners_table_client')
    if filename_owners_table_client is None or not filename:
        return
    try:
        filename_owners_table_client.delete_entity(partition_key=filename, row_key=user_id)
    except Exception:
        pass


def _table_int(value: int):
    # Table Storage maps a bare Python int to Int32; sizes over 2 GiB need an explicit Int64.
    value = int(value)
    return EntityProperty(value, EdmType.INT64) if abs(value) > 2**31 - 1 else value


def reset_received_ranges(user_id: str, filename: str, total_size: int, expected_hash: Optional[str] = None) -> None:
    _require_context()
    metadata_table_client = _CTX['metadata_table_client']
    try:
        entity = metadata_table_client.get_entity(partition_key=user_id, row_key=filename)
    except Exception:
        entity = {'PartitionKey': user_id, 'RowKey': filename}
    entity['received_ranges'] = json.dumps([])
    entity['upload_total_size'] = _table_int(total_size)
    entity['upload_started_at'] = datetime.now(timezone.utc).isoformat()
    if expected_hash:
        entity['upload_sha256_expected'] = expected_hash
    metadata_table_client.upsert_entity(entity)


def reset_upload_tracking_and_reserve_blob(
    user_id: str,
    filename: str,
    total_size: int,
    expected_hash: Optional[str] = None,
    initial_metadata: Optional[Dict] = None,
) -> Optional[str]:
    """Fresh-upload version of /upload/init's per-file bookkeeping: does the
    combined work of reset_received_ranges() + reserve_pending_anonymous_blob()
    against a single fetch of the metadata row instead of each function
    re-reading (and re-writing) it separately. Those two still exist standalone
    for their own tests/callers; this is just the fast path for the common
    case (a brand-new upload, not a resume) where both need to run back to
    back on the same row anyway.
    """
    _require_context()
    metadata_table_client = _CTX['metadata_table_client']
    if not user_id or not filename:
        return None
    try:
        entity = metadata_table_client.get_entity(partition_key=user_id, row_key=filename)
    except Exception:
        entity = {'PartitionKey': user_id, 'RowKey': filename}

    from wave_policy import finalization_check
    live_intake=finalization_check()
    intake_etag=getattr(entity,'metadata',{}).get('etag')
    if live_intake and _is_deletion_tombstone(entity):
        raise ValueError('Photo deletion is in progress')

    # See reserve_pending_anonymous_blob's docstring: only the transient pending
    # field is reusable here, and only when its recorded content hash matches
    # this upload's -- otherwise it belongs to a different, still-in-flight
    # upload that happens to share this filename, and reusing it would stage
    # two unrelated files' chunks onto the same blob. Captured before the
    # mutations below overwrite upload_sha256_expected with the new value.
    existing = str(entity.get(PENDING_ANONYMOUS_BLOB_FIELD) or '').strip()
    existing_hash = str(entity.get('upload_sha256_expected') or '').strip()
    reuse = (bool(existing) and not _upload_cleanup_owns_blob(entity, existing)
             and not _pending_blob_adopted_elsewhere(user_id, filename, existing)
             and (not expected_hash or not existing_hash or existing_hash == expected_hash))

    entity['received_ranges'] = json.dumps([])
    entity['upload_total_size'] = _table_int(total_size)
    entity['upload_started_at'] = datetime.now(timezone.utc).isoformat()
    if expected_hash:
        entity['upload_sha256_expected'] = expected_hash

    anonymous_blob_name = existing if reuse else generate_library_blob_name(user_id)
    entity[PENDING_ANONYMOUS_BLOB_FIELD] = anonymous_blob_name
    entity.update(initial_metadata or {})

    try:
        if live_intake:
            finalization_check()
            if intake_etag:
                metadata_table_client.update_entity(entity,mode=UpdateMode.REPLACE,etag=intake_etag,
                    match_condition=MatchConditions.IfNotModified,timeout=30,retry_total=0)
            else:metadata_table_client.create_entity(entity,timeout=30,retry_total=0)
        else:metadata_table_client.upsert_entity(entity)
    except Exception:
        if live_intake or initial_metadata:
            raise
        return anonymous_blob_name
    return anonymous_blob_name


def reset_upload_tracking_and_reserve_blobs_batch(
    user_id: str,
    files: List[Dict[str, object]],
) -> Dict[str, str]:
    """Batched version of reset_upload_tracking_and_reserve_blob for
    /upload/init-batch: one query to fetch every existing row for this chunk
    of filenames, one transactional batch write to commit all of them --
    instead of a read + write PER FILE. Meant to be called once per ~10-15
    file chunk, not once per file.

    `files` is a list of {'filename', 'total_size', 'expected_hash', 'is_fresh'}
    dicts (all for the same user_id/partition, which submit_transaction
    requires). Returns {filename: anonymous_blob_name}.
    """
    _require_context()
    metadata_table_client = _CTX['metadata_table_client']
    if not user_id or not files:
        return {}

    from wave_policy import finalization_check
    live_intake=finalization_check()

    filenames = [str(f['filename']) for f in files]
    existing_by_name: Dict[str, Dict] = {}
    or_clause = ' or '.join(f"RowKey eq '{_escape_odata(name)}'" for name in filenames)
    try:
        rows = metadata_table_client.query_entities(
            f"PartitionKey eq '{_escape_odata(user_id)}' and ({or_clause})"
        )
        for row in rows:
            existing_by_name[str(row.get('RowKey') or '')] = row if live_intake else dict(row)
    except Exception:
        if live_intake:raise
        existing_by_name = {}

    anonymous_blob_names: Dict[str, str] = {}
    operations = []
    for f in files:
        filename = str(f['filename'])
        entity = existing_by_name.get(filename) or {'PartitionKey': user_id, 'RowKey': filename}
        intake_etag=getattr(entity,'metadata',{}).get('etag')
        if live_intake and _is_deletion_tombstone(entity):raise ValueError('Photo deletion is in progress')
        expected_hash = f.get('expected_hash')

        # See reserve_pending_anonymous_blob's docstring: never fall back to a
        # permanent anonymousImageId here -- these are all fresh uploads, and a
        # prior, unrelated, already-finalized photo under this same filename
        # must not have its blob silently reused/overwritten. Same reasoning
        # extends to a pending (not yet finalized) reservation: only reuse it
        # if its recorded hash matches this file's, otherwise it belongs to a
        # different, still-in-flight upload sharing this filename. Captured
        # before the mutations below overwrite upload_sha256_expected.
        existing_blob = str(entity.get(PENDING_ANONYMOUS_BLOB_FIELD) or '').strip()
        existing_hash = str(entity.get('upload_sha256_expected') or '').strip()
        reuse = (bool(existing_blob) and not _upload_cleanup_owns_blob(entity, existing_blob)
                 and not _pending_blob_adopted_elsewhere(user_id, filename, existing_blob)
                 and (not expected_hash or not existing_hash or existing_hash == expected_hash))

        if f.get('is_fresh'):
            entity['received_ranges'] = json.dumps([])
            entity['upload_total_size'] = _table_int(f['total_size'])
            entity['upload_started_at'] = datetime.now(timezone.utc).isoformat()
            if expected_hash:
                entity['upload_sha256_expected'] = expected_hash

        anonymous_blob_name = existing_blob if reuse else generate_library_blob_name(user_id)
        entity[PENDING_ANONYMOUS_BLOB_FIELD] = anonymous_blob_name
        entity.update(f.get('initial_metadata') or {})
        anonymous_blob_names[filename] = anonymous_blob_name
        if live_intake:
            operations.append(('update',entity,dict(mode=UpdateMode.REPLACE,etag=intake_etag,
                match_condition=MatchConditions.IfNotModified)) if intake_etag else ('create',entity))
        else:operations.append(('upsert', entity))

    try:
        if live_intake:
            finalization_check()
            metadata_table_client.submit_transaction(operations,timeout=30,retry_total=0)
        else:metadata_table_client.submit_transaction(operations)
    except Exception:
        if live_intake:raise
        # A transaction is all-or-nothing -- if the batch itself failed (rare:
        # a real Azure error, not an app bug), fall back to committing each
        # entity individually so this chunk's files still work, just without
        # the round-trip savings for this one chunk.
        for _, entity in operations:
            try:
                metadata_table_client.upsert_entity(entity)
            except Exception:
                if entity.get('processingIsolated') is True:
                    raise
                pass
    return anonymous_blob_names
