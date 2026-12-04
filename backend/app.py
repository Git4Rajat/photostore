import base64
import hashlib
import hmac
import html
import io
import json
import mimetypes
import os
import random
import re
import secrets
import signal
import tempfile
import zipfile
import time
_APP_IMPORT_STARTED_AT = time.monotonic()
import logging
import threading
try:
    import resource  # POSIX-only; ipworker always runs in a Linux container
except ImportError:
    resource = None
import unicodedata
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from collections import deque
from contextlib import ExitStack
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote as _urlquote, urlparse

from azure.core import MatchConditions
from azure.core.exceptions import AzureError, ResourceExistsError, ResourceModifiedError, ResourceNotFoundError
from azure.data.tables import TableServiceClient, UpdateMode
from azure.identity import DefaultAzureCredential
from azure.storage.blob import (
    BlobSasPermissions, BlobServiceClient, ContainerSasPermissions, UserDelegationKey,
    generate_blob_sas, generate_container_sas,
)
from azure.storage.queue import QueueServiceClient
from flask import Flask, Response, g, has_request_context, jsonify, make_response, request, stream_with_context
from auth_utils import validate_bearer_token as validate_entra_bearer_token
import password_auth
import email_utils
import library_utils
from index_ownership import catalog_publisher
import library_revision_scope
import processing_diagnostics
from index_publication import serialize_catalog
import automatic_index_updates
import recent_writes
from automatic_index_updates import quiesced_cleanup
from ipworker_metrics import Metrics as IpworkerMetrics, replica_identity, resource_sample
from ordering_utils import (
    order_photo_entries,
    metadata_capture_datetime,
    metadata_capture_source,
    metadata_upload_datetime,
    epoch_millis_to_iso,
    capture_iso,
)
from timeline_metadata import TimelineAccumulator, build_timeline_summary
from image_utils import (
    BROWSER_UNVIEWABLE_EXTENSIONS,
    RAW_EXTENSIONS_CINEMA,
    RAW_EXTENSIONS_RAWPY,
    VIDEO_EXTENSIONS,
    GRID_CONTENT_TYPE,
    allowed_file,
    convert_image_to_jpeg,
    create_grid_image_data,
    crop_face_thumbnail,
    create_placeholder_thumbnail,
    extract_raw_native_preview_bytes,
    is_video_file,
)
import vision_utils
import place_names
import table_fast_read
from search_utils import (
    build_semantic_text,
    cosine_similarity,
    lexical_search_score,
    row_text_features,
    parse_json_list,
    parse_tags,
    parse_search_query,
    visible_tags,
)
from storage_utils import (
    configure_storage,
    apply_client_processing_results_for_file,
    get_photo_embeddings,
    delete_embeddings_entry,
    get_face_embedding,
    get_face_embeddings_batch,
    delete_face_embeddings_entry,
    get_face_ids_for_filename,
    _set_face_ids_for_filename,
    _face_filename_mutations,
    _renew_face_filename_mutations,
    _renew_face_filename_write,
    _finish_face_filename_write,
    _remove_face_person_member,
    reconcile_face_filename_indexes_batch,
    PHOTO_LIST_SELECT_FIELDS,
    get_user_listing_index,
    download_media_bytes,
    upload_file_to_blob,
    download_file_from_blob,
    finalize_uploaded_file,
    get_media_properties,
    claim_processing_lease,
    heartbeat_processing_lease,
    PhotoNotFoundError,
    reset_received_ranges,
    reset_upload_tracking_and_reserve_blob,
    reset_upload_tracking_and_reserve_blobs_batch,
    release_processing_lease,
    update_processing_status,
    upload_media_file,
    prime_available_vector_indexes,
    refresh_user_vector_index,
    refresh_user_search_db_incremental,
    get_vector_index_blob_location,
    invalidate_user_vector_index_cache,
    delete_user_vector_index_data,
    touch_user_search_indexes_state,
    flush_all_dirty_filename_buffers,
    metadata_updates_affect_search_indexes,
    _photo_processing_complete,
    metadata_updates_affect_sort_index,
    touch_user_sort_index_dirty,
    get_user_sort_index,
    get_sort_index_blob_location,
    delete_user_sort_index_data,
    get_user_access_index,
    delete_user_access_index_data,
    touch_user_albums_index_state,
    get_user_albums_index,
    get_albums_index_blob_location,
    delete_user_albums_index_data,
    touch_user_people_index_state,
    get_user_people_index,
    get_people_index_blob_location,
    delete_user_people_index_data,
    touch_user_people_embedding_index_state,
    get_user_people_embedding_index,
    refresh_user_people_embedding_index,
    delete_user_people_embedding_index_data,
    get_user_lexical_index,
    get_lexical_index_blob_location,
    invalidate_user_lexical_index_cache,
    delete_user_lexical_index_data,
    prime_all_user_indexes_sequentially,
    get_user_index_readiness,
    get_index_manifest_summary,
    get_user_index_build_state,
    index_prime_in_progress,
    store_explore_summary,
    load_explore_summary,
    store_timeline_summary,
    warm_user_index_files_async,
    lookup_access_entries,
    access_index_is_dirty,
    iter_library_rows,
    stream_library_artifacts,
    ListingSink,
    ensure_user_sort_index_current as storage_utils_ensure_sort_current,
    _SORT_INDEX_SCHEMA_VERSION as SORT_INDEX_SCHEMA_VERSION,
    _load_sort_index_manifest,
    _load_lexical_index_manifest,
    load_timeline_summary,
    delete_user_explore_summary_data,
    get_user_tag_embedding_index,
    delete_user_tag_embedding_index_data,
    nearest_tags_for_word,
    vector_search_candidates,
    reserve_pending_anonymous_blob,
    read_pending_anonymous_blob,
    resolve_physical_blob_name,
    original_filename_for_anonymous_id,
    invalidate_image_names_cache,
    delete_image_name_mapping,
    delete_hash_index_entry,
    delete_filename_owner_entry,
    list_known_file_hashes,
    LOCAL_VISION_FALLBACK_MODEL,
    LOCAL_VISION_FALLBACK_TAXONOMY_VERSION,
    LOCAL_VISION_FALLBACK_RUNTIME,
    PHOTO_EMBEDDING_MODEL_VERSION,
    PHOTO_EMBEDDING_DIMENSION,
)
from pillow_heif import register_heif_opener
from PIL import Image, ImageOps
from werkzeug.utils import secure_filename
from exif_utils import (
    extract_gps_decimal_from_exif,
    exif_summary,
    parse_exif_data,
)
# run_clustering_worker/run_ipworker each call this themselves, but the main
# "backend" role (gunicorn running this Flask app directly) never did --
# Flask's default app.logger has no handler/level configured until something
# sets one up, so every app.logger.info(...) call (including the per-request
# phase-timing logs on the three upload endpoints) was being silently
# dropped in production. WARNING/ERROR calls still appeared because of
# Werkzeug/gunicorn's own default handling, which masked the gap until a
# 2026-08-30 Log Analytics query came back with zero "timings" lines despite
# a live, active upload. Matches run_clustering_worker/run_ipworker's exact
# LOG_LEVEL env var pattern.
#
# force=True because a first attempt at this fix (without it) still produced
# zero INFO lines live: gunicorn configures its own logging before importing
# the WSGI app, which leaves the root logger already holding handlers by the
# time this module-level call runs -- plain basicConfig() silently no-ops
# whenever the root logger already has any handler, regardless of level.
# force=True tears those down and installs this configuration instead.
logging.basicConfig(
    level=os.getenv('LOG_LEVEL', 'INFO').upper(),
    format='%(asctime)s %(levelname)s %(name)s %(message)s',
    force=True,
)
# The azure-sdk HTTP pipeline logs a full request/response dump (URL, every
# header, one log line each) at INFO on every single blob/table/queue call --
# previously invisible because the root logger defaulted to WARNING, so this
# fix's INFO level silently turned it on everywhere (backend/worker/ipworker
# all share this module). A job doing thousands of SDK calls back-to-back
# (e.g. _execute_library_download's per-file blob downloads and per-block ZIP
# part uploads) was found live generating tens of thousands of these lines in
# minutes -- real, unrelated resource pressure on top of the job's own work.
# Setting the level on the shared 'azure' parent logger (not each per-role
# basicConfig call above/below) survives every basicConfig(force=True) call
# in this module, since force=True only resets the root logger's handlers,
# not another logger's already-set level.
logging.getLogger('azure').setLevel(logging.WARNING)
app = Flask(__name__)


@app.before_request
def _wave_install_barrier():
    if (os.getenv('UPLOAD_WAVE_BOOTSTRAP_PENDING','').lower()=='true'
            and request.path.rstrip('/')!='/health'):
        return jsonify(error='Wave deployment bootstrap is pending'),503

# Belt-and-suspenders alongside the basicConfig(force=True) above: Flask's
# own app.logger can carry an independent level/handler (attached lazily by
# Flask/Werkzeug) that would otherwise keep filtering out INFO regardless of
# the root logger's configuration.
app.logger.setLevel(os.getenv('LOG_LEVEL', 'INFO').upper())
# The app always runs behind the Azure Container Apps ingress (a single trusted
# reverse proxy) in production. Honor its X-Forwarded-* headers so request.is_secure,
# request.host, and the client IP reflect the real external request. In local
# development there is no proxy, so these headers are absent and behavior is unchanged.
from werkzeug.middleware.proxy_fix import ProxyFix
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
# Behind Cloudflare the ingress only sees a Cloudflare edge; recover the visitor.
from cloudflare_proxy import CloudflareClientIP
app.wsgi_app = CloudflareClientIP(app.wsgi_app)
# Refuse traffic that did not pass through Cloudflare when a shared secret is set.
from cloudflare_proxy import OriginSecretGate, origin_auth_headers
app.wsgi_app = OriginSecretGate(app.wsgi_app, os.getenv('ORIGIN_AUTH_SECRET', ''))
worker_logger = logging.getLogger(__name__)
import album_store
import grid_images
import share_snapshot
import cost_estimate
import perf_instrumentation
import table_scan
import storage_utils as storage_utils_module
perf_instrumentation.install(app)
placeholder_bytes = create_placeholder_thumbnail()

# Face embeddings are unit-normalized before clustering. Browser-generated
# embeddings are the clustering source of truth now, so version gating must stay
# strict and avoid comparing mixed embedding sources.


def _resolve_people_cluster_preset() -> str:
    preset = os.getenv('PEOPLE_CLUSTER_PRESET', 'strictest').strip().lower()
    return preset if preset in {'strictest', 'strict', 'balanced', 'loose'} else 'strictest'


def _resolve_people_cluster_config() -> Dict[str, object]:
    # Calibrated against the real browser-hybrid-arcface-faceapi-v2 similarity
    # distribution (see backend/scripts/calibrate_face_thresholds.py). On real
    # data, the SAME person across photos sits at cosine sim ~0.65-0.95, while
    # DIFFERENT people (two faces in one photo) top out around ~0.59. So a link
    # threshold in the 0.68-0.78 band (eps = 1 - sim, i.e. distance 0.22-0.32)
    # separates them. ``eps`` gathers DBSCAN candidates; ``absolute_max_pair_distance``
    # is the complete-linkage ceiling that then splits any chained cluster so a
    # bigger eps can never fuse two identities. The old 0.03/0.99 values were
    # tuned for the v1 double-normalization bug (unrelated faces scored ~0.98)
    # and left every face in its own singleton once v2 fixed the embeddings.
    presets = {
        'strictest': {
            # Prefer false negatives: only very confident same-person links.
            'eps': 0.24,
            'absolute_max_pair_distance': 0.22,
            'match_threshold': 0.80,
            'match_margin': 0.08,
            'assign_threshold': 0.80,
            'assign_margin': 0.08,
        },
        'strict': {
            # Favor false negatives over false merges.
            'eps': 0.28,
            'absolute_max_pair_distance': 0.26,
            'match_threshold': 0.76,
            'match_margin': 0.07,
            'assign_threshold': 0.78,
            'assign_margin': 0.07,
        },
        'balanced': {
            'eps': 0.32,
            'absolute_max_pair_distance': 0.30,
            'match_threshold': 0.72,
            'match_margin': 0.06,
            'assign_threshold': 0.74,
            'assign_margin': 0.06,
        },
        'loose': {
            'eps': 0.38,
            'absolute_max_pair_distance': 0.36,
            'match_threshold': 0.66,
            'match_margin': 0.05,
            'assign_threshold': 0.68,
            'assign_margin': 0.05,
        },
    }
    preset = _resolve_people_cluster_preset()
    defaults = presets[preset]
    strictest = presets['strictest']

    def _resolve_float(name: str, default: float) -> float:
        raw = os.getenv(name, '').strip()
        if not raw:
            return float(default)
        try:
            return float(raw)
        except Exception:
            return float(default)

    eps = _resolve_float('PEOPLE_CLUSTER_EPS', defaults['eps'])
    absolute_max_pair_distance = _resolve_float(
        'PEOPLE_CLUSTER_ABSOLUTE_MAX_PAIR_DISTANCE',
        defaults['absolute_max_pair_distance'],
    )
    match_threshold = _resolve_float('PEOPLE_MATCH_THRESHOLD', defaults['match_threshold'])
    match_margin = _resolve_float('PEOPLE_MATCH_MARGIN', defaults['match_margin'])
    assign_threshold = _resolve_float('PEOPLE_CLUSTER_ASSIGN_THRESHOLD', defaults['assign_threshold'])
    assign_margin = _resolve_float('PEOPLE_CLUSTER_ASSIGN_MARGIN', defaults['assign_margin'])

    if preset == 'strictest':
        eps = min(eps, strictest['eps'])
        absolute_max_pair_distance = min(absolute_max_pair_distance, strictest['absolute_max_pair_distance'])
        match_threshold = max(match_threshold, strictest['match_threshold'])
        match_margin = max(match_margin, strictest['match_margin'])
        assign_threshold = max(assign_threshold, strictest['assign_threshold'])
        assign_margin = max(assign_margin, strictest['assign_margin'])

    return {
        'preset': preset,
        'eps': eps,
        'absolute_max_pair_distance': absolute_max_pair_distance,
        'match_threshold': match_threshold,
        'match_margin': match_margin,
        'assign_threshold': assign_threshold,
        'assign_margin': assign_margin,
    }


def _resolve_people_cluster_job_params(eps=None, min_samples=2) -> Tuple[float, int]:
    try:
        requested_eps = PEOPLE_CLUSTER_EPS if eps is None else float(eps)
    except Exception:
        requested_eps = PEOPLE_CLUSTER_EPS
    effective_eps = min(float(requested_eps), float(PEOPLE_CLUSTER_EPS))
    try:
        requested_min_samples = int(min_samples)
    except Exception:
        requested_min_samples = 2
    effective_min_samples = max(2, requested_min_samples)
    return effective_eps, effective_min_samples


_PEOPLE_CLUSTER_CONFIG = _resolve_people_cluster_config()
PEOPLE_CLUSTER_PRESET = str(_PEOPLE_CLUSTER_CONFIG['preset'])
# Keep the default strictest so similar-looking but different people stay
# separate unless an environment override explicitly tightens clustering even
# further.
PEOPLE_CLUSTER_EPS = float(_PEOPLE_CLUSTER_CONFIG['eps'])
# Extra guardrail: do not keep members in the same cluster if they are farther
# apart than this absolute cosine-distance ceiling.
PEOPLE_CLUSTER_ABSOLUTE_MAX_PAIR_DISTANCE = float(_PEOPLE_CLUSTER_CONFIG['absolute_max_pair_distance'])
PEOPLE_CLUSTER_MAX_PAIR_DISTANCE = float(os.getenv('PEOPLE_CLUSTER_MAX_PAIR_DISTANCE', str(PEOPLE_CLUSTER_ABSOLUTE_MAX_PAIR_DISTANCE)))
# Separate, looser DBSCAN epsilon for landmark-2pt-tier faces (extreme head
# poses where 5-point alignment was measured to actively hurt the embedding --
# see faceAlignment history). Calibrated directly against real data: 3 real
# confirmed-same-person 2pt embeddings scored cosine distance 0.45-0.49 from
# each other, while 2 different-person comparisons scored 0.88+ -- a wide,
# safe gap. 0.60 sits comfortably in the middle. This is intentionally NOT
# comparable to PEOPLE_CLUSTER_EPS (which is calibrated for 5-point's own,
# much tighter distance range) -- the two tiers are clustered in separate
# DBSCAN passes specifically because cross-tier distances were measured to be
# unreliable (same person, 5pt-vs-2pt, ranged 0.44-0.91 -- indistinguishable
# from noise), so they must never be compared directly against one eps.
PEOPLE_CLUSTER_EPS_2PT = float(os.getenv('PEOPLE_CLUSTER_EPS_2PT', '0.60'))
# DBSCAN epsilon for landmark-5pt-mp (ipworker's MediaPipe-aligned tier --
# same AdaFace weights as landmark-5pt, different landmark source; see
# ipwork_face.py). Deliberately its OWN tier, not merged into
# PEOPLE_CLUSTER_EPS, because real calibration data showed messier separation
# than the browser's own tier. Calibrated twice against real photos (via
# backend/scripts/calibrate_ipworker_face_tier.py's sibling analysis):
#   - first pass: 4 people, 9 photos -- same-person 0.53-0.98 cosine
#     similarity, different-person up to 0.80 (3 of the 4 people happened to
#     look visually similar: young men, dark hair, beards).
#   - second pass, broadened specifically to de-risk the first pass's small/
#     skewed sample: 7 people, 13 photos (added a woman and more head-angle
#     variety, including one full-profile shot MediaPipe couldn't align at
#     all -- see landmark-2pt-mp note below). Same-person 8 pairs: min 0.53,
#     median 0.80, max 0.98. Different-person 83 pairs: p95 0.75, max 0.80.
#     The 0.18 eps below (needs >=0.82 similarity) clears BOTH passes' worst
#     different-person pair with margin, while still auto-clustering the
#     easy/burst-shot same-person pairs (4 of 8 in the second pass).
# No single eps cleanly separates hard same-person pairs from the hardest
# different-person pairs in either sample. Set conservatively tight so this
# tier starts by under-clustering (same person split across singletons --
# safe, user can manually merge) never over-clustering (different people
# wrongly merged -- unsafe, hard to notice) -- matching this codebase's
# existing bias for automatic merges (see MIN_AUTO_FACE_MERGE_SIMILARITY).
# Alignment crops were visually inspected and looked correctly centered/
# upright, so the overlap reflects genuine embedding-space demographic
# similarity in a still-small sample, not a pipeline bug.
# Revisit with calibrate_face_thresholds.py (filtering on this tier's distinct
# modelTaxonomyVersion, FACE_EMBEDDING_MODEL_TAXONOMY_VERSION in
# ipwork_face.py) once enough real landmark-5pt-mp faces accumulate to
# calibrate from a larger, more representative sample than 7 people.
PEOPLE_CLUSTER_EPS_MP = float(os.getenv('PEOPLE_CLUSTER_EPS_MP', '0.18'))
# DBSCAN epsilon for landmark-2pt-mp (ipworker's MediaPipe eyes-only fallback,
# used when 5-point alignment fails -- see landmark-2pt-mp note above
# PEOPLE_CLUSTER_ALIGNMENT_TIERS). Calibrated 2026-10-04 against this tier's
# first real production sample: 17,194 clusterable landmark-2pt-mp faces,
# 123,207 total face rows scanned. SAME-PHOTO pairs (two faces in one image --
# near-certain different people) reached p99=+0.562 cosine similarity, a
# materially higher noise floor than landmark-5pt-mp's. The naive p99+0.03
# formula (calibrate_face_thresholds.py's default suggestion) was rejected: it
# landed at eps=0.408 (needs only >=0.592 similarity), a margin too thin to
# trust blind. Manually inspected the script's top-30 cross-photo pairs by
# downloading and cropping the actual images: nearly every pair at
# similarity>=0.98 turned out to be the SAME photo stored under two different
# filenames (identical bbox/confidence to 3 decimal places -- a duplicate-
# upload/dedup gap, not a same-person signal) rather than a genuine two-photo
# match. The one pair in that top-30 list that was NOT a duplicate (different
# bbox, different confidence) was a confirmed same-person pair (same shoot,
# different frame) scoring +0.983 -- a full 0.42 above the real negative
# ceiling. 0.22 (needs >=0.78 similarity) clears that negative ceiling with a
# healthy margin while comfortably catching that confirmed positive.
#
# KNOWN GAP (tracked, not yet fixed as of 2026-10-04): this eps only governs
# the periodic DBSCAN maintenance pass below. Live incremental assignment
# (faiss_assignment.FaissAssigner/AssignmentConfig, driven by the worker
# role's people_incremental_assign jobs) does NOT look up a per-tier
# threshold at all -- every tier's live match decision uses one blanket
# PEOPLE_CLUSTER_ASSIGN_THRESHOLD regardless of which alignment tier a face
# belongs to. On this account that currently resolves to 0.62 (PEOPLE_CLUSTER_
# PRESET=loose), only 0.058 above this tier's measured +0.562 negative
# ceiling -- a real false-merge risk for landmark-2pt-mp specifically, even
# though 0.62 is presumably fine for landmark-5pt/-5pt-mp's tighter natural
# separation. Enabled anyway at the user's explicit call (ship now, fix
# thresholds later) -- the real fix is making FaissAssigner tier-aware
# (a per-tier threshold/margin instead of one shared AssignmentConfig value),
# not something to paper over with a single global bump that would also
# affect every other tier. Revisit with calibrate_face_thresholds.py
# --alignment-tier landmark-2pt-mp once more production data accumulates, and
# fix the duplicate-photo gap found during this calibration separately (it
# inflated this tier's apparent fragmentation risk and is worth its own look).
PEOPLE_CLUSTER_EPS_2PT_MP = float(os.getenv('PEOPLE_CLUSTER_EPS_2PT_MP', '0.22'))

register_heif_opener()

MAX_UPLOAD_FILE_BYTES = int(os.getenv('MAX_UPLOAD_FILE_BYTES', str(5 * 1024 * 1024 * 1024)))
DIRECT_UPLOAD_SAS_MINUTES = int(os.getenv('DIRECT_UPLOAD_SAS_MINUTES', '360'))
UPLOAD_TMP_DIR = os.getenv('UPLOAD_TMP_DIR', '/tmp/photostore-uploads')

STORAGE_ACCOUNT_NAME = os.getenv('STORAGE_ACCOUNT_NAME') or os.getenv('AZURE_STORAGE_ACCOUNT_NAME')
STORAGE_CONNECTION_STRING = os.getenv('AZURE_STORAGE_CONNECTION_STRING') or os.getenv('AzureWebJobsStorage')
IMAGE_CONTAINER = os.getenv('IMAGE_CONTAINER', 'images')
THUMBNAIL_CONTAINER = os.getenv('THUMBNAIL_CONTAINER', 'thumbnails')
METADATA_TABLE = os.getenv('METADATA_TABLE', 'photometadata')
# Per-photo embedding vectors: PartitionKey=user_id, RowKey=filename. Split out
# of METADATA_TABLE because these are large JSON float-array columns read only
# by the vector-index rebuild (and a rare cold-start fallback), never by
# gallery/lexical-search browsing -- keeping them on the display row bloated
# every full-row read/scan for no benefit to the reader. See storage_utils.py's
# _extract_and_store_embeddings.
EMBEDDINGS_TABLE = os.getenv('EMBEDDINGS_TABLE', 'photoembeddings')
# Same reasoning as EMBEDDINGS_TABLE above, for face-recognition embeddings
# instead of photo-level ones: a 512-float JSON array on every photofaces row
# shrinks Table Storage's effective page size well below its 1000-row cap,
# inflating round-trip counts for any scan over the partition. Confirmed live
# 2026-10-01 on microsvcpoc-dev at 99k+ face rows -- the dominant cost behind
# three separate uncached-scan bugs fixed the same day. See storage_utils.py's
# _extract_and_store_face_embedding.
FACE_EMBEDDINGS_TABLE = os.getenv('FACE_EMBEDDINGS_TABLE', 'photofaceembeddings')
# Dirty-set tracking for incremental search-index rebuilds: PartitionKey=
# f"{user_id}:vector" or f"{user_id}:lexical", RowKey=filename. The vector and
# lexical indexes used to be rebuilt as an all-or-nothing full re-scan/re-embed
# of the whole library on ANY single-photo edit (a rating change on 1 photo
# re-embedded the other 35,999). Each edit now marks just its own filename
# dirty in both partitions; a rebuild only re-fetches/re-embeds the dirty set
# and merges it into the existing snapshot, clearing its own partition when
# done -- kept separate per index kind so the vector rebuild consuming its
# dirty set doesn't blind the lexical rebuild to the same changes (they run on
# independent schedules). See touch_user_search_indexes_state.
SEARCH_INDEX_DIRTY_TABLE = os.getenv('SEARCH_INDEX_DIRTY_TABLE', 'photosearchdirty')
PEOPLE_DIRTY_SET_TABLE = os.getenv('PEOPLE_DIRTY_SET_TABLE', 'peopledirtyset')  # Tracks which people need incremental rebuild
ALBUMS_DIRTY_SET_TABLE = os.getenv('ALBUMS_DIRTY_SET_TABLE', 'albumsdirtyset')  # Tracks which albums need incremental rebuild
ALBUMS_TABLE = os.getenv('ALBUMS_TABLE', 'photoalbums')
# Public-share-link index: PartitionKey=publicToken, RowKey='owner' -> (userId,
# albumId), so a public share view is an O(1) point read instead of an
# unscoped `publicToken eq '...'` scan of every account's albums.
ALBUM_TOKEN_INDEX_TABLE = os.getenv('ALBUM_TOKEN_INDEX_TABLE', 'photoalbumtokens')
PEOPLE_TABLE = os.getenv('PEOPLE_TABLE', 'photopeople')
FACE_TABLE = os.getenv('FACE_TABLE', 'photofaces')
# Keyed photo -> face-id lookup (PartitionKey=userId, RowKey=filename,
# faceIds=json array of photofaces RowKeys for that filename). Dual-written
# alongside every photofaces create/update/delete-by-filename so upload-side
# persistence and incremental-assignment lookups can do a bounded point read
# instead of filtering (or querying) the whole face partition by filename --
# see _store_client_face_entities and _face_ids_awaiting_person_assignment.
FACE_BY_FILENAME_TABLE = os.getenv('FACE_BY_FILENAME_TABLE', 'photofacebyfilename')
# One row per person-membership (PartitionKey=personId, RowKey=faceId,
# userId, addedAt), dual-written alongside every photopeople.faceIds mutation.
# photopeople.faceIds is a single JSON-encoded array on the person row --
# Azure Table strings cap at 64 KiB, so a sufficiently popular person's row
# can hard-fail outright, long before the library itself is especially large,
# and every read/write of it (merge, undo, repair, rep-embedding refresh,
# listing) re-serializes the whole thing regardless of how much of it
# actually changed. This table is additive/dual-write only for now --
# faceIds stays the source of truth every current reader uses; this just
# gives a future paginated reader (and bounded-exemplar rep refresh) an
# access path that doesn't require materializing a popular person's entire
# membership as one string.
PERSON_MEMBERS_TABLE = os.getenv('PERSON_MEMBERS_TABLE', 'photopersonmembers')
ALBUM_MEMBERS_TABLE = os.getenv('ALBUM_MEMBERS_TABLE', 'photoalbummembers')   # one row per photo of an album too big for its row
MERGE_TABLE = os.getenv('MERGE_TABLE', 'personmerges')
# Job status/progress rows: PartitionKey=userId (or libraryId for
# library_clean/library_download, which any member of a shared library must
# be able to check regardless of who started the job), RowKey=jobId. Used to
# live as PartitionKey='jobs' inside METADATA_TABLE -- one shared partition
# across every user, which forced every "is there an active job" check to
# scan and Python-filter the whole thing (213k+ rows, 17-33s/call). See
# _upsert_job_status.
JOBS_TABLE = os.getenv('JOBS_TABLE', 'photojobs')
UPLOAD_SESSIONS_TABLE = os.getenv('UPLOAD_SESSIONS_TABLE', 'photouploadsessions')
# CRUD requests below this size finish on the request thread. Larger requests
# are persisted as blob-backed jobs so queue messages stay far below Azure
# Queue Storage's message-size limit and workers can make bounded progress.
BULK_MUTATION_ASYNC_THRESHOLD = int(os.getenv('BULK_MUTATION_ASYNC_THRESHOLD', '2000'))
BULK_MUTATION_CHUNK_SIZE = max(1, int(os.getenv('BULK_MUTATION_CHUNK_SIZE', '500')))
BULK_MUTATION_MAX_ITEMS = max(
    BULK_MUTATION_ASYNC_THRESHOLD,
    int(os.getenv('BULK_MUTATION_MAX_ITEMS', '100000')),
)
# One row per user-triggered Workbench processing run (action, steps, scope,
# filename count/list, timestamp) -- durable history, modeled on MERGE_TABLE.
WORKBENCH_ACTIONS_TABLE = os.getenv('WORKBENCH_ACTIONS_TABLE', 'workbenchactions')
# Image-name anonymization: maps opaque UUID blob names <-> original filenames,
# partitioned per library. See storage_utils anonymization helpers.
IMAGE_NAMES_TABLE = os.getenv('IMAGE_NAMES_TABLE', 'photoimagenames')
# Upload dedup index: PartitionKey=library_id, RowKey=fileHash -> filename, for an
# O(1) exact-duplicate lookup on every finalize instead of a per-partition scan.
HASH_INDEX_TABLE = os.getenv('HASH_INDEX_TABLE', 'photofilehashes')
# Cross-tenant filename-collision index: PartitionKey=filename, RowKey=library_id,
# so /upload/finalize can check "does any OTHER library already own this filename"
# without scanning the entire metadata table.
FILENAME_OWNERS_TABLE = os.getenv('FILENAME_OWNERS_TABLE', 'photofilenameowners')
# Trash membership index: PartitionKey=user/library id, RowKey=filename (+ a '__init__' marker row).
# "Which photos are in trash" is a non-indexed property, so asking the metadata table scans the
# whole library server-side (~45 s at 130k photos even when the trash is empty).
TRASH_INDEX_TABLE = os.getenv('TRASH_INDEX_TABLE', 'phototrashindex')
# Multi-tenant library sharing (accounts, libraries, memberships, invites, audit).
USERS_TABLE = os.getenv('USERS_TABLE', 'photousers')
LIBRARIES_TABLE = os.getenv('LIBRARIES_TABLE', 'photolibraries')
MEMBERSHIPS_TABLE = os.getenv('MEMBERSHIPS_TABLE', 'photomemberships')
INVITES_TABLE = os.getenv('INVITES_TABLE', 'photoinvites')
AUDIT_TABLE = os.getenv('AUDIT_TABLE', 'photoaudit')
CLEAN_REQUESTS_TABLE = os.getenv('CLEAN_REQUESTS_TABLE', 'photolibraryclean')
ALLOWED_ORIGINS = os.getenv('ALLOWED_ORIGINS', 'http://localhost:3000,http://localhost:5173')
SPA_BASE_URL = os.getenv('SPA_BASE_URL', '').strip()
AZURE_AD_TENANT_ID = os.getenv('AZURE_AD_TENANT_ID', '').strip()
AZURE_AD_CLIENT_ID = os.getenv('AZURE_AD_CLIENT_ID', '').strip()
AZURE_AD_API_AUDIENCE = os.getenv('AZURE_AD_API_AUDIENCE', '').strip()
# Fail closed: unauthenticated requests are only mapped to the local 'owner' user
# when AUTH_REQUIRED=false is set explicitly (local development).
AUTH_REQUIRED = os.getenv('AUTH_REQUIRED', 'true').lower() in ('1', 'true', 'yes')
# Auth mode: 'password' (single-owner email + password, the simple self-host default)
# or 'entra' (Microsoft Entra SSO, for advanced/enterprise deployments).
AUTH_MODE = os.getenv('AUTH_MODE', 'password').strip().lower()
# Single-owner password-mode configuration.
OWNER_EMAIL = os.getenv('OWNER_EMAIL', '').strip()
# An in-place upgrade (template upgradeExisting) never seeds a login; its secret is a placeholder.
OWNER_PASSWORD = '' if os.getenv('OWNER_SEED_DISABLED') == 'true' else os.getenv('OWNER_PASSWORD', '')
CONFIG_TABLE = os.getenv('CONFIG_TABLE', 'photostoreconfig')
# Secret used to sign stateless session tokens. Falls back to a per-process random
# value so the app still runs, but sessions then invalidate on restart / across
# replicas — set it explicitly (a Container App secret) in production.
SESSION_SECRET = os.getenv('SESSION_SECRET', '') or secrets.token_hex(32)
SESSION_TTL_SECONDS = int(os.getenv('SESSION_TTL_SECONDS', str(14 * 24 * 3600)))
# Base URL of the web app, used to build password-reset links in emails.
PUBLIC_APP_BASE_URL = os.getenv('PUBLIC_APP_BASE_URL', '').strip() or SPA_BASE_URL
# Base URL of the 'archive' role (public_bp lives there, not on 'core' -- see
# app.py's APP_ROLE registration block), used to build the /public/album/<token>
# share link returned to the 'core' role's own album endpoints. Falls back to
# this process's own host for single-service deployments where APP_ROLE isn't
# split and public_bp is registered locally.
ARCHIVE_PUBLIC_BASE_URL = os.getenv('ARCHIVE_PUBLIC_BASE_URL', '').strip()
# When false (the default), the unauthenticated `X-User-ID` header is never trusted as
# an identity. It may only be used as a local development convenience by explicitly
# opting in AND leaving auth un-enforced. Any enforced deployment ignores it entirely.
# Admin-only operations (user invite/revoke, index rebuilds) require the caller's role.
# Optionally seed a comma-separated allow-list of admin identifiers/emails for bootstrap.
ADMIN_USER_IDS = {
    value.strip().lower()
    for value in os.getenv('ADMIN_USER_IDS', '').split(',')
    if value.strip()
}

BLOB_CONNECTION_STRING = os.getenv('BLOB_CONNECTION_STRING', '').strip()
BLOB_IMAGE_CONTAINER = os.getenv('BLOB_IMAGE_CONTAINER', IMAGE_CONTAINER).strip()
BLOB_THUMBNAIL_CONTAINER = os.getenv('BLOB_THUMBNAIL_CONTAINER', THUMBNAIL_CONTAINER).strip()
BLOB_COVER_CONTAINER = os.getenv('BLOB_COVER_CONTAINER', 'covers').strip()
# Holds "download entire library" ZIP exports. Blobs are library- and
# part-scoped (see _execute_library_download/_library_export_part_blob_name),
# overwritten on each re-export so this container never accumulates more than
# the current run's parts per library (stale extra parts from a shrinking
# export are swept by _cleanup_stale_library_export_parts).
BLOB_EXPORTS_CONTAINER = os.getenv('BLOB_EXPORTS_CONTAINER', 'library-exports').strip()
# Person-merge undo payloads (base + merged person snapshots, faceMap): these
# can run large enough to threaten Table Storage's 64KB-per-property /
# 1MB-per-entity caps, so they live here instead of inline on the
# personmerges row -- see _write_merge_record.
BLOB_MERGE_PAYLOADS_CONTAINER = os.getenv('BLOB_MERGE_PAYLOADS_CONTAINER', 'merge-payloads').strip()
# Each export "part" ZIP is capped at roughly this many bytes (measured from
# each photo's actual downloaded size as it's added) before it's closed and
# uploaded and a new part is started. Keeps very large libraries from
# producing one impractically large ZIP, bounds peak temp-disk usage to one
# part at a time, and gives natural progress checkpoints.
LIBRARY_EXPORT_PART_MAX_BYTES = int(os.getenv('LIBRARY_EXPORT_PART_MAX_BYTES', str(2 * 1024 ** 3)))
# How many photo downloads _execute_library_download runs concurrently.
# Downloading is pure network I/O wait, so overlapping several at once
# (rather than one full blob round-trip at a time) is a large, low-risk
# throughput win -- results are still consumed in strict row order (see
# _execute_library_download), so this changes nothing about ordering,
# part boundaries, or resumability, only how much wall-clock time each
# batch of downloads actually takes.
LIBRARY_EXPORT_DOWNLOAD_CONCURRENCY = int(os.getenv('LIBRARY_EXPORT_DOWNLOAD_CONCURRENCY', '8'))
# How long a Download library read token lasts; the browser renews it before then (library_download.py).
LIBRARY_DOWNLOAD_SAS_TTL_SECONDS = int(os.getenv('LIBRARY_DOWNLOAD_SAS_TTL_SECONDS', str(12 * 3600)))
# delete_multiple_photos does several point-reads/deletes (metadata, blobs,
# hash/filename-owner index rows) per file, previously run one file at a time
# -- pure network I/O wait each time, same shape as the library-export
# downloads above, so overlapping them is the same low-risk win.
DELETE_IO_CONCURRENCY = int(os.getenv('DELETE_IO_CONCURRENCY', '16'))
# Clean library runs its own bulk wipe (library_clean.py, docs/library-clean-dedicated.md); 'legacy' keeps
# the old per-photo path for one release as a rollback.
LIBRARY_CLEAN_ENGINE = os.getenv('LIBRARY_CLEAN_ENGINE', 'dedicated').strip().lower()
# Per-row source writes each open a coverage reservation on one hot control row, and that row loses races past a
# handful of concurrent writers. Soft delete batches rows into one transaction (one reservation per 100 rows) and
# only the per-row fallback runs concurrently, kept at the width that has not been seen to lose races.
DELETE_SOURCE_WRITE_CONCURRENCY = max(1, int(os.getenv('DELETE_SOURCE_WRITE_CONCURRENCY', '4')))
SOFT_DELETE_TRANSACTION_SIZE = 100  # Azure Table transaction limit
SOFT_DELETE_TRANSACTION_ATTEMPTS = 3  # whole-group retries before the per-row fallback
# How long a soft-deleted photo stays recoverable in trash before the
# retention sweep (see _run_trash_purge_sweep) hard-deletes it for good.
TRASH_RETENTION_DAYS = int(os.getenv('TRASH_RETENTION_DAYS', '30'))
# The azure-core SDK's default requests-based transport caps its underlying
# urllib3 connection pool at 10 per host. That's invisible under sequential
# per-file calls, but DELETE_IO_CONCURRENCY (and any other concurrent callers
# sharing these same process-wide client singletons, e.g. library export's
# LIBRARY_EXPORT_DOWNLOAD_CONCURRENCY) can easily have more than 10 requests
# in flight to the same storage account at once. Once the pool is full,
# urllib3 doesn't queue -- it silently opens a new, unpooled connection and
# discards it after the response ("Connection pool is full, discarding
# connection" in the logs), paying a fresh TCP+TLS handshake on every such
# call instead of reusing a warm one. Confirmed live: this made the
# parallelized delete slower per-file than the sequential version it
# replaced. Sized comfortably above the largest concurrency user in this
# process so pooling stays effective under concurrent requests too.
STORAGE_CONNECTION_POOL_MAXSIZE = int(os.getenv('STORAGE_CONNECTION_POOL_MAXSIZE', '64'))


def _pooled_storage_transport():
    """A transport whose urllib3 pool really holds STORAGE_CONNECTION_POOL_MAXSIZE.

    The Azure SDKs ignore a ``connection_pool_maxsize`` keyword: every
    RequestsTransport mounts its own adapter at urllib3's default of 10 per
    host. Clients built with that keyword still logged "Connection pool is
    full" at pool size 10 during an upload on 2026-11-20, where table calls
    averaged 33 ms in-app against ~10 ms server-side. The pool size can only be
    set on a session the transport is handed. Each service client gets its own.
    """
    import requests
    from urllib3.util.retry import Retry
    from azure.core.pipeline.transport import RequestsTransport
    try:
        # azure-core's own adapter (larger read blocks for blob transfers).
        from azure.core.pipeline.transport._bigger_block_size_http_adapters import (
            BiggerBlockSizeHTTPAdapter as Adapter)
    except ImportError:
        from requests.adapters import HTTPAdapter as Adapter
    session = requests.Session()
    # Matches RequestsTransport._init_session: the pipeline owns retries.
    adapter = Adapter(pool_connections=STORAGE_CONNECTION_POOL_MAXSIZE,
                      pool_maxsize=STORAGE_CONNECTION_POOL_MAXSIZE,
                      max_retries=Retry(total=False, redirect=False, raise_on_status=False))
    for protocol in ('http://', 'https://'):
        session.mount(protocol, adapter)
    return RequestsTransport(session=session, session_owner=False)
# 'sas' hands the browser day-stable read SAS URLs pointing straight at blob
# storage so media bytes never stream through this container; 'proxy' serves
# every byte through the backend. 'sas' silently degrades to proxy URLs when
# minting is impossible (no AAD credential, e.g. Azurite/local dev).
MEDIA_URL_MODE = os.getenv('MEDIA_URL_MODE', 'sas').strip().lower()
# Short validity window for the browser's /api/photos/media-token container
# SAS (thumbnail/preview, cover, and full-res image), independent of the
# day-long default _stable_container_read_sas otherwise uses -- see that
# function's ttl_seconds docstring. The browser re-fetches a fresh token
# periodically while its tab is visible (see mediaToken.ts), so this mainly
# bounds how long a token an abandoned/backgrounded tab cached keeps working.
MEDIA_TOKEN_SAS_TTL_SECONDS = int(os.getenv('MEDIA_TOKEN_SAS_TTL_SECONDS', '600'))
BLOB_VECTOR_INDEX_CONTAINER = os.getenv('BLOB_VECTOR_INDEX_CONTAINER', 'vector-index').strip()
BLOB_LEXICAL_INDEX_CONTAINER = os.getenv('BLOB_LEXICAL_INDEX_CONTAINER', 'lexical-index').strip()
# Person-level rep-embedding index for worker's clustering matcher
# (_load_people_embedding_index) -- distinct from BLOB_LEXICAL_INDEX_CONTAINER's
# People-page listing index (touch_user_people_index_state/
# refresh_user_people_index, a LexicalIndexSnapshot of names/cover photos, not
# embeddings). See PeopleEmbeddingIndexSnapshot in storage_utils.py.
BLOB_PEOPLE_EMBEDDING_INDEX_CONTAINER = os.getenv('BLOB_PEOPLE_EMBEDDING_INDEX_CONTAINER', 'people-embedding-index').strip()
BLOB_TAG_EMBEDDING_INDEX_CONTAINER = os.getenv('BLOB_TAG_EMBEDDING_INDEX_CONTAINER', 'tag-embedding-index').strip()
VECTOR_INDEX_PRIME_ON_STARTUP = os.getenv('VECTOR_INDEX_PRIME_ON_STARTUP', 'false').lower() in ('1', 'true', 'yes')
VECTOR_INDEX_PRIME_MAX_USERS = max(0, int(os.getenv('VECTOR_INDEX_PRIME_MAX_USERS', '200')))
SEMANTIC_SEARCH_ALLOW_QUERYTIME_ROW_EMBEDDINGS = os.getenv(
    'SEMANTIC_SEARCH_ALLOW_QUERYTIME_ROW_EMBEDDINGS',
    'false',
).lower() in ('1', 'true', 'yes')

# Feature toggles
MAPS_ON_UPLOAD = os.getenv('MAPS_ON_UPLOAD', 'false').lower() in ('1', 'true', 'yes')
MAPS_QUEUE_ON_UPLOAD = os.getenv('MAPS_QUEUE_ON_UPLOAD', 'true').lower() in ('1', 'true', 'yes')
CLUSTERING_QUEUE_NAME = os.getenv('CLUSTERING_QUEUE_NAME', 'photostore-clustering')
# Deferred wave-continuation retries (progress/barrier_wait/artifact_cleanup/
# wave_active) land here instead of CLUSTERING_QUEUE_NAME -- see send_stage's
# comment in wave_runtime.py for why that queue's 'all' KEDA strategy can't
# be used for a message that's invisible only because it's intentionally
# scheduled for later, not because a live job is renewing it.
CLUSTERING_DEFERRED_QUEUE_NAME = os.getenv('CLUSTERING_DEFERRED_QUEUE_NAME', 'photostore-clustering-deferred')
# receive_messages() with no visibility_timeout defaults to Azure's 30s -- a
# full DBSCAN pass over a large library (or a multi-hour library_download
# export) can exceed that, making Azure redeliver the same message before
# run_clustering_worker's finally-block delete runs, causing duplicate
# processing. This used to be a large fixed value (1800s) justified by
# "only one consumer, so this just prevents self-redelivery" -- but live
# maxReplicas is actually in the hundreds (KEDA queueLength-based scaling),
# and a fixed long lease meant any scale-down that killed a replica
# mid-job stranded its message, completely dead, for up to the rest of
# that 1800s window regardless of how much work remained (confirmed live:
# one scale-down cost ~12 minutes of zero progress on a library_download
# export). Now short + actively renewed instead: run_clustering_worker
# renews the lease via QueueClient.update_message() every
# CLUSTERING_WORKER_LEASE_RENEWAL_SECONDS while a message is being
# processed, so a healthy worker's message never actually expires no
# matter how long the job runs, while a killed worker's message becomes
# reclaimable in at most this many seconds instead of up to 1800.
CLUSTERING_WORKER_VISIBILITY_TIMEOUT_SECONDS = int(os.getenv('CLUSTERING_WORKER_VISIBILITY_TIMEOUT_SECONDS', '120'))
CLUSTERING_WORKER_LEASE_RENEWAL_SECONDS = int(os.getenv('CLUSTERING_WORKER_LEASE_RENEWAL_SECONDS', '40'))
# Active lease renewal (above) means a healthy replica never loses a message
# mid-job -- but it can't help a message whose processing crashes the whole
# replica every time it's attempted (a "poison" job: a payload that reliably
# OOMs or hard-kills the process before any exception handler runs), or one
# that's redelivered over and over across many separate replica
# restarts/redeploys for unrelated reasons. Without a ceiling, Azure just
# keeps redelivering such a message forever, each attempt burning a full
# replica's worth of compute. Confirmed live 2026-09-03: a batch of
# duplicate clustering jobs (see the atomic-claim fix on
# _clustering_maintenance_due above) kept getting redelivered across
# unrelated restarts for hours. message.dequeue_count is Azure's own
# per-message attempt counter (already used below for IPWORK_LEASE_RETRY_LIMIT);
# once it exceeds this, the message is dropped and its job marked 'failed'
# instead of retried again -- the user can retry manually from the UI if the
# job is still wanted.
CLUSTERING_WORKER_MAX_RETRIES = int(os.getenv('CLUSTERING_WORKER_MAX_RETRIES', '5'))
# library_clean/library_download used to share the clustering queue with every
# auto-triggered clustering job (people_cluster, recluster, propagate...) --
# a user-initiated destructive wipe had no priority over routine backfill
# traffic and could sit FIFO behind it. Their own queue means the worker
# checks for one before ever touching the general clustering backlog (see
# run_clustering_worker), so a clean/download request gets picked up within
# one poll cycle regardless of how deep the clustering queue is.
LIBRARY_OPS_QUEUE_NAME = os.getenv('LIBRARY_OPS_QUEUE_NAME', 'photostore-library-ops')
# Explicit queue configuration is required; never fall back to cluster builds.
INDEX_MAINTENANCE_QUEUE_NAME = os.getenv('INDEX_MAINTENANCE_QUEUE_NAME', '').strip()
# Delayed wakeups (coalescing / dedup-idle wait / WorkStore retry backoff) are
# invisible-by-design, not an actively-renewed in-flight job -- same
# false-start exposure as clustering (see wave_runtime.send_stage and
# CLUSTERING_DEFERRED_QUEUE_NAME). Routed to this sibling queue instead, so
# the main queue's queueLengthStrategy='all' KEDA rule isn't kept reporting
# work while a retry just waits out its delay.
INDEX_MAINTENANCE_DEFERRED_QUEUE_NAME = os.getenv(
    'INDEX_MAINTENANCE_DEFERRED_QUEUE_NAME', 'photostore-index-maintenance-deferred')
INDEX_MAINTENANCE_DEADLETTER_QUEUE_NAME = os.getenv(
    'INDEX_MAINTENANCE_DEADLETTER_QUEUE_NAME', 'photostore-index-maintenance-deadletter')
# _execute_library_clean (and _execute_library_download) are naturally
# idempotent/resumable -- they walk-and-delete/export whatever's still there,
# so redelivering the same message is always safe, unlike a generic
# clustering job. CLUSTERING_WORKER_MAX_RETRIES's 5-strike ceiling exists to
# stop a genuinely poisoned message from retrying forever, but on this queue
# most redeliveries come from worker restarts/redeploys/KEDA scale-down
# SIGTERMs killing an in-flight job (see clustering-worker-sigterm-job-loss),
# not from the clean logic itself failing -- a slow clean can plausibly
# survive more than 5 of those across a busy deploy day. Give it a much
# higher ceiling instead of none, so a truly poisoned library (every attempt
# throws immediately) still eventually stops instead of burning compute
# forever.
LIBRARY_CLEAN_MAX_RETRIES = int(os.getenv('LIBRARY_CLEAN_MAX_RETRIES', '30'))
# Exceeding CLUSTERING_WORKER_MAX_RETRIES/LIBRARY_CLEAN_MAX_RETRIES used to
# just delete the message and mark the job 'failed' -- a genuinely poisoned
# payload (or a bug that makes every attempt throw) was gone for good with no
# way to inspect what it actually contained, only the job-status row's
# generic error string. These two queues hold the exhausted message's
# original body plus failure context instead, so an operator can inspect or
# manually replay it. Separate per source queue (not one shared dead-letter)
# so a replay knows which original queue/consumer to re-enqueue onto.
CLUSTERING_DEADLETTER_QUEUE_NAME = os.getenv('CLUSTERING_DEADLETTER_QUEUE_NAME', 'photostore-clustering-deadletter')
LIBRARY_OPS_DEADLETTER_QUEUE_NAME = os.getenv('LIBRARY_OPS_DEADLETTER_QUEUE_NAME', 'photostore-library-ops-deadletter')
IPWORKER_QUEUE_NAME = os.getenv('IPWORKER_QUEUE_NAME', 'photostore-ipwork')
IPWORKER_DEFERRED_QUEUE_NAME = os.getenv('IPWORKER_DEFERRED_QUEUE_NAME', 'photostore-ipwork-deferred')
# ipworker's job: thumbnail, exif, ocr, geo (map_detection), vision (ai_vision),
# face -- the full set the browser can do client-side. Thumbnail used to be a
# permanent browser-only exception (cheap canvas resize, no model needed, so
# there was "nothing for ipworker to take over") until it became clear that
# reasoning only covers the fresh-upload case: reprocessing/backfill still
# needs a live browser tab to download each photo and redo it, defeating the
# point of 'backend' mode for unattended bulk reprocessing. ipwork_thumbnail.py
# reuses the same PIL/rawpy/ffmpeg path as storage_utils's existing reactive
# server-side thumbnail fallback, so this needed no new ipworker-only deps.
IPWORK_STEPS = ('preview', 'thumbnail', 'exif', 'ocr', 'face', 'ai_vision', 'map_detection')
# How long ipworker holds the per-photo processing lease while it works.
# Generous relative to the browser's 120s because a single ipworker pass runs
# every step server-side inference in sequence (face + OCR + vision + geo)
# rather than one step at a time.
IPWORKER_LEASE_SECONDS = int(os.getenv('IPWORKER_LEASE_SECONDS', '300'))
# How many times ipworker will let a queue message be redelivered (via Azure
# Queue's own visibility timeout) while it keeps losing the per-photo lease
# race to another owner, before giving up and deleting the message. This is
# what lets a photo whose browser tab closed mid-processing still get
# finished by ipworker on its own -- see _handle_ipwork_queue_payload. Each
# retry costs one IPWORKER_VISIBILITY_TIMEOUT_SECONDS wait (below), so keep
# this small -- the browser's own lease (CLIENT_PROCESSING_LEASE_SECONDS,
# 120s) has long since expired by the first retry if the browser really did
# abandon the photo, so more than a couple of retries mainly extends the
# worst-case abandon window (limit x visibility timeout) without actually
# improving the odds of success.
IPWORK_LEASE_RETRY_LIMIT = int(os.getenv('IPWORK_LEASE_RETRY_LIMIT', '3'))
# Same bug class as CLUSTERING_WORKER_VISIBILITY_TIMEOUT_SECONDS above: with no
# visibility_timeout, receive_messages() defaults to Azure's 30s, and one
# ipwork pass (download + YOLO face detection + MediaPipe landmarks + AdaFace
# embedding + CLIP tagging + tesseract OCR, run in sequence) can plausibly
# exceed that on a larger image -- Azure would then redeliver the same
# message to a second replica while the first is still working it, and
# because the redelivered copy carries the same jobId (so the same
# processing-lease owner string), claim_processing_lease's ownership check
# doesn't block the second attempt: two replicas can genuinely run the full
# model pipeline concurrently on one photo. Unlike the clustering worker this
# can't just use a very long window -- ipworker runs maxReplicas=4, so a
# window much longer than one photo's worst-case processing time would delay
# recovery if a replica crashes mid-job while other replicas sit idle.
# Matches IPWORKER_LEASE_SECONDS, the same "how long is one photo allowed to
# take" budget already used for the app-level lease.
IPWORKER_VISIBILITY_TIMEOUT_SECONDS = int(os.getenv('IPWORKER_VISIBILITY_TIMEOUT_SECONDS', '300'))
# Ceiling on total redeliveries for one message regardless of outcome --
# distinct from IPWORK_LEASE_RETRY_LIMIT above, which only bounds the
# lease_busy case. A message whose processing reliably crashes the whole
# replica (e.g. a corrupt/poison image -- see the tesserocr in-process
# migration's blast-radius note) never reaches _process_ipwork_message's own
# except block, so it has no chance to mark itself 'failed' and stop being
# redelivered; without this it would retry forever, one full replica-worth of
# compute per attempt. Checked against the same message.dequeue_count Azure
# already tracks. Same 5-retry default as CLUSTERING_WORKER_MAX_RETRIES.
IPWORKER_MAX_RETRIES = int(os.getenv('IPWORKER_MAX_RETRIES', '5'))
# Bounded worker-thread pool inside a single ipworker replica -- lets one
# replica process several photos' synchronous I/O (blob download/upload,
# table reads/writes, the geocode HTTP call) concurrently instead of one
# photo at a time, without raising replica count or size. Defaults to 1
# (today's exact sequential behavior); raise only after benchmarking --
# see the ipworker intra-replica concurrency plan for the gated rollout
# (Azure Monitor showed real CPU headroom, ~45% avg per replica, but
# memory was already the tighter constraint at ~66-77% peak at
# concurrency=1, so this isn't guessed higher without measurement).
IPWORKER_CONCURRENCY = max(1, int(os.getenv('IPWORKER_CONCURRENCY', '1')))
IPWORKER_FACE_RECONCILE_BATCH_SIZE = max(1, min(32, int(os.getenv('IPWORKER_FACE_RECONCILE_BATCH_SIZE', '8'))))
IPWORKER_TASK_TIMEOUT_SECONDS = max(1, min(240, int(os.getenv('IPWORKER_TASK_TIMEOUT_SECONDS', '120'))))
# How long run_ipworker's SIGTERM handler waits for in-flight messages to
# finish (and their queue messages to be deleted) before force-exiting. Azure
# Container Apps' default terminationGracePeriodSeconds is 30s -- a replica
# that hasn't exited by then gets SIGKILLed with no further chance to clean
# up, so this must stay comfortably under 30 to leave margin for the exit
# itself. Without this, a replica killed while holding an already-completed
# message (result written, just not yet deleted from the queue) orphans that
# message: it sits invisible until IPWORKER_VISIBILITY_TIMEOUT_SECONDS
# elapses, then gets redelivered and reprocessed forever, since scale-down
# during a backlog drain (KEDA shrinking replica count as visible messages
# drop) sends SIGTERM constantly, not just on deploys.
IPWORKER_SHUTDOWN_GRACE_SECONDS = max(1, int(os.getenv('IPWORKER_SHUTDOWN_GRACE_SECONDS', '25')))
LIBRARY_CLEAN_MAX_IN_PROGRESS_SECONDS = max(60, int(os.getenv('LIBRARY_CLEAN_MAX_IN_PROGRESS_SECONDS', '14400')))
DEFAULT_FACE_PERSON_TAGS = (
    'person,people,portrait,human,face,selfie,man,woman,boy,girl,child,baby,'
    'toddler,adult,group,family,crowd'
)
FACE_PERSON_TAGS = {
    tag.strip().lower()
    for tag in os.getenv('FACE_PERSON_TAGS', DEFAULT_FACE_PERSON_TAGS).split(',')
    if tag.strip()
}

# Hard floor for automatic face merges into existing people/clusters. This is a
# safety clamp against a misconfigured-too-loose override, NOT the operating
# point (the preset thresholds above are). It was 0.98 — which silently clamped
# every auto path (match/assign/propagate) up to 0.98 and, once v2 embeddings
# made genuine same-person pairs score ~0.65-0.95, blocked all automatic merges.
MIN_AUTO_FACE_MERGE_SIMILARITY = float(os.getenv('MIN_AUTO_FACE_MERGE_SIMILARITY', '0.60'))

# Keep person matching conservative so clustering does not collapse distinct faces into one cluster.
PEOPLE_MATCH_THRESHOLD = max(float(_PEOPLE_CLUSTER_CONFIG['match_threshold']), MIN_AUTO_FACE_MERGE_SIMILARITY)
PEOPLE_MATCH_MARGIN = float(_PEOPLE_CLUSTER_CONFIG['match_margin'])
PEOPLE_CLUSTER_ASSIGN_THRESHOLD = max(float(_PEOPLE_CLUSTER_CONFIG['assign_threshold']), MIN_AUTO_FACE_MERGE_SIMILARITY)
PEOPLE_CLUSTER_ASSIGN_MARGIN = float(_PEOPLE_CLUSTER_CONFIG['assign_margin'])
# A best match at or above this joins that person even when a runner-up person
# is within PEOPLE_CLUSTER_ASSIGN_MARGIN. Measured 2026-11-13 on a 15,435-face
# AdaFace library (both -mp tiers): 3,318 of 3,981 faces whose nearest
# other-photo face (>=0.62) sat in a different person were refused by the
# margin alone, and in a sampled contact sheet the best and runner-up people
# were the same individual every time (0.99/0.99 down to 0.64/0.63). Once a
# person is split, each new photo ties between the copies and starts another
# one. Different-person pairs (two faces in one photo, double detections
# excluded) sit at p99 ~0.44, so two people both scoring >=0.75 against one face
# is near-impossible. Replayed over that library, waiving the margin here halved
# people (5,454-5,957 -> ~2,950) and singletons, while distinct faces of one
# photo put in one person went 13-14 -> 18 of 12,539 pairs.
PEOPLE_CLUSTER_ASSIGN_CERTAIN = float(os.getenv('PEOPLE_CLUSTER_ASSIGN_CERTAIN', '0.75'))
PEOPLE_ASSIGNMENT_ENGINE = os.getenv('PEOPLE_ASSIGNMENT_ENGINE', 'faiss').strip().lower()
if PEOPLE_ASSIGNMENT_ENGINE not in ('faiss', 'legacy'):
    raise ValueError('PEOPLE_ASSIGNMENT_ENGINE must be faiss or legacy')
_live_faiss_assigner = None
_live_faiss_clients = None

# Identity propagation: once a person cluster is named/merged, use its learned
# representative embedding to pull that person's faces out of *unnamed* clusters.
# These thresholds are intentionally looser than the strict base-clustering
# match threshold (which stays high to avoid false merges at detection time),
# because a named person's confirmed rep is a much stronger, user-vetted anchor.
# ``AUTO`` faces are moved in automatically; faces between ``REVIEW`` and
# ``AUTO`` are surfaced as a per-face review queue for manual accept/decline.
PEOPLE_PROPAGATE_AUTO_THRESHOLD = max(
    float(os.getenv('PEOPLE_PROPAGATE_AUTO_THRESHOLD', '0.74')),
    MIN_AUTO_FACE_MERGE_SIMILARITY,
)
PEOPLE_PROPAGATE_REVIEW_THRESHOLD = float(os.getenv('PEOPLE_PROPAGATE_REVIEW_THRESHOLD', '0.62'))
# A candidate face must beat its best match to any *other* named person by this
# margin before it is auto-assigned, so faces ambiguous between two known people
# are never silently moved.
PEOPLE_PROPAGATE_MARGIN = float(os.getenv('PEOPLE_PROPAGATE_MARGIN', '0.05'))
# Require the target person to have at least this many active faces so a single
# stray face cannot become an over-eager magnet for the whole library.
PEOPLE_PROPAGATE_MIN_FACES = int(os.getenv('PEOPLE_PROPAGATE_MIN_FACES', '2'))
PEOPLE_PROPAGATE_MAX_SUGGESTIONS = int(os.getenv('PEOPLE_PROPAGATE_MAX_SUGGESTIONS', '60'))
# Identity propagation scans the whole face table. Materialising every row (each
# carries an inline ~512-dim embedding) at once spiked RSS enough to OOM-kill the
# replica on a large library. Stream the scan and score the embeddings in bounded
# chunks so peak memory is one batch, not the entire table.
PEOPLE_PROPAGATE_SCAN_BATCH = int(os.getenv('PEOPLE_PROPAGATE_SCAN_BATCH', '1024'))
# _compute_rep_embedding_for_face_ids re-reads and re-averages EVERY face a
# person currently owns on every single new-face assignment to them -- the
# "popular person" cost: O(all their faces) embedding fetches/weighting per
# touch, not O(1). When enabled, caps that to a bounded, confidence/confirmed-
# prioritized sample instead of the full membership. Defaults off: this
# changes what embedding every future match compares against, so it needs to
# be validated against a real library's cosine-similarity drift (not
# synthetic vectors) before enabling in production -- see
# scripts/compare_bounded_exemplars.py.
PEOPLE_REP_BOUNDED_EXEMPLARS = os.getenv('PEOPLE_REP_BOUNDED_EXEMPLARS', 'false').lower() in ('1', 'true', 'yes')
PEOPLE_REP_BOUNDED_EXEMPLARS_CAP = int(os.getenv('PEOPLE_REP_BOUNDED_EXEMPLARS_CAP', '50'))
SUSPICIOUS_FACE_CONFIDENCE = float(os.getenv('SUSPICIOUS_FACE_CONFIDENCE', '0.60'))
FACE_MIN_STORE_CONFIDENCE = float(os.getenv('FACE_MIN_STORE_CONFIDENCE', '0.24'))
FACE_LOW_CONFIDENCE_REJECT_BELOW = float(os.getenv('FACE_LOW_CONFIDENCE_REJECT_BELOW', '0.32'))
FACE_LOW_CONFIDENCE_MAX_AREA_RATIO = float(os.getenv('FACE_LOW_CONFIDENCE_MAX_AREA_RATIO', '0.08'))
FACE_LOW_CONFIDENCE_MAX_SIDE_RATIO = float(os.getenv('FACE_LOW_CONFIDENCE_MAX_SIDE_RATIO', '0.42'))
FACE_CLUSTER_EMBEDDING_VERSION = (
    os.getenv('FACE_CLUSTER_EMBEDDING_VERSION')
    # v3 drops the 128-d face-api descriptor that was concatenated onto
    # ArcFace's 512-d output (it diluted ArcFace's own signal) and feeds
    # ArcFace a 5-point-landmark-aligned crop instead of a plain padded box.
    # See backend/scripts/ for the calibration behind this change: cross-day
    # same-person similarity was landing right at the different-people
    # ceiling under the old unaligned hybrid embedding.
    # -guarded: same v3 model/alignment pipeline; cropFaceCanvas now rejects a
    # geometrically-implausible 5-point solve (bad landmarks producing a
    # garbage transform) and falls back instead of trusting it blindly, and
    # each face is tagged with which alignment tier it got.
    # -diag: real-world testing showed alignmentMethod='none' on 100% of
    # faces post-guard, with zero visibility into why, because
    # detectFaceLandmarks silently swallowed its own errors. That catch is
    # gone now and detectFiveFaceLandmarks records the real reason into
    # alignmentFailureReason.
    # -fixed: -diag caught the real cause via alignmentFailureReason:
    # "faceapi_model_load_failed: No backend found in registry." — tfjs
    # backends only self-register via importing '@tensorflow/tfjs-backend-cpu'
    # as a side effect, and loadFaceApiSession called tf.setBackend('cpu')
    # without ever doing that import, silently relying on an unrelated
    # initialization path (the browser-AI tagging feature) to have already
    # done it. Fixed by importing it directly.
    # -fixed2: -fixed got past that error but hit a new one one layer deeper,
    # again via alignmentFailureReason: "e.toFloat is not a function".
    # face-api.js's bundled code (built against tfjs-core@1.7.0) calls legacy
    # convenience cast methods removed from the app's deduped tfjs-core@4.22.0
    # (only .cast(dtype) remains). Added a one-time compat shim restoring
    # toFloat/toInt/toBool as thin .cast() wrappers (faceApiRuntime.ts).
    # -fixed3: -fixed2's shim only covered casts; the very next call in the
    # same chain hit "e.as4D is not a function". tfjs-core@4.22.0 actually
    # removed essentially ALL chainable Tensor op methods (257 of them), not
    # just casts. faceApiRuntime.ts now generically restores every tf.<op> as
    # an instance method forwarding to its top-level call, plus explicit
    # mappings for the few with no same-named top-level equivalent.
    # -fixed4: -fixed3 was verified against a real production crop before
    # shipping, yet the real deploy still hit a 3rd error: "Size(136) must
    # match the product of shape" (shape stringified to '' -- it was []).
    # Root cause, isolated directly: as1D() is called with ZERO arguments in
    # legacy usage ("flatten to 1D, infer the size"), unlike as2D..as5D which
    # always take explicit dims. The generic shim forwarded the empty args
    # array straight to tf.reshape(this, []), targeting a scalar instead.
    # Fixed by special-casing as1D to reshape to [this.size].
    # -fixed5: -fixed4 finally got real landmarks end-to-end (no more
    # crashes), but 24/25 faces landed on alignmentMethod='landmark-2pt' --
    # the ARC_FACE_MIN_SCALE/MAX_SCALE guard bounds (frontend
    # PhotoGallery.tsx) were copied from the old 2-point path's different
    # crop convention and rejected essentially every real 5-point solve.
    # Recalibrated to 0.03-0.6 after confirming real solved scales (0.08-
    # 0.25) against 6 production faces.
    # -fixed6: cross-photo testing on real confirmed-same-person faces
    # showed the 2-point eye-only fallback actively hurts matches -- mixing
    # it with 5-point-aligned embeddings in the same clustering pool scored
    # near-zero similarity for genuinely identical people, purely from the
    # alignment-tier mismatch. Removed the 2-point fallback from the browser
    # pipeline; _face_embedding_allowed_for_clustering now also requires
    # alignmentMethod == 'landmark-5pt' -- one embedding quality tier in the
    # matching pool, not several silently mixed together.
    # -fixed7: -fixed6's alignment guard (ARC_FACE_MAX_SCALE=0.6) was too
    # tight -- a confirmed-real, downward-tilted face measured 0.68 and was
    # wrongly rejected. Raised to 0.9.
    # -fixed8: -fixed7 was reverted. Real ArcFace embedding testing (actual
    # model inference, not just checking the transform's numbers) proved
    # 5-point alignment for that same case scored only 0.19-0.28 same-person
    # similarity -- worse than plain (0.56-0.68) or 2-point (0.51-0.55).
    # MAX_SCALE reverted to 0.6; the 2-point fallback is restored as a real,
    # separate quality tier. _face_embedding_allowed_for_clustering now
    # accepts both landmark-5pt and landmark-2pt, and
    # _build_people_recluster_plan clusters each tier in its own DBSCAN pass
    # (PEOPLE_CLUSTER_EPS_2PT for 2pt) -- cross-tier comparisons were
    # measured unreliable (0.09-0.56, indistinguishable from noise) so the
    # two tiers are never compared directly.
    # -adaface1: swapped the embedding model itself (ArcFace resnet100 ->
    # AdaFace IR-101/WebFace4M) -- even -fixed8's tier-aware clustering can't
    # fix a case where the pose gap is real rather than an alignment
    # artifact (a confirmed same-person pair at genuinely different
    # head-turn scored only 0.29 on ArcFace's best tier). Head-to-head on
    # identical crops: AdaFace scored 0.68 on that pair vs ArcFace's 0.31,
    # and 0.82-0.85 on a moderate-pose trio vs 0.56-0.67, while an easy
    # frontal pair stayed near ceiling for both (0.89 vs 0.86) -- gain is
    # concentrated in hard-pose cases. Unlike every prior bump on this
    # constant, this is a different model producing a different embedding
    # space, not a different alignment/guard behavior on the same one --
    # AdaFace and ArcFace vectors are both 512-d (so no dimension-mismatch
    # guard would catch mixing them) but are NOT comparable by cosine
    # distance. _face_embedding_allowed_versions() deliberately does NOT
    # carry any ArcFace-family version forward this time (see there).
    # -adaface1-fixed: -adaface1's browser rollout never actually took effect
    # -- the model URL used at inference time is injected at container start
    # from window.__APP_CONFIG__.arcFaceModelUrl (docker-entrypoint.sh),
    # which fell back to the OLD arcface path because
    # APP_CONFIG_ARC_FACE_MODEL_URL was never pinned in resources.bicep. The
    # browser kept loading the old ArcFace model the whole time; confirmed
    # directly by re-fetching "re-embedded" faces post-deploy and finding
    # cosine similarities bit-identical (4 decimals, 4 independent pairs) to
    # their pre-swap values. Re-bumping rather than just fixing the config
    # because every face already carries the -adaface1 label, so the
    # staleness check alone would never trigger a real re-embed.
    or 'browser-adaface-ir101-v1-fixed'
).strip()
FACE_CLUSTER_EMBEDDING_DIMENSIONS = int(os.getenv('FACE_CLUSTER_EMBEDDING_DIMENSIONS', '512'))
# ipworker's embeddingVersion string (must match FACE_EMBEDDING_MODEL_TAXONOMY_VERSION
# in ipwork_face.py verbatim -- duplicated here rather than imported because
# ipwork_face.py pulls in onnxruntime/opencv/mediapipe, which the plain
# backend/worker roles must not import). Unlike the ArcFace->AdaFace jump
# above, this IS the same AdaFace model/weights as FACE_CLUSTER_EMBEDDING_VERSION
# -- only the landmark source differs (MediaPipe vs face-api.js) -- so it's
# safe to allow into the same clustering pool; the alignment-tier split
# ('landmark-5pt-mp' in PEOPLE_CLUSTER_ALIGNMENT_TIERS) is what keeps it from
# ever being compared directly against browser-computed distances.
IPWORKER_FACE_CLUSTER_EMBEDDING_VERSION = os.getenv(
    'IPWORKER_FACE_CLUSTER_EMBEDDING_VERSION',
    'adaface-ir101-webface4m-512d-v1+mediapipe-landmark-478',
).strip()
# The v1->v2->...->fixed8 ArcFace-era legacy version constants that used to
# live here (each kept temporarily in _face_embedding_allowed_versions() so
# faces on the previous version kept clustering among themselves during a
# re-embed sweep) are gone as of adaface1: that whole chain was one model
# (ArcFace) evolving its alignment/guard behavior, so carrying the previous
# version forward was safe. adaface1 is a different model entirely -- see
# the comment on FACE_CLUSTER_EMBEDDING_VERSION above and on
# _face_embedding_allowed_versions() below for why none of them carry over
# this time. Full history of each prior version is preserved in that same
# comment block.
# When true, a photo whose faces were embedded under an older embedding version
# is re-queued for browser face processing so its embeddings get recomputed
# under the current model. This is what makes an embedding-version bump
# self-healing across an existing library (e.g. the v1 -> v2 -> v3 fixes). Set
# to false to freeze re-embedding (e.g. to stagger a large reprocessing wave).
FACE_REEMBED_STALE_VERSION = os.getenv('FACE_REEMBED_STALE_VERSION', 'true').lower() in ('1', 'true', 'yes')


# adaface1 breaks the "carry the previous version forward" pattern every
# bump above followed: those were all the same ArcFace model with a
# different alignment/guard behavior, so an older version's embeddings were
# still meaningfully comparable (just a different quality tier). AdaFace is
# a different model producing a different 512-d embedding space -- same
# dimension as ArcFace (so the dim-mismatch guard in
# _build_people_recluster_plan would NOT catch mixing them), but cosine
# distance between an ArcFace vector and an AdaFace vector is meaningless,
# not just lower-quality. None of the ArcFace-family legacy versions below
# are included in the allowed set for that reason -- every existing face
# needs a real re-embed under adaface1, the same self-healing sweep
# (FACE_REEMBED_STALE_VERSION) used for every prior bump, not a pass-through.
def _face_embedding_allowed_versions() -> set:
    return {
        version
        for version in {
            FACE_CLUSTER_EMBEDDING_VERSION,
            IPWORKER_FACE_CLUSTER_EMBEDDING_VERSION,
        }
        if version
    }
PHOTO_TABLE_SCAN_PAGE_SIZE = int(os.getenv('PHOTO_TABLE_SCAN_PAGE_SIZE', '1000'))
PHOTO_TABLE_SCAN_MAX_ROWS = int(os.getenv('PHOTO_TABLE_SCAN_MAX_ROWS', '250000'))
# Max legacy rows to stamp with a derived uploadDate per /photos request; the
# backfill converges over a few loads without slowing any single one down much.
UPLOAD_DATE_BACKFILL_MAX_PER_REQUEST = int(os.getenv('UPLOAD_DATE_BACKFILL_MAX_PER_REQUEST', '100'))
# Max legacy rows to stamp with a persisted blob size per /photos request. New
# uploads get their size stamped at finalize; this converges pre-existing rows so
# the gallery stops doing a per-photo blob HEAD (24 serial round trips per page).
PHOTO_PROPS_BACKFILL_MAX_PER_REQUEST = int(os.getenv('PHOTO_PROPS_BACKFILL_MAX_PER_REQUEST', '12'))

# Module-level storage/credential defaults (set during startup if available)
account_name = None
credential = None
metadata_table_client = None
table_fast_reader = None   # cheap point reads of metadata rows; managed-identity setups only (see table_fast_read)
embeddings_table_client = None
face_embeddings_table_client = None
face_by_filename_table_client = None
person_members_table_client = None
album_members_table_client = None
search_index_dirty_table_client = None
blob_service_client = None
albums_table_client = None
face_table_client = None
person_table_client = None
merge_table_client = None
jobs_table_client = None
upload_sessions_table_client = None
album_token_index_table_client = None
workbench_actions_table_client = None
people_dirty_set_table_client = None  # Track which people were modified for incremental rebuild
albums_dirty_set_table_client = None  # Track which albums were modified for incremental rebuild
image_names_table_client = None
hash_index_table_client = None
filename_owners_table_client = None
trash_index_table_client = None
config_table_client = None
users_table_client = None
libraries_table_client = None
memberships_table_client = None
invites_table_client = None
audit_table_client = None
clean_requests_table_client = None
library_store = None
clustering_queue_client = None
clustering_deferred_queue_client = None
queue_service_client = None
ipwork_queue_client = None
ipwork_deferred_queue_client = None
library_ops_queue_client = None
index_maintenance_queue_client = None
index_maintenance_deferred_queue_client = None
clustering_deadletter_queue_client = None
library_ops_deadletter_queue_client = None


class _UserScanCache:
    """Short-TTL cache + per-user coalescing for a full per-user partition scan.

    Several listing endpoints each need the user's entire partition from a
    given table. Without this, back-to-back or concurrent calls (e.g. a page
    load that hits /photos, /photos/search-adjacent people lookups, and the
    People page in quick succession) each re-scan the same partition from
    Azure Table Storage, and concurrent requests pile up doing duplicate
    scans instead of sharing one. The first caller performs the scan while
    others for the same user wait on a lock and reuse the result; writes
    invalidate the entry, and the TTL bounds staleness for anything
    invalidation misses.

    Cache-invalidation decision for service splits (2026-09-15): this cache
    and _InvalidatingTableClient's write-triggered invalidation are both
    strictly per-process. That gap is NOT new as of the `tools` service
    split (see backend-cpu-optimization-2026-09 memory) -- it already exists
    today across sibling replicas of one service (backend's own maxReplicas
    can be >1; a write landing on replica 2 never invalidates replica 1's
    copy of this same dict), bounded only by this TTL, and that has been the
    accepted behavior all along. Splitting a route group into its own
    container app is the same risk at a different granularity, not a new
    one -- deliberately NOT adding a shared cache (e.g. Redis) or a
    cross-process invalidation event (e.g. over an existing queue) for this
    reason. Revisit only if a real correctness complaint ties back to this
    TTL window specifically (nothing has, across however long multi-replica
    scale-out has already been live).
    """

    def __init__(self, ttl_seconds: float):
        self._ttl = ttl_seconds
        self._cache: Dict[str, Tuple[float, List[Dict]]] = {}
        self._locks: Dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    def _lock_for(self, key: str) -> threading.Lock:
        with self._guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._locks[key] = lock
            return lock

    def _fresh(self, key: str) -> Optional[List[Dict]]:
        with self._guard:
            entry = self._cache.get(key)
        if entry and entry[0] > time.monotonic():
            return [dict(row) for row in entry[1]]
        return None

    def get(self, key: str, fetch_fn: Callable[[], List[Dict]]) -> List[Dict]:
        cached = self._fresh(key)
        if cached is not None:
            return cached
        lock = self._lock_for(key)
        with lock:
            # Re-check after acquiring: another request may have scanned while we waited.
            cached = self._fresh(key)
            if cached is not None:
                return cached
            rows = fetch_fn()
            if self._ttl > 0:
                with self._guard:
                    self._cache[key] = (time.monotonic() + self._ttl, [dict(row) for row in rows])
            return rows

    def get_or_kick_background(self, key: str, fetch_fn: Callable[[], List[Dict]]) -> Optional[List[Dict]]:
        """Non-blocking counterpart to get(): returns the cached rows if
        fresh, otherwise kicks the scan on a detached daemon thread (deduped
        with any other in-flight scan for this key via the same non-blocking
        lock-acquire idiom as _rebuild_lexical_index_in_background) and
        returns None immediately instead of blocking the caller on a scan
        that can take 60-80s on a large library. For callers where the
        gallery/UI already degrades gracefully to an empty/stale result
        while the real one populates in the background on the next request."""
        cached = self._fresh(key)
        if cached is not None:
            return cached
        lock = self._lock_for(key)
        if not lock.acquire(blocking=False):
            return None

        def _worker() -> None:
            try:
                rows = fetch_fn()
                if self._ttl > 0:
                    with self._guard:
                        self._cache[key] = (time.monotonic() + self._ttl, [dict(row) for row in rows])
            except Exception:
                logging.exception('Background scan (get_or_kick_background) failed for %s', key)
            finally:
                lock.release()

        threading.Thread(target=_worker, name='user-scan-cache-rebuild', daemon=True).start()
        return None

    def invalidate(self, key: str) -> None:
        with self._guard:
            self._cache.pop(key, None)

    def set(self, key: str, rows: List[Dict]) -> None:
        """Install a fresh, already-known-correct value directly, bypassing
        fetch_fn. Used by hot paths that just wrote the underlying data and
        already have the resulting state in memory (see
        _assign_faces_to_people_incrementally) -- avoids the write triggering
        _InvalidatingTableClient's invalidate() only to have the very next
        call rebuild via a full Table Storage scan for data the caller could
        hand back directly."""
        with self._guard:
            self._cache[key] = (time.monotonic() + self._ttl, [dict(row) for row in rows])


# Person/face partitions are read in full by every People/Faces page load and
# by every photo listing (for name lookups) -- see _cached_person_rows_for_user
# and _load_user_face_summary_by_id below -- so they get the same treatment as
# the metadata cache (_cached_metadata_rows_for_user, defined further down).
PEOPLE_SCAN_CACHE_TTL_SECONDS = float(os.getenv('PEOPLE_SCAN_CACHE_TTL_SECONDS', '20'))
_person_scan_cache = _UserScanCache(PEOPLE_SCAN_CACHE_TTL_SECONDS)
_face_summary_scan_cache = _UserScanCache(PEOPLE_SCAN_CACHE_TTL_SECONDS)
# Caches _load_people_embedding_index's built (parsed + normalized) result --
# see that function for why. Same TTL/invalidation semantics as the two
# caches above since it's derived entirely from their underlying data.
_people_embedding_index_cache = _UserScanCache(PEOPLE_SCAN_CACHE_TTL_SECONDS)


def _invalidate_people_scan_cache(user_id: str) -> None:
    if not user_id:
        return
    _person_scan_cache.invalidate(user_id)
    _person_light_scan_cache.invalidate(user_id)
    _face_summary_scan_cache.invalidate(user_id)
    _people_embedding_index_cache.invalidate(user_id)
    # This is the one choke point _InvalidatingTableClient calls on every
    # write to person_table_client/face_table_client, from any code path
    # (HTTP routes or the background clustering worker) -- hooking the
    # people index's dirty-marking in here once gives complete coverage
    # without scattering calls across dozens of mutation call sites.
    touch_user_people_index_state(user_id)


def _partition_key_from_write_call(method_name: str, args: tuple, kwargs: dict) -> str:
    """Best-effort PartitionKey extraction from a table-client write call, so
    _InvalidatingTableClient can invalidate the right user's cache entry
    without every one of the many call sites having to do it explicitly.
    """
    try:
        if method_name == 'delete_entity':
            pk = kwargs.get('partition_key')
            if pk is None and args:
                pk = args[0]
            return str(pk or '')
        if method_name == 'submit_transaction':
            operations = args[0] if args else kwargs.get('entity_operations')
            if operations:
                first = operations[0]
                entity = first[1] if isinstance(first, (list, tuple)) and len(first) > 1 else None
                if isinstance(entity, dict):
                    return str(entity.get('PartitionKey') or '')
            return ''
        entity = kwargs.get('entity')
        if entity is None and args:
            entity = args[0]
        if isinstance(entity, dict):
            return str(entity.get('PartitionKey') or '')
    except Exception:
        pass
    return ''


class _InvalidatingTableClient:
    """Proxy around a Table Storage client that invalidates the read caches for
    the affected user's partition on every write.

    Person/face rows are written from dozens of call sites across app.py and
    storage_utils.py (merges, labels, clustering, deletes, ...). Requiring
    each one to remember to invalidate the cache is exactly how a stale-name
    or vanished-cluster-after-refresh bug creeps back in; wrapping the client
    once at construction makes it impossible to write to the table without
    invalidating, regardless of which function does the writing.
    """

    _MUTATING_METHODS = {'upsert_entity', 'delete_entity', 'create_entity', 'update_entity', 'submit_transaction'}

    def __init__(self, table_client, on_write: Callable[[str], None]):
        self._table_client = table_client
        self._on_write = on_write

    def __getattr__(self, name):
        attr = getattr(self._table_client, name)
        if name not in self._MUTATING_METHODS or not callable(attr):
            return attr

        def _wrapped(*args, **kwargs):
            partition = _partition_key_from_write_call(name, args, kwargs)
            # New unowned upload faces aren't in the live index yet. Do not
            # force a million-face rebuild for every such insertion.
            unowned_insert = False
            if self is face_table_client and name in ('upsert_entity', 'create_entity'):
                entity = args[0] if args else kwargs.get('entity', {})
                unowned_insert = library_revision_scope.unowned_face(entity)
            elif self is face_table_client and library_revision_scope.active():
                # The writer proved the replaced row and the new row are both unowned.
                unowned_insert = True
            revision_required = (PEOPLE_ASSIGNMENT_ENGINE == 'faiss' and partition
                                 and blob_service_client is not None and not unowned_insert)
            if revision_required:
                from clustering_lease import mark_library_changed
                mark_library_changed(blob_service_client, BLOB_PEOPLE_EMBEDDING_INDEX_CONTAINER, partition)
            try:
                self._on_write(partition)
            except Exception:
                pass
            try:
                return attr(*args, **kwargs)
            finally:
                if revision_required:
                    mark_library_changed(blob_service_client, BLOB_PEOPLE_EMBEDDING_INDEX_CONTAINER, partition)

        return _wrapped


def _prime_vector_indexes_on_startup() -> None:
    if not VECTOR_INDEX_PRIME_ON_STARTUP or VECTOR_INDEX_PRIME_MAX_USERS <= 0:
        return

    def _worker() -> None:
        try:
            result = prime_available_vector_indexes(max_users=VECTOR_INDEX_PRIME_MAX_USERS)
            app.logger.info('Vector index startup prime completed: %s', result)
        except Exception as exc:
            app.logger.warning('Vector index startup prime skipped: %s', exc)

    thread = threading.Thread(target=_worker, name='vector-index-prime', daemon=True)
    thread.start()


def _wave_table_service():
    """Table service for the wave certificate seed. Built here, not via _ensure_table_service_client, which is
    defined after the boot code that calls this runs."""
    if STORAGE_CONNECTION_STRING:
        return TableServiceClient.from_connection_string(STORAGE_CONNECTION_STRING)
    return TableServiceClient(endpoint=f'https://{account_name}.table.core.windows.net', credential=credential)


_owner_retry_at = 0.0
_owner_retry_lock = threading.Lock()
OWNER_BOOTSTRAP_RETRY_SECONDS = 900


def _owner_bootstrap_tables() -> list:
    """Tables that seeding the owner reads or writes (creating the personal library writes invites too). The
    module-level create_*_table helpers only run after the boot code, so on a brand-new storage account the jobs
    and metadata tables didn't exist yet when it seeded, and no owner account was ever created (2026-11-14)."""
    return [t for t in (config_table_client, users_table_client, libraries_table_client, memberships_table_client,
                        invites_table_client, audit_table_client, jobs_table_client, metadata_table_client)
            if t is not None]


def _ensure_owner_bootstrap_tables() -> None:
    for table in _owner_bootstrap_tables():
        try:
            table.create_table()
        except ResourceExistsError:
            pass
        except Exception as exc:
            app.logger.debug('Owner bootstrap table ensure skipped: %s', exc)


def retry_owner_bootstrap() -> bool:
    """Seed the owner credential and account again, at most every 30 s. A fresh deployment's first boot can run
    before its storage role assignments take effect, which leaves no owner credential (and no tables, since
    their creation failed too); without this every login would be refused until the app next restarts.
    Returns True once the owner account exists with a password."""
    global _owner_retry_at
    if AUTH_MODE != 'password':
        return False
    # A sign-in arriving while the background retry runs waits for it, instead of being throttled and refused
    # moments before the account appears.
    with _owner_retry_lock:
        if time.monotonic() - _owner_retry_at < 30:
            return False
        _owner_retry_at = time.monotonic()
        _ensure_owner_bootstrap_tables()
        try:
            if password_auth.seed_owner_if_missing(config_table_client, OWNER_EMAIL, OWNER_PASSWORD):
                app.logger.info('Seeded initial owner credential for %s on retry', OWNER_EMAIL or '(no email)')
        except Exception as exc:
            app.logger.warning('Owner credential seeding retry failed: %s', exc)
        return _bootstrap_owner_account()


def _retry_owner_bootstrap_in_background() -> None:
    """Keep retrying a failed first-boot owner bootstrap for a while instead of waiting for a sign-in attempt:
    Forgot password never retried, so an owner without an account got no reset email either."""
    def _loop():
        deadline = time.monotonic() + OWNER_BOOTSTRAP_RETRY_SECONDS
        while time.monotonic() < deadline:
            time.sleep(31)
            if retry_owner_bootstrap():
                app.logger.info('Owner account created on background retry')
                return
        app.logger.warning('Owner account still missing after %ss of retries', OWNER_BOOTSTRAP_RETRY_SECONDS)
    threading.Thread(target=_loop, name='owner-bootstrap-retry', daemon=True).start()


def _bootstrap_owner_account() -> bool:
    """Idempotently mirror the seeded password-mode owner into the account and
    library tables, giving them ``user_id == library_id == OWNER_USER_ID``.

    Prep for multi-account password auth: the credential hash is copied into the
    ``photousers`` row and an email->id lookup created so login-by-email works,
    while the legacy config-table credential remains the source of truth until
    the multi-account cutover. No-op after the first run.

    Returns False while the owner account is missing or has no password (the caller retries), True otherwise.
    """
    if library_store is None or AUTH_MODE != 'password' or os.getenv('UPLOAD_WAVE_BOOTSTRAP_PENDING','').lower()=='true':
        return True
    try:
        if os.getenv('UPLOAD_WAVE_AUTO_BOOTSTRAP') == 'true':
            import wave_bootstrap
            wave_bootstrap.auto_seed(_wave_table_service())
        cred = password_auth.get_owner_credential(config_table_client) or {}
        seeded_hash = str(cred.get('passwordHash') or '')
        # Prefer an explicitly-configured OWNER_EMAIL so an operator can set it
        # after the fact to recover login-by-email; fall back to the seeded value.
        email = OWNER_EMAIL or str(cred.get('email') or '')
        owner = library_store.get_user(password_auth.OWNER_USER_ID)
        if owner is None:
            if not seeded_hash:
                # Roles without OWNER_PASSWORD (cluster, vision) boot alongside core. An account they created
                # before core seeded the credential had no password, and nothing ever added one.
                return False
            library_store.create_user(
                email=email,
                password_hash=seeded_hash,
                user_id=password_auth.OWNER_USER_ID,
            )
        else:
            if email and library_utils.normalize_email(owner.get('emailNorm')) != library_utils.normalize_email(email):
                # Reconcile a changed/newly-set OWNER_EMAIL onto the existing account.
                library_store.set_user_email(password_auth.OWNER_USER_ID, email)
            if seeded_hash and not owner.get('passwordHash'):
                # Created without one by such a role on an older image: give it the deploy-time password.
                library_store.set_user_password(password_auth.OWNER_USER_ID, seeded_hash)
                app.logger.warning('Owner account had no password; set it from the deploy-time credential')
        library_store.ensure_personal_library(
            password_auth.OWNER_USER_ID,
            name=email or 'My Library',
        )
        if not email:
            app.logger.warning(
                'Owner account has no email; login-by-email will fail until '
                'OWNER_EMAIL is set. Set OWNER_EMAIL and restart to enable sign-in.'
            )
        return bool(seeded_hash or owner.get('passwordHash'))
    except Exception as exc:
        app.logger.warning('Owner account bootstrap failed: %s', exc)
        return False


def _init_storage_clients():
    global account_name, credential
    global metadata_table_client, table_fast_reader
    global blob_service_client, albums_table_client, face_table_client, person_table_client, merge_table_client
    global face_by_filename_table_client, person_members_table_client, album_members_table_client
    global album_token_index_table_client
    global jobs_table_client, upload_sessions_table_client
    global workbench_actions_table_client
    global people_dirty_set_table_client, albums_dirty_set_table_client
    global image_names_table_client
    global hash_index_table_client, filename_owners_table_client, trash_index_table_client
    global embeddings_table_client
    global face_embeddings_table_client
    global search_index_dirty_table_client
    global config_table_client
    global users_table_client, libraries_table_client, memberships_table_client
    global invites_table_client, audit_table_client, clean_requests_table_client, library_store
    global clustering_queue_client, clustering_deferred_queue_client, queue_service_client
    global ipwork_queue_client, ipwork_deferred_queue_client, library_ops_queue_client
    global index_maintenance_queue_client, index_maintenance_deferred_queue_client
    global clustering_deadletter_queue_client, library_ops_deadletter_queue_client

    account_name = STORAGE_ACCOUNT_NAME or os.getenv('AZURE_STORAGE_ACCOUNT_NAME')

    # Prefer local/Azurite connection string when provided.
    if STORAGE_CONNECTION_STRING:
        tbl_svc = TableServiceClient.from_connection_string(STORAGE_CONNECTION_STRING)
        metadata_table_client_local = tbl_svc.get_table_client(METADATA_TABLE)
        embeddings_table_client_local = tbl_svc.get_table_client(EMBEDDINGS_TABLE)
        face_embeddings_table_client_local = tbl_svc.get_table_client(FACE_EMBEDDINGS_TABLE)
        search_index_dirty_table_client_local = tbl_svc.get_table_client(SEARCH_INDEX_DIRTY_TABLE)
        albums_table_client_local = tbl_svc.get_table_client(ALBUMS_TABLE)
        album_token_index_table_client_local = tbl_svc.get_table_client(ALBUM_TOKEN_INDEX_TABLE)
        face_table_client_local = tbl_svc.get_table_client(FACE_TABLE)
        person_table_client_local = tbl_svc.get_table_client(PEOPLE_TABLE)
        face_by_filename_table_client_local = tbl_svc.get_table_client(FACE_BY_FILENAME_TABLE)
        person_members_table_client_local = tbl_svc.get_table_client(PERSON_MEMBERS_TABLE)
        album_members_table_client_local = tbl_svc.get_table_client(ALBUM_MEMBERS_TABLE)
        merge_table_client_local = tbl_svc.get_table_client(MERGE_TABLE)
        jobs_table_client_local = tbl_svc.get_table_client(JOBS_TABLE)
        upload_sessions_table_client_local = tbl_svc.get_table_client(UPLOAD_SESSIONS_TABLE)
        workbench_actions_table_client_local = tbl_svc.get_table_client(WORKBENCH_ACTIONS_TABLE)
        image_names_table_client_local = tbl_svc.get_table_client(IMAGE_NAMES_TABLE)
        hash_index_table_client_local = tbl_svc.get_table_client(HASH_INDEX_TABLE)
        filename_owners_table_client_local = tbl_svc.get_table_client(FILENAME_OWNERS_TABLE)
        trash_index_table_client_local = tbl_svc.get_table_client(TRASH_INDEX_TABLE)
        config_table_client_local = tbl_svc.get_table_client(CONFIG_TABLE)
        users_table_client_local = tbl_svc.get_table_client(USERS_TABLE)
        libraries_table_client_local = tbl_svc.get_table_client(LIBRARIES_TABLE)
        memberships_table_client_local = tbl_svc.get_table_client(MEMBERSHIPS_TABLE)
        invites_table_client_local = tbl_svc.get_table_client(INVITES_TABLE)
        audit_table_client_local = tbl_svc.get_table_client(AUDIT_TABLE)
        clean_requests_table_client_local = tbl_svc.get_table_client(CLEAN_REQUESTS_TABLE)
        people_dirty_set_table_client_local = tbl_svc.get_table_client(PEOPLE_DIRTY_SET_TABLE)
        albums_dirty_set_table_client_local = tbl_svc.get_table_client(ALBUMS_DIRTY_SET_TABLE)

        if BLOB_CONNECTION_STRING:
            blob_service_client_local = BlobServiceClient.from_connection_string(BLOB_CONNECTION_STRING)
        else:
            blob_service_client_local = BlobServiceClient.from_connection_string(STORAGE_CONNECTION_STRING)
        queue_service_client_local = QueueServiceClient.from_connection_string(STORAGE_CONNECTION_STRING)
        clustering_queue_client_local = queue_service_client_local.get_queue_client(CLUSTERING_QUEUE_NAME)
        clustering_deferred_queue_client_local = queue_service_client_local.get_queue_client(CLUSTERING_DEFERRED_QUEUE_NAME)
        ipwork_queue_client_local = queue_service_client_local.get_queue_client(IPWORKER_QUEUE_NAME)
        library_ops_queue_client_local = queue_service_client_local.get_queue_client(LIBRARY_OPS_QUEUE_NAME)
        clustering_deadletter_queue_client_local = queue_service_client_local.get_queue_client(CLUSTERING_DEADLETTER_QUEUE_NAME)
        library_ops_deadletter_queue_client_local = queue_service_client_local.get_queue_client(LIBRARY_OPS_DEADLETTER_QUEUE_NAME)
    else:
        # Managed identity mode (Azure)
        credential = DefaultAzureCredential()
        if not account_name:
            raise RuntimeError('STORAGE_ACCOUNT_NAME must be set for managed identity authentication.')
        # Fetch the token once before the startup calls fan out in parallel. The credential's cache doesn't
        # dedupe concurrent misses, so ~18 simultaneous first calls each made their own managed-identity request
        # (37 fetches / 17.5 s per boot in Log Analytics, PERF io_totals localhost:GET:msi, 2026-12-02).
        try:
            credential.get_token('https://storage.azure.com/.default')
        except Exception as exc:
            app.logger.warning('Storage token warm-up skipped: %s', exc)

        if BLOB_CONNECTION_STRING:
            blob_service_client_local = BlobServiceClient.from_connection_string(
                BLOB_CONNECTION_STRING, transport=_pooled_storage_transport(),
            )
        else:
            blob_service_client_local = BlobServiceClient(
                account_url=f'https://{account_name}.blob.core.windows.net',
                credential=credential,
                transport=_pooled_storage_transport(),
            )
        queue_service_client_local = QueueServiceClient(
            account_url=f'https://{account_name}.queue.core.windows.net',
            credential=credential,
            transport=_pooled_storage_transport(),
        )
        clustering_queue_client_local = queue_service_client_local.get_queue_client(CLUSTERING_QUEUE_NAME)
        clustering_deferred_queue_client_local = queue_service_client_local.get_queue_client(CLUSTERING_DEFERRED_QUEUE_NAME)
        ipwork_queue_client_local = queue_service_client_local.get_queue_client(IPWORKER_QUEUE_NAME)
        library_ops_queue_client_local = queue_service_client_local.get_queue_client(LIBRARY_OPS_QUEUE_NAME)
        clustering_deadletter_queue_client_local = queue_service_client_local.get_queue_client(CLUSTERING_DEADLETTER_QUEUE_NAME)
        library_ops_deadletter_queue_client_local = queue_service_client_local.get_queue_client(LIBRARY_OPS_DEADLETTER_QUEUE_NAME)

        # Table clients
        tbl_svc = TableServiceClient(
            endpoint=f'https://{account_name}.table.core.windows.net',
            credential=credential,
            transport=_pooled_storage_transport(),
        )
        metadata_table_client_local = tbl_svc.get_table_client(METADATA_TABLE)
        embeddings_table_client_local = tbl_svc.get_table_client(EMBEDDINGS_TABLE)
        face_embeddings_table_client_local = tbl_svc.get_table_client(FACE_EMBEDDINGS_TABLE)
        search_index_dirty_table_client_local = tbl_svc.get_table_client(SEARCH_INDEX_DIRTY_TABLE)
        albums_table_client_local = tbl_svc.get_table_client(ALBUMS_TABLE)
        album_token_index_table_client_local = tbl_svc.get_table_client(ALBUM_TOKEN_INDEX_TABLE)
        face_table_client_local = tbl_svc.get_table_client(FACE_TABLE)
        person_table_client_local = tbl_svc.get_table_client(PEOPLE_TABLE)
        face_by_filename_table_client_local = tbl_svc.get_table_client(FACE_BY_FILENAME_TABLE)
        person_members_table_client_local = tbl_svc.get_table_client(PERSON_MEMBERS_TABLE)
        album_members_table_client_local = tbl_svc.get_table_client(ALBUM_MEMBERS_TABLE)
        merge_table_client_local = tbl_svc.get_table_client(MERGE_TABLE)
        jobs_table_client_local = tbl_svc.get_table_client(JOBS_TABLE)
        upload_sessions_table_client_local = tbl_svc.get_table_client(UPLOAD_SESSIONS_TABLE)
        workbench_actions_table_client_local = tbl_svc.get_table_client(WORKBENCH_ACTIONS_TABLE)
        image_names_table_client_local = tbl_svc.get_table_client(IMAGE_NAMES_TABLE)
        hash_index_table_client_local = tbl_svc.get_table_client(HASH_INDEX_TABLE)
        filename_owners_table_client_local = tbl_svc.get_table_client(FILENAME_OWNERS_TABLE)
        trash_index_table_client_local = tbl_svc.get_table_client(TRASH_INDEX_TABLE)
        config_table_client_local = tbl_svc.get_table_client(CONFIG_TABLE)
        users_table_client_local = tbl_svc.get_table_client(USERS_TABLE)
        libraries_table_client_local = tbl_svc.get_table_client(LIBRARIES_TABLE)
        memberships_table_client_local = tbl_svc.get_table_client(MEMBERSHIPS_TABLE)
        invites_table_client_local = tbl_svc.get_table_client(INVITES_TABLE)
        audit_table_client_local = tbl_svc.get_table_client(AUDIT_TABLE)
        clean_requests_table_client_local = tbl_svc.get_table_client(CLEAN_REQUESTS_TABLE)
        people_dirty_set_table_client_local = tbl_svc.get_table_client(PEOPLE_DIRTY_SET_TABLE)
        albums_dirty_set_table_client_local = tbl_svc.get_table_client(ALBUMS_DIRTY_SET_TABLE)

    # assign to globals
    metadata_table_client = storage_utils_module.track_index_source_table(metadata_table_client_local, 'metadata')
    table_fast_reader = None
    if credential is not None and account_name and not STORAGE_CONNECTION_STRING:
        reader = table_fast_read.TableFastReader(account_name, credential)
        table_fast_reader = reader if reader.available else None
    embeddings_table_client = storage_utils_module.track_index_source_table(embeddings_table_client_local, 'embeddings')
    face_embeddings_table_client = storage_utils_module.track_index_source_table(face_embeddings_table_client_local, 'face_embeddings')
    search_index_dirty_table_client = search_index_dirty_table_client_local
    config_table_client = config_table_client_local
    blob_service_client = blob_service_client_local
    albums_table_client = albums_table_client_local
    album_token_index_table_client = album_token_index_table_client_local
    # Wrap so every write (from anywhere in app.py or storage_utils.py) auto-invalidates
    # the people/faces scan cache -- see _InvalidatingTableClient.
    face_table_client = _InvalidatingTableClient(
        storage_utils_module.track_index_source_table(face_table_client_local, 'face'), _invalidate_people_scan_cache)
    person_table_client = _InvalidatingTableClient(
        storage_utils_module.track_index_source_table(person_table_client_local, 'person'), _invalidate_people_scan_cache)
    face_by_filename_table_client = face_by_filename_table_client_local
    person_members_table_client = person_members_table_client_local
    album_members_table_client = album_members_table_client_local
    album_store.configure(album_members_table_client)
    merge_table_client = merge_table_client_local
    jobs_table_client = jobs_table_client_local
    upload_sessions_table_client = upload_sessions_table_client_local
    workbench_actions_table_client = workbench_actions_table_client_local
    people_dirty_set_table_client = people_dirty_set_table_client_local
    albums_dirty_set_table_client = albums_dirty_set_table_client_local
    image_names_table_client = image_names_table_client_local
    hash_index_table_client = storage_utils_module.track_index_source_table(hash_index_table_client_local, 'hash')
    filename_owners_table_client = filename_owners_table_client_local
    trash_index_table_client = trash_index_table_client_local
    users_table_client = users_table_client_local
    libraries_table_client = libraries_table_client_local
    memberships_table_client = memberships_table_client_local
    invites_table_client = invites_table_client_local
    audit_table_client = audit_table_client_local
    clean_requests_table_client = clean_requests_table_client_local
    clustering_queue_client = clustering_queue_client_local
    clustering_deferred_queue_client = clustering_deferred_queue_client_local
    ipwork_queue_client = ipwork_queue_client_local
    ipwork_deferred_queue_client = queue_service_client_local.get_queue_client(IPWORKER_DEFERRED_QUEUE_NAME)
    library_ops_queue_client = library_ops_queue_client_local
    index_maintenance_queue_client = (
        queue_service_client_local.get_queue_client(INDEX_MAINTENANCE_QUEUE_NAME)
        if INDEX_MAINTENANCE_QUEUE_NAME else None)
    index_maintenance_deferred_queue_client = (
        queue_service_client_local.get_queue_client(INDEX_MAINTENANCE_DEFERRED_QUEUE_NAME)
        if INDEX_MAINTENANCE_QUEUE_NAME else None)
    clustering_deadletter_queue_client = clustering_deadletter_queue_client_local
    library_ops_deadletter_queue_client = library_ops_deadletter_queue_client_local
    queue_service_client = queue_service_client_local

    # Confirms the deployed pool size and that it now covers queue traffic too
    # (previously only blob/table clients got connection_pool_maxsize, leaving
    # the queue client's urllib3 pool capped at the default of 10/host --
    # plausibly a real contributor to the "Connection pool is full, discarding
    # connection" warnings seen under concurrent enqueue load). Local/Azurite
    # (STORAGE_CONNECTION_STRING branch, above) doesn't set this at all, so it
    # logs the urllib3 default there instead.
    app.logger.info(
        'Storage connection pools: maxsize=%s (blob/table/queue) managed_identity=%s',
        STORAGE_CONNECTION_POOL_MAXSIZE if not STORAGE_CONNECTION_STRING else 'default(10)',
        bool(not STORAGE_CONNECTION_STRING),
    )

    # Ensure the multi-tenant tables/queues exist. Each create call is an
    # independent, idempotent Azure REST round-trip whose steady-state outcome
    # (every boot after the first) is always "already exists" -- with
    # GUNICORN_WORKERS=1 and no --preload, this whole function runs inline in
    # the sole worker before it can accept any request, so running these ~10
    # calls one after another (confirmed via a cold-start HAR: uniform
    # ~19.6-19.8s 503s across every request hitting a just-woken replica) taxes
    # every cold start with their full sum instead of just the slowest one.
    _ensure_fns = [
        lambda t=tbl: t.create_table()
        for tbl in (users_table_client, libraries_table_client, memberships_table_client,
                    invites_table_client, audit_table_client, clean_requests_table_client,
                    face_by_filename_table_client, person_members_table_client, album_members_table_client)
    ] + [
        lambda q=clustering_queue_client: q.create_queue(),
        lambda q=ipwork_queue_client: q.create_queue(),
        lambda q=ipwork_deferred_queue_client: q.create_queue(),
        lambda q=library_ops_queue_client: q.create_queue(),
        lambda q=clustering_deadletter_queue_client: q.create_queue(),
        lambda q=library_ops_deadletter_queue_client: q.create_queue(),
    ]
    if os.getenv('APP_ROLE', 'core').strip().lower() in ('', 'core', 'upload'):
        _ensure_fns.append(upload_sessions_table_client.create_table)
    if index_maintenance_queue_client is not None:
        _ensure_fns.append(index_maintenance_queue_client.create_queue)
    _ensure_blocking_fns = []
    if AUTH_MODE == 'password':
        # Seeding the owner below reads the jobs and metadata tables too (see _owner_bootstrap_tables).
        _ensure_blocking_fns.extend([config_table_client.create_table, jobs_table_client.create_table,
                                     metadata_table_client_local.create_table])

    def _run_ensure(fns):
        with ThreadPoolExecutor(max_workers=len(fns)) as _ensure_pool:
            _ensure_futures = [_ensure_pool.submit(fn) for fn in fns]
            for _fut in _ensure_futures:
                try:
                    _fut.result()
                except Exception as exc:
                    app.logger.debug('Table/queue ensure skipped: %s', exc)

    if os.getenv('APP_ROLE', 'core').strip().lower() == 'archive':
        # The archive role serves the public share page: a visitor waits on its
        # cold start. The tables/queues are provisioned by core's boot, so don't
        # make the first request wait on ~15 "already exists" round-trips.
        threading.Thread(target=_run_ensure, args=(_ensure_fns,), name='storage-ensure', daemon=True).start()
    else:
        _ensure_blocking_fns.extend(_ensure_fns)
    if _ensure_blocking_fns:
        _run_ensure(_ensure_blocking_fns)

    library_store = library_utils.LibraryStore(
        users_table=users_table_client,
        libraries_table=libraries_table_client,
        memberships_table=memberships_table_client,
        invites_table=invites_table_client,
        audit_table=audit_table_client,
        clean_requests_table=clean_requests_table_client,
        require_invite_index=os.getenv('APP_ROLE', 'core').strip().lower() in ('', 'core'),
        before_create=lambda library: __import__('wave_policy').enroll_new(jobs_table_client, library, metadata_table_client),
    )

    # Password-mode: seed the initial owner credential from
    # OWNER_EMAIL/OWNER_PASSWORD on first boot (no-op afterwards). Needs the
    # config table from the parallel batch above to exist first.
    if AUTH_MODE == 'password':
        try:
            if password_auth.seed_owner_if_missing(config_table_client, OWNER_EMAIL, OWNER_PASSWORD):
                app.logger.info('Seeded initial owner credential for %s', OWNER_EMAIL or '(no email)')
        except Exception as exc:
            app.logger.warning('Owner credential seeding failed: %s', exc)

    # Backfill the account + library tables so existing single-owner data maps to
    # a library whose id equals the legacy user id (no photo/face/album data moves).
    # Entra users are bootstrapped lazily on first authenticated request instead.
    if not _bootstrap_owner_account() and OWNER_PASSWORD:
        _retry_owner_bootstrap_in_background()

    # Configure storage_utils (do not pass account keys or SAS keys)
    configure_storage(
        metadata_table_client=metadata_table_client,
        face_table_client=face_table_client,
        person_table_client=person_table_client,
        albums_table_client=albums_table_client,
        blob_service_client=blob_service_client,
        blob_image_container=BLOB_IMAGE_CONTAINER,
        blob_thumbnail_container=BLOB_THUMBNAIL_CONTAINER,
        blob_cover_container=BLOB_COVER_CONTAINER,
        blob_vector_index_container=BLOB_VECTOR_INDEX_CONTAINER,
        blob_lexical_index_container=BLOB_LEXICAL_INDEX_CONTAINER,
        blob_people_embedding_index_container=BLOB_PEOPLE_EMBEDDING_INDEX_CONTAINER,
        blob_tag_embedding_index_container=BLOB_TAG_EMBEDDING_INDEX_CONTAINER,
        image_names_table_client=image_names_table_client,
        hash_index_table_client=hash_index_table_client,
        filename_owners_table_client=filename_owners_table_client,
        embeddings_table_client=embeddings_table_client,
        face_embeddings_table_client=face_embeddings_table_client,
        face_by_filename_table_client=face_by_filename_table_client,
        person_members_table_client=person_members_table_client,
        search_index_dirty_table_client=search_index_dirty_table_client,
        queue_map_on_upload=(MAPS_QUEUE_ON_UPLOAD and not MAPS_ON_UPLOAD),
        # Lambdas, not direct references: both targets are defined later in
        # this module than this call runs at import time -- deferring the
        # name lookup to call time (long after the module has finished
        # importing) sidesteps that ordering issue.
        face_summary_lookup=lambda uid: _load_user_face_summary_by_id(uid),
        face_summary_cache_writer=lambda uid, rows: _face_summary_scan_cache.set(uid, rows),
        source_completion_delivery=lambda uid, intent: _accept_upload_source_completion(uid, intent),
        source_artifact_receipt_capture=lambda uid, metadata: _capture_upload_artifacts(uid, metadata),
        source_policy_check=lambda uid: __import__('processing_cleanup').check_source_policy(jobs_table_client,uid),
        wave_owned=lambda uid: _library_cut_over_to_waves(uid),
    )
    _prime_vector_indexes_on_startup()


# Run initialization at import time (best-effort)
try:
    _init_storage_clients()
except Exception as exc:
    app.logger.error('Storage init failed: %s', exc)


_ensure_table_service_lock = threading.Lock()
_ensure_table_service = None


def _ensure_table_service_client():
    # One shared client (and the credential already built by _init_storage_clients): each create_*_table
    # helper used to build its own DefaultAzureCredential, so a cold start paid ~17 separate managed-identity
    # token fetches back to back before the worker could accept a request.
    global _ensure_table_service
    with _ensure_table_service_lock:
        if _ensure_table_service is not None:
            return _ensure_table_service
        if STORAGE_CONNECTION_STRING:
            _ensure_table_service = TableServiceClient.from_connection_string(STORAGE_CONNECTION_STRING)
            return _ensure_table_service

        # Enforce managed identity only for table access
        if not STORAGE_ACCOUNT_NAME:
            raise RuntimeError('STORAGE_ACCOUNT_NAME is required to initialize TableServiceClient with managed identity.')
        table_endpoint = f'https://{STORAGE_ACCOUNT_NAME}.table.core.windows.net'
        _ensure_table_service = TableServiceClient(endpoint=table_endpoint, credential=credential or DefaultAzureCredential())
        return _ensure_table_service


def create_metadata_table() -> None:
    try:
        svc = _ensure_table_service_client()
        svc.create_table_if_not_exists(table_name=METADATA_TABLE)
    except AzureError:
        pass


def create_albums_table() -> None:
    try:
        svc = _ensure_table_service_client()
        svc.create_table_if_not_exists(table_name=ALBUMS_TABLE)
    except AzureError:
        pass


def create_album_token_index_table() -> None:
    try:
        svc = _ensure_table_service_client()
        svc.create_table_if_not_exists(table_name=ALBUM_TOKEN_INDEX_TABLE)
    except AzureError:
        pass


def create_face_table() -> None:
    try:
        svc = _ensure_table_service_client()
        svc.create_table_if_not_exists(table_name=FACE_TABLE)
    except AzureError:
        pass


def create_person_table() -> None:
    try:
        svc = _ensure_table_service_client()
        svc.create_table_if_not_exists(table_name=PEOPLE_TABLE)
    except AzureError:
        pass


def create_merge_table() -> None:
    try:
        svc = _ensure_table_service_client()
        svc.create_table_if_not_exists(table_name=MERGE_TABLE)
    except AzureError:
        pass


def create_jobs_table() -> None:
    try:
        svc = _ensure_table_service_client()
        svc.create_table_if_not_exists(table_name=JOBS_TABLE)
    except AzureError:
        pass


def create_workbench_actions_table() -> None:
    try:
        svc = _ensure_table_service_client()
        svc.create_table_if_not_exists(table_name=WORKBENCH_ACTIONS_TABLE)
    except AzureError:
        pass


def create_image_names_table() -> None:
    try:
        svc = _ensure_table_service_client()
        svc.create_table_if_not_exists(table_name=IMAGE_NAMES_TABLE)
    except AzureError:
        pass


def create_embeddings_table() -> None:
    try:
        svc = _ensure_table_service_client()
        svc.create_table_if_not_exists(table_name=EMBEDDINGS_TABLE)
    except AzureError:
        pass


def create_face_embeddings_table() -> None:
    try:
        svc = _ensure_table_service_client()
        svc.create_table_if_not_exists(table_name=FACE_EMBEDDINGS_TABLE)
    except AzureError:
        pass


def create_search_index_dirty_table() -> None:
    try:
        svc = _ensure_table_service_client()
        svc.create_table_if_not_exists(table_name=SEARCH_INDEX_DIRTY_TABLE)
    except AzureError:
        pass


def create_hash_index_table() -> None:
    try:
        svc = _ensure_table_service_client()
        svc.create_table_if_not_exists(table_name=HASH_INDEX_TABLE)
    except AzureError:
        pass


def create_trash_index_table() -> None:
    try:
        svc = _ensure_table_service_client()
        svc.create_table_if_not_exists(table_name=TRASH_INDEX_TABLE)
    except AzureError:
        pass


def create_filename_owners_table() -> None:
    try:
        svc = _ensure_table_service_client()
        svc.create_table_if_not_exists(table_name=FILENAME_OWNERS_TABLE)
    except AzureError:
        pass


def create_people_dirty_set_table() -> None:
    try:
        svc = _ensure_table_service_client()
        svc.create_table_if_not_exists(table_name=PEOPLE_DIRTY_SET_TABLE)
    except AzureError:
        pass


def create_albums_dirty_set_table() -> None:
    try:
        svc = _ensure_table_service_client()
        svc.create_table_if_not_exists(table_name=ALBUMS_DIRTY_SET_TABLE)
    except AzureError:
        pass


def create_blob_containers() -> None:
    if blob_service_client is None:
        return
    names = [n for n in (BLOB_IMAGE_CONTAINER, BLOB_THUMBNAIL_CONTAINER, BLOB_VECTOR_INDEX_CONTAINER, BLOB_LEXICAL_INDEX_CONTAINER, BLOB_PEOPLE_EMBEDDING_INDEX_CONTAINER, BLOB_TAG_EMBEDDING_INDEX_CONTAINER, BLOB_EXPORTS_CONTAINER, BLOB_MERGE_PAYLOADS_CONTAINER) if n]

    def _create(container_name):
        try:
            blob_service_client.create_container(container_name)
        except AzureError:
            pass

    if names:
        with ThreadPoolExecutor(max_workers=len(names)) as pool:
            list(pool.map(_create, names))


# Use the implementations from the utility modules (`image_utils`, `storage_utils`).
# The local copies were removed to avoid shadowing the imported helpers.

def parse_allowed_origins(origins_value: str) -> List[str]:
    if not origins_value:
        return []
    origins = []
    for origin in origins_value.split(','):
        cleaned = origin.strip().rstrip('/')
        if not cleaned or cleaned == '*':
            continue
        origins.append(cleaned)
    return origins


DEFAULT_ALLOWED_ORIGINS = set(parse_allowed_origins(ALLOWED_ORIGINS))
# Localhost dev origins are only allowed when auth is not enforced (i.e. local development),
# or when explicitly opted in. An enforced production deployment does not reflect them.
_ALLOW_LOCALHOST_ORIGINS = (
    os.getenv('ALLOW_LOCALHOST_ORIGINS', '').lower() in ('1', 'true', 'yes')
    or not AUTH_REQUIRED
)
if _ALLOW_LOCALHOST_ORIGINS:
    DEFAULT_ALLOWED_ORIGINS.update({
        'http://localhost:3000',
        'http://127.0.0.1:3000',
        'http://localhost:5173',
        'http://127.0.0.1:5173',
        'http://localhost:3001',
        'http://127.0.0.1:3001'
    })
if SPA_BASE_URL:
    DEFAULT_ALLOWED_ORIGINS.add(SPA_BASE_URL.rstrip('/'))
# The static share pages call the archive API (download-check, access-code unlock) from the snapshot origin.
_SHARE_SNAPSHOT_ORIGIN = os.getenv('SHARE_SNAPSHOT_WEB_URL', '').strip().rstrip('/')
if _SHARE_SNAPSHOT_ORIGIN:
    DEFAULT_ALLOWED_ORIGINS.add(_SHARE_SNAPSHOT_ORIGIN)


def _origin_is_allowed(origin: str) -> bool:
    origin = (origin or '').strip().rstrip('/')
    if not origin:
        return False
    if origin in DEFAULT_ALLOWED_ORIGINS:
        return True

    parsed = urlparse(origin)
    origin_host = (parsed.hostname or '').lower()
    request_host = (request.headers.get('X-Forwarded-Host') or request.host or '').split(',')[0].strip().split(':')[0].lower()
    if parsed.scheme not in {'http', 'https'} or not origin_host or not request_host:
        return False
    if not origin_host.endswith('.azurecontainerapps.io') or not request_host.endswith('.azurecontainerapps.io'):
        return False

    origin_parts = origin_host.split('.')
    request_parts = request_host.split('.')
    if len(origin_parts) < 5 or len(request_parts) < 5:
        return False
    # A frontend/backend pair from the same deployment shares an identical host
    # except that the app-name label contains 'frontend' vs 'backend' (e.g.
    # `<appName>-frontend` and `<appName>-backend`). Accept the origin when
    # swapping that token reproduces this backend's own host, regardless of the
    # chosen app-name prefix/suffix. The rest of the host — the Container Apps
    # environment subdomain (unique per environment) and region — must match, so
    # an attacker cannot forge a matching origin under a different environment.
    origin_label = origin_parts[0]
    if 'frontend' not in origin_label:
        return False
    return (
        origin_label.replace('frontend', 'backend') == request_parts[0]
        and origin_parts[1:] == request_parts[1:]
    )


def _escape_odata(value: str) -> str:
    return str(value).replace("'", "''")


def _coerce_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value).strip().lower() in ('1', 'true', 'yes')


def _parse_iso_date(value: str) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    except Exception:
        return None


def _parse_capture_filter(value: str) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.strptime(value, '%Y-%m-%d')
        return parsed.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _parse_capture_range_args() -> Tuple[Optional[datetime], Optional[datetime]]:
    """captureStart/captureEnd query params, shared by /photos, /photos/search
    and /photos/filter (each accepts the same date-range filter)."""
    return (
        _parse_capture_filter(request.args.get('captureStart', '') or ''),
        _parse_capture_filter(request.args.get('captureEnd', '') or ''),
    )


_ENTITY_BATCH_KEYS = 15   # Table Storage allows at most 15 discrete comparisons in one filter
# At or above this many photos, page rows are read as point reads, not RowKey-OR queries (see
# _prefer_point_reads). The OR query walks the partition (~7 us per row passed), a parallel point read
# costs ~20 ms regardless of library size, so they cross at roughly 10k rows. 0 turns point reads off.
METADATA_POINT_READ_MIN_ROWS = 10000
# Serve gallery pages from the library database's tile rows (page_rows.py) instead of one table read per
# tile. Settled rows only, and never a row written on this replica in the last RECENT_WRITE_SECONDS.
GALLERY_PAGES_FROM_DB = os.getenv('GALLERY_PAGES_FROM_DB', 'false').strip().lower() in ('1', 'true', 'yes')


def _prefer_point_reads(user_id: str) -> bool:
    """True when the library is big enough that the ``RowKey eq .. or ..`` query is the slower read.

    Table Storage does not turn a filter of discrete RowKeys into index lookups: it walks the
    partition up to the last matching row. Measured on a 200k-photo library: ~1.4 s for the newest
    page (rows at the end of the partition) and a median of 48 s for rows scattered across it, against
    a median of 0.24 s for the same rows read as parallel point reads. The cost grows with library size,
    so below ``METADATA_POINT_READ_MIN_ROWS`` the few batched queries stay cheaper in round trips."""
    if METADATA_POINT_READ_MIN_ROWS <= 0:
        return False
    return storage_utils_module._library_row_count(user_id) >= METADATA_POINT_READ_MIN_ROWS


_FAST_READ_FALLBACK_LOG_SECONDS = 60.0
_fast_read_fallback_logged = [0.0]


def _point_reader(user_id: str):
    """``name -> metadata row or None`` for one page. A page is 24 of these and the SDK's ``get_entity`` costs about
    3.7 ms of CPU each against about 1 ms for ``table_fast_read``. Inside a coalesced write scope the SDK path is
    kept (its wrapper records those reads), and any row the fast path cannot answer is read through the SDK."""
    reader = table_fast_reader
    if reader is None or automatic_index_updates._COALESCED.get() is not None:
        return lambda name: _get_metadata_entity(user_id, name)

    def read(name: str):
        try:
            return reader.get_entity(METADATA_TABLE, user_id, name)
        except Exception as exc:
            now = time.monotonic()
            if now - _fast_read_fallback_logged[0] > _FAST_READ_FALLBACK_LOG_SECONDS:
                _fast_read_fallback_logged[0] = now
                app.logger.warning('Fast table read fell back to the SDK: %s (counters %s)', exc, reader.stats())
            return _get_metadata_entity(user_id, name)
    return read


def _get_metadata_entities(user_id: str, filenames: List[str], workers: int = 8, *, point_reads: Optional[bool] = None) -> Dict[str, Optional[Dict]]:
    """Fresh full metadata rows for one page of filenames. The library-sized queries (search,
    list, filter) run against the local SQLite database and only ever need this for the page
    they return.

    A 48-photo page used to cost 48 point reads (the dominant storage cost of every gallery page).
    For small libraries the names are fetched 15 at a time with one ``RowKey eq .. or RowKey eq ..``
    query each, in parallel -- ~4 round trips. For big libraries (see ``_prefer_point_reads``) that
    query scans the partition, so they are read as parallel point reads instead. ``point_reads`` forces
    one strategy; None chooses by library size. If a batched query fails, those names fall back to
    point reads."""
    names = list(dict.fromkeys(filenames))
    if not names:
        return {}
    if len(names) == 1 or metadata_table_client is None:
        return {name: _get_metadata_entity(user_id, name) for name in names}
    if point_reads is None:
        point_reads = _prefer_point_reads(user_id)
    if point_reads:
        # Parallel point reads (PartitionKey+RowKey: always an index lookup). Search results are an
        # arbitrary scatter of rows, and the OR-filter query was measured at 2-6 s per query there
        # (vs ~50 ms for gallery pages), so search reads its few rows directly.
        read_row = _point_reader(user_id)
        with ThreadPoolExecutor(max_workers=min(max(workers, 16), len(names))) as executor:
            return dict(zip(names, executor.map(read_row, names)))
    pk = _escape_odata(user_id)

    def _fetch_batch(batch: List[str]) -> Dict[str, Optional[Dict]]:
        clause = ' or '.join(f"RowKey eq '{_escape_odata(name)}'" for name in batch)
        started = time.monotonic()
        try:
            rows = {str(r.get('RowKey') or ''): dict(r)
                    for r in metadata_table_client.query_entities(f"PartitionKey eq '{pk}' and ({clause})")}
            elapsed_ms = (time.monotonic() - started) * 1000
            if elapsed_ms > 800:       # evidence for tuning: how slow, how many rows, how big
                perf_instrumentation.log_event(
                    'metadata_batch_slow', names=len(batch), rows=len(rows), ms=round(elapsed_ms),
                    kb=round(sum(len(json.dumps(r, default=str)) for r in rows.values()) / 1024))
            return {name: rows.get(name) for name in batch}
        except Exception:
            return {name: _get_metadata_entity(user_id, name) for name in batch}

    batches = [names[i:i + _ENTITY_BATCH_KEYS] for i in range(0, len(names), _ENTITY_BATCH_KEYS)]
    out: Dict[str, Optional[Dict]] = {}
    with ThreadPoolExecutor(max_workers=min(workers, len(batches))) as executor:
        for part in executor.map(_fetch_batch, batches):
            out.update(part)
    return out


def _open_library_db(user_id: str):
    """The library's SQLite read model on this replica's ephemeral disk, or None
    when no current one exists yet (then tools is asked to build it)."""
    import search_db
    db = search_db.open_database(user_id)
    if db is None:
        # Only a library that truly has no database is built. A failed download or a blip reading
        # the manifest must not start a full rebuild (the caller just reports "warming").
        try:
            if search_db.needs_build(user_id):
                _trigger_indexer_rebuild(user_id, reason='no-search-db')
        except Exception:
            pass
    return db


def _day_ordinal(value: Optional[datetime]) -> Optional[int]:
    return value.date().toordinal() if value else None


def _build_photo_summaries_page(
    user_id: str,
    filename_row_pairs: List[Tuple[str, Dict]],
    pid_to_name: Dict[str, str],
) -> List[Dict]:
    """Shared page-building step for /photos, /photos/search and /photos/filter:
    turn a page's (filename, metadata row) pairs into response photo dicts.
    Size comes from the metadata row (stamped at finalize / backfilled by the
    caller) -- never HEADs a blob per result.
    """
    return [
        _build_photo_summary(user_id, filename, row, include_props=True, head_missing=False, pid_to_name=pid_to_name)
        for filename, row in filename_row_pairs
    ]


def _metadata_upload_date(metadata: Dict) -> datetime:
    # Delegates to ordering_utils so listing and any other caller share one
    # definition of "upload date". The datetime.min fallback keeps callers that
    # expect a non-optional datetime (e.g. range comparisons) working.
    return metadata_upload_datetime(metadata) or datetime.min.replace(tzinfo=timezone.utc)


def _metadata_capture_date(metadata: Dict) -> datetime:
    # Capture date with upload date as the documented fallback (see ordering_utils).
    return metadata_capture_datetime(metadata) or datetime.min.replace(tzinfo=timezone.utc)


def _capture_in_range(metadata: Dict, capture_start: Optional[datetime], capture_end: Optional[datetime]) -> bool:
    if not capture_start and not capture_end:
        return True
    # Falls back to upload date when EXIF capture date is absent, matching the
    # gallery's default sort (see _metadata_capture_date) — otherwise undated
    # photos silently vanish from date-filtered results even though they still
    # sort into the gallery by the same fallback date.
    captured = _metadata_capture_date(metadata)
    if captured == datetime.min.replace(tzinfo=timezone.utc):
        return False
    if capture_start and captured.date() < capture_start.date():
        return False
    if capture_end and captured.date() > capture_end.date():
        return False
    return True


def _get_spa_base_url() -> str:
    if SPA_BASE_URL:
        return SPA_BASE_URL.rstrip('/')
    origin = (request.headers.get('Origin') or '').strip()
    if origin:
        return origin.rstrip('/')
    return request.host_url.rstrip('/')


def _album_is_expired(entity: Dict) -> bool:
    expires_at = entity.get('publicExpiresAt') or ''
    expires_dt = _parse_iso_date(str(expires_at))
    if not expires_dt:
        return False
    return datetime.now(timezone.utc) > expires_dt


# Secret used to sign short-lived access grants for code-protected public albums so that
# the media routes (loaded as <img src>, which cannot carry the access code) can verify
# the visitor already cleared the code check. Falls back to a per-process random secret,
# which simply means outstanding grants are invalidated on restart (when neither
# ALBUM_GRANT_SECRET nor SESSION_SECRET is set).
def _derive_album_grant_secret() -> str:
    explicit = os.getenv('ALBUM_GRANT_SECRET', '').strip()
    if explicit:
        return explicit
    # Derive from the configured session secret so every replica agrees (a random
    # per-process value made grants fail whenever a request hit another replica)
    # without needing a second secret to provision.
    configured = os.getenv('SESSION_SECRET', '').strip()
    if configured:
        return hmac.new(configured.encode('utf-8'), b'album-grant-v1', hashlib.sha256).hexdigest()
    return secrets.token_hex(32)


_ALBUM_GRANT_SECRET = _derive_album_grant_secret()
_ALBUM_GRANT_COOKIE_PREFIX = 'album_grant_'
MIN_ALBUM_ACCESS_CODE_LENGTH = 6


def _hash_album_access_code(code: str) -> str:
    """Stored form of a new access code (scrypt, never the plaintext)."""
    return password_auth.hash_password(code)


def _album_access_code_matches(stored: str, provided: str) -> bool:
    # Codes saved before hashing was introduced are still plaintext; they keep
    # working and are replaced by a hash the next time the owner re-shares.
    if stored.startswith('scrypt$'):
        return password_auth.verify_password(provided, stored)
    return hmac.compare_digest(stored.encode('utf-8'), provided.encode('utf-8'))


def _album_access_code(entity: Dict) -> str:
    return str(entity.get('accessCode') or '').strip()


def _album_grant_cookie_name(token: str) -> str:
    digest = hashlib.sha256(str(token).encode('utf-8')).hexdigest()[:16]
    return f'{_ALBUM_GRANT_COOKIE_PREFIX}{digest}'


ALBUM_GRANT_TTL_SECONDS = 60 * 60 * 6


def _sign_album_grant(token: str, access_code: str, expires_at: Optional[int] = None) -> str:
    """Cookie value ``<expiry>.<hmac>``; the expiry is covered by the signature so a
    captured cookie can't outlive its window."""
    if expires_at is None:
        expires_at = int(time.time()) + ALBUM_GRANT_TTL_SECONDS
    message = f'{token}:{access_code}:{expires_at}'.encode('utf-8')
    digest = hmac.new(_ALBUM_GRANT_SECRET.encode('utf-8'), message, hashlib.sha256).hexdigest()
    return f'{int(expires_at)}.{digest}'


# Proof that the owner re-entered their password in the "Delete everything" dialog. The
# password is checked by core (POST /api/library/verify-password), which hands back this
# short-lived signed proof; the archive's clean request only checks the signature, so the
# slow archive never touches a password and a direct call can't skip the check.
LIBRARY_CLEAN_REAUTH_TTL_SECONDS = 5 * 60


def _library_clean_reauth_proof(account_id: str, library_id: str, expires_at: Optional[int] = None) -> str:
    """``<expiry>.<hmac>``, bound to this account and library; the expiry is signed."""
    if expires_at is None:
        expires_at = int(time.time()) + LIBRARY_CLEAN_REAUTH_TTL_SECONDS
    key = hmac.new(SESSION_SECRET.encode('utf-8'), b'library-clean-reauth-v1', hashlib.sha256).digest()
    message = f'{account_id}:{library_id}:{int(expires_at)}'.encode('utf-8')
    return f'{int(expires_at)}.{hmac.new(key, message, hashlib.sha256).hexdigest()}'


def _library_clean_reauth_valid(proof: str, account_id: str, library_id: str) -> bool:
    expiry_text, _, _ = str(proof or '').partition('.')
    if not expiry_text.isdigit() or int(expiry_text) < time.time():
        return False
    expected = _library_clean_reauth_proof(account_id, library_id, int(expiry_text))
    return hmac.compare_digest(str(proof).encode('utf-8'), expected.encode('utf-8'))


def _album_media_cache_control(entity: Dict, max_age: int) -> str:
    """Code-protected albums must not land in shared caches, where the next
    visitor would be served the media without presenting a grant."""
    scope = 'private' if _album_access_code(entity) else 'public'
    return f'{scope}, max-age={max_age}'


def _album_grant_valid(entity: Dict, token: str) -> bool:
    """True when the album is unprotected, or the request carries a valid signed grant."""
    access_code = _album_access_code(entity)
    if not access_code:
        return True
    provided = str(request.cookies.get(_album_grant_cookie_name(token), '') or '')
    expiry_text, _, _ = provided.partition('.')
    if not expiry_text.isdigit() or int(expiry_text) < time.time():
        return False
    expected = _sign_album_grant(token, access_code, int(expiry_text))
    return hmac.compare_digest(provided.encode('utf-8'), expected.encode('utf-8'))


def _album_access_code_gate(entity: Dict, token: str, provided: str):
    """None if the caller may proceed past a public album's access code, else an
    (response, status) tuple to return as-is.

    Wrong-code attempts are throttled per album token with the same
    exponential-backoff lockout `password_auth` uses for login attempts, so a
    public album's access code (which has no format/complexity requirement --
    it's a plain user-chosen string) can't be brute-forced by an automated
    caller that already knows the (unguessable) share token.
    """
    access_code = _album_access_code(entity)
    if not access_code or _album_grant_valid(entity, token):
        return None
    row_key = f'album-code-throttle:{token}'
    if not password_auth.login_attempt_allowed(config_table_client, row_key):
        retry_after = password_auth.seconds_until_unlocked(config_table_client, row_key)
        return jsonify({'codeRequired': True, 'retryAfterSeconds': retry_after}), 429
    if provided and _album_access_code_matches(access_code, provided):
        password_auth.record_login_success(config_table_client, row_key)
        return None
    if provided:
        password_auth.record_login_failure(config_table_client, row_key=row_key)
    return jsonify({'codeRequired': True, 'retryAfterSeconds': 0}), 401


def _album_cover_thumbnail_url(user_id: str, filenames: List[str], entity: Optional[Dict] = None) -> str:
    """The album's cover thumbnail. The cover is the photo stored on the album row (chosen once, see
    album_store), so it does not change between opens. A row without one (created before covers were
    stored) gets one chosen and persisted here, once. The few top candidates are point-read to find one
    with a usable thumbnail only when no stored cover applies."""
    if not filenames and not (entity and album_store.cover_of(entity)):
        return ''
    import search_db
    try:
        if entity is not None:
            if not album_store.cover_of(entity):
                album_store.choose_cover(entity, filenames)
                if album_store.cover_of(entity) and albums_table_client is not None:
                    try:
                        albums_table_client.update_entity({
                            'PartitionKey': entity['PartitionKey'], 'RowKey': entity['RowKey'],
                            'coverFilename': album_store.cover_of(entity)}, mode='merge')
                    except Exception:
                        app.logger.warning('Could not persist album cover', exc_info=True)
            stored = album_store.cover_of(entity)
            if stored:
                row = _get_metadata_entities(user_id, [stored]).get(stored)
                if row and row.get('processing_state') != 'deleted':
                    return _thumbnail_url_from_metadata(row, stored)
                return ''
        db = search_db.open_database(user_id)
        if db is None:
            return ''
        candidates = db.top_rated(filenames, limit=12)
        fetched = _get_metadata_entities(user_id, candidates)
    except Exception:
        return ''
    for name in candidates:
        row = fetched.get(name)
        if not row or row.get('processing_state') == 'deleted':
            continue
        url = _thumbnail_url_from_metadata(row, name)
        if url:
            return url
    return ''


def _album_entity_to_payload(entity: Dict, cover_thumbnail_url: Optional[str] = None) -> Dict:
    table_backed = album_store.is_table_backed(entity)
    filenames = [] if table_backed else album_store.read_filenames(entity)   # a big album is paged, never inlined
    is_public = _coerce_bool(entity.get('isPublic', False))
    token = entity.get('publicToken') or ''
    has_access_code = bool(str(entity.get('accessCode', '')).strip())
    is_expired = _album_is_expired(entity)
    public_url = ''
    if is_public and token and not is_expired:
        # Points at the share page's /public/album/<token> route (not directly
        # at the SPA) so link-preview bots see the album's real name/thumbnail;
        # that page then redirects human visitors into the SPA. That route
        # lives on the 'archive' role, not this ('core') role -- see
        # ARCHIVE_PUBLIC_BASE_URL -- so it must not be built from this
        # process's own request.host_url.
        public_url = share_snapshot.public_url(entity, token)
        if not public_url:
            base = ARCHIVE_PUBLIC_BASE_URL or request.host_url.rstrip('/')
            public_url = f"{base.rstrip('/')}/public/album/{token}"
    deleted_at = str(entity.get('deletedAt') or '')
    payload = {
        'id': entity.get('RowKey'),
        'name': entity.get('name', ''),
        'photoCount': album_store.count(entity),
        'updatedAt': entity.get('updatedAt') or '',
        'filenames': filenames,
        'membersPaged': table_backed,
        'isPublic': is_public and not is_expired,
        'publicUrl': public_url,
        'publicExpiresAt': entity.get('publicExpiresAt') or '',
        'hasAccessCode': has_access_code,
        'isExpired': is_expired,
    }
    if deleted_at:
        payload['deletedAt'] = deleted_at
        payload['purgeAt'] = _compute_trash_purge_at(deleted_at, TRASH_RETENTION_DAYS)
    if cover_thumbnail_url is not None:
        payload['coverThumbnailUrl'] = cover_thumbnail_url
    rule_person_id = entity.get('rulePersonId')
    if rule_person_id and str(entity.get('ruleType') or '') == 'person':
        payload['rulePersonId'] = rule_person_id
    return payload


def _location_from_metadata(metadata: Dict, exif_data: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    lat = str(metadata.get('latitude', '') or '')
    lon = str(metadata.get('longitude', '') or '')
    if (not lat or not lon) and exif_data:
        exif_lat, exif_lon = extract_gps_decimal_from_exif(exif_data)
        lat = lat or exif_lat
        lon = lon or exif_lon

    # Local spelling at read time ("Malmoe" -> "Malmö"), so rows geocoded
    # before maps_utils localized names need no re-geocode.
    place = place_names.localize_place({
        'address': metadata.get('address', ''),
        'city': metadata.get('locationCity', ''),
        'region': metadata.get('locationRegion', ''),
        'country': metadata.get('locationCountry', ''),
    })
    return {
        'latitude': lat,
        'longitude': lon,
        'address': place['address'],
        'city': place['city'],
        'country': place['country'],
    }


def _resolution_from_exif(exif_data: Dict[str, str]) -> Dict[str, int]:
    def _to_int(value) -> int:
        try:
            return max(0, int(float(value)))
        except Exception:
            return 0

    width = (
        _to_int(exif_data.get('ExifImageWidth'))
        or _to_int(exif_data.get('PixelXDimension'))
        or _to_int(exif_data.get('ImageWidth'))
    )
    height = (
        _to_int(exif_data.get('ExifImageHeight'))
        or _to_int(exif_data.get('PixelYDimension'))
        or _to_int(exif_data.get('ImageLength'))
    )
    return {'width': width, 'height': height}


def _normalize_rotation(value) -> int:
    try:
        rotation = int(value or 0)
    except Exception:
        rotation = 0
    return rotation % 360


def _thumbnail_rotation_from_metadata(metadata: Optional[Dict]) -> int:
    """Rotation baked into the stored thumbnail blob at generation time (e.g. RAW/HEIC
    orientation correction), as opposed to `rotation` (the user's manual rotate action)."""
    try:
        processing_metadata = json.loads((metadata or {}).get('processing_metadata') or '{}')
    except Exception:
        return 0
    client_thumbnail = processing_metadata.get('client_thumbnail') if isinstance(processing_metadata, dict) else {}
    if isinstance(client_thumbnail, dict):
        return _normalize_rotation(client_thumbnail.get('rotationDegrees', 0))
    return 0


def _blob_name_from_metadata(metadata: Optional[Dict], filename: str) -> str:
    """Physical blob name (anonymous UUID) for a photo, or the filename if not
    anonymized. Reads only the metadata already in hand — no extra table call."""
    if metadata:
        anonymous_id = str(metadata.get('anonymousImageId') or '').strip()
        if anonymous_id:
            return anonymous_id
    return filename


def _effective_thumbnail_status(meta: Dict) -> str:
    thumbnail_status = str(meta.get('thumbnail_status') or '').strip().lower()
    # Soft-delete stamps every browser-processing status (thumbnail_status
    # included) to 'deleted' via _mark_processing_deleted_for_file, even though
    # the thumbnail/preview blobs are left fully intact for the retention
    # window. Recover the real pre-delete thumbnail status from the snapshot so
    # the Recently Deleted grid serves the actual thumbnail that's still
    # sitting in blob storage instead of the empty-URL placeholder the
    # overwritten 'deleted' status would otherwise produce.
    if str(meta.get('processing_state') or '').strip().lower() == 'deleted' and thumbnail_status == 'deleted':
        try:
            pre_delete = json.loads(meta.get('preDeleteStatuses') or '{}')
        except (TypeError, ValueError):
            pre_delete = {}
        thumbnail_status = str((pre_delete or {}).get('thumbnail_status') or '').strip().lower()
    return thumbnail_status


def _direct_media_requested() -> bool:
    """True when the current request opted into token-based media: the client
    holds a container-scoped read token (GET /api/photos/media-token) and builds
    thumbnail URLs itself from blob names, so the backend skips signing one SAS
    URL per photo (an HMAC + ~400 bytes of response each)."""
    try:
        return bool(has_request_context() and getattr(g, 'direct_media', False)) and MEDIA_URL_MODE == 'sas'
    except Exception:
        return False


def _derivative_blob_from_metadata(metadata, filename, kind, *, physical=None):
    from processing_artifacts import derivative_blob
    physical = physical or _blob_name_from_metadata(metadata, filename)
    fallback = physical if kind == 'thumbnail' else _preview_cache_blob_name(physical)
    return derivative_blob(metadata or {}, kind, fallback)


def _direct_thumbnail_blob(metadata: Dict, filename: str) -> str:
    """Physical blob name the client uses to build thumbnail/preview/full-res
    URLs directly from its container tokens (see /api/photos/media-token),
    else '' when direct media wasn't requested at all.

    Deliberately NOT gated on thumbnail_status/preview_status: the physical
    blob name (anonymousImageId or filename) is assigned at upload time,
    before any processing step runs, so it's always resolvable. The client
    attempts the direct blob URL unconditionally and treats a 404 as "still
    generating" (showing a placeholder) rather than asking this backend
    whether it's ready first -- that status check was the dominant source of
    /api/photos/access-batch traffic (see the 2026-10-09 HAR investigation)."""
    if not _direct_media_requested():
        return ''
    return _derivative_blob_from_metadata(metadata, filename, 'thumbnail')


def _thumbnail_url_from_metadata(metadata: Dict, filename: str) -> str:
    """Return a thumbnail URL when a real thumbnail or backend preview can be served."""
    meta = metadata or {}
    thumbnail_status = _effective_thumbnail_status(meta)
    if thumbnail_status != 'done':
        if _filename_requires_backend_preview(filename):
            # No thumbnail blob exists yet; the proxy route falls through to the
            # server-side RAW/HEIC preview converter, which a direct blob URL can't.
            return make_proxy_url(filename, 'thumbnail')
        # For regular photos without a thumbnail yet, fall back to preview if available.
        # This is especially important for deleted photos where users need to see what
        # they're restoring or permanently deleting.
        if str(meta.get('preview_status') or '').strip().lower() == 'done':
            return make_proxy_url(filename, 'preview')
        return ''
    return make_media_url(filename, 'thumbnail', blob_name=_derivative_blob_from_metadata(metadata, filename, 'thumbnail'))



def _photo_people_list(metadata: Dict, pid_to_name: Optional[Dict[str, str]]) -> List[Dict[str, str]]:
    try:
        people_ids = json.loads(metadata.get('peopleIds', '[]') or '[]')
    except Exception:
        people_ids = []
    names = pid_to_name or {}
    people = []
    for pid in people_ids:
        pid_str = str(pid or '').strip()
        if not pid_str:
            continue
        people.append({'personId': pid_str, 'name': names.get(pid_str, '')})
    return people


def _active_processing_worker(metadata: Dict) -> Optional[str]:
    """Returns 'ipworker' if ipworker currently holds an unexpired processing
    lease on this photo, else None. Used by the gallery to show a
    "processing on server" icon distinct from the browser's own in-tab work.
    """
    lease_owner = str(metadata.get('processing_lease_owner') or '').strip()
    if not lease_owner.startswith('ipworker-'):
        return None
    expires_at = str(metadata.get('processing_lease_expires_at') or '').strip()
    if not expires_at:
        return None
    try:
        if datetime.fromisoformat(expires_at.replace('Z', '+00:00')) <= datetime.now(timezone.utc):
            return None
    except Exception:
        return None
    return 'ipworker'


def _processing_step_reasons(metadata: Dict) -> Dict[str, str]:
    """Compact, human-diagnosable reason per non-'done' step, read from the
    row's own processing_metadata breadcrumbs.

    Makes a 'failed'/'no_data' tile explain itself (e.g. face
    'quality_filter_rejected', exif 'exif_processing_failed', ocr
    'ocr_decode_failed') on the processing-status poller / Tools page, instead
    of a status string that needs a server-side forensic dig to interpret. Only
    non-'done' steps with an available reason are included, so the common
    all-done response stays empty. Deeper per-candidate detail
    (faceDiagnostics.reasonCounts) still lives in processing_metadata for the
    rare case that needs it. Never raises; absent/malformed metadata -> {}.
    """
    try:
        processing = json.loads(metadata.get('processing_metadata') or '{}')
    except (ValueError, TypeError):
        return {}
    if not isinstance(processing, dict):
        return {}

    def _first(*values) -> str:
        for value in values:
            text = str(value or '').strip()
            if text:
                return text[:120]
        return ''

    def _section(key, *fields) -> str:
        section = processing.get(key)
        if not isinstance(section, dict):
            return ''
        return _first(*(section.get(field) for field in fields))

    reasons: Dict[str, str] = {}

    def _put(step: str, status_field: str, reason: str) -> None:
        status = str(metadata.get(status_field) or '').strip().lower()
        if reason and status not in ('', 'done'):
            reasons[step] = reason

    face = processing.get('client_face') if isinstance(processing.get('client_face'), dict) else {}
    _put('face', 'face_status', _first(
        face.get('faceFailureStage'), face.get('filteredReason'),
        face.get('noDetectionReason'), face.get('deferredReason')))
    _put('exif', 'exif_status', _first(_section('client_exif', 'errorCode'), _section('server_exif', 'errorCode')))
    _put('ocr', 'ocr_status', _section('client_ocr', 'errorCode'))
    _put('aiVision', 'ai_vision_status', _section('client_ai_vision_rejected', 'reason'))
    _put('mapDetection', 'map_detection_status',
         _first(_section('client_map_detection', 'errorCode'), _section('server_geo', 'errorCode')))
    _put('thumbnail', 'thumbnail_status', _section('client_thumbnail_rejected', 'reason'))
    _put('preview', 'preview_status', _section('client_preview_rejected', 'reason'))
    return reasons


def _build_photo_summary(user_id: str, filename: str, metadata: Dict, include_props: bool = True,
                         head_missing: bool = True, pid_to_name: Optional[Dict[str, str]] = None) -> Dict:
    # Prefer the size/last-modified persisted on the metadata row (stamped at
    # finalize / backfilled). Only fall back to a blob HEAD when a caller allows
    # it (head_missing) and the value is absent — the gallery list path passes
    # head_missing=False so it never fans out a HEAD per tile.
    size = 0
    try:
        size = int(metadata.get('size') or 0)
    except Exception:
        size = 0
    last_modified_iso = metadata.get('lastModified') or None
    if include_props and head_missing and not size:
        try:
            props = get_media_properties('image', _blob_name_from_metadata(metadata, filename))
            size = int(props.get('size') or 0)
            lm = props.get('last_modified')
            if lm is not None:
                last_modified_iso = lm.isoformat()
        except Exception:
            pass

    exif_data = parse_exif_data(metadata.get('exifData', '{}'))
    summary = exif_summary(exif_data) if exif_data else {}
    liked_by = json.loads(metadata.get('likedBy', '[]') or '[]')
    try:
        processing_metadata = json.loads(metadata.get('processing_metadata') or '{}')
    except Exception:
        processing_metadata = {}
    client_face = processing_metadata.get('client_face') if isinstance(processing_metadata, dict) else {}
    face_source = ''
    if isinstance(client_face, dict):
        face_source = str(client_face.get('detectionSource') or client_face.get('source') or '').strip()
    client_thumbnail = processing_metadata.get('client_thumbnail') if isinstance(processing_metadata, dict) else {}
    thumbnail_rotation = 0
    if isinstance(client_thumbnail, dict):
        thumbnail_rotation = _normalize_rotation(client_thumbnail.get('rotationDegrees', 0))

    # Dates the gallery sorts and groups by. captureDate is a date a person set,
    # else the EXIF capture time, else a date in the filename (see
    # metadata_capture_source); a photo with none is undated (captureDate null,
    # dateSource 'none') and the gallery lists it last, flagged.
    upload_dt = metadata_upload_datetime(metadata)
    capture_dt, date_source = metadata_capture_source(metadata)

    # Token mode (see _direct_media_requested): no signing at all -- the client
    # builds thumbnail URLs from blob names + its container token, and resolves
    # full-size originals on demand when the viewer opens. Otherwise sign only
    # what the response actually uses (the thumbnail is signed below).
    media_urls = {'url': ''} if _direct_media_requested() else {
        'url': make_media_url(filename, 'image', blob_name=_blob_name_from_metadata(metadata, filename)),
    }
    return {
        'filename': filename,
        'url': media_urls['url'],
        'thumbnailUrl': '' if _direct_thumbnail_blob(metadata, filename) else _thumbnail_url_from_metadata(metadata, filename),
        **({'thumbnailBlob': _direct_thumbnail_blob(metadata, filename)} if _direct_thumbnail_blob(metadata, filename) else {}),
        # Token mode only, like thumbnailBlob: the grid's srcset image (see grid_images.py).
        **({'gridBlob': grid_images.served_blob(metadata)} if _direct_media_requested() and grid_images.served_blob(metadata) else {}),
        'size': size,
        'lastModified': last_modified_iso,
        'uploadDate': upload_dt.isoformat() if upload_dt else None,
        'captureDate': capture_iso(capture_dt),
        'dateSource': date_source,
        'rating': metadata.get('rating', 0),
        'likes': metadata.get('likes', 0),
        'liked': user_id in liked_by,
        'tags': visible_tags(metadata),
        'rotation': _normalize_rotation(metadata.get('rotation', 0)),
        'thumbnailRotation': thumbnail_rotation,
        'location': _location_from_metadata(metadata, exif_data),
        'hasExif': bool(metadata.get('exifCount', 0)),
        'exifSummary': summary,
        'resolution': _resolution_from_exif(exif_data),
        'faceCount': metadata.get('faceCount', 0),
        'people': _photo_people_list(metadata, pid_to_name),
        # A Live Photo: the attached motion clip, played from its own filename (see live_photos.py).
        **({'liveClip': str(metadata['livePhotoClip'])} if metadata.get('livePhotoClip') else {}),
        'processing': {
            'preview': metadata.get('preview_status'),
            'thumbnail': metadata.get('thumbnail_status'),
            'exif': metadata.get('exif_status'),
            'ocr': metadata.get('ocr_status'),
            'face': metadata.get('face_status'),
            'faceSource': face_source or None,
            'aiVision': metadata.get('ai_vision_status'),
            'mapDetection': metadata.get('map_detection_status'),
            # Which side currently holds the active processing lease on this
            # photo, if any -- lets the gallery show a "processing on server"
            # icon (see PhotoGallery.tsx tile-badges) distinct from the
            # browser's own in-tab processing. Origin is inferred from the
            # lease-owner id prefix set at claim time (_queue_ipwork_processing
            # uses 'ipworker-<jobId>', /upload/processing/claim uses
            # 'browser-<uuid>' by default).
            'activeWorker': _active_processing_worker(metadata),
            # Human-diagnosable reason per non-'done' step (e.g. 'unrecoverable'
            # thumbnail's 'raw_preview_extraction_failed'), so the Tools page can
            # show *why* a step didn't complete instead of just a status color --
            # computed server-side from processing_metadata breadcrumbs already,
            # just not previously attached to the photo payload the frontend reads.
            'reasons': _processing_step_reasons(metadata) or None,
        },
    }


def _ensure_account_bootstrapped(user_id: str, email: Optional[str] = None) -> Optional[Dict]:
    """Idempotently ensure an account + its personal library/membership exist,
    returning the account row.

    Password-mode accounts are created at invite acceptance; Entra users are
    bootstrapped here on first authenticated request (they have no prior row).
    An existing account implies its personal library/membership already exist
    (they are created together), so this reads once and writes only on first use.
    """
    if library_store is None or not user_id:
        return None
    try:
        account = library_store.get_user(user_id)
        if account is None:
            library_store.create_user(email=email or '', user_id=user_id)
            library_store.ensure_personal_library(user_id, name=(email or 'My Library'))
            account = library_store.get_user(user_id)
        return account
    except Exception as exc:
        app.logger.warning('Account bootstrap failed for %s: %s', user_id, exc)
        return None


def _resolve_session_payload(require_auth: bool):
    """Validate the Photostore-issued session token (both auth modes).

    Returns (payload|None, error_response|None). ``payload is None`` with no
    error means no token was presented and auth is not being enforced (the
    local-dev convenience path).
    """
    auth_header = str(request.headers.get('Authorization', '') or '')
    if auth_header.lower().startswith('bearer '):
        token = auth_header.split(' ', 1)[1].strip()
        try:
            return password_auth.validate_session_token(SESSION_SECRET, token), None
        except Exception as exc:
            app.logger.warning('Session token validation failed: %s', exc)
            return None, (jsonify({'error': 'Invalid or expired session'}), 401)
    if AUTH_REQUIRED or require_auth:
        return None, (jsonify({'error': 'Authorization token is required.'}), 401)
    return None, None


def _auth_lookup_with_retry(fn, attempts: int = 3):
    """Run an auth-critical table lookup, retrying transient failures with a
    short backoff. The backend runs several gunicorn threads that share the
    Azure table clients and managed-identity credential; an occasional storage
    or token blip under that concurrency should be absorbed here rather than
    surface as a spurious 401/403. Only raises if every attempt fails; a
    definitively-absent row returns None without retrying (the *_checked lookups
    return None for not-found and raise only on real errors)."""
    last_exc: Optional[Exception] = None
    for attempt in range(max(1, attempts)):
        try:
            return fn()
        except Exception as exc:
            last_exc = exc
            if attempt < attempts - 1:
                time.sleep(0.05 * (2 ** attempt))
    raise last_exc if last_exc is not None else RuntimeError('auth lookup failed')


def _require_library_context(require_auth: bool = False):
    """The single tenant-isolation boundary.

    Resolves the authenticated account and its *active* library from the signed
    session token, then, per request: (1) enforces the token version so a reset/
    removal kills outstanding tokens, and (2) confirms the caller is a live
    member of the active library, so access revocation is immediate. The active
    library is taken ONLY from the signed token (``lib`` claim) — never from
    client input — so a caller cannot point requests at a library they are not a
    member of.

    Returns (account_user_id, library_id, None) or (None, None, error_response).
    """
    payload, error = _resolve_session_payload(require_auth)
    if error:
        return None, None, error

    if payload is None:
        # Unauthenticated dev convenience: behave as the single owner identity.
        if AUTH_MODE == 'password':
            uid = password_auth.OWNER_USER_ID
            _ensure_account_bootstrapped(uid, email=None)
            g.upload_session_library = uid
            return uid, uid, None
        return None, None, (jsonify({'error': 'Authorization token is required.'}), 401)

    user_id = str(payload.get('sub') or '').strip()
    if not user_id:
        return None, None, (jsonify({'error': 'Invalid session (no subject).'}), 401)

    # Accounts are created at login / token-exchange / invite-acceptance, not
    # here: a valid token whose account row is gone means the account was
    # deleted, so reject rather than silently resurrecting it from the token.
    # The *_checked lookups raise on a transient storage error (rather than
    # returning None), so a storage blip under concurrency can't be mistaken for
    # "account deleted"/"not a member" — that surfaces as a retryable 503 instead
    # of a spurious 401/403 that reads as being logged out.
    account = None
    if library_store is not None:
        try:
            account = _auth_lookup_with_retry(lambda: library_store.get_user_checked(user_id))
        except Exception:
            app.logger.warning('Account lookup failed transiently for %s', user_id, exc_info=True)
            return None, None, (jsonify({'error': 'Account verification is temporarily unavailable. Please retry.'}), 503)
        if account is None:
            return None, None, (jsonify({'error': 'This account no longer exists. Please sign in again.'}), 401)

    # Session-kill: the token's version must match the account's current version.
    token_ver = payload.get('ver')
    if token_ver is not None and account is not None:
        current_ver = int(account.get('tokenVersion', 1) or 1)
        if int(token_ver) != current_ver:
            return None, None, (jsonify({'error': 'Session expired. Please sign in again.'}), 401)
    # Per-session revocation (explicit sign-out): the token's jti is listed on
    # the account until the token would have expired anyway.
    if account is not None and library_store is not None and library_store.session_revoked(account, payload.get('jti')):
        return None, None, (jsonify({'error': 'Session expired. Please sign in again.'}), 401)

    library_id = str(payload.get('lib') or user_id).strip() or user_id

    # Membership check: the caller must currently belong to the active library.
    # A user's own personal-library membership is never removed while the account
    # exists, so we only need the lookup when acting in a *different* library.
    if library_id != user_id and library_store is not None:
        try:
            is_member = _auth_lookup_with_retry(
                lambda: library_store.get_membership_checked(user_id, library_id)
            ) is not None
        except Exception:
            app.logger.warning('Membership lookup failed transiently for %s/%s', user_id, library_id, exc_info=True)
            return None, None, (jsonify({'error': 'Library access check is temporarily unavailable. Please retry.'}), 503)
        if not is_member:
            return None, None, (jsonify({'error': 'You no longer have access to this library.'}), 403)

    g.upload_session_library = library_id
    blocked = _library_suspension_block(library_id)
    if blocked is not None:
        return None, None, blocked
    return user_id, library_id, None


# -- Stopped (suspended) libraries ---------------------------------------------
# A platform admin can stop a library: its members keep read-only access at
# preview size, and every change, upload and download is refused until it is
# resumed. Enforced here, in the one access check every library route passes
# through, so a new write route is covered without remembering to opt in.
_SUSPENSION_CACHE_SECONDS = 15
_suspension_cache: Dict[str, Tuple[float, Optional[Dict]]] = {}
_suspension_cache_lock = threading.Lock()

# Non-GET routes that only read, or that tidy up work already under way.
_SUSPENDED_ALLOWED_WRITES = frozenset({
    'auth.auth_change_password',
    'auth.auth_logout',
    'auth.auth_logout_all',
    'library.library_switch',
    # Members may always walk away from a stopped library.
    'library.library_leave',
    'library.library_invite_accept',
    # Joining or declining another library's invitation; the target is checked on its own.
    'library.library_invitation_accept',
    'library.library_invitation_decline',
    'library.platform_library_suspend',
    'library.platform_library_resume',
    'photos.lookup_photos_batch',
    'photos.photo_access_url_batch',
    'index_events.negotiate_index_events',
    'system.client_perf_report',
    'upload_sessions.acknowledge_upload_notice',
    'upload_sessions.dismiss_processing',
    'upload_sessions.reconcile_upload_sessions',
    # Processing of photos that were already uploaded is left to finish.
    'upload.upload_processing_claim',
    'upload.upload_processing_claim_batch',
    'upload.upload_processing_heartbeat',
    'upload.upload_processing_release',
    'upload.upload_client_processing_results',
    'upload.upload_telemetry',
    'upload.cancel_uploads',
    'upload.cleanup_abandoned_uploads',
})
# GET routes that hand out whole files.
_SUSPENDED_BLOCKED_READS = frozenset({
    'photos.proxy_image',
    'photos.proxy_raw_full_preview',
    'library_operations.library_download_status',
    'library_operations.library_export_manifest_page',
    'library_operations.library_download_manifest',
    'library_operations.library_download_token',
    'library_operations.library_download_info',
})


def _library_suspension(library_id: str, *, fresh: bool = False) -> Optional[Dict]:
    """The library's Stop state, cached briefly per process: a Stop or Resume
    takes effect everywhere within _SUSPENSION_CACHE_SECONDS. ``fresh`` reads
    storage, for background jobs that must not act on a stale answer."""
    if library_store is None or not library_id:
        return None
    now = time.monotonic()
    with _suspension_cache_lock:
        cached = _suspension_cache.get(library_id)
    if cached and not fresh and now - cached[0] < _SUSPENSION_CACHE_SECONDS:
        return cached[1]
    try:
        meta = library_store._get_checked(library_store.libraries, 'library', str(library_id)) or {}
    except Exception:
        app.logger.warning('Suspension lookup failed for %s', library_id, exc_info=True)
        # Keep the last known state through a storage blip rather than guessing.
        return cached[1] if cached else None
    state = library_utils.suspension_snapshot(meta)
    with _suspension_cache_lock:
        _suspension_cache[library_id] = (now, state)
    return state


def _forget_library_suspension(library_id: str) -> None:
    with _suspension_cache_lock:
        _suspension_cache.pop(library_id, None)


def _library_suspended_response():
    return jsonify({
        'error': 'This library has been stopped by the administrator. You can view photos, but not change or download anything.',
        'code': 'library_suspended',
    }), 423


def _library_suspension_block(library_id: str):
    """423 for a change or a file download in a stopped library, else None."""
    if not has_request_context():
        return None
    endpoint = request.endpoint or ''
    if request.method in ('GET', 'HEAD', 'OPTIONS'):
        if endpoint not in _SUSPENDED_BLOCKED_READS:
            return None
    elif endpoint in _SUSPENDED_ALLOWED_WRITES:
        return None
    if _library_suspension(library_id) is None:
        return None
    return _library_suspended_response()


def _library_is_suspended(library_id: str) -> bool:
    return _library_suspension(library_id) is not None


# -- Per-library cost estimate ----------------------------------------------------
_COST_ESTIMATE_CACHE_SECONDS = 600
_cost_estimate_cache: Dict[str, Tuple[float, Dict]] = {}
_cost_estimate_lock = threading.Lock()


def _library_cost_rows(library_id: str) -> List[Dict]:
    """Size, upload date and state of every photo row. The cached listing index
    when it is current; otherwise one narrow scan of the library's partition."""
    try:
        listing = get_user_listing_index(library_id, allow_sync_build=False)
    except Exception:
        listing = None
    if listing is not None:
        return list(listing.get('rows') or [])
    if metadata_table_client is None:
        return []
    return list(metadata_table_client.query_entities(
        f"PartitionKey eq '{_escape_odata(library_id)}'",
        select=['RowKey', 'size', 'uploadedAt', 'processing_state']))


def _library_cost_estimate(library_id: str) -> Dict:
    """This month's upper-end cost estimate for a library, cached for ten minutes."""
    now = time.monotonic()
    with _cost_estimate_lock:
        cached = _cost_estimate_cache.get(library_id)
    if cached and now - cached[0] < _COST_ESTIMATE_CACHE_SECONDS:
        return cached[1]
    result = cost_estimate.estimate(_library_cost_rows(library_id))
    with _cost_estimate_lock:
        _cost_estimate_cache[library_id] = (now, result)
    return result


def _sync_share_snapshots_for_suspension(library_id: str, *, suspended: bool) -> int:
    """Static share pages are served straight from storage, so Stop takes them
    down and Resume queues them to be built again. Returns albums affected."""
    if not share_snapshot.enabled() or albums_table_client is None or not library_id:
        return 0
    affected = 0
    try:
        rows = list(albums_table_client.query_entities(f"PartitionKey eq '{_escape_odata(library_id)}'"))
    except Exception:
        worker_logger.warning('Share snapshot suspension sync failed for %s', library_id, exc_info=True)
        return 0
    for row in rows:
        entity = dict(row)
        try:
            if suspended:
                token = str(entity.get('shareSnapshotToken') or '')
                if token:
                    _revoke_share_snapshot(token, library_id, str(entity.get('RowKey') or ''))
                    _set_share_snapshot_marker(entity, '', '')
                    affected += 1
            elif share_snapshot.eligible(entity) and not _coerce_bool(entity.get('deleted')):
                _sync_share_snapshot(entity)
                affected += 1
        except Exception:
            worker_logger.warning('Share snapshot suspension sync failed for album %s', entity.get('RowKey'), exc_info=True)
    return affected


def _is_safe_path_segment(name: str) -> bool:
    """True if name is a bare path segment safe to use as a blob/metadata key
    (no path traversal, separators, or null bytes)."""
    if not name or name in ('.', '..'):
        return False
    if '/' in name or '\\' in name or '\x00' in name:
        return False
    return os.path.basename(name) == name


_MAX_MEDIA_FILENAME_BYTES = 512
_TABLE_KEY_UNSAFE_CHARS = re.compile(r'[\x00-\x1f\x7f-\x9f#?]')


def _validate_media_filename(filename: str) -> Optional[str]:
    """Validate a user-supplied photo/video filename for use as a metadata
    key. Returns the filename unchanged if it is safe (no path traversal)
    and has an allowed extension, else None.

    Deliberately does NOT use werkzeug's secure_filename() for this check:
    secure_filename() strips leading '.'/'_' characters, which silently
    mangles legitimate camera filenames such as Canon's "_MG_1234.CR3"
    (the AdobeRGB-color-space naming convention), either rejecting them
    outright (round-trip equality checks) or renaming them out from under
    the caller (bare sanitize-and-continue call sites).

    The name is returned in NFC so the same visible name (an accented letter
    or an emoji with a variation selector, sent decomposed by one device and
    composed by another) always maps to one key. A name over the 512-byte
    Table Storage key limit is rejected here instead of failing at write time.
    """
    name = unicodedata.normalize('NFC', (filename or '').strip())
    if not _is_safe_path_segment(name):
        return None
    # '#', '?' and control characters are not allowed in Table Storage keys, so a name like
    # "Mello Yello - # 6352.png" made every upload/init fail (503, retried forever).
    name = _TABLE_KEY_UNSAFE_CHARS.sub('_', name)
    if not allowed_file(name):
        return None
    if len(name.encode('utf-8')) > _MAX_MEDIA_FILENAME_BYTES:
        return None
    return name


def _require_user_id(require_auth: bool = False):
    """Compatibility shim: returns the *active library id* (the data partition
    key) for the current request, so every data endpoint transparently operates
    on the active library. Use _require_library_context() where the account
    identity (attribution, permissions, audit actor) is needed."""
    _account_id, library_id, error = _require_library_context(require_auth=require_auth)
    if error:
        return None, error
    return library_id, None


def _resolve_user_role(user_id: str) -> str:
    """Role lookup for the authenticated identity: the OWNER_EMAIL account is
    the platform admin, plus anyone on the ADMIN_USER_IDS allow-list."""
    if user_id and str(user_id).strip().lower() in ADMIN_USER_IDS:
        return 'admin'
    if not user_id:
        return ''
    if AUTH_MODE == 'password':
        # The seeded owner always has this fixed id; other accounts get random ones.
        return 'admin' if str(user_id) == password_auth.OWNER_USER_ID else ''
    owner_email = library_utils.normalize_email(OWNER_EMAIL)
    if owner_email and library_store is not None:
        account = library_store.get_user(str(user_id)) or {}
        if library_utils.normalize_email(account.get('email')) == owner_email:
            return 'admin'
    return ''


def _require_library_owner_id(require_auth: bool = False):
    """Like _require_user_id (returns the active library id) but only for the
    library's owner. Repair/rebuild/purge tools act on the whole library, so a
    shared-library member must not be able to run them."""
    account_id, library_id, error = _require_library_context(require_auth=require_auth)
    if error:
        return None, error
    if library_store is not None and not library_store.is_owner(account_id, library_id):
        return None, (jsonify({'error': 'Only the library owner can do that.'}), 403)
    return library_id, None


def _require_admin(require_auth: bool = True):
    """Return (library_id, None) for admins, or (None, error_response) otherwise.

    The admin allow-list is checked against the authenticated *account* id, but
    the returned id is the active library so admin data operations stay scoped.
    """
    account_id, library_id, error = _require_library_context(require_auth=require_auth)
    if error:
        return None, error
    if _resolve_user_role(account_id) != 'admin':
        return None, (jsonify({'error': 'Administrator privileges are required.'}), 403)
    return library_id, None


def _issue_session_for(
    user_id: str,
    *,
    library_id: Optional[str] = None,
    email: str = '',
    mode: str = 'password',
    ttl_seconds: Optional[int] = None,
) -> str:
    """Mint a session token for a user, defaulting the active library to their
    own and stamping the account's current token version."""
    ver = library_store.token_version(user_id) if library_store is not None else 1
    return password_auth.issue_session_token(
        SESSION_SECRET,
        user_id=user_id,
        library_id=library_id or user_id,
        token_version=ver or 1,
        email=email,
        mode=mode,
        ttl_seconds=SESSION_TTL_SECONDS if ttl_seconds is None else ttl_seconds,
    )


def _get_metadata_entity(user_id: str, filename: str) -> Optional[Dict]:
    try:
        return metadata_table_client.get_entity(partition_key=user_id, row_key=filename)
    except Exception:
        return None


def _resolve_media_blob_name(user_id: str, filename: str, metadata: Optional[Dict] = None) -> str:
    """Resolve the physical blob name for a photo.

    Anonymized uploads store their blob under a UUID (metadata['anonymousImageId']);
    pre-anonymization photos are stored under the original filename. Callers that
    already hold the metadata row should pass it to avoid a table read; otherwise
    the row is fetched here. Falls back to the original filename when no anonymous
    id is present, keeping old photos serving correctly."""
    entity = metadata
    if entity is None:
        entity = _get_metadata_entity(user_id, filename)
    if entity:
        anonymous_id = str(entity.get('anonymousImageId') or '').strip()
        if anonymous_id:
            return anonymous_id
    return filename


def _get_throughput_metrics(window_minutes: int = 60) -> Dict[str, Dict[str, float]]:
    result = {
        'uploads': {'count': 0, 'bytes': 0},
        'processed': {'count': 0, 'bytes': 0},
    }
    if metadata_table_client is None:
        return result
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=window_minutes)
    try:
        rows = metadata_table_client.query_entities("PartitionKey eq 'performance'")
    except Exception:
        return result
    for row in rows:
        try:
            occurred_at = datetime.fromisoformat(str(row.get('occurredAt') or '').replace('Z', '+00:00'))
        except Exception:
            continue
        if occurred_at < cutoff:
            continue
        metric_type = str(row.get('metricType') or '').lower()
        if metric_type not in result:
            continue
        result[metric_type]['count'] += 1
        result[metric_type]['bytes'] += int(row.get('byteCount') or 0)
    for key in result:
        bytes_per_second = result[key]['bytes'] / max(window_minutes * 60, 1)
        result[key]['bytesPerSecond'] = round(bytes_per_second, 2)
        result[key]['mbPerSecond'] = round(bytes_per_second / (1024 * 1024), 2)
    return result


def _normalize_search_phrase(value: str) -> str:
    folded = unicodedata.normalize('NFKD', str(value)).encode('ascii', 'ignore').decode('ascii')
    return re.sub(r'\s+', ' ', re.sub(r'[^a-z0-9]+', ' ', folded.lower())).strip()


def _parse_embedding(value) -> List[float]:
    if isinstance(value, list):
        return [float(item) for item in value if isinstance(item, (int, float))]
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            if isinstance(parsed, list):
                return [float(item) for item in parsed if isinstance(item, (int, float))]
        except Exception:
            pass
    return []


def _semantic_embedding_for_row(
    user_id: str,
    filename: str,
    metadata: Dict,
    current_version: str,
    *,
    allow_compute: bool = True,
) -> Tuple[List[float], str]:
    semantic_text = str(metadata.get('semanticText') or '').strip()
    if not semantic_text:
        semantic_text = build_semantic_text(filename, metadata)
    # Embeddings live in EMBEDDINGS_TABLE now, not on the row (see
    # _extract_and_store_embeddings) -- this cold-start fallback (vector index
    # not yet built) only ever sees them on `metadata` for rows written before
    # that table existed, so fall back to a point-read against the new table.
    embedding_row = metadata if (metadata.get('photoEmbedding') or metadata.get('semanticEmbedding')) else (
        get_photo_embeddings(user_id, filename) or metadata
    )
    # A real image embedding (from the browser's CLIP encoder) is a much stronger
    # semantic signal than an embedding of the tag list, and doesn't inherit tag
    # mistakes. Use it whenever it shares the active embedding's vector space.
    if (
        vision_utils.get_text_embedding_dimension() == PHOTO_EMBEDDING_DIMENSION
        and str(embedding_row.get('photoEmbeddingVersion') or '').strip() == PHOTO_EMBEDDING_MODEL_VERSION
    ):
        photo_embedding = _parse_embedding(embedding_row.get('photoEmbedding', '[]'))
        if len(photo_embedding) == PHOTO_EMBEDDING_DIMENSION:
            return photo_embedding, semantic_text
    stored_version = str(embedding_row.get('semanticEmbeddingVersion') or '').strip()
    stored_embedding = _parse_embedding(embedding_row.get('semanticEmbedding', '[]'))
    if stored_embedding and stored_version == current_version:
        return stored_embedding, semantic_text
    if not allow_compute:
        return [], semantic_text
    return vision_utils.encode_text_embedding(semantic_text), semantic_text


# Every person column EXCEPT repEmbedding. A repEmbedding is a 512-float JSON string
# (~5-8KB); holding it for tens of thousands of clusters is hundreds of MB per
# cached copy, and the People list/roster/name-lookup routes never read it.
PERSON_LIGHT_COLUMNS = ['PartitionKey', 'RowKey', 'name', 'faceIds', 'createdAt', 'declinedFaceSuggestions', 'groupId', 'shardIds']
_person_light_scan_cache = _UserScanCache(PEOPLE_SCAN_CACHE_TTL_SECONDS)


def _cached_person_rows_for_user(user_id: str, *, with_embeddings: bool = True) -> List[Dict]:
    """Every person row for user_id, from the short-TTL cache when fresh.

    Shared by every caller that needs the full person partition (name index,
    People/Faces page listings, ...) so they scan Azure Table Storage once per
    TTL window instead of once per call. See _UserScanCache / _person_scan_cache.

    with_embeddings=False (list/roster/name lookups) returns rows WITHOUT
    repEmbedding, from a separate light cache; only code that reads
    repEmbedding (clustering, assignment, the embedding index) needs True.
    """
    if person_table_client is None:
        return []

    if not with_embeddings:
        def _fetch_light() -> List[Dict]:
            try:
                try:
                    rows = list(table_scan.scan_partition(
                        person_table_client.query_entities,
                        f"PartitionKey eq '{_escape_odata(user_id)}'", select=PERSON_LIGHT_COLUMNS))
                except TypeError:
                    rows = person_table_client.query_entities(f"PartitionKey eq '{_escape_odata(user_id)}'")
                return [{k: v for k, v in row.items() if k != 'repEmbedding'} for row in rows]
            except Exception:
                return []
        return _person_light_scan_cache.get(user_id, _fetch_light)

    def _fetch() -> List[Dict]:
        try:
            return list(person_table_client.query_entities(f"PartitionKey eq '{_escape_odata(user_id)}'"))
        except Exception:
            return []

    return _person_scan_cache.get(user_id, _fetch)


def _person_shard_ids(user_id: str, person_id: str, row: Optional[Dict] = None) -> List[str]:
    """Ids of the person's overflow rows (see faiss_assignment.choose_person): a person whose membership list
    filled its table column spills further faces into them. Read from the person's own row (``shardIds``, see
    person_groups.py), one point read -- or none when the caller already holds the row."""
    import person_groups
    if row is None:
        if person_table_client is None:
            return []
        try:
            row = person_table_client.get_entity(partition_key=user_id, row_key=person_id)
        except Exception:
            return []
    return person_groups.shard_ids(dict(row, RowKey=person_id))


def _set_group_pointer(user_id: str, person_id: str, add=(), remove=()) -> None:
    """Record overflow rows on the first person's ``shardIds`` (ETag-guarded read-modify-write)."""
    import person_groups

    def _mutate(person: Dict) -> Optional[Dict]:
        current = set(person_groups.shard_ids(person))
        updated = (current | {str(i) for i in add if i}) - {str(i) for i in remove}
        if updated == current:
            return None
        person['shardIds'] = person_groups.encode(updated)
        return person
    _update_person_entity_with_retry(user_id, person_id, _mutate)


def _refresh_group_pointers(user_id: str, *, dry_run: bool = False) -> Dict[str, str]:
    """Add every overflow row its ``groupId`` tag shows but the first person's ``shardIds`` lacks (clustering
    creates overflow rows without touching it). Returns what was missing; writes it unless ``dry_run``."""
    import person_groups
    if person_table_client is None:
        return {}
    rows = [dict(row) for row in person_table_client.query_entities(
        f"PartitionKey eq '{_escape_odata(user_id)}'", select=['PartitionKey', 'RowKey', 'groupId', 'shardIds'])]
    missing = person_groups.missing_pointers(rows)
    if not dry_run:
        for root_id, value in missing.items():
            person_table_client.upsert_entity({'PartitionKey': user_id, 'RowKey': root_id, 'shardIds': value},
                                              mode='merge')
    return missing


def _person_group_ids(user_id: str, person_id: str) -> List[str]:
    """The person's own row id first, then its overflow shards (usually none)."""
    return [person_id, *_person_shard_ids(user_id, person_id)]


def _person_group_roots(user_id: str) -> Dict[str, str]:
    """{shard row id: first person's id} for every overflow shard (from the short-TTL scan cache)."""
    roots: Dict[str, str] = {}
    for row in _cached_person_rows_for_user(user_id, with_embeddings=False):
        group_id = str(row.get('groupId') or '')
        person_id = str(row.get('RowKey') or '')
        if group_id and person_id and group_id != person_id:
            roots[person_id] = group_id
    return roots


def _group_row_for_face(user_id: str, person_id: str, face_id: str) -> str:
    """The row of ``person_id``'s group that actually owns the face (the person's own row when it is not a
    grouped person's face). The UI addresses a group by its first person's id."""
    shards = _person_shard_ids(user_id, person_id)
    if not shards or face_table_client is None:
        return person_id
    try:
        owner = str(face_table_client.get_entity(partition_key=user_id, row_key=face_id).get('personId') or '')
    except Exception:
        return person_id
    return owner if owner in shards else person_id


class PersonMergeUnsupported(Exception):
    """The merge target is itself an overflow shard, so it can't be merged into."""


GROUP_MERGE_MIN_FACES = int(os.environ.get('GROUP_MERGE_MIN_FACES', '150'))


def _merge_needs_group_mode(user_id: str, rows: List[Dict]) -> bool:
    """True when a plain merge (faces rewritten into the target's one membership list) is not possible: a
    person involved has overflow shards, or the combined list would not fit one row (60 KiB). Such merges
    re-tag the source rows into the target's group instead (see _merge_persons_group)."""
    from faiss_assignment import FaissAssigner
    base = rows[0]
    if str(base.get('groupId') or ''):
        raise PersonMergeUnsupported('Open this person from the People list and merge again.')
    face_ids: set = set()
    grouped = False
    for row in rows:
        if str(row.get('groupId') or '') or _person_shard_ids(user_id, str(row.get('RowKey') or ''), row):
            grouped = True
        try:
            face_ids.update(str(fid) for fid in json.loads(row.get('faceIds', '[]') or '[]'))
        except Exception:
            pass
    if grouped or not FaissAssigner._membership_fits({'faceIds': json.dumps(sorted(face_ids))}, ''):
        return True
    # A plain merge rewrites every moved face and membership row, so its cost (and the chance the request is
    # cut off at the ingress limit part-way) grows with the faces moved. Re-tagging costs a few row writes.
    moved = 0
    for row in rows[1:]:
        try:
            moved += len(json.loads(row.get('faceIds', '[]') or '[]'))
        except Exception:
            pass
    return moved >= GROUP_MERGE_MIN_FACES


def _apply_person_names(user_id: str, names: Dict[str, str]) -> None:
    """Give each person row its name through the label path (source write plus recoverable publication intent)."""
    from routes.people import _save_person_label
    for row_id, name in names.items():
        try:
            person = _save_person_label(user_id, row_id, name)
            if person is not None:
                publish_person_label_intent(user_id, row_id, person)
        except Exception:
            worker_logger.warning('Could not label person %s', row_id, exc_info=True)


def _merge_persons_group(user_id: str, person_id: str, merge_ids: List, base: Dict, merged_snapshots: List[Dict]) -> Dict:
    """Merge by re-tagging: every row of each merged person (its own and its shards) joins the target's group
    and takes the group's name. No face or membership row moves, so nothing can overflow, and undo only has
    to put the saved rows back. The People list, detail, photos and rename already treat a group as one person."""
    group_ids = set(_person_group_ids(user_id, person_id))
    retag: List[Dict] = []
    seen = set(group_ids)
    for snapshot in merged_snapshots:
        for row_id in [str(snapshot['RowKey']), *_person_shard_ids(user_id, str(snapshot['RowKey']), snapshot)]:
            if row_id in seen:
                continue
            seen.add(row_id)
            try:
                retag.append(dict(person_table_client.get_entity(partition_key=user_id, row_key=row_id)))
            except Exception:
                continue

    def _named(row: Dict) -> bool:
        name = str(row.get('name') or '').strip()
        return bool(name) and not _is_unnamed_name(name)

    def _count(row: Dict) -> int:
        try:
            return len(json.loads(row.get('faceIds', '[]') or '[]'))
        except Exception:
            return 0

    group_name = str(base.get('name') or '').strip()
    if not _named(base):
        candidates = [row for row in retag if _named(row)]
        group_name = str(max(candidates, key=_count)['name']).strip() if candidates else group_name

    def _restorable(row: Dict) -> Dict:
        # '' clears a column the merge added when undo upserts (merge semantics)
        return dict(row, groupId=str(row.get('groupId') or ''), shardIds=str(row.get('shardIds') or ''))

    snapshots = [_restorable(row) for row in retag]
    merge_id = str(uuid.uuid4())
    blob_name = f'{user_id}/{merge_id}.json'
    payload = {'base': _restorable(base), 'merged': snapshots, 'faceMap': {}, 'mode': 'group'}
    upload_file_to_blob(BLOB_MERGE_PAYLOADS_CONTAINER, blob_name, json.dumps(payload).encode('utf-8'), 'application/json')
    merge_table_client.upsert_entity({
        'PartitionKey': user_id, 'RowKey': merge_id, 'targetPersonId': person_id,
        'mergedIds': json.dumps(merge_ids), 'targetName': group_name,
        'mergedNames': json.dumps([str(row.get('name')) for row in snapshots if row.get('name')]),
        'payloadBlobName': blob_name, 'createdAt': datetime.now(timezone.utc).isoformat(),
    })
    # The record is durable before any row changes, so a crash part-way can always be undone.
    for row in retag:
        person_table_client.upsert_entity({'PartitionKey': user_id, 'RowKey': row['RowKey'],
                                           'groupId': person_id, 'shardIds': ''}, mode='merge')
    _set_group_pointer(user_id, person_id, add=[str(row['RowKey']) for row in retag])
    # Names reach the photos' metadata through the same recoverable label intent a rename uses (the index
    # worker rewrites the affected photos), not inside this request: that per-photo work is what made big
    # merges outlive the 240 s ingress limit.
    renames = {str(row['RowKey']): group_name for row in retag if str(row.get('name') or '').strip() != group_name}
    if group_name != str(base.get('name') or '').strip():
        renames[person_id] = group_name
    _apply_person_names(user_id, renames)
    _resync_person_rule_albums_for_many(user_id, [str(m) for m in merge_ids])
    _resync_person_rule_albums(user_id, person_id)
    return {'mergeId': merge_id}


def _load_people_name_index(user_id: str) -> Tuple[Dict[str, str], Dict[str, List[str]]]:
    pid_to_name: Dict[str, str] = {}
    name_to_ids: Dict[str, List[str]] = {}
    if person_table_client is None:
        return pid_to_name, name_to_ids
    rows = _cached_person_rows_for_user(user_id, with_embeddings=False)
    for row in rows:
        person_id = str(row.get('RowKey') or '')
        name = str(row.get('name') or '').strip()
        if not person_id or not name or _is_unnamed_name(name):
            continue
        pid_to_name[person_id] = name
        normalized_name = _normalize_search_phrase(name)
        if normalized_name:
            name_to_ids.setdefault(normalized_name, []).append(person_id)
        first_name = _normalize_search_phrase(name.split()[0])
        if first_name and first_name != normalized_name:
            name_to_ids.setdefault(first_name, []).append(person_id)
    return pid_to_name, name_to_ids


def _metadata_with_people_names(metadata: Dict, pid_to_name: Dict[str, str]) -> Dict:
    row = dict(metadata)
    try:
        people_ids = json.loads(row.get('peopleIds', '[]') or '[]')
    except Exception:
        people_ids = []
    people_names = [pid_to_name.get(str(pid), '') for pid in people_ids]
    row['peopleNames'] = json.dumps([name for name in people_names if name])
    return row


def _matched_query_people_groups(query_text: str, name_to_ids: Dict[str, List[str]]) -> List[List[str]]:
    # One group of person_ids per distinct name matched in the query (a name can
    # map to more than one person_id when duplicate/unmerged clusters share a
    # display name). Kept as separate groups -- not flattened into one list --
    # so a multi-person query ("alice and bob") can require a photo to satisfy
    # EVERY named person (at least one id from each group), instead of ANY
    # queried person, which is what a single flat list would collapse to.
    query_norm = _normalize_search_phrase(query_text)
    groups = []
    for name, person_ids in name_to_ids.items():
        if name and re.search(rf'(^| ){re.escape(name)}( |$)', query_norm):
            groups.append(list(dict.fromkeys(person_ids)))
    return groups


def _known_location_terms(rows: List[Dict]) -> List[str]:
    terms = []
    for row in rows:
        for field in ('locationCity', 'locationRegion', 'locationCountry', 'address'):
            term = _normalize_search_phrase(str(row.get(field) or ''))
            for part in term.split(' '):
                if len(part) >= 3 and part not in terms:
                    terms.append(part)
            if term and term not in terms:
                terms.append(term)
    return sorted(terms, key=len, reverse=True)


def _matched_query_locations(query_text: str, rows: List[Dict]) -> List[str]:
    query_norm = _normalize_search_phrase(query_text)
    return [term for term in _known_location_terms(rows) if re.search(rf'(^| ){re.escape(term)}( |$)', query_norm)]


def _metadata_matches_locations(metadata: Dict, location_terms: List[str]) -> bool:
    if not location_terms:
        return True
    location_text = _normalize_search_phrase(' '.join([
        str(metadata.get('address', '')),
        str(metadata.get('locationCity', '')),
        str(metadata.get('locationRegion', '')),
        str(metadata.get('locationCountry', '')),
    ]))
    return any(term in location_text for term in location_terms)


PROCESSING_STUCK_SECONDS = int(os.getenv('PROCESSING_STUCK_SECONDS', '900'))


def _running_processing_started_at(entity: Dict, step: str) -> Optional[datetime]:
    try:
        processing = json.loads(entity.get('processing_metadata') or '{}')
    except Exception:
        processing = {}
    step_meta = processing.get(step) or {}
    if isinstance(step_meta, dict):
        started_at = _parse_iso_date(str(step_meta.get('startedAt') or ''))
        if started_at is not None:
            return started_at
    return _parse_iso_date(str(entity.get('last_processing_update') or ''))


def _is_stale_running_processing(entity: Dict, step: str) -> bool:
    started_at = _running_processing_started_at(entity, step)
    if started_at is None:
        return False
    return (datetime.now(timezone.utc) - started_at).total_seconds() >= PROCESSING_STUCK_SECONDS


# Legacy RowKey shape for the old shared 'jobs' partition in METADATA_TABLE
# (see _upsert_job_status's fallback-read note below). New rows in
# JOBS_TABLE key by the raw job_id instead -- it only ever contains
# `[prefix]:[id]:[hex]`, all valid Table Storage RowKey characters, so this
# sanitize-through-secure_filename round-trip (which silently turned ':'
# into '_') is no longer needed.
def _job_row_key(job_id: str) -> str:
    return secure_filename(job_id) or str(uuid.uuid4())


_LIBRARY_SCOPED_JOB_TYPES = ('library_clean', 'library_download')


def _job_partition_key(user_id: str, job_type: str, fields: Dict) -> str:
    """Jobs are partitioned by their natural scope so an "is there an active
    job" check is a cheap single-partition query instead of a fleet-wide scan:
    userId for personal jobs, libraryId for library_clean/library_download
    since any member of a shared library must be able to check those
    regardless of who started the job (see _active_library_cleanup_job)."""
    if job_type in _LIBRARY_SCOPED_JOB_TYPES:
        library_id = fields.get('libraryId')
        if library_id:
            return str(library_id)
    return user_id


def _upsert_job_status(job_id: str, user_id: str, job_type: str, status: str, **fields) -> None:
    if jobs_table_client is None:
        return
    partition_key = _job_partition_key(user_id, job_type, fields)
    entity = {
        'PartitionKey': partition_key,
        'RowKey': job_id,
        'jobId': job_id,
        'userId': user_id,
        'jobType': job_type,
        'status': status,
        'updatedAt': datetime.now(timezone.utc).isoformat(),
    }
    for key, value in fields.items():
        if value is not None:
            entity[key] = json.dumps(value, separators=(',', ':')) if isinstance(value, (dict, list)) else value
    try:
        jobs_table_client.upsert_entity(entity)
    except Exception:
        return
    if partition_key != user_id:
        # jobs_status() (the notification-bell poller) only ever queries the
        # caller's own userId partition. library_clean/library_download jobs
        # are authoritatively keyed by libraryId instead (so any member of a
        # shared library can see an in-progress cleanup, not just whoever
        # started it) -- mirror the same row under the initiator's userId
        # partition too, purely so their own bell/toast still sees it. Same
        # hand-rolled-secondary-index shape as _store_hash_index/
        # _store_filename_owner.
        try:
            jobs_table_client.upsert_entity({**entity, 'PartitionKey': user_id})
        except Exception:
            pass


JOB_RETENTION_DAYS = int(os.getenv('JOB_RETENTION_DAYS', '14'))
_JOB_SWEEP_INTERVAL_SECONDS = float(os.getenv('JOB_SWEEP_INTERVAL_SECONDS', '3600'))
_JOB_SWEEP_LAST: Dict[str, float] = {}
_JOB_SWEEP_LOCK = threading.Lock()
_JOB_SWEEP_MAX_ROWS = 1000


def _sweep_old_job_rows(user_id: str) -> int:
    """Delete finished job rows older than JOB_RETENTION_DAYS from one partition.

    The jobs table otherwise grows forever (one row per upload batch, clustering run, preview...),
    and every per-user job query scales with it. In-flight rows are never touched. Returns how many
    rows were removed; at most _JOB_SWEEP_MAX_ROWS per call so a big backlog drains over several."""
    if jobs_table_client is None or JOB_RETENTION_DAYS <= 0:
        return 0
    cutoff = (datetime.now(timezone.utc) - timedelta(days=JOB_RETENTION_DAYS)).isoformat()
    removed = 0
    try:
        doomed = []
        for row in jobs_table_client.query_entities(
            f"PartitionKey eq '{_escape_odata(user_id)}' and updatedAt lt '{cutoff}'"
        ):
            if str(row.get('status') or '').lower() in {'queued', 'running'}:
                continue
            doomed.append({'PartitionKey': row['PartitionKey'], 'RowKey': row['RowKey']})
            if len(doomed) >= _JOB_SWEEP_MAX_ROWS:
                break
        submit = getattr(jobs_table_client, 'submit_transaction', None)
        for start in range(0, len(doomed), 100):
            chunk = doomed[start:start + 100]
            done = False
            if submit is not None:
                try:
                    submit([('delete', entity) for entity in chunk])
                    done = True
                except Exception:
                    done = False
            if not done:
                for entity in chunk:
                    try:
                        jobs_table_client.delete_entity(partition_key=entity['PartitionKey'], row_key=entity['RowKey'])
                    except Exception:
                        continue
            removed += len(chunk)
    except Exception:
        app.logger.warning('Job row sweep failed for %s', user_id, exc_info=True)
    if removed:
        perf_instrumentation.log_event('job_sweep', user=user_id, removed=removed)
    return removed


def _maybe_sweep_old_job_rows(user_id: str) -> None:
    """At most once per interval per user, in the background (never on the request thread)."""
    now = time.monotonic()
    with _JOB_SWEEP_LOCK:
        last = _JOB_SWEEP_LAST.get(user_id)
        if last is not None and now - last < _JOB_SWEEP_INTERVAL_SECONDS:
            return
        _JOB_SWEEP_LAST[user_id] = now
    threading.Thread(target=_sweep_old_job_rows, args=(user_id,), name='job-sweep', daemon=True).start()


def _get_job_row(partition_key: str, job_id: str) -> Optional[Dict]:
    """Point-read a job row by its scope (userId or libraryId) and jobId.

    Falls back to the old shared 'jobs' partition in METADATA_TABLE if not
    found in JOBS_TABLE, so a job that was already fully terminal (and thus
    never wrote another update) at the moment JOBS_TABLE went live is still
    findable for a bridging period. TODO(remove ~2 weeks after this ships):
    every legitimate job will have cycled through the new table by then.
    """
    if jobs_table_client is not None:
        try:
            return jobs_table_client.get_entity(partition_key=partition_key, row_key=job_id)
        except Exception:
            pass
    if metadata_table_client is not None:
        try:
            return metadata_table_client.get_entity(partition_key='jobs', row_key=_job_row_key(job_id))
        except Exception:
            pass
    return None


# How far back the /api/jobs/status endpoint looks for finished jobs. In-flight
# jobs are always returned; terminal ones only while this fresh, so a client
# opening the app long after a job completed does not get a stale notification.
JOB_STATUS_WINDOW_MINUTES = 60


def _humanize_job(row: Dict) -> Dict:
    """Turn a raw ``jobs`` table row into a client-facing summary the in-app
    notifier can surface on completion.

    The stored ``jobType`` is coarse — ``clustering`` covers recluster, initial
    clustering, and identity propagation ("find more faces") alike — so the
    specific operation is inferred from the shape of the ``result`` payload each
    of those code paths writes.
    """
    job_type = str(row.get('jobType') or '')
    status = str(row.get('status') or 'unknown').lower()
    error = str(row.get('error') or '') or None
    result = row.get('result')
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except Exception:
            result = {}
    if not isinstance(result, dict):
        result = {}

    kind = 'job'
    title = 'Background task'
    message = ''

    def _plural(count: int, word: str) -> str:
        return f"{count} {word}" if count == 1 else f"{count} {word}s"

    if job_type == 'library_clean':
        kind = 'library_clean'
        if status == 'done':
            title = 'Library cleanup finished'
            message = f"Removed {_plural(int(result.get('photosDeleted') or 0), 'photo')}."
        elif status == 'failed':
            title = 'Library cleanup failed'
    elif job_type == 'library_download':
        kind = 'library_download'
        if status == 'done':
            title = 'Library export ready'
            parts = result.get('parts')
            part_count = len(parts) if isinstance(parts, list) else 0
            message = f"{_plural(int(result.get('photosIncluded') or 0), 'photo')} ready to download"
            message += f" across {_plural(part_count, 'part')}." if part_count > 1 else '.'
        elif status == 'failed':
            title = 'Library export failed'
    elif job_type == 'ipwork':
        # One of these per photo in backend/both processing mode -- the gallery
        # tile's own "processing on server" badge (_active_processing_worker)
        # already gives per-photo feedback, so this must not also surface a
        # bell/toast per file (see kind='ipwork' exclusion in the frontend
        # poller) or a bulk backend upload spams one "Background task
        # finished" per photo.
        kind = 'ipwork'
        if status == 'done':
            title = 'Photo processed'
        elif status == 'failed':
            title = 'Photo processing failed'
    elif job_type == PREVIEW_JOB_TYPE:
        kind = 'preview'
        name = str(row.get('filename') or '').rsplit('/', 1)[-1]
        if status == 'done':
            title = 'Preview ready'
            message = f"{name} is ready to view." if name else 'A preview finished generating.'
        elif status == 'failed':
            title = 'Preview generation failed'
    elif job_type == INDEX_BUILD_JOB_TYPE:
        import index_updates
        kind = 'index_build'
        scope = str(row.get('indexScope') or result.get('scope') or '')
        if scope not in index_updates.SCOPE_KINDS:
            # Older workers did not retain scope in result. Match the complete
            # deterministic ID, not a suffix that could be part of a user ID.
            base = _index_build_job_id(str(row.get('userId') or row.get('PartitionKey') or ''))
            scope = next((name for name in index_updates.SCOPE_KINDS if name != 'full'
                          if row.get('jobId') == f'{base}-{name}'), 'full')
        label, description = {
            'full': ('Full library indexes', 'Photo browsing, search, albums and people indexes finished updating. '
                     'Duplicate-check updates are reported separately.'),
            'light': ('Photo browsing index', 'Photo ordering and library access refreshed. '
                      'Search, people and album updates can finish separately.'),
            'people': ('People index', 'People listings and pending search changes refreshed. '
                       'Photo analysis and face grouping can still be running.'),
            'albums': ('Albums index', 'Album listings refreshed.'),
            'sort': ('Photo ordering index', 'Photo ordering and gallery fields refreshed.'),
            'access': ('Photo access index', 'Photo media availability refreshed.'),
            'search': ('Search index', 'Pending photo search changes refreshed.'),
            'lexical_artifact': ('Search text index', 'Photo text search refreshed.'),
            'compact': ('Search database compaction', 'Search database maintenance completed.'),
            'reconcile': ('Library reconciliation', 'Missing catalog records checked and queued for repair.'),
            'vector': ('Photo vector index', 'Photo embedding lookup refreshed.'),
            'tag_embedding': ('Tag embedding index', 'Tag embedding lookup refreshed.'),
            'people_embedding': ('People embedding index', 'People embedding lookup refreshed.'),
            'dedup': ('Duplicate-check index', 'Saved file hashes for checking future uploads for duplicates refreshed. '
                      'This is separate from photo processing and search.'),
            'dedup-idle': ('Duplicate-check index', 'The duplicate-check snapshot is current for the last observed uploads. '
                           'This is separate from photo processing and search.'),
        }[scope]
        title = f'{label} updating'
        if status == 'done':
            title = f'{label} updated'
            message = description
            if result.get('status') in ('deferred', 'no_base'):
                title = f'{label} maintenance scheduled'
                message = 'Repair work is queued; this index is not yet current.'
        elif status == 'failed':
            title = f'{label} update failed'
    elif job_type == 'upload_wave':
        kind = 'upload_wave'
        if status == 'failed':
            title = 'Upload processing stalled'
            message = ('Some uploaded photos could not finish processing and later uploads are waiting on them. '
                       'Open Tools, find the stuck upload wave and retry it.')
    elif job_type == 'photo_soft_delete':
        kind = 'bulk_mutation'
        count = int(result.get('deleted') or row.get('totalItems') or 0)
        if status == 'done':
            title = 'Photos moved to trash'
            message = f"{_plural(count, 'photo')} moved to Recently Deleted."
        elif status == 'failed':
            title = 'Could not finish deleting photos'
    elif job_type == 'photo_hard_delete':
        kind = 'bulk_mutation'
        count = int(result.get('deleted') or row.get('totalItems') or 0)
        if status == 'done':
            title = 'Photos permanently deleted'
            message = f"{_plural(count, 'photo')} permanently deleted."
        elif status == 'failed':
            title = 'Could not finish permanently deleting photos'
    elif job_type == 'clustering':
        recluster_keys = {'peopleAlbums', 'detectedFaces', 'candidateFaces', 'skippedConfirmedFaces', 'assignments'}
        cluster_keys = {'createdPeople', 'clusterCount', 'faceCount'}
        if recluster_keys & set(result.keys()):
            kind = 'recluster'
            if status == 'done':
                title = 'Reclustering finished'
                processed = int(result.get('processed') or 0)
                new_groups = int(result.get('peopleAlbums') or 0)
                parts = []
                if processed:
                    parts.append(f"{_plural(processed, 'face')} reorganized")
                if new_groups:
                    parts.append(f"{_plural(new_groups, 'new group')}")
                message = (', '.join(parts) + '.') if parts else 'No changes were needed.'
            elif status == 'failed':
                title = 'Reclustering failed'
        elif cluster_keys & set(result.keys()):
            kind = 'cluster'
            if status == 'done':
                title = 'People grouping finished'
                created = int(result.get('createdPeople') or 0)
                faces = int(result.get('faceCount') or 0)
                person = 'person' if created == 1 else 'people'
                message = f"{created} new {person}, {_plural(faces, 'face')} grouped."
            elif status == 'failed':
                title = 'People grouping failed'
        else:
            kind = 'find_faces'
            found = int(result.get('autoAssignedFaces') or 0)
            people_count = result.get('peopleCount')
            if status == 'done':
                title = 'Find more faces finished'
                if isinstance(people_count, int) and people_count > 1:
                    # A batched pass from bulk-approving several merge
                    # suggestions at once — see _enqueue_propagate_batch_job.
                    people_phrase = f"{people_count} people"
                    message = (f"Updated {people_phrase}, added {_plural(found, 'matching face')}."
                               if found > 0 else f"Checked {people_phrase} — no new matching faces found.")
                elif result.get('skipped') == 'not enough anchor faces':
                    message = 'This person needs at least 2 faces before more can be found.'
                else:
                    message = (f"Added {_plural(found, 'matching face')}."
                               if found > 0 else 'No new matching faces found.')
            elif status == 'failed':
                title = 'Find more faces failed'
    else:
        if status == 'done':
            title = 'Background task finished'
        elif status == 'failed':
            title = 'Background task failed'

    if status == 'failed' and not message:
        message = error or 'Something went wrong.'

    suppress_notification = bool(result.get('isIntermediate')) and status == 'done'

    return {
        'jobId': str(row.get('jobId') or ''),
        'status': status,
        'kind': kind,
        'title': title,
        'message': message,
        'error': error,
        'updatedAt': str(row.get('updatedAt') or ''),
        'suppressNotification': suppress_notification,
        'snapshotId': str(result.get('snapshotId') or ''),
        **({'indexScope': scope} if job_type == INDEX_BUILD_JOB_TYPE else {}),
    }


def _row_without_etag(row: Dict) -> Dict:
    """The row's values with no ETag, so a caller reading it as ``initial_entity`` reads the row instead."""
    from azure.data.tables import TableEntity
    return TableEntity(row)


def _update_metadata_entity_fields(
    user_id: str, filename: str, updates: Dict, *,
    derive_updates: Optional[Callable[[Dict], Dict]] = None,
    initial_entity: Optional[Dict] = None,
) -> Optional[Dict]:
    if metadata_table_client is None:
        return None
    last_exc = None
    for attempt in range(5):
        try:
            from index_work import etag
            if (attempt == 0 and initial_entity is not None and etag(initial_entity)
                    and initial_entity.get('PartitionKey') == user_id
                    and initial_entity.get('RowKey') == filename):
                # Keep the captured ETag. A concurrent change fails CAS and the
                # next attempt reads fresh source state before deriving fields.
                import copy
                entity = copy.deepcopy(initial_entity)
            else:
                entity = metadata_table_client.get_entity(partition_key=user_id, row_key=filename)
        except Exception:
            return None
        if str(entity.get('processing_state') or '').strip().lower() == 'deleted':
            return None
        # Recompute derived fields after every fresh read/ETag retry.
        current_updates = derive_updates(entity) if derive_updates is not None else updates
        if (storage_utils_module.DURABLE_INDEX_UPDATES and all(entity.get(k) == v for k, v in (current_updates or {}).items())
                and entity.get('processing_complete') == _photo_processing_complete(entity)):
            try:
                storage_utils_module.publish_metadata_index_intent(user_id, filename, entity)
            except Exception:
                app.logger.warning('Metadata saved; index intent delivery pending for %s/%s', user_id, filename, exc_info=True)
            return _row_without_etag(entity) if str(entity.get('indexPending') or '') else entity
        changed = {k: v for k, v in (current_updates or {}).items() if entity.get(k) != v}
        entity.update(current_updates or {})
        complete = _photo_processing_complete(entity)
        if entity.get('processing_complete') != complete:
            changed['processing_complete'] = complete
        storage_utils_module.prepare_metadata_index_intent(entity, changed)
        entity['last_processing_update'] = datetime.now(timezone.utc).isoformat()
        entity['processing_complete'] = complete
        try:
            # Conditional on the etag just read -- see _update_metadata_fields's
            # identical comment in storage_utils.py.
            written = metadata_table_client.update_entity(entity, mode=UpdateMode.MERGE, match_condition=MatchConditions.IfNotModified)
        except ResourceNotFoundError:
            # Deleted between our read and this write -- nothing left to retry.
            return None
        except Exception as exc:
            last_exc = exc
            time.sleep(0.05 * (2 ** attempt))
            continue
        # The source commit succeeded. Projection delivery must not replay the
        # mutation or turn its acknowledgement into a failed source write.
        # Durable mode retains the publication intent on the metadata row.
        for delivery_attempt in range(3):
            try:
                _invalidate_metadata_scan_cache(user_id)
                if storage_utils_module.DURABLE_INDEX_UPDATES:
                    storage_utils_module.publish_metadata_index_intent(user_id, filename, entity)
                elif metadata_updates_affect_search_indexes(current_updates or {}):
                    touch_user_search_indexes_state(
                        user_id, filenames=filename,
                        touch_albums=storage_utils_module.metadata_updates_affect_album_covers(current_updates or {}),
                    )
                elif metadata_updates_affect_sort_index(current_updates or {}):
                    touch_user_sort_index_dirty(user_id, [filename])
                break
            except Exception:
                if delivery_attempt == 2:
                    app.logger.warning('Metadata saved; index refresh pending for %s/%s', user_id, filename, exc_info=True)
                else:
                    time.sleep(0.05 * (2 ** delivery_attempt))
        if str(entity.get('indexPending') or ''):
            # Publishing the index intent rewrites the row to clear it, so no ETag is current any more.
            return _row_without_etag(entity)
        # Carries this write's ETag, so a caller updating the row again can pass it back as initial_entity.
        return storage_utils_module.row_after_write(entity, written)
    if last_exc:
        app.logger.warning('Failed to update metadata entity %s/%s: %s', user_id, filename, last_exc)
    return None


def _clustering_job_types() -> set:
    return {'people_recluster', 'people_cluster', 'people_propagate', 'people_propagate_batch'}


# A queued/running clustering job older than this is treated as dead (worker
# killed mid-job, or its queue message was dropped) and no longer blocks new
# enqueues. Without this, one orphaned job row would suppress all future
# clustering for a user forever now that the de-dupe guard actually matches.
CLUSTERING_ACTIVE_JOB_STALE_MINUTES = int(os.getenv('CLUSTERING_ACTIVE_JOB_STALE_MINUTES', '15'))

# How often _handle_clustering_queue_payload refreshes a job row's updatedAt
# while cluster_user_faces/_build_people_recluster_plan/etc. are still
# computing. Without this, a full recluster over a large-enough face table
# can legitimately take longer than CLUSTERING_ACTIVE_JOB_STALE_MINUTES --
# confirmed live 2026-09-04, a healthy worker (0 restarts) still got its
# in-progress people_cluster job force-flipped to 'failed' ("worker
# restarted or timed out") by /api/jobs/status's staleness sweep, purely
# because nothing had touched updatedAt since the single write at dispatch
# time. Mirrors the fix already applied to _execute_library_download for
# the identical failure mode (see LIBRARY_EXPORT_PART_MAX_BYTES's sibling
# heartbeat, _live_progress_heartbeat).
CLUSTERING_JOB_HEARTBEAT_SECONDS = int(os.getenv('CLUSTERING_JOB_HEARTBEAT_SECONDS', '120'))

# _has_active_clustering_job used to run query_entities("PartitionKey eq
# 'jobs'") -- an unfiltered scan of the SAME shared 'jobs' partition
# _active_library_cleanup_job was found scanning on every upload request
# (213k+ rows and growing, confirmed live to cost 17-33s/call -- see that
# fix's own comments). Jobs now live in their own JOBS_TABLE partitioned by
# userId (or libraryId for library_clean/library_download -- see
# _job_partition_key), so this is a normal scoped partition query instead.
def _has_active_clustering_job(user_id: str) -> Optional[str]:
    if jobs_table_client is None:
        return None
    try:
        rows = list(jobs_table_client.query_entities(f"PartitionKey eq '{_escape_odata(user_id)}'"))
    except Exception:
        return None
    stale_before = datetime.now(timezone.utc) - timedelta(minutes=CLUSTERING_ACTIVE_JOB_STALE_MINUTES)
    for row in rows:
        # Job rows store the coarse category (see _upsert_job_status), so every
        # people_cluster/people_recluster/people_propagate job is written with
        # jobType='clustering'. Comparing against the fine-grained message types
        # in _clustering_job_types() never matched, so the force=False de-dupe
        # guard never fired and each upload enqueued a redundant full recluster.
        if str(row.get('jobType') or '') != 'clustering':
            continue
        if str(row.get('status') or '').lower() not in {'queued', 'running'}:
            continue
        # Ignore rows that never reached a terminal state but are old enough that
        # the worker clearly is not still working them, so they cannot wedge the
        # de-dupe guard shut and starve the user of clustering indefinitely.
        updated = _parse_iso_date(str(row.get('updatedAt') or ''))
        if updated is not None and updated < stale_before:
            continue
        return str(row.get('jobId') or '')
    return None


def _waiting_propagate_jobs(user_id: str) -> Dict[str, str]:
    """person_id -> jobId of each "Find more faces" pass (single or batch) still
    queued for this library, under the same staleness cutoff as
    _has_active_clustering_job. Lets propagation de-dupe per person; reclusters
    keep _has_active_clustering_job's per-library guard.

    Only passes that haven't started count. A running pass read the person's
    rep and face list when it started, so a merge that lands after that (Tanu,
    2026-11-13 16:59) needs a pass of its own; folding it into the running one
    skipped what the merge changed. Per person that is still at most one pass
    running plus one waiting, however many requests come in."""
    if jobs_table_client is None:
        return {}
    try:
        rows = list(jobs_table_client.query_entities(f"PartitionKey eq '{_escape_odata(user_id)}'"))
    except Exception:
        return {}
    stale_before = datetime.now(timezone.utc) - timedelta(minutes=CLUSTERING_ACTIVE_JOB_STALE_MINUTES)
    active: Dict[str, str] = {}
    for row in rows:
        job_id = str(row.get('jobId') or '')
        if str(row.get('jobType') or '') != 'clustering' or not job_id.startswith(('propagate:', 'propagate-batch:')):
            continue
        if str(row.get('status') or '').lower() != 'queued':
            continue
        updated = _parse_iso_date(str(row.get('updatedAt') or ''))
        if updated is not None and updated < stale_before:
            continue
        try:
            raw = row.get('payload')
            payload = raw if isinstance(raw, dict) else json.loads(raw or '{}')
        except Exception:
            continue
        person_ids = payload.get('personIds') if isinstance(payload.get('personIds'), list) else [payload.get('personId')]
        for pid in person_ids:
            if pid:
                active.setdefault(str(pid), job_id)
    return active


def _mark_clustering_job_rerun_requested(job_id: str, user_id: str) -> None:
    """Flag an in-flight clustering job so the worker fires exactly one
    follow-up job once it finishes, instead of the caller enqueueing its own.

    Used to coalesce a burst of per-photo triggers (e.g. every photo in a big
    upload finishing face detection) into a single clustering pass — and a
    single completion notification — rather than one job per photo.
    """
    if jobs_table_client is None:
        return
    try:
        jobs_table_client.upsert_entity({
            'PartitionKey': user_id,
            'RowKey': job_id,
            'rerunRequested': True,
        })
    except Exception:
        pass


# Minimum time between automatic full-recluster (DBSCAN) maintenance passes
# for a given user. New faces are assigned synchronously via
# _assign_faces_to_people_incrementally (no worker involved) as they arrive;
# this pass exists only to merge fragmented unnamed-person clusters that the
# greedy matcher can leave behind, so it doesn't need to run on every upload
# -- it previously did (via unconditional coalesced reruns), which is what
# kept ownphotostore-worker alive continuously during a sustained backfill.
PEOPLE_CLUSTER_MAINTENANCE_COOLDOWN_SECONDS = int(os.getenv('PEOPLE_CLUSTER_MAINTENANCE_COOLDOWN_SECONDS', '1800'))

# Caps how many maintenance passes can auto-fire back-to-back (each still
# individually cooldown-gated above) without a genuinely fresh upload in
# between. The cooldown alone only bounds *frequency* -- it doesn't stop an
# indefinite drip of non-upload triggers (the ipwork sweep recovering old
# stuck/stale-face-version photos, client-processing resubmissions after a
# rotation, coalesced reruns) from re-arming this full ~9000+-face DBSCAN
# pass every 30 minutes forever, even when the user hasn't uploaded anything
# in weeks -- pure wasted worker compute. Once the cap is hit, maintenance
# stays paused until _mark_fresh_upload_activity resets the counter.
PEOPLE_CLUSTER_MAX_MAINTENANCE_RUNS_WITHOUT_UPLOAD = int(os.getenv('PEOPLE_CLUSTER_MAX_MAINTENANCE_RUNS_WITHOUT_UPLOAD', '3'))


def _clustering_maintenance_due(user_id: str) -> bool:
    """Atomic cooldown check + claim in one round trip (create-then-
    conditional-update, mirroring _try_claim_ipwork_sweep_lock below), gating
    the automatic maintenance recluster (not the explicit user-triggered
    endpoints, which call _enqueue_clustering_job directly and must stay
    immediate).

    Used to be a blind read-then-upsert with no concurrency control, on the
    documented assumption that _has_active_clustering_job's de-dupe bounded
    any race to "one extra job enqueue, not a repeating chain." Confirmed
    live 2026-09-03 that assumption was wrong: a burst of uploads whose
    face-processing lands within the same _jobs_partition_scan_cache TTL
    window (20s) can each independently read this row as "not due yet"
    before any of their own writes lands, and each proceeds to
    _enqueue_clustering_job -- observed 9 concurrent full-library clustering
    jobs for one user from a single upload batch, not one. The etag-
    conditional update here closes that race: only one concurrent caller can
    win the claim no matter how many check within the same window.
    """
    if metadata_table_client is None:
        return False
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    claim_row = {
        'PartitionKey': 'clustering_maintenance',
        'RowKey': user_id,
        'lastStartedAt': now_iso,
        'updatedAt': now_iso,
        'runsSinceUpload': 1,
    }
    try:
        metadata_table_client.create_entity(dict(claim_row))
        return True
    except ResourceExistsError:
        pass
    except Exception:
        return False

    try:
        existing = metadata_table_client.get_entity('clustering_maintenance', user_id)
    except Exception:
        return False

    last = _parse_iso_date(str(existing.get('lastStartedAt') or ''))
    cutoff = now - timedelta(seconds=PEOPLE_CLUSTER_MAINTENANCE_COOLDOWN_SECONDS)
    if last is not None and last >= cutoff:
        return False

    try:
        runs_since_upload = int(existing.get('runsSinceUpload') or 0)
    except Exception:
        runs_since_upload = 0
    if runs_since_upload >= PEOPLE_CLUSTER_MAX_MAINTENANCE_RUNS_WITHOUT_UPLOAD:
        return False
    claim_row['runsSinceUpload'] = runs_since_upload + 1

    try:
        metadata_table_client.update_entity(
            claim_row, etag=existing.metadata['etag'], match_condition=MatchConditions.IfNotModified,
        )
        return True
    except Exception:
        return False  # lost the race to claim the next window


def _mark_fresh_upload_activity(user_id: str) -> None:
    """Resets the PEOPLE_CLUSTER_MAX_MAINTENANCE_RUNS_WITHOUT_UPLOAD counter
    on a genuinely fresh upload -- called only from /upload/finalize and
    /upload/finalize-batch, not from client-processing resubmissions or the
    ipwork sweep's recovery of old stuck photos, so those non-upload triggers
    can't extend the maintenance-pass budget. Deliberately leaves
    lastStartedAt untouched: this only affects the run-count cap, not the
    per-pass cooldown timer, so an upload can't force an early recluster.

    Reads the existing row (if any) and writes every field back rather than
    upserting just {runsSinceUpload: 0} -- upsert_entity's merge-vs-replace
    behavior shouldn't be relied on here (a blind partial upsert would risk
    wiping lastStartedAt/updatedAt entirely under replace semantics). No
    etag/conditional-update needed despite the read-then-write shape: unlike
    _clustering_maintenance_due's claim, concurrent resets all want the same
    outcome (runsSinceUpload=0, lastStartedAt unchanged), so there's no
    lost-update case to guard against; the worst a race with a concurrent
    claim above can do is make this cycle's maintenance pass skip once,
    which is harmless.
    """
    if metadata_table_client is None:
        return
    try:
        existing = metadata_table_client.get_entity('clustering_maintenance', user_id)
    except Exception:
        existing = None
    row = dict(existing) if isinstance(existing, dict) else {}
    row['PartitionKey'] = 'clustering_maintenance'
    row['RowKey'] = user_id
    row['runsSinceUpload'] = 0
    try:
        metadata_table_client.upsert_entity(row)
    except Exception:
        app.logger.exception('Failed to reset clustering maintenance run counter for %s', user_id)


def _enqueue_clustering_job(
    user_id: str,
    *,
    force: bool = False,
    job_type: str = 'people_recluster',
    allow_reassign_confirmed: bool = False,
    payload: Optional[Dict] = None,
    coalesce_on_conflict: bool = False,
) -> Dict[str, str]:
    if job_type == 'people_cluster' and _library_cut_over_to_waves(user_id): return {'status': 'wave_owned'}
    if not force:
        existing_job_id = _has_active_clustering_job(user_id)
        if existing_job_id:
            if coalesce_on_conflict:
                _mark_clustering_job_rerun_requested(existing_job_id, user_id)
                return {'status': 'coalesced', 'jobId': existing_job_id}
            return {'status': 'already_queued', 'jobId': existing_job_id}
    job_id = f"cluster:{user_id}:{uuid.uuid4().hex}"
    if clustering_queue_client is None:
        app.logger.warning('Clustering queue client is unavailable; job %s was not enqueued', job_id)
        return {'status': 'unavailable', 'jobId': job_id}
    message = {
        'jobId': job_id,
        'correlationId': job_id,
        'user_id': user_id,
        'type': job_type,
        'force': bool(force),
        'allowReassignConfirmed': bool(allow_reassign_confirmed),
    }
    if isinstance(payload, dict):
        for key, value in payload.items():
            if key not in message and value is not None:
                message[key] = value
    try:
        clustering_queue_client.send_message(json.dumps(message, separators=(',', ':')))
    except Exception:
        app.logger.exception('Failed to enqueue clustering job %s', job_id)
        return {'status': 'failed', 'jobId': job_id}
    _upsert_job_status(job_id, user_id, 'clustering', 'queued', payload=payload or {})
    return {'status': 'queued', 'jobId': job_id}


def _enqueue_admin_repair_job(user_id: str, *, action: str, dry_run: bool) -> Dict[str, str]:
    """Queue one of the Tools/Workbench admin repair actions (dedupe, suppress-
    suspicious, unblock-low-confidence, rebuild-people-index, repair-stale-
    memberships, purge-orphaned) instead of running its full-account scan
    inline on a backend request thread. force=True: each is an explicit,
    one-off click, not a recurring background trigger, so it shouldn't be
    silently coalesced against an unrelated in-flight clustering job the way
    automatic re-cluster triggers are."""
    return _enqueue_clustering_job(
        user_id,
        force=True,
        job_type='people_admin_repair',
        payload={'action': action, 'dryRun': dry_run},
    )


def _enqueue_library_purge_job(library_id: str) -> bool:
    """Fire-and-forget: queue the full-account data purge for a just-deleted
    library (see library_delete) instead of running it inline on the request
    thread -- _purge_library_data does a full row-by-row scan/delete across
    6 tables, the same worst-case-sizing shape as the admin repair actions
    (see _enqueue_admin_repair_job). No job_id/status bookkeeping: by the
    time this could finish, the library and account rows are already gone,
    so nothing can poll for a result and there's no jobs-table partition key
    left to scope one to -- same reasoning as _enqueue_incremental_assign_job."""
    if clustering_queue_client is None:
        app.logger.warning('Clustering queue client is unavailable; purge for %s was not enqueued', library_id)
        return False
    message = {'user_id': library_id, 'type': 'library_delete_purge', 'libraryId': library_id}
    try:
        clustering_queue_client.send_message(json.dumps(message, separators=(',', ':')))
    except Exception:
        app.logger.exception('Failed to enqueue library purge for %s', library_id)
        return False
    return True


def _enqueue_incremental_assign_job(user_id: str, filenames: List[str]) -> Dict[str, str]:
    """Queue asynchronous face-to-person assignment for a batch of
    just-processed photos (one filename, or many -- see
    _buffer_incremental_assign_filename), run by the standalone clustering
    worker instead of inline in the upload request path (see
    _queue_people_clustering_after_face_processing for why: this used to run
    synchronously in-process, and moving it here was what made
    /upload/finalize and /upload/client-processing responses balloon from ms
    to tens-of-seconds under a large burst -- an unvectorized per-photo
    embedding-index rebuild competing for the same GIL as every other
    concurrent upload request on the replica).

    Deliberately skips _enqueue_clustering_job's active-job de-dupe and
    _upsert_job_status bookkeeping: that guard exists so a slow full-library
    DBSCAN maintenance pass doesn't get duplicated, but here every photo
    needs its own assignment pass -- coalescing them would silently drop
    faces, and a status row per photo would add exactly the kind of
    per-upload Table Storage write churn this fix is trying to get off the
    request path. No jobId means the worker's own status/coalesced-rerun
    bookkeeping (which all key off a truthy job_id) is a no-op for these.
    """
    if _library_cut_over_to_waves(user_id): return {'status': 'wave_owned'}
    if not filenames:
        return {'status': 'noop'}
    if clustering_queue_client is None:
        app.logger.warning('Clustering queue client is unavailable; incremental-assign for %s/%s filenames (user=%s) was not enqueued',
                           len(filenames), filenames[0], user_id)
        return {'status': 'unavailable'}
    # Split a large buffered batch into bounded messages instead of one fat
    # message. An idle-triggered flush can carry many thousands of filenames
    # (IPWORK_CLUSTER_BATCH_SAFETY_MAX_FILENAMES); as a single message that is one
    # atomic assignment unit -- it holds the library lease for its whole run,
    # and ANY one filename's failure re-raises and redelivers the WHOLE thing
    # (measured live at ~19k table round trips / ~260s for a single ~1,200-
    # filename message). Bounding it caps per-message lease hold, redelivery
    # cost and tail latency, and keeps each message within the staged-batch
    # face cap (see _process_clustering_user_group) so it is eligible for the
    # grouped-transaction fast path when staged writes are enabled. The drain
    # still re-groups adjacent small messages up to that cap, so this does not
    # fragment the work -- it only bounds the blast radius of one message.
    cap = max(1, INCREMENTAL_ASSIGN_MAX_FILENAMES_PER_MESSAGE)
    sent = 0
    for start in range(0, len(filenames), cap):
        chunk = filenames[start:start + cap]
        message = {
            'user_id': user_id,
            'type': 'people_incremental_assign',
            'filenames': chunk,
        }
        try:
            clustering_queue_client.send_message(json.dumps(message, separators=(',', ':')))
            sent += 1
            for name in chunk:
                processing_diagnostics.file_event('cluster_enqueued', user_id, name, role='cluster')
        except Exception:
            app.logger.exception('Failed to enqueue incremental-assign job for %s filenames (user=%s, first=%s)',
                                 len(chunk), user_id, chunk[0])
            return {'status': 'failed' if sent == 0 else 'partial', 'messages': sent}
    return {'status': 'queued', 'messages': sent}


# Filename safety ceiling is independent of the normal face-count deadline.
IPWORK_CLUSTER_BATCH_SAFETY_MAX_FILENAMES = int(os.getenv('IPWORK_CLUSTER_BATCH_SAFETY_MAX_FILENAMES', '15000'))
IPWORK_CLUSTER_BATCH_MAX_FACES = max(1, int(os.getenv('IPWORK_CLUSTER_BATCH_MAX_FACES', '1500')))
IPWORK_CLUSTER_MAX_WAIT_SECONDS = max(1, float(os.getenv('IPWORK_CLUSTER_MAX_WAIT_SECONDS', '300')))
# Per-queue-message ceiling for incremental-assign: any flush (idle, manual,
# or the safety ceiling above) is split into messages of at most this many
# filenames so no single message becomes the ~260s / ~19k-round-trip monster
# measured live. ~128 keeps a typical photo's faces within the staged-batch
# 256-face cap in _process_clustering_user_group. A large flush still dispatches
# all of its messages at once -- the clustering worker wakes once and drains
# them back-to-back, rather than waking once per 1500-ish filenames while
# vision is still actively running.
INCREMENTAL_ASSIGN_MAX_FILENAMES_PER_MESSAGE = int(os.getenv('INCREMENTAL_ASSIGN_MAX_FILENAMES_PER_MESSAGE', '128'))
# Used elsewhere (dedup-idle index snapshot, ipwork release idle-check) for an
# upload-quietness window -- NOT read by the cluster-batch flush below. That
# flush tracks the vision/face pipeline's own idleness instead, since an
# unrelated ongoing upload says nothing about whether more faces are coming.
UPLOAD_ACTIVITY_WINDOW_SECONDS = float(os.getenv('UPLOAD_ACTIVITY_WINDOW_SECONDS', '300'))
# Flush-loop check cadence -- a cheap per-buffered-user in-memory check now,
# not a single queue-depth call, so this can poll much more often than the
# old fixed-timer design without meaningful extra cost.
IPWORK_CLUSTER_BATCH_POLL_SECONDS = float(os.getenv('IPWORK_CLUSTER_BATCH_POLL_SECONDS', '15'))
# Flush a buffer once no new face-identified filename has been added to it
# for this long -- independent of upload activity, since the vision pipeline
# (ipworker) going quiet, not the upload finishing, is what actually means
# "no more faces are coming soon."
IPWORK_CLUSTER_IDLE_SECONDS = float(os.getenv('IPWORK_CLUSTER_IDLE_SECONDS', '300'))
# A manual "Cluster now" request (Tools) is a wall-clock timestamp written to
# the clustering_maintenance row, not a direct call into this process's
# in-memory buffer -- multiple ipworker replicas may each hold part of a
# user's buffer, so every replica's poll tick checks this shared signal and
# flushes its own local piece once it sees a recent-enough request.
IPWORK_CLUSTER_FORCE_FLUSH_WINDOW_SECONDS = float(os.getenv('IPWORK_CLUSTER_FORCE_FLUSH_WINDOW_SECONDS', '120'))
# A SIGTERM (deploy, KEDA scale-down) gives _flush_all_incremental_assign_buffers
# a chance to drain everything, but a SIGKILL (OOM, grace-period exhaustion)
# does not -- Python gets no notice at all. CLUSTER_BUFFER_CHECKPOINT_DIR, when
# set (a mounted shared volume -- see the 'vision' container app's
# 'index-cache' AzureFile mount), makes the in-memory buffer recoverable
# across a hard kill: the flush loop periodically mirrors each buffered
# user's current filenames to a small file here, clears it once that user's
# buffer is actually flushed, and recovers/re-enqueues any leftover file a
# dead process never got to clear. Unset (the default) disables checkpointing
# entirely -- same in-memory-only behavior as before.
CLUSTER_BUFFER_CHECKPOINT_DIR = os.getenv('CLUSTER_BUFFER_CHECKPOINT_DIR', '').strip()
# A checkpoint file older than this is treated as abandoned (its writer is
# presumed dead) and recovered -- several multiples of IPWORK_CLUSTER_BATCH_POLL_SECONDS
# so a live process's own routine rewrite always wins the race.
CLUSTER_BUFFER_CHECKPOINT_STALE_SECONDS = float(os.getenv('CLUSTER_BUFFER_CHECKPOINT_STALE_SECONDS', '90'))


def _mark_upload_activity_heartbeat(user_id: str) -> None:
    """Cheap recency signal for ipworker's cluster-batch flush decision (see
    _is_upload_active) -- deliberately separate from
    _mark_fresh_upload_activity's runsSinceUpload reset (that one is
    finalize-only by design; this one is called from init too, so the
    signal stays fresh across a single large file's upload window). A plain
    MERGE-mode upsert only touches this one field, leaving
    runsSinceUpload/lastStartedAt on the same row untouched."""
    if metadata_table_client is None:
        return
    try:
        metadata_table_client.upsert_entity(
            {'PartitionKey': 'clustering_maintenance', 'RowKey': user_id,
             'lastUploadActivityAt': datetime.now(timezone.utc).isoformat()},
            mode=UpdateMode.MERGE)
        processing_diagnostics.emit('upload_heartbeat', library_id=processing_diagnostics.file_id(user_id, ''))
    except Exception:
        app.logger.exception('Failed to record upload activity heartbeat for %s', user_id)


def _is_upload_active(user_id: str) -> bool:
    """Whether user_id has touched _mark_upload_activity_heartbeat within
    UPLOAD_ACTIVITY_WINDOW_SECONDS -- the real signal _flush_stale_incremental_assign_buffers
    needs ('is more work likely still coming') in place of a fixed timer
    that can't tell a sustained upload apart from a finished one. Returns
    False (flush now) on any missing/unparseable/unavailable row -- the
    only way this can be wrong is flushing a little early, never stuck."""
    if metadata_table_client is None:
        return False
    try:
        row = metadata_table_client.get_entity('clustering_maintenance', user_id)
    except Exception:
        return False
    raw = row.get('lastUploadActivityAt')
    if not raw:
        return False
    try:
        last = datetime.fromisoformat(str(raw))
    except ValueError:
        return False
    age = (datetime.now(timezone.utc) - last).total_seconds()
    active = age <= UPLOAD_ACTIVITY_WINDOW_SECONDS
    processing_diagnostics.emit('cluster_upload_gate', library_id=processing_diagnostics.file_id(user_id, ''),
        activity_age_seconds=age, active=active, window_seconds=UPLOAD_ACTIVITY_WINDOW_SECONDS)
    return active

# Per-user in-memory buffer of filenames awaiting an incremental-assign
# flush. _queue_people_clustering_after_face_processing runs inside
# IPWORKER_CONCURRENCY worker threads, so mutation is lock-protected; the
# actual send_message call happens outside the lock.
_cluster_batch_lock = threading.Lock()
_cluster_batch_buffers: Dict[str, List[str]] = {}
_cluster_batch_face_counts: Dict[str, Dict[str, int]] = {}
_cluster_batch_inflight: Dict[str, List[List[str]]] = {}
_cluster_batch_started_at: Dict[str, float] = {}
_cluster_batch_last_activity_at: Dict[str, float] = {}
# This process's stable identity for the checkpoint files it writes -- reusing
# processing_diagnostics' own per-process id rather than inventing a second one.
_cluster_buffer_writer_id = processing_diagnostics._INSTANCE


def _cluster_buffer_checkpoint_path(user_id: str, writer_id: Optional[str] = None) -> Optional[str]:
    if not CLUSTER_BUFFER_CHECKPOINT_DIR:
        return None
    return os.path.join(CLUSTER_BUFFER_CHECKPOINT_DIR, user_id, f'{writer_id or _cluster_buffer_writer_id}.json')


def _write_cluster_buffer_checkpoint(user_id: str, filenames: List[str]) -> None:
    """Best-effort mirror of one user's current in-memory buffer to the
    shared volume, so a SIGKILL (which _flush_all_incremental_assign_buffers
    never gets a chance to run for) doesn't silently lose filenames whose
    faces are already durably stored but never got their clustering message
    sent. Called once per poll tick, not per filename -- see
    _run_incremental_assign_flush_loop -- so this never adds per-photo I/O."""
    path = _cluster_buffer_checkpoint_path(user_id)
    if not path:
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp_path = f'{path}.tmp-{os.getpid()}'
        with open(tmp_path, 'w') as f:
            json.dump({'filenames': filenames, 'updatedAt': datetime.now(timezone.utc).isoformat()}, f)
        os.replace(tmp_path, path)  # atomic on the same filesystem, including AzureFile SMB
    except Exception:
        worker_logger.exception('Failed to checkpoint cluster buffer for %s', user_id)


def _clear_cluster_buffer_checkpoint(user_id: str) -> None:
    path = _cluster_buffer_checkpoint_path(user_id)
    if not path:
        return
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except Exception:
        worker_logger.exception('Failed to clear cluster buffer checkpoint for %s', user_id)
        return
    _rmdir_if_empty(os.path.dirname(path))


def _rmdir_if_empty(dir_path: str) -> None:
    """Best-effort: a user's checkpoint directory on the shared volume
    otherwise accumulates forever (one empty dir per user who ever had a
    buffer), growing every future os.listdir() scan in
    _recover_stranded_cluster_buffer_checkpoints indefinitely. Safe to race --
    os.rmdir only succeeds on a genuinely empty directory, so a concurrent
    writer's file (e.g. another replica, once maxReplicas > 1) just fails
    this harmlessly instead of losing anything."""
    try:
        os.rmdir(dir_path)
    except OSError:
        pass  # not empty (concurrent writer) or already gone -- both fine


def _checkpoint_all_cluster_buffers() -> None:
    """Called once per flush-loop poll tick -- mirrors every currently
    buffered user, not just ones about to flush, so the checkpoint always
    reflects what's actually sitting in memory right now."""
    if not CLUSTER_BUFFER_CHECKPOINT_DIR:
        return
    with _cluster_batch_lock:
        for user_id in _cluster_batch_buffers.keys() | _cluster_batch_inflight.keys():
            _checkpoint_cluster_buffer_locked(user_id)


def _checkpoint_cluster_buffer_locked(user_id):
    filenames = list(_cluster_batch_buffers.get(user_id, []))
    for sending in _cluster_batch_inflight.get(user_id, []):
        filenames.extend(sending)
    if filenames:
        _write_cluster_buffer_checkpoint(user_id, list(dict.fromkeys(filenames)))
    else:
        _clear_cluster_buffer_checkpoint(user_id)


def _send_cluster_batch(user_id, filenames, age_s=0, counts=None):
    """Keep in-flight batches checkpointed; retry partial sends idempotently."""
    with _cluster_batch_lock:
        _cluster_batch_inflight.setdefault(user_id, []).append(filenames)
        _checkpoint_cluster_buffer_locked(user_id)
    sent = False
    try:
        result = _enqueue_incremental_assign_job(user_id, filenames)
        sent = result is None or result.get('status') in ('queued', 'noop')
    finally:
        with _cluster_batch_lock:
            inflight = _cluster_batch_inflight[user_id]
            inflight.remove(filenames)
            if not inflight:
                _cluster_batch_inflight.pop(user_id, None)
            if not sent:
                buffer = _cluster_batch_buffers.setdefault(user_id, [])
                current_counts = _cluster_batch_face_counts.setdefault(user_id, {})
                for filename in filenames:
                    if filename not in buffer:
                        buffer.append(filename)
                    current_counts[filename] = max(current_counts.get(filename, 0), (counts or {}).get(filename, 1))
                started = time.monotonic() - max(0, age_s)
                _cluster_batch_started_at[user_id] = min(_cluster_batch_started_at.get(user_id, started), started)
                _cluster_batch_last_activity_at.setdefault(user_id, time.monotonic())
            _checkpoint_cluster_buffer_locked(user_id)


def _recover_stranded_cluster_buffer_checkpoints() -> None:
    """Finds checkpoint files whose writer is presumed dead (old enough that
    a live process would have rewritten or cleared it by now -- see
    CLUSTER_BUFFER_CHECKPOINT_STALE_SECONDS) and re-enqueues their filenames
    directly, skipping the in-memory buffer entirely since nothing is tracking
    them anymore. No claim/lock step: two processes racing on the same stale
    file might both enqueue it, but duplicate incremental-assign enqueues are
    idempotent (_prepare_incremental_assignment re-derives each filename's
    still-unassigned face_ids fresh at processing time, so whichever message
    runs second finds nothing left to do) -- so there is nothing to protect
    against here, and no intermediate claimed-but-not-yet-deleted state that
    a second crash could orphan forever."""
    if not CLUSTER_BUFFER_CHECKPOINT_DIR:
        return
    try:
        user_dirs = os.listdir(CLUSTER_BUFFER_CHECKPOINT_DIR)
    except FileNotFoundError:
        return
    except Exception:
        worker_logger.exception('Failed to list cluster buffer checkpoint dir')
        return
    now = time.time()
    for user_id in user_dirs:
        user_dir = os.path.join(CLUSTER_BUFFER_CHECKPOINT_DIR, user_id)
        try:
            entries = os.listdir(user_dir)
        except Exception:
            continue
        for entry in entries:
            if not entry.endswith('.json'):
                continue
            path = os.path.join(user_dir, entry)
            try:
                age = now - os.path.getmtime(path)
            except FileNotFoundError:
                continue
            if age < CLUSTER_BUFFER_CHECKPOINT_STALE_SECONDS:
                continue  # its writer is presumably still alive and refreshing it
            try:
                with open(path) as f:
                    data = json.load(f)
                filenames = data.get('filenames') or []
                if filenames:
                    worker_logger.info('Recovering %d stranded cluster-buffer filename(s) for user=%s (age=%.0fs)',
                                       len(filenames), user_id, age)
                    processing_diagnostics.emit('cluster_buffer_flush', filenames=len(filenames),
                                                 reason='recovered_checkpoint', seconds=age)
                    result = _enqueue_incremental_assign_job(user_id, filenames)
                    if result is not None and result.get('status') not in ('queued', 'noop'):
                        continue  # Preserve the abandoned checkpoint for retry.
            except FileNotFoundError:
                continue  # another process already recovered/cleared it
            except Exception:
                worker_logger.exception('Failed to recover cluster buffer checkpoint %s', path)
                continue
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
            _rmdir_if_empty(user_dir)


def _buffer_incremental_assign_filename(user_id: str, filename: str, face_count: int = 1) -> None:
    """Accumulate per-library photos until the face cap or oldest deadline."""
    if _library_cut_over_to_waves(user_id): return
    processing_diagnostics.file_event('cluster_buffered', user_id, filename, role='vision')
    to_flush: Optional[List[str]] = None
    started_at = None
    with _cluster_batch_lock:
        buffer = _cluster_batch_buffers.setdefault(user_id, [])
        if not buffer:
            _cluster_batch_started_at[user_id] = time.monotonic()
            _cluster_batch_face_counts[user_id] = {}
        counts = _cluster_batch_face_counts.setdefault(user_id, {})
        if filename not in counts:
            buffer.append(filename)
        counts[filename] = max(counts.get(filename, 0), max(1, int(face_count)))
        _cluster_batch_last_activity_at[user_id] = time.monotonic()
        face_limit = sum(counts.values()) >= IPWORK_CLUSTER_BATCH_MAX_FACES
        if face_limit or len(buffer) >= IPWORK_CLUSTER_BATCH_SAFETY_MAX_FILENAMES:
            to_flush = buffer
            started_at = _cluster_batch_started_at.get(user_id)
            _cluster_batch_buffers[user_id] = []
            _cluster_batch_started_at.pop(user_id, None)
            _cluster_batch_last_activity_at.pop(user_id, None)
            _cluster_batch_face_counts.pop(user_id, None)
    if to_flush:
        age_s = (time.monotonic() - started_at) if started_at is not None else -1
        reason = 'face_limit' if face_limit else 'safety_cap'
        processing_diagnostics.emit('cluster_buffer_flush', filenames=len(to_flush), reason=reason, seconds=age_s)
        worker_logger.info('ipwork cluster batch flush user=%s filenames=%d reason=%s age_s=%.1f',
                           user_id, len(to_flush), reason, age_s)
        _send_cluster_batch(user_id, to_flush, age_s, counts)


def request_cluster_batch_flush(user_id: str) -> str:
    """Manual "Cluster now" trigger (Tools): records a wall-clock request so
    every ipworker replica's background flush loop picks it up on its next
    poll tick (see _flush_stale_incremental_assign_buffers), since a buffer
    for this user may be split across multiple replicas' in-memory state."""
    if metadata_table_client is None:
        return 'unavailable'
    try:
        metadata_table_client.upsert_entity(
            {'PartitionKey': 'clustering_maintenance', 'RowKey': user_id,
             'forceClusterFlushAt': datetime.now(timezone.utc).isoformat()},
            mode=UpdateMode.MERGE)
    except Exception:
        app.logger.exception('Failed to record manual cluster-flush request for %s', user_id)
        return 'unavailable'
    return 'queued'


def _cluster_flush_recently_requested(user_id: str) -> bool:
    if metadata_table_client is None:
        return False
    try:
        row = metadata_table_client.get_entity('clustering_maintenance', user_id)
    except Exception:
        return False
    raw = row.get('forceClusterFlushAt')
    if not raw:
        return False
    try:
        requested_at = datetime.fromisoformat(str(raw))
    except ValueError:
        return False
    age = (datetime.now(timezone.utc) - requested_at).total_seconds()
    return 0 <= age <= IPWORK_CLUSTER_FORCE_FLUSH_WINDOW_SECONDS


def _flush_stale_incremental_assign_buffers() -> None:
    """Flush once the vision/face pipeline itself has gone quiet for this
    user (no new filename buffered in IPWORK_CLUSTER_IDLE_SECONDS), or on a
    manual "Cluster now" request -- never on upload activity, which says
    nothing about whether more faces are still coming from ipworker."""
    now = time.monotonic()
    to_flush = []
    with _cluster_batch_lock:
        candidates = list(_cluster_batch_started_at.items())
    for user_id, started_at in candidates:
        age_s = now - started_at
        last_activity = _cluster_batch_last_activity_at.get(user_id, started_at)
        idle = (now - last_activity) >= IPWORK_CLUSTER_IDLE_SECONDS
        expired = age_s >= IPWORK_CLUSTER_MAX_WAIT_SECONDS
        forced = (not idle and not expired) and _cluster_flush_recently_requested(user_id)
        if idle or forced or expired:
            with _cluster_batch_lock:
                # Re-check under the lock -- the buffer may have already
                # been flushed (safety cap) or grown since the snapshot above.
                if _cluster_batch_started_at.get(user_id) != started_at:
                    continue
                buffer = _cluster_batch_buffers.get(user_id)
                if buffer:
                    reason = 'idle' if idle else ('deadline' if expired else 'manual')
                    to_flush.append((user_id, buffer, reason, age_s, _cluster_batch_face_counts.get(user_id, {})))
                _cluster_batch_buffers[user_id] = []
                _cluster_batch_started_at.pop(user_id, None)
                _cluster_batch_last_activity_at.pop(user_id, None)
                _cluster_batch_face_counts.pop(user_id, None)
    for user_id, filenames, reason, age_s, counts in to_flush:
        processing_diagnostics.emit('cluster_buffer_flush', filenames=len(filenames), reason=reason, seconds=age_s)
        worker_logger.info('ipwork cluster batch flush user=%s filenames=%d reason=%s age_s=%.1f',
                           user_id, len(filenames), reason, age_s)
        _send_cluster_batch(user_id, filenames, age_s, counts)


def _flush_all_incremental_assign_buffers() -> None:
    """Flush every remaining non-empty buffer regardless of age -- called on
    ipworker shutdown so a scale-to-zero replica never strands filenames
    that were waiting on either the safety cap or the time-based flush."""
    now = time.monotonic()
    with _cluster_batch_lock:
        pending = [(user_id, filenames, now - _cluster_batch_started_at.get(user_id, now),
                    _cluster_batch_face_counts.get(user_id, {}))
                  for user_id, filenames in _cluster_batch_buffers.items() if filenames]
        _cluster_batch_buffers.clear()
        _cluster_batch_started_at.clear()
        _cluster_batch_last_activity_at.clear()
        _cluster_batch_face_counts.clear()
    for user_id, filenames, age_s, counts in pending:
        processing_diagnostics.emit('cluster_buffer_flush', filenames=len(filenames), reason='shutdown', seconds=age_s)
        worker_logger.info('ipwork cluster batch flush user=%s filenames=%d reason=shutdown age_s=%.1f',
                           user_id, len(filenames), age_s)
        _send_cluster_batch(user_id, filenames, age_s, counts)


def _run_incremental_assign_flush_loop(shutdown_requested: threading.Event) -> None:
    """Background daemon loop started once in run_ipworker; polls every
    IPWORK_CLUSTER_BATCH_POLL_SECONDS -- cheap now that each check is an
    in-memory per-user last-activity lookup rather than a fixed timer, so
    this can run far more often without meaningful cost. Also mirrors every
    buffered user's filenames to the shared-volume checkpoint (if configured)
    and recovers any checkpoint left behind by a process that never got to
    clean up -- see CLUSTER_BUFFER_CHECKPOINT_DIR."""
    while not shutdown_requested.wait(IPWORK_CLUSTER_BATCH_POLL_SECONDS):
        try:
            _flush_stale_incremental_assign_buffers()
        except Exception:
            worker_logger.exception('Incremental-assign activity-based flush failed')
        try:
            _checkpoint_all_cluster_buffers()
        except Exception:
            worker_logger.exception('Incremental-assign checkpoint write failed')
        try:
            _recover_stranded_cluster_buffer_checkpoints()
        except Exception:
            worker_logger.exception('Incremental-assign checkpoint recovery failed')


def _enqueue_propagate_job(user_id: str, person_id: str) -> Dict[str, str]:
    """Queue an asynchronous identity-propagation pass for a named person.

    Reclaiming a person's faces from unnamed clusters scans the whole face table
    (a past OOM driver), so it runs on the queue-scaled worker instead of blocking
    the request that triggered it (e.g. a merge or label).

    Unlike _enqueue_clustering_job, this had no de-dupe guard: every call (e.g.
    repeated "Find more faces" clicks, since the button re-enables as soon as
    the job is *queued*, well before it finishes) fired its own full-table-scan
    job. They queue up and run serially, so the "Finding more faces…" indicator
    stays lit for the whole backlog and the worker burns time re-scanning.
    Reuse a pass still waiting to start for this same person instead (see
    _waiting_propagate_jobs for why a running one doesn't count). The guard is
    per person, not _has_active_clustering_job's per library: reusing whatever
    clustering job was running answered a second person's request with the
    first person's job id, so that person was never searched (2026-11-13).
    """
    existing_job_id = _waiting_propagate_jobs(user_id).get(str(person_id))
    if existing_job_id:
        return {'status': 'queued', 'jobId': existing_job_id}
    job_id = f"propagate:{user_id}:{uuid.uuid4().hex}"
    if clustering_queue_client is None:
        app.logger.warning('Clustering queue client is unavailable; propagate job %s was not enqueued', job_id)
        return {'status': 'unavailable', 'jobId': job_id}
    message = {
        'jobId': job_id,
        'correlationId': job_id,
        'user_id': user_id,
        'type': 'people_propagate',
        'personId': person_id,
    }
    try:
        clustering_queue_client.send_message(json.dumps(message, separators=(',', ':')))
    except Exception:
        app.logger.exception('Failed to enqueue propagate job %s', job_id)
        return {'status': 'failed', 'jobId': job_id}
    _upsert_job_status(job_id, user_id, 'clustering', 'queued', payload={'personId': person_id})
    return {'status': 'queued', 'jobId': job_id}


def _enqueue_propagate_batch_job(user_id: str, person_ids: List[str]) -> Dict[str, str]:
    """Queue one identity-propagation pass covering several named people.

    Used by the bulk merge-suggestion approval flow so approving N suggestions
    at once produces a single background job (and a single completion
    notification) instead of N — see _merge_persons_core's callers.

    Same per-person de-dupe guard as _enqueue_propagate_job — see its
    docstring: people already covered by a pass waiting to start are left
    out, and only the rest are queued.
    """
    waiting = _waiting_propagate_jobs(user_id)
    requested = [str(pid) for pid in dict.fromkeys(person_ids) if pid]
    person_ids = [pid for pid in requested if pid not in waiting]
    if not person_ids:
        return {'status': 'queued', 'jobId': waiting[requested[0]]} if requested else {'status': 'skipped', 'jobId': ''}
    job_id = f"propagate-batch:{user_id}:{uuid.uuid4().hex}"
    if clustering_queue_client is None:
        app.logger.warning('Clustering queue client is unavailable; batch propagate job %s was not enqueued', job_id)
        return {'status': 'unavailable', 'jobId': job_id}
    message = {
        'jobId': job_id,
        'correlationId': job_id,
        'user_id': user_id,
        'type': 'people_propagate_batch',
        'personIds': list(person_ids),
    }
    try:
        clustering_queue_client.send_message(json.dumps(message, separators=(',', ':')))
    except Exception:
        app.logger.exception('Failed to enqueue batch propagate job %s', job_id)
        return {'status': 'failed', 'jobId': job_id}
    _upsert_job_status(job_id, user_id, 'clustering', 'queued', payload={'personIds': list(person_ids)})
    return {'status': 'queued', 'jobId': job_id}


def _clustering_queue_response(queue_result: Dict[str, str], **extra) -> Dict:
    response = {
        'success': queue_result.get('status') == 'queued',
        'queued': queue_result.get('status') == 'queued',
        'jobId': queue_result.get('jobId'),
        'status': queue_result.get('status'),
    }
    response.update({key: value for key, value in extra.items() if value is not None})
    return response


def _enqueue_processing_steps(
    user_id: str,
    filename: str,
    steps: List[str],
    *,
    force: bool = False,
    visibility_timeout: int = 0,
) -> Dict[str, Dict[str, str]]:
    if is_video_file(filename):
        return {step: {'status': 'skipped', 'reason': 'video_browser_only'} for step in steps}
    results: Dict[str, Dict[str, str]] = {}
    entity = _get_metadata_entity(user_id, filename)
    if entity is None:
        for step in steps:
            results[step] = {'status': 'error', 'reason': 'not found'}
        return results

    if entity.get('processingIsolated') is True:
        return {step: {'status': 'skipped', 'reason': 'upload_only_benchmark'} for step in steps}

    import processing_generation
    if force and _library_cut_over_to_waves(user_id):
        from wave_policy import require_capability
        from upload_waves import ShadowWaves
        require_capability(ShadowWaves(jobs_table_client,user_id),os.getenv('APP_ROLE','core'))
    if force and processing_generation.enforcement_enabled():
        # Partial forced reprocessing needs explicit carry-forward receipts.
        # Reject it in enforced mode rather than reuse the old proof identity.
        required = set(processing_generation.REQUIRED_STEPS)
        if not required.issubset(steps):
            return {step: {'status': 'error', 'reason': 'partial_force_requires_full_reprocess'} for step in steps}
        if required and required.issubset(steps):
            try:
                if _library_cut_over_to_waves(user_id):
                    entity = storage_utils_module.supersede_processing_generation(user_id, filename,record_supersession=True)
                else:
                    entity = storage_utils_module.supersede_processing_generation(user_id, filename)
            except Exception:
                app.logger.exception('Forced reprocess could not allocate a new processing generation for %s/%s', user_id, filename)
                return {step: {'status': 'error', 'reason': 'generation_allocation_failed'} for step in steps}

    if _library_cut_over_to_waves(user_id):
        if force:
            from wave_settlement import reconcile_supersession
            from upload_waves import ShadowWaves
            reconcile_supersession(ShadowWaves(jobs_table_client,user_id),metadata_table_client,entity)
        return {step: {'status': 'wave_owned'} for step in steps}
    visibility_timeout = max(0, min(int(visibility_timeout or 0), 7 * 24 * 60 * 60))
    for step in steps:
        status_field = f'{step}_status'
        current = str(entity.get(status_field) or '').lower()
        if current == 'done' and not force:
            results[step] = {'status': 'skipped', 'reason': f'already_{current}'}
            continue
        if current == 'running' and not force and not _is_stale_running_processing(entity, step):
            results[step] = {'status': 'skipped', 'reason': 'already_running'}
            continue
        update_processing_status(
            user_id,
            filename,
            step,
            'queued',
            result={'forced': True} if force else ({'delaySeconds': visibility_timeout, 'reason': 'client_late_result_wait'} if visibility_timeout > 0 else None),
        )
        results[step] = {
            'status': 'queued',
            'reason': 'client_late_result_wait' if visibility_timeout > 0 else ('force_queued' if force else 'queued'),
        }
    return results



# Short-TTL cache + coalescing for full metadata scans. Listing endpoints
# (/photos, search, filter, …) each scan the user's entire metadata partition;
# back-to-back or concurrent calls used to repeat that scan and starve the
# server. The first request performs the scan while identical concurrent
# requests wait on a per-user lock and reuse the result; writes invalidate the
# user's entry, and the TTL bounds staleness for anything invalidation misses.
# (Uses the same _UserScanCache as the person/face caches defined near
# _init_storage_clients -- metadata writes go through many call sites rather
# than a wrapped client, so this table still invalidates explicitly.)
#
# Must stay comfortably above the scan's own elapsed time or the cache can
# never actually stay warm -- live 2026-09-16 on a 36,633-row account: even
# the narrow-column scan below (PHOTO_LIST_SELECT_FIELDS) took 17-20s against
# a 20s TTL, so entries were expiring before the next request could reuse
# them, collapsing into the exact back-to-back full-partition-scan thrash
# this cache exists to prevent. Same fix already applied once for ipwork's
# people-scan cache (20s TTL < 77s/photo cadence -> 120s).
METADATA_SCAN_CACHE_TTL_SECONDS = float(os.getenv('METADATA_SCAN_CACHE_TTL_SECONDS', '120'))
def _invalidate_metadata_scan_cache(user_id: str) -> None:
    """Kept as a no-op: write paths call this after mutating metadata. There is no
    longer any in-process cache of the whole library to invalidate -- library-
    sized reads come from the per-library SQLite database (search_db.py), which
    is refreshed by the index build, and the pages those endpoints return are
    always re-read fresh from the table."""
    return None


_LIBRARY_LOAD_REMOVED = (
    'Loading the whole library into memory was removed (it OOM-ed the 1Gi backend at ~130k photos). '
    'Use _iter_metadata_rows_for_user() to stream, or the per-library SQLite database in search_db.py '
    '(list/filter/search/on-this-day/typeahead/covers) for indexed queries.'
)


def _cached_metadata_rows_for_user(user_id: str, purpose: str) -> List[Dict]:
    raise RuntimeError(_LIBRARY_LOAD_REMOVED)


def _cached_sorted_metadata_rows_for_user(user_id: str, purpose: str) -> List[Dict]:
    raise RuntimeError(_LIBRARY_LOAD_REMOVED)


def _cached_metadata_list_rows_for_user(user_id: str, purpose: str, *, allow_sync_build: bool = True) -> List[Dict]:
    raise RuntimeError(_LIBRARY_LOAD_REMOVED)


def _cached_sorted_metadata_list_rows_for_user(user_id: str, purpose: str) -> List[Dict]:
    raise RuntimeError(_LIBRARY_LOAD_REMOVED)


def _iter_metadata_rows_for_user(
    user_id: str, select: Optional[List[str]] = None, include_deleted: bool = False,
    extra_filter: str = '', purpose: str = 'metadata',
    page_size: Optional[int] = None,
):
    """Stream a library's metadata rows one at a time (lazily paged -- the table
    pager never holds more than a page). Use this, never a list, for anything
    that only needs to look at each row once; ``extra_filter`` pushes positive
    conditions (e.g. "processing_state eq 'deleted'") to the server so only the
    matching rows are transferred. Trashed rows are skipped unless
    ``include_deleted``; if ``select`` is given, callers needing deleted rows
    must include 'processing_state' in it (it is added when they do not)."""
    if metadata_table_client is None:
        raise RuntimeError('Metadata table is not configured.')
    query = f"PartitionKey eq '{_escape_odata(user_id)}'"
    if extra_filter:
        query += f' and ({extra_filter})'
    kwargs = {}
    if select:
        kwargs['select'] = select if include_deleted or 'processing_state' in select else [*select, 'processing_state']
    effective_page_size = PHOTO_TABLE_SCAN_PAGE_SIZE if page_size is None else max(1, int(page_size))
    if effective_page_size > 0:
        kwargs['results_per_page'] = effective_page_size
    partition_filter = f"PartitionKey eq '{_escape_odata(user_id)}'"
    if extra_filter:
        partition_filter += f' and ({extra_filter})'

    def _query(filter_str, **query_kwargs):
        try:
            return metadata_table_client.query_entities(filter_str, **query_kwargs)
        except TypeError:
            query_kwargs.pop('results_per_page', None)
            try:
                return metadata_table_client.query_entities(filter_str, **query_kwargs)
            except TypeError:
                return metadata_table_client.query_entities(filter_str)

    # Several RowKey ranges are read at once, still in RowKey order (see table_scan.py).
    # Explicit small pages are used by bounded mutations: avoid parallel range
    # prefetching the library when the caller only needs a handful of rows.
    rows_iter = table_scan.scan_partition(
        _query, partition_filter, workers=1 if page_size is not None else None, **kwargs,
    )
    scanned = 0
    for row in rows_iter:
        scanned += 1
        if scanned > PHOTO_TABLE_SCAN_MAX_ROWS:
            raise RuntimeError(f'Metadata scan exceeded {PHOTO_TABLE_SCAN_MAX_ROWS} rows.')
        if not include_deleted and row.get('processing_state') == 'deleted':
            continue
        yield dict(row)


def _query_metadata_rows_for_user(
    user_id: str, select: Optional[List[str]] = None, purpose: str = 'metadata', include_deleted: bool = False,
) -> List[Dict]:
    """include_deleted=False (the default, and what every normal listing/search/
    export path gets) drops trashed rows (processing_state == 'deleted') after
    the fetch. This is a Python-side filter deliberately, not an OData 'and
    processing_state ne ...' clause -- Table Storage's eq/ne comparisons
    exclude entities missing the property entirely, which would have silently
    dropped every pre-existing row from before this field existed. Pass
    include_deleted=True only for trash listing and admin/repair tooling that
    genuinely needs to see trashed rows too. If ``select`` is given, callers
    that need include_deleted=True must include 'processing_state' in it."""
    if metadata_table_client is None:
        raise RuntimeError('Metadata table is not configured.')

    query = f"PartitionKey eq '{_escape_odata(user_id)}'"
    kwargs = {}
    if select:
        kwargs['select'] = select if include_deleted or 'processing_state' in select else [*select, 'processing_state']
    if PHOTO_TABLE_SCAN_PAGE_SIZE > 0:
        kwargs['results_per_page'] = PHOTO_TABLE_SCAN_PAGE_SIZE

    started = time.monotonic()
    try:
        try:
            rows_iter = metadata_table_client.query_entities(query, **kwargs)
        except TypeError:
            kwargs.pop('results_per_page', None)
            try:
                rows_iter = metadata_table_client.query_entities(query, **kwargs)
            except TypeError:
                rows_iter = metadata_table_client.query_entities(query)

        rows: List[Dict] = []
        if hasattr(rows_iter, 'by_page'):
            for page in rows_iter.by_page():
                for row in page:
                    rows.append(dict(row))
                    if len(rows) > PHOTO_TABLE_SCAN_MAX_ROWS:
                        raise RuntimeError(f'Metadata scan exceeded {PHOTO_TABLE_SCAN_MAX_ROWS} rows.')
        else:
            for row in rows_iter:
                rows.append(dict(row))
                if len(rows) > PHOTO_TABLE_SCAN_MAX_ROWS:
                    raise RuntimeError(f'Metadata scan exceeded {PHOTO_TABLE_SCAN_MAX_ROWS} rows.')
        if not include_deleted:
            rows = [row for row in rows if row.get('processing_state') != 'deleted']
        app.logger.info(
            'Metadata scan completed purpose=%s user=%s rows=%s elapsed_ms=%s',
            purpose,
            user_id,
            len(rows),
            round((time.monotonic() - started) * 1000),
        )
        return rows
    except Exception:
        app.logger.exception('Metadata scan failed purpose=%s user=%s', purpose, user_id)
        raise


def _normalize_face_bbox(face_or_row: Dict) -> Dict[str, int]:
    bbox = face_or_row.get('bbox', {}) if isinstance(face_or_row, dict) else {}
    if isinstance(bbox, str):
        try:
            bbox = json.loads(bbox or '{}')
        except Exception:
            bbox = {}
    try:
        image_width = max(0, int(face_or_row.get('imageWidth', 0) or 0))
    except Exception:
        image_width = 0
    try:
        image_height = max(0, int(face_or_row.get('imageHeight', 0) or 0))
    except Exception:
        image_height = 0

    def px(key: str) -> int:
        try:
            return int(round(float(bbox.get(key, 0) or 0)))
        except Exception:
            return 0

    left = max(0, px('left'))
    top = max(0, px('top'))
    width = max(0, px('width'))
    height = max(0, px('height'))
    if image_width > 0:
        left = min(left, image_width)
        width = min(width, max(0, image_width - left))
    if image_height > 0:
        top = min(top, image_height)
        height = min(height, max(0, image_height - top))
    return {
        'left': left,
        'top': top,
        'width': width,
        'height': height,
        'imageWidth': image_width,
        'imageHeight': image_height,
    }


def _face_identity_key(user_id: str, filename: str, face_or_row: Dict) -> str:
    normalized = _normalize_face_bbox(face_or_row)
    return json.dumps({
        'v': 1,
        'userId': user_id,
        'filename': filename,
        **normalized,
    }, sort_keys=True, separators=(',', ':'))


def _deterministic_face_id(user_id: str, filename: str, face_or_row: Dict) -> str:
    digest = hashlib.sha256(_face_identity_key(user_id, filename, face_or_row).encode('utf-8')).hexdigest()
    return f'face-v1-{digest[:40]}'


def _face_is_rejected(face: Dict) -> bool:
    return _coerce_bool(face.get('rejected', False)) or str(face.get('reviewStatus') or '').lower() == 'rejected'


def _face_is_confirmed(face: Dict) -> bool:
    return _coerce_bool(face.get('confirmedByUser', False)) or str(face.get('reviewStatus') or '').lower() == 'confirmed'


def _face_is_propagation_assigned(face: Dict) -> bool:
    """True when a face was auto-attached to a named person by identity
    propagation. Such assignments are treated as sticky so a later recluster
    does not scatter faces the user's named-person anchor already pulled in."""
    return _coerce_bool(face.get('assignedByPropagation', False))


def _face_assignment_is_sticky(face: Dict) -> bool:
    return _face_is_confirmed(face) or _face_is_propagation_assigned(face)


def _face_is_suspicious(face: Dict) -> bool:
    if _face_is_confirmed(face) or _face_is_rejected(face):
        return False
    if str(face.get('reviewStatus') or '').lower() == 'suspicious':
        return True
    try:
        return float(face.get('confidence', 0.0) or 0.0) < SUSPICIOUS_FACE_CONFIDENCE
    except Exception:
        return True


def _face_is_clusterable(face: Dict) -> bool:
    if _face_is_rejected(face):
        return False
    if _face_is_confirmed(face):
        return True
    if str(face.get('reviewStatus') or '').lower() == 'suspicious':
        return False
    confidence = face.get('confidence')
    if confidence is None or str(confidence).strip() == '':
        return True
    try:
        return float(confidence) >= SUSPICIOUS_FACE_CONFIDENCE
    except Exception:
        return False


def _face_passes_auto_store_quality(face: Dict, confidence: Optional[float] = None, normalized: Optional[Dict] = None) -> bool:
    try:
        confidence_value = float(confidence if confidence is not None else (face.get('confidence', 0.0) or 0.0))
    except Exception:
        confidence_value = 0.0
    if confidence_value < FACE_MIN_STORE_CONFIDENCE:
        return False
    bbox = normalized or _normalize_face_bbox(face)
    if bbox.get('width', 0) <= 0 or bbox.get('height', 0) <= 0:
        return False
    try:
        image_width = max(0, int(bbox.get('imageWidth', 0) or face.get('imageWidth', 0) or 0))
    except Exception:
        image_width = 0
    try:
        image_height = max(0, int(bbox.get('imageHeight', 0) or face.get('imageHeight', 0) or 0))
    except Exception:
        image_height = 0
    if image_width <= 0 or image_height <= 0 or confidence_value >= FACE_LOW_CONFIDENCE_REJECT_BELOW:
        return True
    image_area = max(1, image_width * image_height)
    area_ratio = (bbox.get('width', 0) * bbox.get('height', 0)) / image_area
    side_ratio = max(
        bbox.get('width', 0) / max(1, image_width),
        bbox.get('height', 0) / max(1, image_height),
    )
    return area_ratio <= FACE_LOW_CONFIDENCE_MAX_AREA_RATIO and side_ratio <= FACE_LOW_CONFIDENCE_MAX_SIDE_RATIO


def _face_payload_for_metadata(face_id: str, face: Dict) -> Dict:
    bbox = face.get('bbox', {})
    if isinstance(bbox, str):
        try:
            bbox = json.loads(bbox or '{}')
        except Exception:
            bbox = {}
    # Callers build this payload in a list comprehension over every stored
    # face for a photo/library -- a non-numeric field on one corrupted row
    # must not raise, or it takes down the whole response instead of just
    # that one face.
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
    payload = {
        'faceId': face_id,
        'bbox': bbox,
        'imageWidth': face_image_width,
        'imageHeight': face_image_height,
        'confidence': face_confidence,
    }
    if face.get('personId'):
        payload['personId'] = face.get('personId')
    if face.get('reviewStatus'):
        payload['reviewStatus'] = face.get('reviewStatus')
    if face.get('suspiciousReason'):
        payload['suspiciousReason'] = face.get('suspiciousReason')
    for key in ('qualityScore', 'detector', 'alignmentMethod', 'alignmentFailureReason', 'model', 'modelVersion', 'embeddingVersion', 'runtime'):
        if face.get(key) is not None:
            payload[key] = face.get(key)
    if _face_is_rejected(face):
        payload['rejected'] = True
    return payload


def _add_person_member(user_id: str, person_id: str, face_id: str) -> None:
    """Dual-write a single row into photopersonmembers alongside a face being
    added to a person's faceIds array. Additive only for now -- faceIds stays
    the source of truth every current reader uses (see PERSON_MEMBERS_TABLE's
    comment) -- so a failure here is logged but must never block the faceIds
    write it's shadowing."""
    if person_members_table_client is None or not person_id or not face_id:
        return
    try:
        person_members_table_client.upsert_entity({
            'PartitionKey': person_id,
            'RowKey': face_id,
            'userId': user_id,
            'addedAt': datetime.now(timezone.utc).isoformat(),
        })
    except Exception:
        app.logger.exception('Failed to add person-membership row for %s/%s', person_id, face_id)


def _remove_person_member(person_id: str, face_id: str) -> None:
    if person_members_table_client is None or not person_id or not face_id:
        return
    try:
        person_members_table_client.delete_entity(partition_key=person_id, row_key=face_id)
    except ResourceNotFoundError:
        pass
    except Exception:
        app.logger.exception('Failed to remove person-membership row for %s/%s', person_id, face_id)


def _person_member_ids(person_id: str) -> Optional[set]:
    """Current photopersonmembers rows for one person -- cheap, since the
    table is partitioned by person_id (one partition scan per person, not per
    library). Used by _repair_face_memberships to reconcile this table
    against faceIds after bulk, overwrite-style writers (cluster_user_faces,
    _build_people_recluster_plan) that recompute a person's whole faceIds
    list at once instead of calling _add_person_member/_remove_person_member
    incrementally -- those don't track which individual faces moved, so
    reconciling here after the fact closes the gap instead of threading exact
    diffs through DBSCAN's cluster-assignment logic.

    None when the read fails: an empty set would read as "every face is
    missing its row", and callers would rewrite them all."""
    if person_members_table_client is None or not person_id:
        return set()
    try:
        rows = person_members_table_client.query_entities(f"PartitionKey eq '{_escape_odata(person_id)}'")
        return {str(row.get('RowKey') or '') for row in rows if row.get('RowKey')}
    except Exception:
        app.logger.exception('Failed to read person-membership rows for %s', person_id)
        return None


def _bounded_io_map(executor, function, items):
    """Unlike Executor.map, keep only a worker-sized window of pending work."""
    iterator = iter(items)
    pending = set()
    exhausted = False
    while pending or not exhausted:
        while not exhausted and len(pending) < executor._max_workers * 2:
            try:
                item = next(iterator)
            except StopIteration:
                exhausted = True
                break
            pending.add(executor.submit(function, item))
        if pending:
            done, pending = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                yield future.result()


def _table_operation_chunks(operations, chunk_size=100):
    """Stream single-partition transactions with conservative wire-size headroom.

    JSON body size alone misses multipart headers and OData annotations. Reserve
    2 KiB per operation and limit batches to 3 MiB, below Azure's 4 MiB limit.
    """
    limit = max(1, min(100, int(chunk_size)))
    chunk, size, partition = [], 0, None
    for operation in operations:
        entity = operation[1]
        estimate = len(json.dumps(entity, default=str, ensure_ascii=True).encode('utf-8')) + 2048
        if estimate >= 3 * 1024 * 1024:
            raise ValueError('Entity exceeds the safe Table transaction payload limit')
        key = entity['PartitionKey']
        if chunk and (len(chunk) >= limit or size + estimate >= 3 * 1024 * 1024 or key != partition):
            yield chunk
            chunk, size = [], 0
        partition = key
        chunk.append(operation)
        size += estimate
    if chunk:
        yield chunk


def _sync_person_members(entity: Dict) -> None:
    """Best-effort shadow delta, only after an authoritative person commit.

    Compare actual shadow rows, not the prior faceIds: retrying an interrupted
    shadow write must repair missing rows even when faceIds is unchanged. Reads
    and temporary sets are limited to this person's partition, never a library.
    """
    if person_members_table_client is None or 'faceIds' not in entity:
        return
    person_id = entity['RowKey']
    try:
        raw = entity['faceIds']
        desired = set(json.loads(raw) if isinstance(raw, str) else raw)
        existing = {
            row['RowKey'] for row in person_members_table_client.query_entities(
                f"PartitionKey eq '{_escape_odata(person_id)}'", select=['RowKey'])
        }
        added_at = datetime.now(timezone.utc).isoformat()

        def operations():
            for face_id in desired:
                if face_id and face_id not in existing:
                    yield ('upsert', {'PartitionKey': person_id, 'RowKey': face_id,
                                      'userId': entity['PartitionKey'], 'addedAt': added_at})
            for face_id in existing:
                if face_id not in desired:
                    yield ('delete', {'PartitionKey': person_id, 'RowKey': face_id})

        for chunk in _table_operation_chunks(operations()):
            try:
                person_members_table_client.submit_transaction(chunk)
            except Exception:
                # Transactions are atomic. A repeated upsert/delete is safe;
                # fallback also supports clients without transaction support.
                for action, row in chunk:
                    if action == 'upsert':
                        _add_person_member(entity['PartitionKey'], person_id, row['RowKey'])
                    else:
                        _remove_person_member(person_id, row['RowKey'])
    except Exception:
        # Membership remains additive, not authoritative. Repair can retry a
        # partial shadow failure; never hide failures of the actual person row.
        app.logger.exception('Failed to synchronize person-membership rows for %s', person_id)


def _create_person_entity(
    user_id: str,
    face_ids: List[str],
    rep_embedding: List[float],
    *,
    person_id: Optional[str] = None,
    name: str = '',
    _defer_into: Optional[Dict[str, Dict]] = None,
) -> str:
    """_defer_into lets a caller doing many of these in one pass (see
    cluster_user_faces) stage entities into a dict keyed by person_id instead
    of writing immediately -- last write per person_id naturally wins, same
    final state as calling this repeatedly, but the caller can then flush
    everything in one _batch_upsert_entities call instead of one network
    round-trip per cluster."""
    if person_table_client is None:
        return ''
    person_id = person_id or str(uuid.uuid4())
    entity = {
        'PartitionKey': user_id,
        'RowKey': person_id,
        'name': name or '',
        'faceIds': json.dumps(face_ids),
        'repEmbedding': json.dumps(rep_embedding),
        'createdAt': None,
    }
    if _defer_into is not None:
        _defer_into[person_id] = entity
        return person_id
    try:
        person_table_client.upsert_entity(entity)
    except Exception:
        app.logger.exception('Failed to persist person %s/%s', user_id, person_id)
        raise
    _sync_person_members(entity)
    return person_id


def _face_embedding_from_entity(face: Dict) -> List[float]:
    try:
        emb = json.loads(face.get('embedding', '[]') or '[]')
        return emb if isinstance(emb, list) else []
    except Exception:
        return []


def _ensure_face_embedding_present(user_id: str, face_id: str, face_ent: Dict) -> Dict:
    """Merge FACE_EMBEDDINGS_TABLE's embedding into face_ent (in place) when
    the row doesn't already carry one inline -- covers both newly-written
    faces (embedding never was inline, see _extract_and_store_face_embedding)
    and not-yet-backfilled old rows transparently, so every existing
    _face_embedding_from_entity(face_ent) call site downstream keeps working
    unchanged regardless of which schema generation wrote this row. One
    point-read, for the single-face-at-a-time call sites; see
    get_face_embeddings_batch for the bounded-batch equivalent."""
    if not face_ent.get('embedding'):
        emb = get_face_embedding(user_id, face_id)
        if emb:
            face_ent['embedding'] = json.dumps(emb)
    return face_ent


def _face_embedding_version(face: Dict) -> str:
    return str(
        face.get('embeddingVersion')
        or face.get('modelTaxonomyVersion')
        or ''
    ).strip()


def _face_alignment_tier(face: Dict) -> str:
    return str(face.get('alignmentMethod') or '').strip()


# 'landmark-5pt-mp' (ipworker, MediaPipe-aligned) added after real-data
# calibration -- see PEOPLE_CLUSTER_EPS_MP's comment. 'landmark-2pt-mp'
# (ipworker's own eyes-only fallback, used when 5-point alignment fails) was
# excluded for the same reason until 2026-10-04: the original 13-photo
# calibration sample never produced a single real landmark-2pt-mp face to
# measure (the one deliberately-extreme full-profile shot included to probe
# it instead produced no detection at all -- MediaPipe couldn't resolve
# landmarks well enough for either path). Added now that a real production
# sample exists (17,194 faces) -- see PEOPLE_CLUSTER_EPS_2PT_MP's comment for
# the calibration. 'none' (no alignment could be solved at all) stays
# excluded -- there's still no calibrated distance metric for it.
PEOPLE_CLUSTER_ALIGNMENT_TIERS = ('landmark-5pt', 'landmark-2pt', 'landmark-5pt-mp', 'landmark-2pt-mp')


def _face_embedding_allowed_for_clustering(face: Dict) -> bool:
    versions = _face_embedding_allowed_versions()
    if versions and _face_embedding_version(face) not in versions:
        return False
    # Two embedding quality tiers are allowed into the matching pool:
    # landmark-5pt (real 5-point alignment, near-frontal faces) and
    # landmark-2pt (eyes-only alignment, restored for extreme head poses
    # where forcing a 5-point frontal-template fit was measured to actively
    # HURT the embedding -- a confirmed-same-person face scored 0.19-0.28
    # aligned via 5-point vs 0.51-0.55 via 2-point, with noise floors of
    # -0.03-0.15 and 0.00-0.12 respectively; 5-point barely clears its own
    # noise floor for this case while 2-point clears it with a wide margin).
    # Crucially, the two tiers are NEVER compared directly against each
    # other: a same-person cross-tier check (5pt embedding vs 2pt embedding)
    # measured 0.09-0.56 -- indistinguishable from noise. See
    # _build_people_recluster_plan, which clusters each tier in its own
    # DBSCAN pass with its own epsilon, precisely to avoid ever forming a
    # cross-tier neighbor link. 'none' (no alignment could be solved at all)
    # stays excluded -- there's no calibrated distance metric for it.
    return _face_alignment_tier(face) in PEOPLE_CLUSTER_ALIGNMENT_TIERS


def _compute_rep_embedding(face_entities: List[Dict], np) -> List[float]:
    if not face_entities:
        return []

    by_tier: Dict[str, List[Tuple[List[float], float]]] = {}
    for face in face_entities:
        if _face_is_rejected(face):
            continue
        if not _face_embedding_allowed_for_clustering(face):
            continue
        emb = _face_embedding_from_entity(face)
        if not emb:
            continue
        try:
            confidence = float(face.get('confidence', 0.5) or 0.5)
        except Exception:
            confidence = 0.5
        if _coerce_bool(face.get('confirmedByUser', False)):
            confidence = max(confidence, 1.0)
        elif _face_is_suspicious(face):
            confidence = min(confidence, 0.35)
        by_tier.setdefault(_face_alignment_tier(face), []).append((emb, max(0.05, confidence)))

    if not by_tier:
        return []

    # A person can accumulate faces from more than one alignment tier (e.g. a
    # manual merge of a landmark-5pt-mp cluster and a landmark-2pt-mp cluster
    # for the same real individual). Averaging across tiers would blend
    # embeddings this project's own calibration already measured as
    # incomparable -- see PEOPLE_CLUSTER_EPS_2PT_MP's comment (same-person
    # cross-tier similarity lands at 0.09-0.56, indistinguishable from noise).
    # Restrict the representative embedding to that person's single dominant
    # (most-faces) tier instead, same principle the live FAISS assigner
    # already follows by keeping one tier's first exemplar
    # (faiss_assignment.py's "never mix/average tiers"). Faces from other
    # tiers still belong to this person (faceIds/live matching are untouched
    # by this) -- they just don't contribute to this one scalar rep vector,
    # which only feeds the periodic recluster's existing-person matching and
    # people-similarity search, not live incremental assignment.
    dominant_tier = max(by_tier, key=lambda tier: (len(by_tier[tier]), sum(w for _, w in by_tier[tier]), tier))
    embeddings = [emb for emb, _ in by_tier[dominant_tier]]
    weights = [w for _, w in by_tier[dominant_tier]]

    expected_dim = max(len(emb) for emb in embeddings)
    X = np.vstack([
        np.asarray(_align_embedding_dimension(emb, expected_dim), dtype=_embedding_precision_dtype(np))
        for emb in embeddings
    ])
    w = np.asarray(weights, dtype=_embedding_precision_dtype(np))
    mean = np.average(X, axis=0, weights=w)
    mean = mean / (np.linalg.norm(mean) + 1e-12)

    Xn = X / (np.linalg.norm(X, axis=1, keepdims=True) + 1e-12)
    similarities = Xn @ mean
    combined_weights = w * np.clip(similarities, 0.1, 1.0)
    refined = np.average(X, axis=0, weights=combined_weights)
    refined = refined / (np.linalg.norm(refined) + 1e-12)
    return refined.tolist()


def _normalized_embedding(vec: List[float], np):
    if not vec:
        return None
    arr = np.asarray(vec, dtype=_embedding_precision_dtype(np))
    norm = np.linalg.norm(arr) + 1e-12
    return arr / norm


def _attach_normalized_embeddings_batched(entries: List[Dict], raw_reps: List[List[float]], np) -> None:
    """Same per-entry result as calling _normalized_embedding(rep, np) once for
    each entries[i]/raw_reps[i] pair, but batches same-dimension embeddings
    into one vectorized norm+divide instead of one numpy call per entry --
    same technique _best_two_person_matches already uses for the comparison
    step (see its docstring), applied to the other half of
    _load_people_embedding_index's per-photo rebuild cost. A minority of
    entries on a different (legacy) embedding dimension are simply grouped
    into their own smaller batch, so correctness for mixed-dimension
    libraries is unaffected."""
    groups: Dict[int, List[int]] = {}
    for pos, rep in enumerate(raw_reps):
        groups.setdefault(len(rep), []).append(pos)

    dtype = _embedding_precision_dtype(np)
    for dim, positions in groups.items():
        if dim == 0:
            continue
        matrix = np.asarray([raw_reps[pos] for pos in positions], dtype=dtype)
        norms = np.linalg.norm(matrix, axis=1, keepdims=True) + 1e-12
        normalized = matrix / norms
        for row_idx, pos in enumerate(positions):
            entries[pos]['_normalized_rep_embedding'] = normalized[row_idx]


def _normalized_embedding_for_entry(entry: Dict, np):
    cached = entry.get('_normalized_rep_embedding')
    if cached is not None:
        return cached
    normalized = _normalized_embedding(entry.get('repEmbedding') or [], np)
    entry['_normalized_rep_embedding'] = normalized
    return normalized


def _align_embedding_dimension(vec: List[float], target_dim: int) -> List[float]:
    if not vec:
        return []
    try:
        target = max(1, int(target_dim))
    except Exception:
        target = len(vec)
    if len(vec) >= target:
        return [float(item) for item in vec[:target]]
    return [float(item) for item in vec] + [0.0] * (target - len(vec))


def _shared_embedding_views(vec_a: List[float], vec_b: List[float]) -> Tuple[List[float], List[float]]:
    if not vec_a or not vec_b:
        return [], []
    if len(vec_a) == len(vec_b):
        return vec_a, vec_b
    shared_dim = min(len(vec_a), len(vec_b))
    if shared_dim <= 0:
        return [], []
    return vec_a[:shared_dim], vec_b[:shared_dim]


def _embeddings_are_comparable(vec_a: List[float], vec_b: List[float]) -> bool:
    return bool(vec_a and vec_b)


def _supported_person_match_score_from_normalized(
    rep_norm,
    person_entry: Dict,
    np,
    *,
    allow_confirmed_bonus: bool = True,
) -> Optional[float]:
    existing = _normalized_embedding_for_entry(person_entry, np)
    if rep_norm is None or existing is None:
        return None
    rep_view, existing_view = _shared_embedding_views(list(rep_norm), list(existing))
    rep_norm_view = _normalized_embedding(rep_view, np)
    existing_view_norm = _normalized_embedding(existing_view, np)
    if rep_norm_view is None or existing_view_norm is None:
        return None
    score = float(np.dot(rep_norm_view, existing_view_norm))
    if allow_confirmed_bonus:
        confirmed_count = int(person_entry.get('confirmedFaceCount') or 0)
        if confirmed_count > 0:
            score = min(score + min(0.05 * confirmed_count, 0.10), 1.0)
    return score


def _embedding_similarity(vec_a: List[float], vec_b: List[float], np) -> Optional[float]:
    if not _embeddings_are_comparable(vec_a, vec_b):
        return None
    vec_a, vec_b = _shared_embedding_views(vec_a, vec_b)
    a = _normalized_embedding(vec_a, np)
    b = _normalized_embedding(vec_b, np)
    if a is None or b is None:
        return None
    return float(np.dot(a, b))


def _embedding_similarity_between_normalized(vec_a_norm, vec_b_norm, np) -> Optional[float]:
    if vec_a_norm is None or vec_b_norm is None:
        return None
    vec_a, vec_b = _shared_embedding_views(list(vec_a_norm), list(vec_b_norm))
    if not vec_a or not vec_b:
        return None
    return float(np.dot(
        np.asarray(vec_a, dtype=_embedding_precision_dtype(np)),
        np.asarray(vec_b, dtype=_embedding_precision_dtype(np)),
    ))


def _embedding_precision_dtype(np):
    return getattr(np, 'float64', getattr(np, 'float32', float))


def _best_two_person_matches(
    face_norm,
    session_embedding_index: List[Dict],
    np,
) -> Tuple[float, float, Optional[Dict]]:
    """Same result as scanning session_embedding_index in order and tracking
    best/second-best via strict '>' comparisons (first entry wins an exact
    tie) -- but computes it with one batched numpy matmul across every
    same-dimension entry instead of one _embedding_similarity_between_normalized
    Python call (with its own per-call numpy<->list round trip) per entry.
    That per-entry call overhead, multiplied by every person in the library
    on every uploaded photo, was a real, unvectorized CPU cost -- see
    _load_people_embedding_index's docstring for the sibling fix addressing
    the other half of that same bottleneck (the GIL contention documented in
    deploy/resources.bicep's reverted GUNICORN_THREADS 4->12 experiment).

    Entries whose normalized embedding has a different length than
    face_norm (a person still on an older embedding-taxonomy version) are
    scored individually via the original per-entry path, preserving its
    truncate-without-renormalize behavior for that legacy comparison.
    """
    best_score = 0.0
    second_best_score = 0.0
    best_person = None
    if face_norm is None or not session_embedding_index:
        return best_score, second_best_score, best_person

    face_len = len(face_norm)
    same_dim_positions: List[int] = []
    same_dim_norms = []
    scores: List[Optional[float]] = [None] * len(session_embedding_index)

    for idx, entry in enumerate(session_embedding_index):
        if not (entry.get('repEmbedding') or []):
            continue
        existing_norm = _normalized_embedding_for_entry(entry, np)
        if existing_norm is None:
            continue
        if len(existing_norm) == face_len:
            same_dim_positions.append(idx)
            same_dim_norms.append(existing_norm)
        else:
            scores[idx] = _embedding_similarity_between_normalized(face_norm, existing_norm, np)

    if same_dim_norms:
        batch_scores = np.vstack(same_dim_norms) @ face_norm
        for pos, idx in enumerate(same_dim_positions):
            scores[idx] = float(batch_scores[pos])

    for idx, score in enumerate(scores):
        if score is None:
            continue
        if score > best_score:
            second_best_score = best_score
            best_score = score
            best_person = session_embedding_index[idx]
        elif score > second_best_score:
            second_best_score = score
    return best_score, second_best_score, best_person


def _cosine_eps_to_euclidean(eps_cosine: float, np) -> float:
    """For L2-normalized vectors, ||a-b||^2 = 2 - 2*cos_sim(a,b) =
    2*cosine_distance(a,b) -- an exact identity, not an approximation. So a
    DBSCAN eps calibrated in cosine-distance terms (this codebase's existing
    PEOPLE_CLUSTER_EPS* constants) converts losslessly to the equivalent
    euclidean eps via sqrt(2*eps_cosine), letting DBSCAN run metric='euclidean'
    directly on the normalized embeddings instead of metric='precomputed'
    against a dense NxN distance matrix built from them."""
    return float(np.sqrt(max(0.0, 2.0 * eps_cosine)))


def _split_cluster_by_max_pair_distance(indices: List[int], dist_matrix, max_distance: float) -> List[List[int]]:
    if len(indices) <= 1:
        return [list(indices)]

    import numpy as np

    threshold = max(0.0, float(max_distance))
    remaining = np.asarray(indices, dtype=np.int64)
    split_clusters: List[List[int]] = []

    while remaining.size:
        # Seed = point with the smallest total distance to everything else
        # still unclustered. Vectorized: was an O(M^2) Python-level loop
        # (sum() over a generator per candidate, for every candidate) --
        # cheap at a few hundred faces, but every sub-cluster formed pays
        # this cost, so it compounds badly once a library's largest DBSCAN
        # cluster reaches the thousands.
        sub = dist_matrix[np.ix_(remaining, remaining)]
        seed_pos = int(np.argmin(sub.sum(axis=1)))
        seed = int(remaining[seed_pos])
        cluster = [seed]
        remaining = np.delete(remaining, seed_pos)

        # dist_to_cluster[i] / max_dist_to_cluster[i] are running aggregates
        # of dist_matrix[remaining[i], member] over members already accepted
        # into `cluster`, updated incrementally as one member is added per
        # inner-loop step. This replaces recomputing every pairwise distance
        # in the growing candidate_cluster from scratch on every candidate
        # check -- that used to be O(cluster_size^2) work per candidate,
        # repeated for every remaining candidate, every step, which made the
        # whole function roughly O(cluster_size^3): fine for the few hundred
        # faces this was calibrated against, but an effective multi-hour
        # hang once one person's cluster grew into the low thousands (a real
        # 2026-09-04 incident: a single clustering job pegged a worker's CPU
        # at 100% for 7+ hours, masked from the 15-minute stale-job sweep by
        # the heartbeat added the same day, once this account's face count
        # reached ~15k). The candidate_cluster's max pairwise distance is
        # exactly max(cluster's existing diameter, max distance from the
        # candidate to each existing member) since every accepted member
        # already satisfies the threshold against the rest of the cluster by
        # construction -- no need to ever recheck pairs already in `cluster`.
        cluster_diam = 0.0
        if remaining.size:
            dist_to_cluster = dist_matrix[seed, remaining].astype(np.float64)
            max_dist_to_cluster = dist_to_cluster.copy()

        while remaining.size:
            candidate_diam = np.maximum(max_dist_to_cluster, cluster_diam)
            ok = candidate_diam <= threshold
            if not np.any(ok):
                break
            ok_idx = np.nonzero(ok)[0]
            # Same tie-break as the original: smallest resulting diameter,
            # then smallest summed distance to the cluster, then smallest
            # index. np.lexsort's last key is primary.
            order = np.lexsort((remaining[ok_idx], dist_to_cluster[ok_idx], candidate_diam[ok_idx]))
            chosen_pos = int(ok_idx[order[0]])
            next_idx = int(remaining[chosen_pos])
            cluster_diam = float(candidate_diam[chosen_pos])
            cluster.append(next_idx)

            remaining = np.delete(remaining, chosen_pos)
            dist_to_cluster = np.delete(dist_to_cluster, chosen_pos)
            max_dist_to_cluster = np.delete(max_dist_to_cluster, chosen_pos)
            if remaining.size:
                new_dists = dist_matrix[next_idx, remaining].astype(np.float64)
                dist_to_cluster = dist_to_cluster + new_dists
                max_dist_to_cluster = np.maximum(max_dist_to_cluster, new_dists)

        split_clusters.append(sorted(cluster))

    return split_clusters


def _refine_clusters_by_max_pair_distance(
    clusters: Dict[int, List[int]],
    normalized_embeddings,
    max_distance: float,
) -> Dict[int, List[int]]:
    """normalized_embeddings is the L2-normalized embedding matrix (Xn),
    indexed by the same global positions clusters' indices refer to.

    Builds a small per-cluster distance submatrix on demand instead of
    slicing one shared matrix covering every face DBSCAN was asked to
    cluster -- that candidate pool can be tens of thousands of faces wide
    (see cluster_user_faces/_build_people_recluster_plan), where a single
    NxN matrix would be gigabytes to tens of gigabytes. Each individual
    DBSCAN cluster is comparatively tiny by construction, so a matrix scoped
    to just its own members costs nothing by comparison.
    """
    import numpy as np
    refined: Dict[int, List[int]] = {}
    next_label = 0
    for indices in clusters.values():
        local = np.asarray(indices, dtype=np.int64)
        sub_matrix = np.clip(1.0 - (normalized_embeddings[local] @ normalized_embeddings[local].T), 0.0, 2.0)
        for split_local in _split_cluster_by_max_pair_distance(list(range(len(indices))), sub_matrix, max_distance):
            refined[next_label] = [indices[i] for i in split_local]
            next_label += 1
    return refined


def _face_is_owned_by_person(face: Optional[Dict], person_id: str) -> bool:
    if not face or not person_id:
        return False
    return str(face.get('personId') or '') == str(person_id)


def _select_bounded_exemplar_ids(face_ids: List[str], summary: Dict[str, Dict], cap: int) -> List[str]:
    if cap <= 0:
        raise ValueError('Exemplar cap must be positive')
    """Rank candidates confirmed-by-user first, then by confidence
    descending, and return at most `cap` of them -- used by
    _compute_rep_embedding_for_face_ids when PEOPLE_REP_BOUNDED_EXEMPLARS is
    enabled. Pure in-memory ranking over already-fetched summary metadata
    (no extra I/O): the expensive part this bounds is the embedding fetch
    and weighted-average that follow, not this selection itself."""
    def _rank_key(face_id: str):
        face = summary.get(str(face_id)) or {}
        confirmed = bool(face.get('confirmedByUser', False))
        try:
            confidence = float(face.get('confidence', 0.0) or 0.0)
        except Exception:
            confidence = 0.0
        return (0 if confirmed else 1, -confidence)

    return sorted(face_ids, key=_rank_key)[:cap]


def _compute_rep_embedding_for_face_ids(
    user_id: str, face_ids: List[str], person_id: str, face_summary: Optional[Dict[str, Dict]] = None,
) -> List[float]:
    """Embedding-computation half of what _update_person_rep_embedding does,
    factored out so _add_face_to_person's merged person-row write (below)
    can reuse it without duplicating the logic.

    Pulls face metadata from the already-cached, shared face-summary scan
    (_load_user_face_summary_by_id) instead of one face_table_client.get_entity()
    point-read per face_id -- for a person with hundreds/thousands of faces
    (exactly the popular-person case), that was hundreds/thousands of
    synchronous Table round trips on every single new assignment to them,
    in the clustering worker's hot path. Embeddings still come from the
    dedicated table via the existing batched fetch below, since the
    summary projection deliberately excludes that column.

    face_summary: pass _assign_faces_to_people_incrementally's own local,
    continuously-patched snapshot to use it directly instead of this
    function re-reading _load_user_face_summary_by_id -- that shared cache
    gets invalidated by this very call's own person/face-table writes (see
    _invalidate_people_scan_cache), so on a message with more than one
    face, every face after the first would otherwise force a fresh
    full-partition rescan here. Falls back to the shared cache when
    omitted, for any other caller."""
    summary = face_summary if face_summary is not None else _load_user_face_summary_by_id(user_id)
    candidate_ids = [
        str(fid) for fid in face_ids
        if (summary.get(str(fid)) is not None
            and _face_is_owned_by_person(summary[str(fid)], person_id)
            and _face_is_clusterable(summary[str(fid)])
            and _face_embedding_allowed_for_clustering(summary[str(fid)]))
    ]
    if PEOPLE_REP_BOUNDED_EXEMPLARS and len(candidate_ids) > PEOPLE_REP_BOUNDED_EXEMPLARS_CAP:
        candidate_ids = _select_bounded_exemplar_ids(candidate_ids, summary, PEOPLE_REP_BOUNDED_EXEMPLARS_CAP)
    embeddings_by_id = get_face_embeddings_batch(user_id, candidate_ids)
    face_entities = []
    for face_id in candidate_ids:
        face = summary.get(str(face_id))
        if face is not None and _face_is_owned_by_person(face, person_id):
            if not face.get('embedding'):
                emb = embeddings_by_id.get(str(face_id))
                if emb:
                    face = dict(face)
                    face['embedding'] = json.dumps(emb)
            face_entities.append(face)

    try:
        import numpy as np
        return _compute_rep_embedding(face_entities, np)
    except Exception:
        return []


def _update_person_rep_embedding(
    user_id: str, person_id: str, face_summary: Optional[Dict[str, Dict]] = None,
) -> List[float]:
    if face_table_client is None or person_table_client is None:
        return []
    try:
        person = person_table_client.get_entity(partition_key=user_id, row_key=person_id)
        face_ids = json.loads(person.get('faceIds', '[]') or '[]')
    except Exception:
        return []

    rep = _compute_rep_embedding_for_face_ids(user_id, face_ids, person_id, face_summary)
    _update_person_entity(user_id, person_id, {'repEmbedding': json.dumps(rep)})
    return rep


def _confirmed_face_count(user_id: str, face_ids: List[str], person_id: str = '') -> int:
    # Was one face_table_client.get_entity() per face_id -- for
    # _load_people_embedding_index (called once per photo now that face
    # assignment is synchronous, see _queue_people_clustering_after_face_processing)
    # that's ~2x(all faces owned by all the user's people) point-read RPCs per
    # photo. _load_user_face_summary_by_id already scans+caches this same data
    # (PEOPLE_SCAN_CACHE_TTL_SECONDS-window shared across calls in a backfill).
    summary = _load_user_face_summary_by_id(user_id)
    count = 0
    for face_id in face_ids:
        face = summary.get(str(face_id))
        if face is None:
            continue
        if person_id and not _face_is_owned_by_person(face, person_id):
            continue
        if _face_is_rejected(face):
            continue
        if _coerce_bool(face.get('confirmedByUser', False)):
            count += 1
    return count


def _load_people_embedding_index(user_id: str) -> List[Dict]:
    if person_table_client is None:
        return []

    # Was rebuilt from scratch (JSON-decode every person's repEmbedding + a
    # fresh numpy normalize) on every single call -- and this runs once per
    # uploaded photo, synchronously, inline in /upload/finalize and
    # /upload/client-processing (see _queue_people_clustering_after_face_processing).
    # For a library with hundreds of people that's real, unvectorized
    # Python-level CPU work (not I/O wait) repeated per photo; under a burst
    # of many photos finishing face detection near-simultaneously, that many
    # gthread threads doing this at once is genuine GIL contention -- the
    # same class of bottleneck that made raising GUNICORN_THREADS 4->12 make
    # things WORSE instead of better (see deploy/resources.bicep's comment on
    # that reverted experiment). Cache the built index the same way
    # _cached_person_rows_for_user already caches the raw rows it's built
    # from -- correctness is unaffected since this index is entirely derived
    # from _cached_person_rows_for_user + the face-summary cache, both
    # already governed by the same PEOPLE_SCAN_CACHE_TTL_SECONDS/
    # _invalidate_people_scan_cache (via _InvalidatingTableClient on every
    # person/face table write), so this adds no new staleness window beyond
    # what those two already tolerate.
    def _build() -> List[Dict]:
        try:
            import numpy as np
        except Exception:
            np = None

        # Durable blob first (allow_refresh=False -- a cold/missing/dirty
        # blob just falls through to the scan below rather than forcing an
        # expensive synchronous rebuild here; that scan separately refreshes
        # the blob for the NEXT cold start, see the end of this function).
        # Lets a freshly-scaled-up worker replica skip straight to a ready
        # index instead of redoing the full person+face scan this cache
        # build would otherwise always pay on its very first call.
        if np is not None:
            blob_data = get_user_people_embedding_index(user_id, allow_refresh=False)
            if blob_data is not None:
                index: List[Dict] = []
                raw_reps: List[List[float]] = []
                embeddings = blob_data.get('embeddings')
                for i, person_id in enumerate(blob_data.get('person_ids') or []):
                    meta = (blob_data.get('people_meta') or [{}])[i]
                    face_ids = [str(f) for f in (meta.get('faceIds') or [])]
                    rep = embeddings[i].tolist() if embeddings is not None else []
                    index.append({
                        'personId': str(person_id),
                        'name': meta.get('name', ''),
                        'faceIds': face_ids,
                        'repEmbedding': rep,
                        'confirmedFaceCount': _confirmed_face_count(user_id, face_ids, str(person_id)),
                    })
                    raw_reps.append(rep)
                if index:
                    _attach_normalized_embeddings_batched(index, raw_reps, np)
                return index

        if (not storage_utils_module.index_build_allowed()
                and os.getenv('APP_ROLE', '').strip().lower() != 'cluster'):
            # Serving process (upload/backend/extras/...) with no durable blob yet:
            # do NOT scan every person row incl. its repEmbedding here -- at tens of
            # thousands of clusters that is what OOM-killed `extras`. Ask the worker
            # to build the blob and carry on with no index for now (callers treat an
            # empty index as "nothing to match against yet").
            storage_utils_module.request_index_build(user_id, kind='people_embedding')
            return []

        rows = _cached_person_rows_for_user(user_id)

        index = []
        raw_reps: List[List[float]] = []
        for row in rows:
            try:
                face_ids = json.loads(row.get('faceIds', '[]') or '[]')
            except Exception:
                face_ids = []
            person_id = str(row.get('RowKey') or '')
            active_face_ids = _active_face_ids_for_person(user_id, person_id, face_ids)
            if not active_face_ids:
                continue
            try:
                rep = json.loads(row.get('repEmbedding', '[]') or '[]')
            except Exception:
                rep = []
            if not rep:
                continue
            entry = {
                'personId': person_id,
                'name': row.get('name', ''),
                'faceIds': active_face_ids,
                'repEmbedding': rep,
                'confirmedFaceCount': _confirmed_face_count(user_id, active_face_ids, person_id),
            }
            index.append(entry)
            raw_reps.append(rep)

        if np is not None and index:
            # Precomputed once per cache build instead of once per caller
            # (_normalized_embedding_for_entry would otherwise redo this on
            # every fresh copy of the entry) -- read-only downstream, so
            # sharing the same array across cached copies is safe. Batched
            # across all entries (see _attach_normalized_embeddings_batched)
            # instead of one numpy call per person -- that per-person call
            # overhead, multiplied by every person in the library on every
            # uploaded photo, was the other half of this function's
            # unvectorized CPU cost (see module docstring above).
            _attach_normalized_embeddings_batched(index, raw_reps, np)
        # Best-effort: persist this fresh scan to the durable blob so the
        # NEXT cold start (worker scaling up from zero) can skip straight to
        # it via the allow_refresh=False read above, instead of every cold
        # start always paying this same scan. Never blocks/fails this call
        # on a storage hiccup.
        # Only on the build roles: a serving process (upload/backend/extras) must
        # not re-scan the person + face tables here -- it asks the worker instead.
        if storage_utils_module.index_build_allowed():
            try:
                refresh_user_people_embedding_index(user_id)
            except Exception:
                pass
        else:
            storage_utils_module.request_index_build(user_id, kind='people_embedding')
        return index

    return _people_embedding_index_cache.get(user_id, _build)


def _make_unnamed_person_name_allocator(user_id: str, person_rows: Optional[List[Dict]] = None):
    """person_rows: pass an already-fetched full person-row list (e.g.
    _assign_faces_to_people_incrementally's own local snapshot) to skip
    this function's own uncached person_table_client.query_entities call --
    it bypassed _cached_person_rows_for_user entirely, duplicating a scan
    callers typically just did moments earlier for the exact same data.
    Falls back to fetching it itself when omitted."""
    next_suffix = 0
    if person_rows is not None:
        rows = person_rows
    else:
        try:
            if person_table_client is not None:
                rows = list(person_table_client.query_entities(f"PartitionKey eq '{_escape_odata(user_id)}'"))
            else:
                rows = []
        except Exception:
            rows = []
    for row in rows:
        candidate = str(row.get('name') or '').strip()
        match = re.match(r'^unnamed\s*(\d+)$', candidate, re.IGNORECASE)
        if not match:
            continue
        try:
            next_suffix = max(next_suffix, int(match.group(1)))
        except ValueError:
            continue

    def _next_name() -> str:
        nonlocal next_suffix
        next_suffix += 1
        return f'Unnamed {next_suffix}'

    return _next_name


def _is_unnamed_name(name: str) -> bool:
    # People the FAISS assigner creates carry an empty name, not "Unnamed N".
    # Reading '' as a name made identity propagation treat every such cluster
    # as a named person it must never take faces from, so "Find more faces"
    # moved nothing.
    name = (name or '').strip()
    return not name or bool(re.match(r'^unnamed\s*\d*$', name, re.IGNORECASE))


def _person_entity_is_named(person: Dict) -> bool:
    """True when the user explicitly named this cluster (not a placeholder).

    Named clusters must never be silently auto-deleted when they transiently
    lose their last face to a merge / identity-propagation reassignment — that
    discards the user's naming work. Callers keep such a person (empty) instead.
    """
    name = str((person or {}).get('name') or '').strip()
    return bool(name) and not _is_unnamed_name(name)


def _update_person_entity_with_retry(
    user_id: str,
    person_id: str,
    mutate_fn: Callable[[Dict], Optional[Dict]],
    *,
    max_attempts: int = 5,
) -> Optional[Dict]:
    """Read-modify-write a person entity using ETag optimistic concurrency.

    Person entities are read-modify-written from several places
    (_add_face_to_person, _remove_face_from_other_people, _update_person_entity)
    and, unlike the per-(user_id, filename) metadata entity, are keyed only
    by (user_id, person_id) -- coarser-grained, since one person aggregates
    faces from many photos. Concurrent ipworker threads/replicas processing
    two different photos for the same user can genuinely both match the
    same existing person, so an unconditional upsert_entity here silently
    drops whichever thread's write lost the race. mutate_fn(person_dict) ->
    mutated dict, or None to skip the write entirely (e.g. the mutation
    turned out to be a no-op).
    """
    if person_table_client is None:
        return None
    for _ in range(max_attempts):
        try:
            person = person_table_client.get_entity(partition_key=user_id, row_key=person_id)
        except Exception:
            return None
        mutated = mutate_fn(dict(person))
        if mutated is None:
            return None
        try:
            person_table_client.update_entity(
                mutated, etag=person.metadata['etag'], match_condition=MatchConditions.IfNotModified,
            )
            return mutated
        except ResourceModifiedError:
            continue  # someone else wrote first -- re-read and retry
        except Exception:
            return None
    worker_logger.warning('person entity update retries exhausted for %s/%s', user_id, person_id)
    return None


def _update_person_entity(user_id: str, person_id: str, updates: Dict) -> bool:
    result = _update_person_entity_with_retry(user_id, person_id, lambda person: {**person, **updates})
    return result is not None


def _batch_upsert_entities(table_client, entities, *, chunk_size: int = 100) -> None:
    """Upsert entities in transactional batches instead of one round-trip each.

    Stream partition-local, count- and payload-bounded batches with the same
    MERGE semantics as ``upsert_entity``. Fall back to individual writes when
    a transaction fails. Preserve best-effort behavior for other tables, but
    propagate actual person write failures and synchronize only committed rows.
    """
    if table_client is None:
        return
    is_people = person_table_client is not None and table_client is person_table_client
    # Different people are different membership partitions: bounded parallel
    # I/O, not cross-partition transactions or a library-sized futures list.
    with ThreadPoolExecutor(max_workers=min(32, max(2, 2 * (os.cpu_count() or 1)))) as executor:
        for chunk in _table_operation_chunks((('upsert', entity) for entity in entities), chunk_size):
            committed = []
            failure = None
            try:
                table_client.submit_transaction(chunk)
                committed = [entity for _, entity in chunk]
            except Exception:
                for _, entity in chunk:
                    try:
                        table_client.upsert_entity(entity)
                        committed.append(entity)
                    except Exception as exc:
                        app.logger.exception('Failed to persist table row %s/%s', entity['PartitionKey'], entity['RowKey'])
                        if is_people:
                            failure = exc
            if is_people:
                for _ in _bounded_io_map(executor, _sync_person_members, committed):
                    pass
            if failure is not None:
                raise failure


def _load_searchable_person_name_index(user_id: str) -> Dict[str, str]:
    if person_table_client is None:
        return {}
    rows = _cached_person_rows_for_user(user_id)
    index: Dict[str, str] = {}
    for row in rows:
        person_id = str(row.get('RowKey') or '').strip()
        name = str(row.get('name') or '').strip()
        if person_id and name and not _is_unnamed_name(name):
            index[person_id] = name
    return index


def _filename_from_face(user_id: str, face_id: str) -> str:
    if face_table_client is None or not face_id:
        return ''
    try:
        face = face_table_client.get_entity(partition_key=user_id, row_key=face_id)
        return str(face.get('filename') or '')
    except Exception:
        return ''


def _io_pool_map(function, items, workers: int = 12) -> List:
    """Ordered parallel map for storage round trips (a sequential loop over thousands of faces or
    files is minutes of latency). Falls back to a plain loop for tiny inputs."""
    items = list(items)
    if len(items) <= 1:
        return [function(item) for item in items]
    with ThreadPoolExecutor(max_workers=min(workers, len(items))) as executor:
        return list(executor.map(function, items))


def _filenames_for_face_ids(user_id: str, face_ids: List[str], summary: Optional[Dict[str, Dict]] = None) -> List[str]:
    """Filenames of the given faces, in order, de-duplicated. The (cached) face summary map answers
    most ids with no storage call; only ids it lacks are point-read, in parallel."""
    ids = [str(f) for f in face_ids]
    if summary is None:
        summary = _load_user_face_summary_by_id(user_id) if ids else {}
    resolved: Dict[str, str] = {}
    missing = []
    for face_id in ids:
        row = summary.get(face_id)
        if row is not None and row.get('filename'):
            resolved[face_id] = str(row.get('filename'))
        else:
            missing.append(face_id)
    if missing:
        for face_id, name in zip(missing, _io_pool_map(lambda f: _filename_from_face(user_id, f), missing)):
            resolved[face_id] = name
    filenames = []
    seen = set()
    for face_id in ids:
        filename = resolved.get(face_id, '')
        if filename and filename not in seen:
            filenames.append(filename)
            seen.add(filename)
    return filenames


def _remove_face_from_person(user_id: str, person_id: str, face_id: str) -> None:
    if person_table_client is None:
        return
    try:
        person = person_table_client.get_entity(partition_key=user_id, row_key=person_id)
    except Exception:
        return
    try:
        face_ids = json.loads(person.get('faceIds', '[]'))
    except Exception:
        face_ids = []
    if face_id not in face_ids:
        return
    face_ids = [fid for fid in face_ids if fid != face_id]
    if not face_ids:
        # Keep a user-named cluster even when it loses its last face here (only
        # remove unnamed clusters); deleting it would silently discard the name.
        try:
            if _person_entity_is_named(person):
                person['faceIds'] = json.dumps([])
                person_table_client.upsert_entity(person)
            else:
                person_table_client.delete_entity(partition_key=user_id, row_key=person_id)
            _remove_person_member(person_id, face_id)
        except Exception:
            return
        _resync_person_rule_albums(user_id, person_id)
        return
    person['faceIds'] = json.dumps(face_ids)
    try:
        person_table_client.upsert_entity(person)
        _remove_person_member(person_id, face_id)
        _update_person_rep_embedding(user_id, person_id)
    except Exception:
        return
    # Covers every caller of this primitive (confirm_face, the suggested-
    # faces accept route, recluster/propagation's old-owner cleanup) -- not
    # just the paths that happen to also call _remove_face_from_other_people.
    _resync_person_rule_albums(user_id, person_id)


def _remove_face_from_person_with_retry(
    user_id: str, person_id: str, face_id: str, *, max_attempts: int = 5,
) -> Optional[str]:
    """Removes face_id from one person's faceIds, re-reading fresh state on
    every attempt -- an etag conflict means another thread/replica just
    changed this same person, so which branch (update / keep-empty-named /
    delete) applies may have changed too, not just the faceIds list.
    Returns 'updated', 'kept_empty', 'deleted', or None if nothing needed
    to change (face_id was already gone by the time this ran)."""
    if person_table_client is None:
        return None
    for _ in range(max_attempts):
        try:
            person = person_table_client.get_entity(partition_key=user_id, row_key=person_id)
        except Exception:
            return None
        try:
            face_ids = json.loads(person.get('faceIds', '[]') or '[]')
        except Exception:
            face_ids = []
        if face_id not in face_ids:
            return None
        next_face_ids = [fid for fid in face_ids if fid != face_id]
        etag = person.metadata['etag']
        try:
            if next_face_ids:
                person['faceIds'] = json.dumps(next_face_ids)
                person_table_client.update_entity(person, etag=etag, match_condition=MatchConditions.IfNotModified)
                _remove_person_member(person_id, face_id)
                return 'updated'
            if _person_entity_is_named(person):
                # Preserve a user-named cluster that loses its last face to this
                # reassignment; keep it empty rather than silently deleting it.
                person['faceIds'] = json.dumps([])
                person_table_client.update_entity(person, etag=etag, match_condition=MatchConditions.IfNotModified)
                _remove_person_member(person_id, face_id)
                return 'kept_empty'
            person_table_client.delete_entity(partition_key=user_id, row_key=person_id, etag=etag, match_condition=MatchConditions.IfNotModified)
            _remove_person_member(person_id, face_id)
            return 'deleted'
        except ResourceModifiedError:
            continue  # someone else wrote first -- re-read and retry
        except Exception:
            return None
    worker_logger.warning('person face-removal retries exhausted for %s/%s', user_id, person_id)
    return None


def _remove_face_from_other_people(
    user_id: str, face_id: str, keep_person_id: str, person_rows: Optional[List[Dict]] = None,
) -> Dict:
    if person_table_client is None or not face_id:
        return {'removed': 0, 'deletedPeople': 0, 'touchedPeople': []}
    # Was an always-live person_table_client.query_entities call, bypassing
    # _person_scan_cache entirely -- unlike the reads elsewhere in this file
    # that share that cache, this one re-scanned the full person partition on
    # every call regardless of TTL. _add_face_to_person's only caller
    # (_assign_faces_to_people_incrementally) only ever passes face_ids
    # already confirmed ownerless by _face_ids_awaiting_person_assignment, so
    # in the common case every row here has to be examined just to find
    # nothing to remove.
    #
    # person_rows: pass _assign_faces_to_people_incrementally's own
    # snapshot (captured once, before this message's writes) to use it
    # directly instead of this function re-reading _cached_person_rows_for_user
    # -- that shared cache gets invalidated by this same call's own
    # person/face-table writes, so on a message with more than one face,
    # every face after the first would otherwise force a fresh
    # full-partition rescan here. A face_id this message is processing is
    # never touched by another iteration of the same loop, so this
    # snapshot's staleness for that specific lookup is no different from
    # the TTL-window tolerance every other reader of this cache already
    # accepts -- the removal below still re-reads fresh state per-candidate
    # via _remove_face_from_person_with_retry before writing, so a stale
    # candidate list can only cost a wasted no-op retry, never a missed
    # removal it would have caught anyway. Falls back to the shared cache
    # when omitted, for any other caller.
    rows = person_rows if person_rows is not None else _cached_person_rows_for_user(user_id)

    removed = 0
    deleted_people = 0
    touched_people = []
    for row in rows:
        person_id = str(row.get('RowKey') or '')
        if not person_id or person_id == keep_person_id:
            continue
        try:
            face_ids = json.loads(row.get('faceIds', '[]') or '[]')
        except Exception:
            face_ids = []
        if face_id not in face_ids:
            continue
        # row is a possibly-stale snapshot from the query above -- the retry
        # helper re-reads fresh state (and re-checks face_id is still
        # present) before writing, so a race with another thread/replica
        # touching this same person is handled there, not here.
        outcome = _remove_face_from_person_with_retry(user_id, person_id, face_id)
        if outcome is None:
            continue
        removed += 1
        touched_people.append(person_id)
        if outcome == 'deleted':
            deleted_people += 1
        elif outcome == 'updated':
            _update_person_rep_embedding(user_id, person_id)
    if touched_people:
        _resync_person_rule_albums_for_many(user_id, touched_people)
    return {'removed': removed, 'deletedPeople': deleted_people, 'touchedPeople': touched_people}


OVERFLOW_ROW_FACES = 400


def _move_faces_to_overflow_rows(user_id: str, root_id: str, face_ids: List[str]) -> List[str]:
    """Give faces that belong to ``root_id`` (their rows name it) but cannot be listed on its full row to new
    overflow rows of its group: the rows list them, the face rows point at them and the membership rows follow.
    Rerunning after an interruption only touches faces still pointing at ``root_id``."""
    try:
        root = person_table_client.get_entity(partition_key=user_id, row_key=root_id)
    except Exception:
        return []
    name = str(root.get('name') or '')
    created: List[str] = []
    for start in range(0, len(face_ids), OVERFLOW_ROW_FACES):
        chunk = face_ids[start:start + OVERFLOW_ROW_FACES]
        try:
            embedding = _face_embedding_from_entity(face_table_client.get_entity(partition_key=user_id, row_key=chunk[0]))
        except Exception:
            embedding = []
        shard_id = _create_person_entity(user_id, chunk, embedding, name=name)   # lists the faces, syncs members
        person_table_client.upsert_entity({'PartitionKey': user_id, 'RowKey': shard_id, 'groupId': root_id}, mode='merge')
        _set_group_pointer(user_id, root_id, add=[shard_id])
        _batch_upsert_entities(face_table_client, [{'PartitionKey': user_id, 'RowKey': fid, 'personId': shard_id}
                                                   for fid in chunk])
        for fid in chunk:
            _remove_person_member(root_id, fid)
        created.append(shard_id)
    _invalidate_people_scan_cache(user_id)
    return created


def _owner_row_for_new_face(user_id: str, person_id: str, face_id: str) -> str:
    """The row that should hold ``face_id`` when the user puts it in ``person_id``: the person's own row while
    its membership list has room, else a row of the same group with room, else a new overflow row (tagged with
    the group, named like it). Callers add the face to, and point the face at, the returned row."""
    from faiss_assignment import FaissAssigner
    try:
        person = person_table_client.get_entity(partition_key=user_id, row_key=person_id)
    except Exception:
        return person_id
    root = str(person.get('groupId') or person_id)
    rows = []
    for row_id in _person_group_ids(user_id, root):
        try:
            rows.append(dict(person if row_id == person_id else
                             person_table_client.get_entity(partition_key=user_id, row_key=row_id)))
        except Exception:
            continue
    for row in rows:
        try:
            if face_id in json.loads(row.get('faceIds', '[]') or '[]'):
                return str(row['RowKey'])
        except Exception:
            continue
    for row in rows:
        if FaissAssigner._membership_fits(row, face_id):
            return str(row['RowKey'])
    face = {}
    try:
        face = face_table_client.get_entity(partition_key=user_id, row_key=face_id)
    except Exception:
        pass
    root_row = next((row for row in rows if str(row['RowKey']) == root), person)
    shard_id = _create_person_entity(user_id, [], _face_embedding_from_entity(face), name=str(root_row.get('name') or ''))
    person_table_client.upsert_entity({'PartitionKey': user_id, 'RowKey': shard_id, 'groupId': root}, mode='merge')
    _set_group_pointer(user_id, root, add=[shard_id])
    _invalidate_people_scan_cache(user_id)
    return shard_id


def _add_face_to_person(
    user_id: str,
    person_id: str,
    face_id: str,
    face_ent: Optional[Dict] = None,
    *,
    face_summary: Optional[Dict[str, Dict]] = None,
    person_rows: Optional[List[Dict]] = None,
) -> bool:
    """Returns whether the person's faceIds actually changed AND its
    repEmbedding was refreshed as a result -- callers that need a refreshed
    rep embedding (e.g. _assign_faces_to_people_incrementally) use this to
    avoid a redundant second _update_person_rep_embedding call for a person
    this function already just refreshed.

    face_ent: pass the caller's already-fetched face row to skip this
    function's own point-read -- _assign_faces_to_people_incrementally's
    hot loop already has it from matching this face in the first place.
    Falls back to fetching it itself when omitted, for any other caller.

    face_summary/person_rows: forwarded as-is to
    _compute_rep_embedding_for_face_ids/_remove_face_from_other_people --
    see their own docstrings for why a hot-loop caller should pass its own
    local snapshots here instead of leaving these as None."""
    if person_table_client is None or not person_id or not face_id:
        return False
    if face_ent is None and face_table_client is not None:
        try:
            face_ent = face_table_client.get_entity(partition_key=user_id, row_key=face_id)
        except Exception:
            face_ent = None
    if face_ent is not None:
        if _face_is_rejected(face_ent) or (_face_is_suspicious(face_ent) and not _face_is_confirmed(face_ent)):
            return False
    _remove_face_from_other_people(user_id, face_id, person_id, person_rows)

    def _mutate(person: Dict) -> Optional[Dict]:
        try:
            face_ids = json.loads(person.get('faceIds', '[]') or '[]')
        except Exception:
            face_ids = []
        next_face_ids = _dedupe_face_ids_preserving_order([*face_ids, face_id])
        if next_face_ids == face_ids:
            return None
        person['faceIds'] = json.dumps(next_face_ids)
        # Set repEmbedding in this same read-modify-write instead of calling
        # _update_person_rep_embedding as a separate step right after --
        # that was a second full read-modify-write cycle on the exact same
        # row (its own get_entity + update_entity) for every matched-face
        # assignment, the dominant case once a library has any established
        # people at all.
        person['repEmbedding'] = json.dumps(
            _compute_rep_embedding_for_face_ids(user_id, next_face_ids, person_id, face_summary),
        )
        return person

    result = _update_person_entity_with_retry(user_id, person_id, _mutate)
    if result is not None:
        _add_person_member(user_id, person_id, face_id)
        # Covers every caller of this primitive, not just the
        # _assign_faces_to_people_incrementally dispatcher (which has its own
        # hook for the engines that don't route through here) -- confirm_face
        # and the suggested-faces accept route call this directly.
        _resync_person_rule_albums(user_id, person_id)
    return result is not None


def _remove_faces_for_filename(user_id: str, filename: str) -> None:
    if face_table_client is None:
        return
    # Share the strict, leased cascade so single-file cleanup cannot publish
    # a false zero after a failed scan/delete either.
    _batch_remove_faces_for_filenames(user_id, {filename})
    _rebuild_metadata_faces_for_filename(user_id, filename)



def _dedupe_face_ids_preserving_order(face_ids: List[str]) -> List[str]:
    return list(dict.fromkeys([str(face_id) for face_id in face_ids if face_id]))



def _prepare_existing_people_match(existing_people: Optional[List[Dict]], np=None) -> Dict[str, object]:
    if not existing_people:
        return {'face_to_person': {}, 'embedding_index': []}

    face_to_person: Dict[str, Dict[str, str]] = {}
    embedding_index = []
    for person in existing_people:
        person_id = str(person.get('personId') or '')
        if not person_id:
            continue
        name = str(person.get('name') or '')
        face_ids = person.get('faceIds') or []
        for face_id in face_ids:
            if face_id:
                face_to_person[str(face_id)] = {'personId': person_id, 'name': name}
        rep = person.get('repEmbedding') or []
        confirmed_count = int(person.get('confirmedFaceCount') or 0)
        entry = {
            'personId': person_id,
            'name': name,
            'repEmbedding': rep,
            'confirmedFaceCount': confirmed_count,
        }
        if np is not None:
            entry['_normalized_rep_embedding'] = _normalized_embedding(rep, np)
        embedding_index.append(entry)

    return {'face_to_person': face_to_person, 'embedding_index': embedding_index}


def _active_face_ids_for_person(user_id: str, person_id: str, face_ids: List[str]) -> List[str]:
    if not user_id or not person_id:
        return []
    # See _confirmed_face_count for why this uses the cached face summary
    # instead of a per-face_id get_entity() call.
    summary = _load_user_face_summary_by_id(user_id)
    active_face_ids = []
    for face_id in face_ids:
        face = summary.get(str(face_id))
        if face is None:
            continue
        if _face_is_owned_by_person(face, person_id) and not _face_is_rejected(face):
            active_face_ids.append(str(face_id))
    return active_face_ids


def _match_existing_person(
    cluster_face_ids: List[str],
    rep_embedding: List[float],
    match_index: Dict[str, object],
    np,
    *,
    threshold: float = PEOPLE_MATCH_THRESHOLD,
    margin: float = PEOPLE_MATCH_MARGIN,
    rep_norm=None,
) -> Tuple[Optional[str], str]:
    face_to_person = match_index.get('face_to_person', {})
    embedding_index = match_index.get('embedding_index', [])

    overlap_counts: Dict[str, int] = {}
    for face_id in cluster_face_ids:
        match = face_to_person.get(str(face_id))
        if not match:
            continue
        person_id = match.get('personId')
        if person_id:
            overlap_counts[person_id] = overlap_counts.get(person_id, 0) + 1

    if overlap_counts:
        ranked_candidates = sorted(overlap_counts.items(), key=lambda kv: kv[1], reverse=True)
        if rep_embedding:
            if rep_norm is None:
                rep_norm = _normalized_embedding(rep_embedding, np)
            for person_id, _count in ranked_candidates:
                for entry in embedding_index:
                    if entry.get('personId') != person_id:
                        continue
                    score = _embedding_similarity_between_normalized(rep_norm, _normalized_embedding_for_entry(entry, np), np)
                    if score is not None and score >= PEOPLE_MATCH_THRESHOLD:
                        return person_id, str(entry.get('name') or '')
                    break
            # No overlap candidate passed the similarity check; fall through to the
            # normal embedding matching path instead of forcing a stale merge.
        else:
            return None, ''

    if not rep_embedding or not embedding_index:
        return None, ''

    if rep_norm is None:
        rep_norm = _normalized_embedding(rep_embedding, np)
    best_score = None
    second_best_score = None
    best_person = None
    for entry in embedding_index:
        score = _supported_person_match_score_from_normalized(rep_norm, entry, np, allow_confirmed_bonus=False)
        if score is None:
            continue
        if best_score is None or score > best_score:
            second_best_score = best_score
            best_score = score
            best_person = entry
        elif second_best_score is None or score > second_best_score:
            second_best_score = score

    if (
        best_person
        and best_score is not None
        and best_score >= threshold
        and (second_best_score is None or (best_score - second_best_score) >= margin)
    ):
        return str(best_person.get('personId') or ''), str(best_person.get('name') or '')

    return None, ''


def _live_faiss_metadata_update(user_id: str, filename: str) -> None:
    """Bounded, fresh per-photo projection; never scan all people/faces."""
    concurrency = int(os.getenv('PEOPLE_FAISS_IO_CONCURRENCY', '4'))
    if not 1 <= concurrency <= 16:
        raise ValueError('PEOPLE_FAISS_IO_CONCURRENCY must be between 1 and 16')
    started = time.monotonic()
    ids = get_face_ids_for_filename(user_id, filename)
    lookup_finished = time.monotonic()
    path = 'filename_query' if ids is None else 'indexed_point_reads'
    face_retrieval_started = time.monotonic()

    def read_face(face_id):
        try:
            row = face_table_client.get_entity(partition_key=user_id, row_key=face_id)
        except ResourceNotFoundError:
            return None
        if row.get('filename') != filename:
            raise ValueError('Filename index references another photo')
        return row

    def read_person(pid):
        try:
            person = person_table_client.get_entity(partition_key=user_id, row_key=pid)
        except ResourceNotFoundError:
            return pid, False
        return pid, bool(person.get('name') and not _is_unnamed_name(person['name']))

    with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix='faiss-metadata') as pool:
        if ids is None:
            rows = face_table_client.query_entities(
                f"PartitionKey eq '{_escape_odata(user_id)}' and filename eq '{_escape_odata(filename)}'")
        else:
            rows = _bounded_io_map(pool, read_face, dict.fromkeys(ids))
        # Future completion order is nondeterministic; retain the original
        # RowKey order for faces and first-face order for named people.
        rows = sorted((row for row in rows if row is not None and not _face_is_rejected(row)),
                      key=lambda row: row['RowKey'])
        faces_finished = time.monotonic()
        person_ids = list(dict.fromkeys(row['personId'] for row in rows if row.get('personId')))
        named = dict(_bounded_io_map(pool, read_person, person_ids))
        people_ids = [pid for pid in person_ids if named[pid]]
    people_finished = time.monotonic()
    if metadata_table_client is not None:
        _update_metadata_entity_fields(user_id, filename, {
            'faces': json.dumps([_face_payload_for_metadata(row['RowKey'], row) for row in rows]),
            'faceCount': len(rows), 'peopleIds': json.dumps(people_ids),
        })
    # Drop legacy/UI snapshots, without scheduling a giant representative build.
    # FAISS persists through the inner SourceTable proxy, retaining old/new
    # owners before writes. Replays also re-mark resulting owners here, so
    # completion retries deliver the durable scheduling signal again.
    import automatic_index_updates as automatic
    automatic.people_completion(user_id, person_ids)
    _person_scan_cache.invalidate(user_id)
    _face_summary_scan_cache.invalidate(user_id)
    _people_embedding_index_cache.invalidate(user_id)
    worker_logger.info('faiss metadata projection user=%s filename=%s faces=%d people=%d '
                       'concurrency=%d face_read_ms=%d person_read_ms=%d write_ms=%d total_ms=%d',
                       user_id, filename, len(rows), len(person_ids), concurrency,
                       int((faces_finished - started) * 1000),
                       int((people_finished - faces_finished) * 1000),
                       int((time.monotonic() - people_finished) * 1000),
                       int((time.monotonic() - started) * 1000))
    worker_logger.info('faiss metadata face retrieval user=%s filename=%s path=%s '
                       'lookup_ms=%d fallback_query_ms=%d face_point_reads_ms=%d lookup_ids=%d',
                       user_id, filename, path, int((lookup_finished - started) * 1000),
                       int((faces_finished - face_retrieval_started) * 1000) if ids is None else 0,
                       int((faces_finished - face_retrieval_started) * 1000) if ids is not None else 0,
                       len(ids) if ids is not None else -1)


def _get_live_faiss_assigner():
    global _live_faiss_assigner, _live_faiss_clients
    from faiss_assignment import AssignmentConfig, FaissAssigner
    from clustering_index import IndexConfig
    from clustering_lease import BlobLibraryLeaseFactory
    if blob_service_client is None:
        raise RuntimeError('FAISS assignment requires Blob Storage for library ownership')
    clients = (face_table_client, person_table_client, face_embeddings_table_client,
               person_members_table_client, blob_service_client)
    if _live_faiss_assigner is None or _live_faiss_clients != clients:
        if _live_faiss_assigner is not None:
            _live_faiss_assigner.invalidate()
        def raw(client):
            return client._table_client if isinstance(client, _InvalidatingTableClient) else client
        _live_faiss_assigner = FaissAssigner(
            face_table=raw(face_table_client), person_table=raw(person_table_client),
            embedding_table=raw(face_embeddings_table_client),
            member_table=raw(person_members_table_client),
            metadata_callback=_live_faiss_metadata_update,
            clusterable=_face_is_clusterable, eligible=_face_embedding_allowed_for_clustering,
            tier=_face_alignment_tier, version=_face_embedding_version,
            lease=BlobLibraryLeaseFactory(blob_service_client, BLOB_PEOPLE_EMBEDDING_INDEX_CONTAINER),
            config=AssignmentConfig(
                threshold=PEOPLE_CLUSTER_ASSIGN_THRESHOLD, margin=PEOPLE_CLUSTER_ASSIGN_MARGIN,
                certain=PEOPLE_CLUSTER_ASSIGN_CERTAIN,
                candidates=int(os.getenv('PEOPLE_FAISS_CANDIDATES', '64')),
                nprobe=int(os.getenv('PEOPLE_FAISS_NPROBE', '64')),
                delta_limit=int(os.getenv('PEOPLE_FAISS_DELTA_LIMIT', '10000')),
                threads=int(os.getenv('PEOPLE_FAISS_THREADS', '2')),
                cold_stream_embeddings=True,
                cold_readahead=os.getenv('PEOPLE_FAISS_COLD_READAHEAD_ENABLED', 'true').strip().lower() in ('true', '1', 'yes'),
                io_concurrency=int(os.getenv('PEOPLE_FAISS_IO_CONCURRENCY', '4')),
                coalesce_writes=os.getenv('PEOPLE_FAISS_COALESCE_WRITES', 'false').strip().lower() in ('true', '1', 'yes'),
                work_dir=os.getenv('PEOPLE_FAISS_WORK_DIR') or None,
                checkpoint_dir=os.getenv('PEOPLE_FAISS_CHECKPOINT_DIR') or None,
                checkpoint_interval_seconds=float(os.getenv('PEOPLE_FAISS_CHECKPOINT_INTERVAL_SECONDS', '1800')),
                index_config=IndexConfig(memory_budget_bytes=int(
                    os.getenv('PEOPLE_FAISS_MEMORY_BUDGET_BYTES', str(2 * 1024 ** 3)))),
            ),
        )
        _live_faiss_clients = clients
    return _live_faiss_assigner


def _assign_faces_to_people_incrementally(user_id: str, filename: str, face_ids: List[str]) -> Tuple[Dict[str, str], set]:
    if PEOPLE_ASSIGNMENT_ENGINE == 'faiss':
        if not face_ids:
            return {}, set()
        assignments, created = _get_live_faiss_assigner().assign(user_id, filename, face_ids)
    else:
        assignments, created = _assign_faces_to_people_incrementally_legacy(user_id, filename, face_ids)
    if assignments:
        _resync_person_rule_albums_for_many(user_id, set(assignments.values()))
    return assignments, created


def _assign_faces_to_people_incrementally_legacy(user_id: str, filename: str, face_ids: List[str]) -> Tuple[Dict[str, str], set]:
    if not face_ids or face_table_client is None or person_table_client is None:
        return {}, set()
    try:
        import numpy as np
    except Exception:
        return {}, set()

    session_embedding_index = [dict(entry) for entry in _load_people_embedding_index(user_id)]
    # Local, mutable snapshot of the face-summary cache for this call's
    # duration -- patched in place as faces get assigned below and flushed
    # back via _face_summary_scan_cache.set() once at the end, the same
    # shape session_embedding_index/_people_embedding_index_cache already
    # use. Reading through _load_user_face_summary_by_id again inside the
    # loop (instead of keeping this local copy) wouldn't actually avoid a
    # rescan: the person-table writes below (_create_person_entity/
    # _add_face_to_person) invalidate this same cache via the shared
    # _invalidate_people_scan_cache, moments before this loop's own face
    # write would otherwise re-read it. Keeping one local copy and writing
    # it back once sidesteps that regardless of how many times the shared
    # cache was invalidated out from under it in between.
    face_summary = _load_user_face_summary_by_id(user_id)
    # Keyed view of the same entries session_embedding_index holds, so the
    # people_to_refresh loop below can patch a person's repEmbedding back
    # into its entry in O(1) instead of re-scanning the list. Entries are the
    # same dict objects in both structures, so mutating via this map mutates
    # what _best_two_person_matches sees too.
    index_by_person_id = {
        str(entry.get('personId') or ''): entry for entry in session_embedding_index
    }

    # Reverse index: face_id -> (person_id, raw person row), built from every
    # person's RAW faceIds list -- not just the cross-verified "active" faces
    # session_embedding_index exposes (_active_face_ids_for_person drops any
    # face whose OWN personId doesn't point back yet). Person-side and
    # face-side state are written as two separate, non-atomic calls below
    # (_create_person_entity/_add_face_to_person, then this loop's own
    # face_table_client.upsert_entity) -- Table Storage batch transactions
    # can't span two different tables, so true atomicity isn't available
    # here. If this process dies between those two writes (confirmed
    # happening repeatedly live 2026-10-01 on microsvcpoc-dev: a worker that
    # kept getting killed mid-message), the face never gets its personId
    # stamp, so it's still reported "awaiting assignment" on redelivery --
    # but the person row it was already claimed by is invisible to matching
    # (zero active faces), so without this, every redelivery created ANOTHER
    # new orphan person for the same face. This map lets the loop below
    # recognize "a person already claims this face, just finish the stamp"
    # instead of re-matching/re-creating. Confirmed live: 450k+ person rows
    # against ~100k faces on this account before this fix.
    # Kept as a local variable (not just iterated inline) so it can be
    # threaded into _add_face_to_person -> _remove_face_from_other_people
    # below instead of that helper re-reading _cached_person_rows_for_user
    # itself -- see that function's docstring for why.
    person_rows = _cached_person_rows_for_user(user_id)
    face_already_claimed_by: Dict[str, Tuple[str, Dict]] = {}
    for row in person_rows:
        claimant_id = str(row.get('RowKey') or '')
        if not claimant_id:
            continue
        try:
            claimed_face_ids = json.loads(row.get('faceIds', '[]') or '[]')
        except Exception:
            claimed_face_ids = []
        for fid in claimed_face_ids:
            face_already_claimed_by.setdefault(str(fid), (claimant_id, row))

    assignments: Dict[str, str] = {}
    created_person_ids: set = set()
    people_to_refresh = set()
    next_unnamed_person_name = _make_unnamed_person_name_allocator(user_id, person_rows)

    for face_id in face_ids:
        try:
            face_ent = face_table_client.get_entity(partition_key=user_id, row_key=face_id)
        except ResourceNotFoundError:
            continue
        if not _face_is_clusterable(face_ent):
            continue
        if not _face_embedding_allowed_for_clustering(face_ent):
            continue
        _ensure_face_embedding_present(user_id, face_id, face_ent)
        emb = _face_embedding_from_entity(face_ent)
        if not emb:
            continue
        face_norm = _normalized_embedding(emb, np)

        # Whether _add_face_to_person already ran _update_person_rep_embedding
        # for this person as part of this same write -- if so, the
        # people_to_refresh loop below must not redo it (that used to happen
        # unconditionally for every matched face: get person + get every one
        # of its face entities + upsert, all a second time for no new data).
        rep_already_refreshed = False
        claim = face_already_claimed_by.get(face_id)
        if claim is not None:
            # Self-heal: a prior attempt already recorded this face under an
            # existing person but crashed before stamping personId back onto
            # the face row below. Complete that missing half instead of
            # re-matching or creating a new person -- also skips the O(num
            # people) embedding comparison entirely, since where this face
            # belongs is already known.
            person_id, claimant_row = claim
            if person_id not in index_by_person_id:
                # This claimant has zero OTHER active faces (exactly why it
                # was invisible to matching) -- add it so the cache this
                # function hands back at the end reflects it correctly, and
                # so a second claimed face_id in this same batch matches it
                # too instead of each independently rebuilding the same fix.
                try:
                    claimant_rep = json.loads(claimant_row.get('repEmbedding', '[]') or '[]')
                except Exception:
                    claimant_rep = []
                new_entry = {
                    'personId': person_id,
                    'name': claimant_row.get('name', ''),
                    'faceIds': [face_id],
                    'repEmbedding': claimant_rep or emb,
                    '_normalized_rep_embedding': _normalized_embedding(claimant_rep or emb, np),
                    'confirmedFaceCount': 0,
                }
                session_embedding_index.append(new_entry)
                index_by_person_id[person_id] = new_entry
        else:
            best_score, second_best_score, best_person = _best_two_person_matches(
                face_norm, session_embedding_index, np,
            )

            person_id = ''
            if (
                best_person
                and best_score >= PEOPLE_CLUSTER_ASSIGN_THRESHOLD
                and (
                    (best_score - second_best_score) >= PEOPLE_CLUSTER_ASSIGN_MARGIN
                    or best_score >= PEOPLE_CLUSTER_ASSIGN_CERTAIN
                )
            ):
                person_id = str(best_person.get('personId') or '')
                rep_already_refreshed = _add_face_to_person(
                    user_id, person_id, face_id, face_ent, face_summary=face_summary, person_rows=person_rows,
                )
                if rep_already_refreshed:
                    best_person['faceIds'] = [*best_person.get('faceIds', []), face_id]
            else:
                name = next_unnamed_person_name()
                person_id = _create_person_entity(user_id, [face_id], emb, name=name)
                if person_id:
                    created_person_ids.add(person_id)
                new_entry = {
                    'personId': person_id,
                    'name': name,
                    'faceIds': [face_id],
                    'repEmbedding': emb,
                    '_normalized_rep_embedding': face_norm,
                    'confirmedFaceCount': 0,
                }
                session_embedding_index.append(new_entry)
                index_by_person_id[person_id] = new_entry

        if not person_id:
            continue
        face_ent['personId'] = person_id
        try:
            face_table_client.upsert_entity(face_ent)
            if not rep_already_refreshed:
                people_to_refresh.add(person_id)
            face_summary[str(face_id)] = {col: face_ent.get(col) for col in FACE_SUMMARY_COLUMNS}
        except Exception:
            _person_scan_cache.invalidate(user_id)
            _face_summary_scan_cache.invalidate(user_id)
            _people_embedding_index_cache.invalidate(user_id)
            raise
        assignments[face_id] = person_id

    for person_id in people_to_refresh:
        new_rep = _update_person_rep_embedding(user_id, person_id, face_summary)
        entry = index_by_person_id.get(person_id)
        if entry is not None and new_rep:
            entry['repEmbedding'] = new_rep
            entry['_normalized_rep_embedding'] = _normalized_embedding(new_rep, np)

    if assignments:
        # Pass the names already sitting in session_embedding_index instead
        # of letting _rebuild_metadata_faces_for_filename fall back to
        # _load_searchable_person_name_index -- that helper reads through
        # _person_scan_cache, which the person-table writes above (via
        # _add_face_to_person/_create_person_entity/_update_person_rep_embedding)
        # just invalidated for this user, so the fallback would otherwise
        # force yet another full person-partition scan this call already has
        # the answer to in memory.
        searchable_person_index = {
            str(pid): str(entry.get('name') or '')
            for pid, entry in index_by_person_id.items()
            if entry.get('name') and not _is_unnamed_name(str(entry.get('name') or ''))
        }
        _rebuild_metadata_faces_for_filename(
            user_id, filename, searchable_person_index=searchable_person_index, face_summary=face_summary,
        )

    # session_embedding_index now reflects every write this call just made
    # (new persons appended, matched persons' faceIds/repEmbedding patched
    # above) -- hand it straight back to the cache instead of leaving it
    # invalidated by the writes above. Without this, the very next
    # people_incremental_assign message for this user (typically seconds
    # away during a backfill/upload burst, well under
    # PEOPLE_SCAN_CACHE_TTL_SECONDS) would re-derive the exact same index
    # from scratch: a full person-partition scan, a full face-summary scan
    # for _confirmed_face_count, and renormalizing every person's embedding
    # -- all Table Storage round-trips this process already has the answer
    # to in memory.
    _people_embedding_index_cache.set(user_id, session_embedding_index)
    _face_summary_scan_cache.set(user_id, list(face_summary.values()))
    worker_logger.info(
        'incremental assign summary user=%s filename=%s total=%d assigned=%d matched_existing=%d '
        'created_new=%d skipped=%d',
        user_id, filename, len(face_ids), len(assignments),
        len(assignments) - len(created_person_ids), len(created_person_ids),
        len(face_ids) - len(assignments),
    )
    if assignments:
        # Cheap dirty-mark only (deduped by _manifest_already_marked_dirty) --
        # the durable blob's actual rebuild happens lazily on the next read
        # that finds it dirty, not synchronously here. See
        # touch_user_people_embedding_index_state's module docstring.
        touch_user_people_embedding_index_state(user_id)
    return assignments, created_person_ids


def _load_existing_people_for_matching(user_id: str) -> List[Dict]:
    if person_table_client is None:
        return []
    existing_rows = _cached_person_rows_for_user(user_id)

    existing_people = []
    for row in existing_rows:
        person_id = str(row.get('RowKey') or '')
        if not person_id:
            continue
        try:
            face_ids = json.loads(row.get('faceIds', '[]') or '[]')
        except Exception:
            face_ids = []
        active_face_ids = _active_face_ids_for_person(user_id, person_id, face_ids)
        if not active_face_ids:
            continue
        try:
            rep_embedding = json.loads(row.get('repEmbedding', '[]') or '[]')
        except Exception:
            rep_embedding = []
        existing_people.append({
            'personId': person_id,
            'name': row.get('name', ''),
            'faceIds': active_face_ids,
            'repEmbedding': rep_embedding,
            'confirmedFaceCount': _confirmed_face_count(user_id, active_face_ids, person_id),
        })
    return existing_people


def cluster_user_faces(
    user_id: str,
    eps: Optional[float] = None,
    min_samples: int = 2,
    *,
    preserve_people: Optional[List[Dict]] = None,
) -> Dict:
    if face_table_client is None or person_table_client is None:
        return {'created': [], 'clusters': {}}
    try:
        rows = list(face_table_client.query_entities(f"PartitionKey eq '{_escape_odata(user_id)}'"))
    except Exception:
        return {'created': [], 'clusters': {}}

    # Full-partition join with FACE_EMBEDDINGS_TABLE, mirroring
    # _build_user_vector_index_snapshot's photo-level embeddings_by_filename
    # join (storage_utils.py) -- one extra full scan, not a per-face
    # point-read (would be 99k+ round trips on this account). Only fills in
    # rows that don't already carry an inline embedding, so not-yet-migrated
    # old rows keep working unchanged.
    embeddings_by_face_id: Dict[str, List[float]] = {}
    if face_embeddings_table_client is not None:
        try:
            embeddings_by_face_id = {
                str(r.get('RowKey') or ''): json.loads(r.get('embedding', '[]') or '[]')
                for r in face_embeddings_table_client.query_entities(f"PartitionKey eq '{_escape_odata(user_id)}'")
            }
        except Exception:
            embeddings_by_face_id = {}

    # Faces that must never be re-clustered away from their current person:
    # confirmed / propagation-assigned (sticky), or any face already owned by a
    # user-named cluster. This is the upload path (people_cluster runs on every
    # new photo); without this guard DBSCAN re-pooled a named person's faces into
    # fresh unnamed clusters, then stale-membership repair emptied the named
    # person — the "named cluster gets cleaned up after upload" bug. Faces stay
    # glued to their person here; only genuinely free faces get (re)clustered,
    # mirroring the guard in _build_people_recluster_plan.
    #
    # Through the cached scan (and kept as a local variable, below) instead
    # of this function's own direct, uncached person_table_client.query_entities
    # call -- that bypassed _cached_person_rows_for_user entirely, so this
    # function paid for its own full person-partition scan here, ANOTHER
    # one moments later inside _load_existing_people_for_matching, and (once
    # per new-person-naming cluster) a third inside
    # _make_unnamed_person_name_allocator -- three redundant full scans of
    # the same data in one call. Warming the cache here first turns the
    # other two into cache hits.
    person_rows = _cached_person_rows_for_user(user_id)
    named_person_ids = {
        str(row.get('RowKey') or '')
        for row in person_rows
        if _person_entity_is_named(row)
    }

    embeddings = []
    face_ids = []
    filenames = []
    face_id_to_entity = {}  # Cache face data to avoid N+1 queries
    for row in rows:
        try:
            if not _face_is_clusterable(row):
                continue
            if not _face_embedding_allowed_for_clustering(row):
                continue
            owner_id = str(row.get('personId') or '')
            if owner_id and (_face_assignment_is_sticky(row) or owner_id in named_person_ids):
                continue
            if not row.get('embedding'):
                fallback_emb = embeddings_by_face_id.get(str(row.get('RowKey') or ''))
                if fallback_emb:
                    row['embedding'] = json.dumps(fallback_emb)
            emb = _face_embedding_from_entity(row)
            if not emb:
                continue
            embeddings.append(emb)
            face_id = row['RowKey']
            face_ids.append(face_id)
            filenames.append(row.get('filename'))
            face_id_to_entity[face_id] = row  # Store for later use
        except Exception:
            continue

    if not embeddings:
        return {'created': [], 'clusters': {}}

    try:
        import numpy as np
        from sklearn.cluster import DBSCAN
    except Exception:
        return {'created': [], 'clusters': {}}

    effective_eps, effective_min_samples = _resolve_people_cluster_job_params(eps, min_samples)
    target_embedding_dim = max(len(emb) for emb in embeddings)
    X = np.asarray([
        _align_embedding_dimension(emb, target_embedding_dim)
        for emb in embeddings
    ], dtype=_embedding_precision_dtype(np))
    norms = np.linalg.norm(X, axis=1, keepdims=True) + 1e-12
    Xn = X / norms
    # metric='euclidean' directly on the normalized embeddings instead of
    # metric='precomputed' against a dense NxN cosine-distance matrix -- at
    # this account's scale (tens of thousands of not-yet-clustered faces
    # during a backfill), that matrix would be tens of gigabytes and OOM the
    # worker outright rather than just run slowly. See
    # _cosine_eps_to_euclidean's docstring for why this is an exact
    # reparameterization, not an approximation.
    clustering = DBSCAN(
        eps=_cosine_eps_to_euclidean(effective_eps, np), min_samples=effective_min_samples, metric='euclidean',
    ).fit(Xn)
    labels = clustering.labels_

    clusters: Dict[int, List[int]] = {}
    next_noise_label = int(np.max(labels)) + 1
    for idx, label in enumerate(labels):
        if label == -1:
            clusters[next_noise_label] = [idx]
            next_noise_label += 1
        else:
            clusters.setdefault(int(label), []).append(idx)
    clusters = _refine_clusters_by_max_pair_distance(
        clusters,
        Xn,
        min(
            effective_eps,
            PEOPLE_CLUSTER_MAX_PAIR_DISTANCE,
            PEOPLE_CLUSTER_ABSOLUTE_MAX_PAIR_DISTANCE,
        ),
    )

    if preserve_people is None:
        preserve_people = _load_existing_people_for_matching(user_id)
    match_index = _prepare_existing_people_match(preserve_people, np)
    # Allocator created once, reused across every cluster below -- this
    # loop runs once per DBSCAN cluster (thousands at this account's scale,
    # see the person_entities_to_write comment below), and the two
    # _next_unnamed_person_name(user_id) call sites it replaces each did
    # their own full, uncached person-table scan on every single call. A
    # backfill producing hundreds of new unnamed clusters paid for hundreds
    # of redundant full-partition scans just to pick names. Passed the
    # same person_rows snapshot taken above instead of letting it do its
    # own fallback scan.
    next_unnamed_person_name = _make_unnamed_person_name_allocator(user_id, person_rows)
    preserved_face_ids_by_person: Dict[str, List[str]] = {}
    for person in preserve_people or []:
        person_id = str(person.get('personId') or '')
        if person_id:
            preserved_face_ids_by_person[person_id] = _dedupe_face_ids_preserving_order(person.get('faceIds') or [])
    created = []
    created_by_person_id: Dict[str, Dict[str, object]] = {}
    faces_to_update = []  # Batch updates instead of one-by-one
    metadata_updates: Dict[str, set] = {}  # filename -> person ids
    # Staged, not written yet -- _create_person_entity(_defer_into=...) below
    # stashes each cluster's person entity here instead of upserting inline.
    # 2026-09-04: this loop runs once per DBSCAN cluster (thousands, at this
    # account's ~15k-face scale) and used to call upsert_entity() inline on
    # every iteration -- one sequential network round-trip per cluster, the
    # dominant cost of a full recluster once _split_cluster_by_max_pair_distance's
    # O(n^3) hang (fixed the same day) was no longer masking it. Deduping by
    # person_id here also means a person touched by multiple clusters gets
    # written once with its final combined faceIds, not once per touch.
    person_entities_to_write: Dict[str, Dict] = {}

    for label, indices in clusters.items():
        cluster_face_ids = [face_ids[i] for i in indices]
        cluster_faces = []
        
        # Use cached face data instead of calling get_entity() again (eliminates N+1 queries)
        for i in indices:
            face_id = face_ids[i]
            if face_id in face_id_to_entity:
                cluster_faces.append(face_id_to_entity[face_id])
        
        if cluster_faces:
            rep = _compute_rep_embedding(cluster_faces, np)
        else:
            cluster_embs = X[indices]
            rep = np.mean(cluster_embs, axis=0).tolist()
        rep_norm = _normalized_embedding(rep, np)
        matched_id, matched_name = _match_existing_person(
            cluster_face_ids,
            rep,
            match_index,
            np,
            threshold=PEOPLE_MATCH_THRESHOLD,
            margin=PEOPLE_MATCH_MARGIN,
            rep_norm=rep_norm,
        )
        if not matched_name:
            matched_name = next_unnamed_person_name()

        person_id = matched_id or str(uuid.uuid4())
        existing_created = created_by_person_id.get(person_id)
        if existing_created:
            existing_face_ids = existing_created['faceIds']
            existing_rep = existing_created.get('repEmbedding') or []
            split_from_existing = False
            cross_score = _embedding_similarity(existing_rep, rep, np)
            if cross_score is not None and cross_score < PEOPLE_MATCH_THRESHOLD:
                person_id = str(uuid.uuid4())
                matched_id = None
                matched_name = next_unnamed_person_name()
                existing_created = None
                existing_face_ids = []
                split_from_existing = True
            combined_face_ids = list(dict.fromkeys([*existing_face_ids, *cluster_face_ids]))
            combined_faces = [
                face_id_to_entity[face_id]
                for face_id in combined_face_ids
                if face_id in face_id_to_entity
            ]
            combined_rep = _compute_rep_embedding(combined_faces, np) if combined_faces else rep
            _create_person_entity(
                user_id,
                combined_face_ids,
                combined_rep,
                person_id=person_id,
                name=str((existing_created or {}).get('name') or matched_name),
                _defer_into=person_entities_to_write,
            )
            if existing_created is not None:
                existing_created['faceIds'] = combined_face_ids
                existing_created['repEmbedding'] = combined_rep
            elif split_from_existing:
                created_entry = {
                    'personId': person_id,
                    'faceIds': combined_face_ids,
                    'name': matched_name,
                    'repEmbedding': combined_rep,
                }
                created.append(created_entry)
                created_by_person_id[person_id] = created_entry
        else:
            existing_face_ids = preserved_face_ids_by_person.get(person_id, []) if matched_id else []
            combined_face_ids = list(dict.fromkeys([*existing_face_ids, *cluster_face_ids]))
            combined_faces = [
                face_id_to_entity[face_id]
                for face_id in combined_face_ids
                if face_id in face_id_to_entity
            ]
            combined_rep = _compute_rep_embedding(combined_faces, np) if combined_faces else rep
            person_id = _create_person_entity(
                user_id,
                combined_face_ids,
                combined_rep,
                person_id=person_id,
                name=matched_name,
                _defer_into=person_entities_to_write,
            )
            created_entry = {
                'personId': person_id,
                'faceIds': combined_face_ids,
                'name': matched_name,
                'repEmbedding': combined_rep,
            }
            created.append(created_entry)
            created_by_person_id[person_id] = created_entry

        # Queue face updates for batch operation
        for i in indices:
            face_id = face_ids[i]
            if face_id in face_id_to_entity:
                face_ent = face_id_to_entity[face_id]
                face_ent['personId'] = person_id
                faces_to_update.append(face_ent)

            # Queue metadata updates
            if filenames[i]:
                filename = filenames[i]
                if filename not in metadata_updates:
                    metadata_updates[filename] = set()
                metadata_updates[filename].add(person_id)

    # Flush every cluster's staged person entity now, deduped by person_id,
    # in real Table Storage transactional batches instead of the sequential
    # upsert-per-cluster this used to be.
    _batch_upsert_entities(person_table_client, person_entities_to_write.values())

    # Batch update faces -- was a sequential upsert-per-face loop despite the
    # comment; see _batch_upsert_entities for why this is now a real batch.
    _batch_upsert_entities(face_table_client, faces_to_update)

    candidate_face_ids = set(face_ids)
    assigned_face_ids = {str(face_ent.get('RowKey') or '') for face_ent in faces_to_update if face_ent.get('RowKey')}
    if assigned_face_ids != candidate_face_ids:
        return {
            'error': 'invalid clustering result: incomplete face assignment',
            'candidateFaces': len(face_ids),
            'assignedFaces': len(assigned_face_ids),
            'missingFaceIds': sorted(candidate_face_ids - assigned_face_ids)[:50],
            'unexpectedFaceIds': sorted(assigned_face_ids - candidate_face_ids)[:50],
        }

    # Batch update metadata -- was a sequential upsert-per-photo loop despite
    # the comment (same class of bug as the two loops above: fine at a
    # handful of touched photos, thousands of sequential round-trips once a
    # full recluster touches most of a ~15k-face library).
    if metadata_updates:
        try:
            query = f"PartitionKey eq '{_escape_odata(user_id)}'"
            metadata_rows = list(metadata_table_client.query_entities(query))
            metadata_entities_to_update = []
            for metadata in metadata_rows:
                if metadata.get('RowKey') in metadata_updates:
                    people_ids = parse_json_list(metadata.get('peopleIds', '[]'))
                    for person_id in metadata_updates[metadata.get('RowKey')]:
                        if person_id not in people_ids:
                            people_ids.append(person_id)
                    metadata['peopleIds'] = json.dumps(people_ids)
                    metadata_entities_to_update.append(metadata)
            _batch_upsert_entities(metadata_table_client, metadata_entities_to_update)
        except Exception:
            pass

    return {'created': created, 'clusters': {str(k): [face_ids[i] for i in v] for k, v in clusters.items()}}


def _assign_unclustered_faces(user_id: str) -> Dict:
    if not _people_features_available():
        return {'error': 'People features not configured'}
    if clustering_queue_client is None:
        try:
            rows = list(face_table_client.query_entities(f"PartitionKey eq '{_escape_odata(user_id)}'"))
        except Exception:
            rows = []
        candidates_by_filename: Dict[str, List[str]] = {}
        for row in rows:
            face_id = str(row.get('RowKey') or '')
            filename = str(row.get('filename') or '')
            if not face_id or not filename:
                continue
            if row.get('personId'):
                continue
            if not _face_is_clusterable(row):
                continue
            if not _face_embedding_allowed_for_clustering(row):
                continue
            if not _face_embedding_from_entity(row):
                continue
            candidates_by_filename.setdefault(filename, []).append(face_id)

        # Track newly-created person ids as they're created instead of diffing two
        # full person-table scans (before/after) -- each of those was a full
        # partition scan paid just to compute a count.
        assignments: Dict[str, str] = {}
        created_person_ids: set = set()
        for filename, face_ids in candidates_by_filename.items():
            filename_assignments, filename_created = _assign_faces_to_people_incrementally(user_id, filename, face_ids)
            assignments.update(filename_assignments)
            created_person_ids.update(filename_created)

        return {
            'success': True,
            'queued': False,
            'candidateFaces': sum(len(face_ids) for face_ids in candidates_by_filename.values()),
            'assignedFaces': len(assignments),
            'createdPeople': len(created_person_ids),
        }
    queued = _enqueue_clustering_job(
        user_id,
        force=True,
        job_type='people_recluster',
        allow_reassign_confirmed=False,
    )
    return {
        'success': queued.get('status') == 'queued',
        'queued': queued.get('status') == 'queued',
        'jobId': queued.get('jobId'),
        'status': queued.get('status'),
    }


def _serialize_table_row(row: Dict) -> Dict:
    return dict(row or {})


def _create_people_repair_snapshot(
    user_id: str,
    *,
    snapshot_prefix: str = 'recluster-snapshot',
    kind: str = 'recluster_snapshot',
) -> str:
    if merge_table_client is None:
        return ''
    snapshot_id = f"{snapshot_prefix}-{uuid.uuid4().hex}"
    try:
        people_rows = [_serialize_table_row(row) for row in person_table_client.query_entities(f"PartitionKey eq '{_escape_odata(user_id)}'")]
    except Exception:
        people_rows = []
    try:
        face_rows = [_serialize_table_row(row) for row in face_table_client.query_entities(f"PartitionKey eq '{_escape_odata(user_id)}'")]
    except Exception:
        face_rows = []
    try:
        metadata_rows = [
            {
                'PartitionKey': row.get('PartitionKey'),
                'RowKey': row.get('RowKey'),
                'peopleIds': row.get('peopleIds', '[]'),
            }
            for row in metadata_table_client.query_entities(f"PartitionKey eq '{_escape_odata(user_id)}'")
        ]
    except Exception:
        metadata_rows = []

    payload = json.dumps({
        'people': people_rows,
        'faces': face_rows,
        'metadata': metadata_rows,
    }, separators=(',', ':'))
    chunk_size = 24000
    chunks = [payload[i:i + chunk_size] for i in range(0, len(payload), chunk_size)] or ['']
    created_at = datetime.now(timezone.utc).isoformat()
    manifest = {
        'PartitionKey': user_id,
        'RowKey': snapshot_id,
        'kind': kind,
        'chunkCount': len(chunks),
        'createdAt': created_at,
    }
    merge_table_client.upsert_entity(manifest)
    for index, chunk in enumerate(chunks):
        merge_table_client.upsert_entity({
            'PartitionKey': user_id,
            'RowKey': f'{snapshot_id}:chunk:{index}',
            'kind': f'{kind}_chunk',
            'snapshotId': snapshot_id,
            'chunkIndex': index,
            'payload': chunk,
            'createdAt': created_at,
        })
    return snapshot_id



def _build_people_recluster_plan(user_id: str, *, allow_reassign_confirmed: bool = False) -> Dict:
    if face_table_client is None or person_table_client is None:
        return {'created': [], 'assignments': {}, 'people': {}}
    try:
        import numpy as np
        from sklearn.cluster import DBSCAN
    except Exception as exc:
        app.logger.exception('Clustering dependencies unavailable')
        return {'error': 'clustering unavailable'}

    try:
        rows = list(face_table_client.query_entities(f"PartitionKey eq '{_escape_odata(user_id)}'"))
    except Exception:
        rows = []
    # Same bulk join as cluster_user_faces -- one extra full scan of
    # FACE_EMBEDDINGS_TABLE instead of a per-face point-read, fills in rows
    # that don't already carry an inline embedding.
    embeddings_by_face_id: Dict[str, List[float]] = {}
    if face_embeddings_table_client is not None:
        try:
            embeddings_by_face_id = {
                str(r.get('RowKey') or ''): json.loads(r.get('embedding', '[]') or '[]')
                for r in face_embeddings_table_client.query_entities(f"PartitionKey eq '{_escape_odata(user_id)}'")
            }
        except Exception:
            embeddings_by_face_id = {}
    existing_rows = _cached_person_rows_for_user(user_id)

    existing_people = []
    existing_face_ids_by_person: Dict[str, List[str]] = {}
    # Track user-named clusters so a plain recluster never re-pools (and thus
    # never scatters/renames) them — naming is explicit user intent. The explicit
    # repair path (allow_reassign_confirmed) can still override this.
    named_person_ids: set = set()
    for row in existing_rows:
        try:
            face_ids = json.loads(row.get('faceIds', '[]') or '[]')
        except Exception:
            face_ids = []
        person_id = str(row.get('RowKey') or '')
        if person_id and _person_entity_is_named(row):
            named_person_ids.add(person_id)
        active_face_ids = _active_face_ids_for_person(user_id, person_id, face_ids)
        if not active_face_ids:
            continue
        try:
            rep_embedding = json.loads(row.get('repEmbedding', '[]') or '[]')
        except Exception:
            rep_embedding = []
        existing_face_ids_by_person[person_id] = list(active_face_ids)
        existing_people.append({
            'personId': person_id,
            'name': row.get('name', ''),
            'faceIds': active_face_ids,
            'repEmbedding': rep_embedding,
            'confirmedFaceCount': _confirmed_face_count(user_id, active_face_ids, person_id),
        })

    embeddings = []
    face_ids = []
    face_entities: Dict[str, Dict] = {}
    skipped_confirmed = 0
    expected_embedding_dim = 0
    skip_reasons = {'no_id_or_emb': 0, 'not_clusterable': 0, 'embedding_version': 0, 'dim_mismatch': 0, 'sticky': 0}
    embedding_versions_seen = set()
    for row in rows:
        face_id = str(row.get('RowKey') or '')
        if not row.get('embedding'):
            fallback_emb = embeddings_by_face_id.get(face_id)
            if fallback_emb:
                row['embedding'] = json.dumps(fallback_emb)
        emb = _face_embedding_from_entity(row)
        if not face_id or not emb:
            skip_reasons['no_id_or_emb'] += 1
            continue
        if not _face_is_clusterable(row):
            skip_reasons['not_clusterable'] += 1
            continue
        version = _face_embedding_version(row)
        embedding_versions_seen.add(version)
        if not _face_embedding_allowed_for_clustering(row):
            skip_reasons['embedding_version'] += 1
            continue
        if expected_embedding_dim == 0:
            expected_embedding_dim = len(emb)
        elif len(emb) != expected_embedding_dim:
            skip_reasons['dim_mismatch'] += 1
            continue
        owner_id = str(row.get('personId') or '')
        # Keep a face glued to its person when it is sticky (confirmed / propagation
        # assigned) OR belongs to a user-named cluster. Without the named-cluster
        # guard, reclustering re-pooled a named person's unconfirmed faces and
        # scattered them into fresh unnamed clusters — silently "un-merging" and
        # un-naming the person. The explicit repair path can still reassign.
        if owner_id and not allow_reassign_confirmed and (
            _face_assignment_is_sticky(row) or owner_id in named_person_ids
        ):
            skipped_confirmed += 1
            skip_reasons['sticky'] += 1
            continue
        embeddings.append(emb)
        face_ids.append(face_id)
        face_entities[face_id] = row

    if not embeddings:
        app.logger.warning('Recluster plan: no clusterable faces. Total rows: %d, skip_reasons: %s, skipped_confirmed: %d, embedding_versions: %s', len(rows), skip_reasons, skipped_confirmed, embedding_versions_seen)
        return {
            'created': [],
            'assignments': {},
            'people': {},
            'candidateFaces': 0,
            'skippedConfirmedFaces': skipped_confirmed,
            'debugSkipReasons': skip_reasons,
            'debugEmbeddingVersions': sorted(list(embedding_versions_seen)),
        }

    X = np.asarray(embeddings, dtype=_embedding_precision_dtype(np))
    Xn = X / (np.linalg.norm(X, axis=1, keepdims=True) + 1e-12)

    def _dbscan_pass(global_indices: List[int], eps: float, max_pair_distance: float) -> Dict[int, List[int]]:
        # Runs DBSCAN + max-pair-distance refinement on a SUBSET of faces
        # (one alignment tier), entirely in that subset's own local index
        # space, then maps the result back to indices into the shared
        # embeddings/face_ids arrays. Keeping each tier's distance matrix
        # separate is the whole point: a tier-appropriate eps only makes
        # sense if it's never applied to another tier's differently-scaled
        # distances (see PEOPLE_CLUSTER_EPS_2PT for the calibration this
        # protects).
        if not global_indices:
            return {}
        sub_Xn = Xn[global_indices]
        # metric='euclidean' directly on the normalized embeddings instead of
        # metric='precomputed' against a dense per-tier cosine-distance
        # matrix -- the 'landmark-5pt' tier alone can hold tens of thousands
        # of faces during a backfill (most faces land in one tier), where
        # that matrix would be tens of gigabytes. See
        # _cosine_eps_to_euclidean's docstring for the exact reparameterization.
        sub_labels = DBSCAN(eps=_cosine_eps_to_euclidean(eps, np), min_samples=2, metric='euclidean').fit(sub_Xn).labels_
        local_clusters: Dict[int, List[int]] = {}
        next_noise_label = int(np.max(sub_labels)) + 1 if len(sub_labels) else 0
        for local_idx, label in enumerate(sub_labels):
            if label == -1:
                local_clusters[next_noise_label] = [local_idx]
                next_noise_label += 1
            else:
                local_clusters.setdefault(int(label), []).append(local_idx)
        local_clusters = _refine_clusters_by_max_pair_distance(local_clusters, sub_Xn, max_pair_distance)
        return {label: [global_indices[li] for li in local_idxs] for label, local_idxs in local_clusters.items()}

    tier_indices: Dict[str, List[int]] = {tier: [] for tier in PEOPLE_CLUSTER_ALIGNMENT_TIERS}
    for idx, face_id in enumerate(face_ids):
        tier = _face_alignment_tier(face_entities[face_id])
        if tier in tier_indices:
            tier_indices[tier].append(idx)

    clusters: Dict[int, List[int]] = {}
    next_label = 0
    for tier_clusters in (
        _dbscan_pass(
            tier_indices['landmark-5pt'],
            PEOPLE_CLUSTER_EPS,
            min(PEOPLE_CLUSTER_EPS, PEOPLE_CLUSTER_MAX_PAIR_DISTANCE, PEOPLE_CLUSTER_ABSOLUTE_MAX_PAIR_DISTANCE),
        ),
        _dbscan_pass(tier_indices['landmark-2pt'], PEOPLE_CLUSTER_EPS_2PT, PEOPLE_CLUSTER_EPS_2PT),
        _dbscan_pass(tier_indices['landmark-5pt-mp'], PEOPLE_CLUSTER_EPS_MP, PEOPLE_CLUSTER_EPS_MP),
        _dbscan_pass(tier_indices['landmark-2pt-mp'], PEOPLE_CLUSTER_EPS_2PT_MP, PEOPLE_CLUSTER_EPS_2PT_MP),
    ):
        for _, global_idxs in tier_clusters.items():
            clusters[next_label] = global_idxs
            next_label += 1

    match_index = _prepare_existing_people_match(existing_people, np)
    planned_people: Dict[str, Dict] = {}
    assignments: Dict[str, str] = {}
    created = []
    next_unnamed_person_name = _make_unnamed_person_name_allocator(user_id)
    used_existing_person_ids: set = set()
    for _, indices in clusters.items():
        cluster_face_ids = [face_ids[i] for i in indices]
        cluster_faces = [face_entities[fid] for fid in cluster_face_ids if fid in face_entities]
        rep = _compute_rep_embedding(cluster_faces, np) if cluster_faces else np.mean(X[indices], axis=0).tolist()
        rep_norm = _normalized_embedding(rep, np)
        matched_id, matched_name = _match_existing_person(
            cluster_face_ids,
            rep,
            match_index,
            np,
            threshold=PEOPLE_MATCH_THRESHOLD,
            margin=PEOPLE_MATCH_MARGIN,
            rep_norm=rep_norm,
        )
        if matched_id:
            cluster_face_id_set = set(cluster_face_ids)
            existing_face_id_set = set(existing_face_ids_by_person.get(matched_id, []))
            if matched_id in used_existing_person_ids and not (cluster_face_id_set & existing_face_id_set):
                matched_id = None
                matched_name = ''
        if matched_id:
            used_existing_person_ids.add(matched_id)
        person_id = matched_id or str(uuid.uuid4())
        if not matched_name:
            matched_name = next_unnamed_person_name()

        existing_face_ids = planned_people.get(person_id, {}).get('faceIds') or existing_face_ids_by_person.get(person_id, [])
        existing_rep = planned_people.get(person_id, {}).get('repEmbedding')
        if existing_face_ids and existing_rep:
            cross_score = _embedding_similarity_between_normalized(_normalized_embedding(existing_rep, np), rep_norm, np)
            if cross_score is not None and cross_score < PEOPLE_MATCH_THRESHOLD:
                person_id = str(uuid.uuid4())
                matched_id = None
                matched_name = next_unnamed_person_name()
                existing_face_ids = []
        combined_face_ids = list(dict.fromkeys([*existing_face_ids, *cluster_face_ids]))
        combined_faces = [face_entities[fid] for fid in combined_face_ids if fid in face_entities]
        combined_rep = _compute_rep_embedding(combined_faces, np) if combined_faces else rep
        planned_people[person_id] = {
            'personId': person_id,
            'name': matched_name,
            'faceIds': combined_face_ids,
            'repEmbedding': combined_rep,
        }
        if not matched_id:
            created.append({'personId': person_id, 'faceIds': cluster_face_ids, 'name': matched_name})
        for face_id in cluster_face_ids:
            assignments[face_id] = person_id

    candidate_face_ids = set(face_ids)
    assigned_face_ids = set(assignments.keys())
    if assigned_face_ids != candidate_face_ids:
        return {
            'error': 'invalid plan: incomplete face assignment',
            'candidateFaces': len(face_ids),
            'assignedFaces': len(assignments),
            'missingFaceIds': sorted(candidate_face_ids - assigned_face_ids)[:50],
            'unexpectedFaceIds': sorted(assigned_face_ids - candidate_face_ids)[:50],
        }
    return {
        'created': created,
        'assignments': assignments,
        'people': planned_people,
        'candidateFaces': len(face_ids),
        'skippedConfirmedFaces': skipped_confirmed,
    }


def _apply_people_recluster_plan(user_id: str, plan: Dict) -> Dict:
    assignments = plan.get('assignments') or {}
    people = plan.get('people') or {}
    if not isinstance(assignments, dict) or not isinstance(people, dict):
        return {'processed': 0, 'failed': 1}

    processed = 0
    failed = 0
    touched_people = set()
    affected_files = set()
    for person_id, person_plan in people.items():
        face_ids = list(dict.fromkeys(person_plan.get('faceIds') or []))
        rep_embedding = person_plan.get('repEmbedding') or []
        name = str(person_plan.get('name') or '')
        try:
            existing = person_table_client.get_entity(partition_key=user_id, row_key=person_id)
            if not name:
                name = str(existing.get('name') or '')
            existing.update({
                'name': name,
                'faceIds': json.dumps(face_ids),
                'repEmbedding': json.dumps(rep_embedding),
            })
            person_table_client.upsert_entity(existing)
        except Exception:
            _create_person_entity(user_id, face_ids, rep_embedding, person_id=person_id, name=name)
        touched_people.add(person_id)

    for face_id, person_id in assignments.items():
        try:
            face_ent = face_table_client.get_entity(partition_key=user_id, row_key=face_id)
            if not _face_is_clusterable(face_ent):
                continue
            old_person_id = str(face_ent.get('personId') or '')
            filename = face_ent.get('filename')
            if old_person_id and old_person_id != person_id:
                _remove_face_from_person(user_id, old_person_id, face_id)
                if filename:
                    affected_files.add(filename)
            _remove_face_from_other_people(user_id, face_id, person_id)
            face_ent['personId'] = person_id
            face_table_client.upsert_entity(face_ent)
            if filename:
                affected_files.add(filename)
            touched_people.add(person_id)
            processed += 1
        except Exception:
            failed += 1

    try:
        current_people = list(person_table_client.query_entities(f"PartitionKey eq '{_escape_odata(user_id)}'"))
    except Exception:
        current_people = []
    planned_person_ids = set(people.keys())
    for person in current_people:
        person_id = str(person.get('RowKey') or '')
        if not person_id or person_id in planned_person_ids:
            continue
        try:
            face_ids = json.loads(person.get('faceIds', '[]') or '[]')
        except Exception:
            face_ids = []
        active_face_ids = []
        for face_id in face_ids:
            try:
                face_ent = face_table_client.get_entity(partition_key=user_id, row_key=str(face_id))
                if _face_is_owned_by_person(face_ent, person_id) and not _face_is_rejected(face_ent):
                    active_face_ids.append(str(face_id))
            except Exception:
                continue
        if active_face_ids:
            continue
        # Never delete a user-named cluster that transiently lost its faces to a
        # recluster reassignment — deleting it silently discards the user's name
        # (the "cluster lost its name after find-faces/refresh" bug). Keep it empty
        # like every other membership path does; only unnamed clusters are removed.
        if _person_entity_is_named(person):
            try:
                person['faceIds'] = json.dumps([])
                person_table_client.upsert_entity(person)
            except Exception:
                pass
            continue
        try:
            person_table_client.delete_entity(partition_key=user_id, row_key=person_id)
        except Exception:
            continue

    for person_id in touched_people:
        _update_person_rep_embedding(user_id, person_id)
    rebuild = _rebuild_metadata_faces_for_filenames(user_id, affected_files)
    _resync_person_rule_albums_for_many(user_id, touched_people)
    return {'processed': processed, 'failed': failed, 'rebuiltMetadataFiles': rebuild.get('updatedFiles', 0)}


def _face_duplicate_group_key(user_id: str, row: Dict) -> str:
    filename = str(row.get('filename') or '').strip()
    return _face_identity_key(user_id, filename, row)


def _choose_canonical_face_row(rows: List[Dict]) -> Dict:
    def score(row: Dict) -> Tuple[int, int, float, int]:
        deterministic = 1 if str(row.get('RowKey') or '').startswith('face-v1-') else 0
        confirmed = 1 if _coerce_bool(row.get('confirmedByUser', False)) else 0
        assigned = 1 if row.get('personId') else 0
        try:
            confidence = float(row.get('confidence', 0.0) or 0.0)
        except Exception:
            confidence = 0.0
        return (confirmed, assigned, confidence, deterministic)

    return sorted(rows, key=score, reverse=True)[0]


def _rebuild_metadata_faces_for_filename(
    user_id: str,
    filename: str,
    *,
    searchable_person_index: Optional[Dict[str, str]] = None,
    dry_run: bool = False,
    face_summary: Optional[Dict[str, Dict]] = None,
    strict: bool = False,
) -> Dict:
    if metadata_table_client is None or face_table_client is None:
        return {'updated': False, 'missingMetadata': True}
    try:
        metadata = metadata_table_client.get_entity(partition_key=user_id, row_key=filename)
    except Exception as error:
        if strict and not isinstance(error, ResourceNotFoundError):
            raise
        return {'updated': False, 'missingMetadata': True}
    if str(metadata.get('processing_state') or '').lower() == 'deleted':
        return {'updated': False, 'missingMetadata': True}
    # Was an uncached query_entities("PartitionKey eq user and filename eq X")
    # -- same bug class as _store_client_face_entities's (storage_utils.py)
    # and _face_ids_awaiting_person_assignment's, just never fixed here: no
    # secondary index on filename means Table Storage scans the whole
    # partition regardless. This is the hottest of the three -- called on
    # every people_incremental_assign message that produces an assignment
    # (see _assign_faces_to_people_incrementally's call below), the dominant
    # message type behind a 63k-deep clustering queue when this was found
    # live 2026-10-01 on microsvcpoc-dev, with a 99k-row face partition.
    # _load_user_face_summary_by_id is the same cached per-user face scan
    # those other two fixes use, filtered here in-memory by filename.
    #
    # face_summary: pass _assign_faces_to_people_incrementally's own local,
    # continuously-patched snapshot instead of letting this function
    # re-read the shared cache -- that cache was just invalidated by this
    # same call's own person/face-table writes (this function runs right
    # after the per-face loop, before that loop's own cache flush), so
    # every assignment-producing message -- not just multi-face ones --
    # would otherwise force a fresh full-partition rescan here. Falls back
    # to the shared cache when omitted, for any other caller.
    rows = None
    if face_summary is None:
        # This photo's faces come from the filename -> face-ids index (a point read plus a few face point
        # reads), not from the whole-library face summary: naming a cluster rebuilds one photo per face, and
        # scanning every face in the library once per photo was O(faces x photos).
        try:
            indexed_ids = get_face_ids_for_filename(user_id, filename)
        except Exception:
            if strict:
                raise
            indexed_ids = None
        if strict and indexed_ids is None:
            raise RuntimeError('Face filename lookup unavailable')
        if indexed_ids is not None:
            rows = []
            for face_id in indexed_ids:
                try:
                    rows.append(face_table_client.get_entity(partition_key=user_id, row_key=str(face_id)))
                except Exception as error:
                    if strict and not isinstance(error, ResourceNotFoundError):
                        raise
                    continue
    if rows is None:
        summary = face_summary if face_summary is not None else _load_user_face_summary_by_id(user_id)
        rows = [row for row in summary.values() if str(row.get('filename') or '') == filename]
    if searchable_person_index is None:
        searchable_person_index = _load_searchable_person_name_index(user_id)
    rows = sorted([row for row in rows if not _face_is_rejected(row)], key=lambda row: str(row.get('RowKey') or ''))
    faces_payload = [_face_payload_for_metadata(str(row.get('RowKey') or ''), row) for row in rows if row.get('RowKey')]
    people_ids = []
    group_roots = _person_group_roots(user_id)
    for row in rows:
        person_id = str(row.get('personId') or '').strip()
        if person_id and person_id in searchable_person_index:
            person_id = group_roots.get(person_id, person_id)     # a shard's face counts for its group
            if person_id not in people_ids:
                people_ids.append(person_id)
    try:
        before_people_ids = [str(pid) for pid in json.loads(metadata.get('peopleIds', '[]') or '[]')]
    except Exception:
        before_people_ids = []
    try:
        before_faces = json.loads(metadata.get('faces', '[]') or '[]')
    except Exception:
        before_faces = []
    before_face_count = int(metadata.get('faceCount', 0) or 0)
    after_people_json = json.dumps(people_ids)
    changed = (
        json.dumps(before_faces, sort_keys=True, separators=(',', ':')) != json.dumps(faces_payload, sort_keys=True, separators=(',', ':'))
        or before_face_count != len(faces_payload)
        or before_people_ids != people_ids
    )
    result = {
        'updated': bool(changed and not dry_run),
        'changed': changed,
        'missingMetadata': False,
        'filename': filename,
        'faceCountBefore': before_face_count,
        'faceCountAfter': len(faces_payload),
        'peopleIdsBefore': before_people_ids,
        'peopleIdsAfter': people_ids,
        'peopleIdsAdded': len([pid for pid in people_ids if pid not in before_people_ids]),
        'peopleIdsRemoved': len([pid for pid in before_people_ids if pid not in people_ids]),
        'stalePeopleIdsRemoved': len([pid for pid in before_people_ids if pid not in people_ids]),
    }
    if dry_run or not changed:
        return result
    try:
        written = _update_metadata_entity_fields(user_id, filename, {
            'faces': json.dumps(faces_payload),
            'faceCount': len(faces_payload),
            'peopleIds': after_people_json,
        }, initial_entity=metadata)
        if strict and written is None:
            raise RuntimeError('Photo membership update failed')
    except Exception:
        if strict:
            raise
        pass
    return result


def _rebuild_metadata_faces_for_filenames(
    user_id: str,
    filenames,
    *,
    searchable_person_index: Optional[Dict[str, str]] = None,
    dry_run: bool = False,
    strict: bool = False,
) -> Dict:
    if searchable_person_index is None:
        searchable_person_index = _load_searchable_person_name_index(user_id)
    unique_filenames = []
    seen = set()
    for filename in filenames or []:
        value = str(filename or '').strip()
        if value and value not in seen:
            unique_filenames.append(value)
            seen.add(value)
    results = _io_pool_map(
        lambda filename: _rebuild_metadata_faces_for_filename(
            user_id,
            filename,
            searchable_person_index=searchable_person_index,
            dry_run=dry_run,
            strict=strict,
        ),
        unique_filenames,
    )
    return {
        'affectedFiles': len(unique_filenames),
        'updatedFiles': sum(1 for result in results if result.get('updated')),
        'changedFiles': sum(1 for result in results if result.get('changed')),
        'missingMetadataFiles': sum(1 for result in results if result.get('missingMetadata')),
        'peopleIdsAdded': sum(int(result.get('peopleIdsAdded') or 0) for result in results),
        'peopleIdsRemoved': sum(int(result.get('peopleIdsRemoved') or 0) for result in results),
        'stalePeopleIdsRemoved': sum(int(result.get('stalePeopleIdsRemoved') or 0) for result in results),
        'files': results[:100],
    }


def _dedupe_duplicate_faces(user_id: str, *, dry_run: bool = True) -> Dict:
    if face_table_client is None or person_table_client is None:
        return {'success': False, 'error': 'People features not configured'}
    rows = list(face_table_client.query_entities(f"PartitionKey eq '{_escape_odata(user_id)}'"))
    if dry_run:
        return _dedupe_duplicate_face_rows(user_id, rows, dry_run=True)
    # The discovery scan is advisory only. Acquire leases, then rescan and
    # recompute groups from fresh rows before ANY canonical/shadow mutation.
    counts = {}
    for row in rows:
        if str(row.get('filename') or '').strip():
            key = _face_duplicate_group_key(user_id, row)
            counts[key] = counts.get(key, 0) + 1
    filenames = {str(row['filename']).strip() for row in rows
                 if str(row.get('filename') or '').strip()
                 and counts[_face_duplicate_group_key(user_id, row)] > 1}
    if not filenames:
        return _dedupe_duplicate_face_rows(user_id, rows, dry_run=False)
    with _face_filename_mutations(user_id, filenames) as generations:
        rows = _face_rows_under_mutation(user_id, generations)
        result = _dedupe_duplicate_face_rows(user_id, rows, dry_run=False, generations=generations)
        # Publish the entire surviving set, not just dedupe's adjustments.
        # This also establishes coverage for legacy/missing lookup rows.
        remaining = _face_rows_under_mutation(user_id, generations, select=FACE_SUMMARY_COLUMNS)
        ids_by_filename = {name: [] for name in generations}
        for row in remaining:
            ids_by_filename[str(row['filename'])].append(str(row['RowKey']))
        for filename, generation in generations.items():
            _renew_face_filename_write(user_id, filename, generation)
            _finish_face_filename_write(user_id, filename, generation, ids_by_filename[filename])
        return result


def _dedupe_duplicate_face_rows(user_id: str, rows: List[Dict], *, dry_run: bool,
                               generations=None) -> Dict:

    groups: Dict[str, List[Dict]] = {}
    for row in rows:
        filename = str(row.get('filename') or '').strip()
        if not filename:
            continue
        groups.setdefault(_face_duplicate_group_key(user_id, row), []).append(row)
    duplicate_groups = [group for group in groups.values() if len(group) > 1]

    impact_groups = []
    face_id_to_canonical: Dict[str, Tuple[str, str]] = {}
    affected_files = set()
    affected_people = set()
    duplicate_faces_to_delete = 0

    for group in duplicate_groups:
        canonical = _choose_canonical_face_row(group)
        filename = str(canonical.get('filename') or '').strip()
        canonical_id = _deterministic_face_id(user_id, filename, canonical)
        canonical_person_id = str(canonical.get('personId') or '').strip()
        for row in group:
            row_person_id = str(row.get('personId') or '').strip()
            if row_person_id:
                affected_people.add(row_person_id)
        if canonical_person_id:
            affected_people.add(canonical_person_id)
        if filename:
            affected_files.add(filename)
        ids = [str(row.get('RowKey') or '') for row in group if row.get('RowKey')]
        for face_id in ids:
            face_id_to_canonical[face_id] = (canonical_id, canonical_person_id)
            if face_id != canonical_id:
                duplicate_faces_to_delete += 1
        impact_groups.append({
            'filename': filename,
            'canonicalFaceId': canonical_id,
            'canonicalPersonId': canonical_person_id,
            'faceIds': ids,
            'deleteCount': len([face_id for face_id in ids if face_id != canonical_id]),
            'bbox': _normalize_face_bbox(canonical),
        })

    result = {
        'success': True,
        'dryRun': dry_run,
        'duplicateGroups': len(duplicate_groups),
        'duplicateFacesToDelete': duplicate_faces_to_delete,
        'affectedFiles': len(affected_files),
        'affectedPeople': len(affected_people),
        'groups': impact_groups[:100],
    }
    if dry_run or not duplicate_groups:
        return result

    snapshot_id = _create_people_repair_snapshot(
        user_id,
        snapshot_prefix='face-dedupe-snapshot',
        kind='face_dedupe_snapshot',
    )

    canonical_entities: Dict[str, Dict] = {}
    for group in duplicate_groups:
        canonical = _choose_canonical_face_row(group)
        filename = str(canonical.get('filename') or '').strip()
        canonical_id = _deterministic_face_id(user_id, filename, canonical)
        normalized = _normalize_face_bbox(canonical)
        max_confidence = 0.0
        confirmed = False
        canonical_person_id = str(canonical.get('personId') or '').strip()
        for row in group:
            confirmed = confirmed or _coerce_bool(row.get('confirmedByUser', False))
            try:
                max_confidence = max(max_confidence, float(row.get('confidence', 0.0) or 0.0))
            except Exception:
                pass
        entity = dict(canonical)
        entity.update({
            'PartitionKey': user_id,
            'RowKey': canonical_id,
            'filename': filename,
            'bbox': json.dumps({
                'left': normalized['left'],
                'top': normalized['top'],
                'width': normalized['width'],
                'height': normalized['height'],
            }),
            'imageWidth': normalized['imageWidth'],
            'imageHeight': normalized['imageHeight'],
            'confidence': max_confidence,
            'identityKey': _face_identity_key(user_id, filename, canonical),
            'identityVersion': 'face-v1',
        })
        if canonical_person_id:
            entity['personId'] = canonical_person_id
        else:
            entity.pop('personId', None)
        if confirmed:
            entity['confirmedByUser'] = True
        else:
            entity.pop('confirmedByUser', None)
        canonical_entities[canonical_id] = entity

    for entity in canonical_entities.values():
        _renew_face_filename_mutations(user_id, generations)
        filename = str(entity['filename'])
        _renew_face_filename_write(user_id, filename, generations[filename])
        face_table_client.upsert_entity(entity)

    people_rows = list(person_table_client.query_entities(f"PartitionKey eq '{_escape_odata(user_id)}'"))
    _renew_face_filename_mutations(user_id, generations)
    updated_people = 0
    for person in people_rows:
        person_id = str(person.get('RowKey') or '')
        try:
            face_ids = json.loads(person.get('faceIds', '[]') or '[]')
        except Exception:
            face_ids = []
        next_face_ids = []
        changed = False
        for face_id in face_ids:
            face_id = str(face_id)
            canonical_info = face_id_to_canonical.get(face_id)
            if not canonical_info:
                next_face_ids.append(face_id)
                continue
            canonical_id, canonical_person_id = canonical_info
            changed = True
            if canonical_person_id and person_id == canonical_person_id:
                next_face_ids.append(canonical_id)
        next_face_ids = _dedupe_face_ids_preserving_order(next_face_ids)
        if changed or next_face_ids != face_ids:
            person['faceIds'] = json.dumps(next_face_ids)
            _renew_face_filename_mutations(user_id, generations)
            person_table_client.upsert_entity(person)
            updated_people += 1
            affected_people.add(person_id)

    deleted_faces = 0
    # Source deletes happen after canonical/person writes. Failures remain
    # dirty and propagate; the caller publishes a fresh authoritative scan.
    for group in duplicate_groups:
        canonical = _choose_canonical_face_row(group)
        filename = str(canonical.get('filename') or '').strip()
        canonical_id = _deterministic_face_id(user_id, filename, canonical)
        for row in group:
            face_id = str(row.get('RowKey') or '')
            if not face_id or face_id == canonical_id:
                continue
            _renew_face_filename_mutations(user_id, generations)
            _renew_face_filename_write(user_id, filename, generations[filename])
            try:
                face_table_client.delete_entity(partition_key=user_id, row_key=face_id)
                deleted_faces += 1
            except ResourceNotFoundError:
                pass

    rebuild = _rebuild_metadata_faces_for_filenames(user_id, affected_files)
    for person_id in affected_people:
        _update_person_rep_embedding(user_id, person_id)

    result.update({
        'snapshotId': snapshot_id,
        'deletedFaces': deleted_faces,
        'updatedPeople': updated_people,
        'rebuiltMetadataFiles': rebuild.get('updatedFiles', 0),
    })
    return result


def _suppress_suspicious_faces(user_id: str, *, dry_run: bool = True) -> Dict:
    if face_table_client is None or person_table_client is None:
        return {'success': False, 'error': 'People features not configured'}
    try:
        # select= excludes 'embedding' -- this scan only feeds decision-making
        # (confidence/bbox/personId checks below); the actual write path
        # re-fetches a fresh full row per face before mutating+upserting it,
        # so this read is never the one that gets written back.
        rows = list(face_table_client.query_entities(f"PartitionKey eq '{_escape_odata(user_id)}'", select=FACE_SUMMARY_COLUMNS))
    except Exception:
        rows = []

    candidates = []
    affected_files = set()
    affected_people = set()
    singleton_clusters_to_delete = set()
    for row in rows:
        if _face_is_rejected(row) or _face_is_confirmed(row):
            continue
        try:
            confidence = float(row.get('confidence', 0.0) or 0.0)
        except Exception:
            confidence = 0.0
        if confidence >= SUSPICIOUS_FACE_CONFIDENCE:
            continue
        face_id = str(row.get('RowKey') or '')
        filename = str(row.get('filename') or '')
        person_id = str(row.get('personId') or '')
        delete_singleton = False
        if person_id:
            try:
                person = person_table_client.get_entity(partition_key=user_id, row_key=person_id)
                face_ids = json.loads(person.get('faceIds', '[]') or '[]')
                has_confirmed = _confirmed_face_count(user_id, face_ids, person_id) > 0
                delete_singleton = len(face_ids) == 1 and face_ids[0] == face_id and _is_unnamed_name(str(person.get('name') or '')) and not has_confirmed
            except Exception:
                delete_singleton = False
        if filename:
            affected_files.add(filename)
        if person_id:
            affected_people.add(person_id)
        if delete_singleton and person_id:
            singleton_clusters_to_delete.add(person_id)
        normalized = _normalize_face_bbox(row)
        reject_as_false_face = not _face_passes_auto_store_quality(row, confidence, normalized)
        candidates.append({
            'faceId': face_id,
            'filename': filename,
            'personId': person_id,
            'confidence': confidence,
            'deleteSingletonCluster': delete_singleton,
            'rejectAsFalseFace': reject_as_false_face,
        })

    false_positive_candidates = [item for item in candidates if item.get('rejectAsFalseFace')]
    result = {
        'success': True,
        'dryRun': dry_run,
        'threshold': SUSPICIOUS_FACE_CONFIDENCE,
        'autoRejectThreshold': FACE_MIN_STORE_CONFIDENCE,
        'candidateFaces': len(candidates),
        'falsePositiveCandidates': len(false_positive_candidates),
        'affectedFiles': len(affected_files),
        'affectedPeople': len(affected_people),
        'singletonClustersToDelete': len(singleton_clusters_to_delete),
        'faces': candidates[:100],
    }
    if dry_run or not candidates:
        return result

    snapshot_id = _create_people_repair_snapshot(
        user_id,
        snapshot_prefix='suspicious-face-snapshot',
        kind='suspicious_face_snapshot',
    )

    marked = 0
    unassigned = 0
    rejected_false_faces = 0
    deleted_people = 0
    for item in candidates:
        face_id = item['faceId']
        person_id = item.get('personId') or ''
        try:
            face = face_table_client.get_entity(partition_key=user_id, row_key=face_id)
        except Exception:
            continue
        reject_as_false_face = bool(item.get('rejectAsFalseFace'))
        if reject_as_false_face:
            face['reviewStatus'] = 'rejected'
            face['rejected'] = True
            face['rejectedReason'] = 'low_confidence_false_positive'
            face['rejectedAt'] = datetime.now(timezone.utc).isoformat()
            face.pop('suspiciousReason', None)
            face.pop('confirmedByUser', None)
            rejected_false_faces += 1
        else:
            face['reviewStatus'] = 'suspicious'
            face['suspiciousReason'] = 'low_confidence'
            face['rejected'] = False
        face.pop('personId', None)
        if person_id:
            try:
                person = person_table_client.get_entity(partition_key=user_id, row_key=person_id)
                face_ids = json.loads(person.get('faceIds', '[]') or '[]')
                next_face_ids = [fid for fid in face_ids if fid != face_id]
                if item.get('deleteSingletonCluster'):
                    person_table_client.delete_entity(partition_key=user_id, row_key=person_id)
                    _remove_person_member(person_id, face_id)
                    deleted_people += 1
                    unassigned += 1
                elif len(next_face_ids) != len(face_ids):
                    person['faceIds'] = json.dumps(next_face_ids)
                    person_table_client.upsert_entity(person)
                    _remove_person_member(person_id, face_id)
                    unassigned += 1
            except Exception:
                pass
        face_table_client.upsert_entity(face)
        marked += 1

    rebuild = _rebuild_metadata_faces_for_filenames(user_id, affected_files)
    for person_id in affected_people:
        if person_id not in singleton_clusters_to_delete:
            _update_person_rep_embedding(user_id, person_id)

    result.update({
        'snapshotId': snapshot_id,
        'markedSuspicious': marked,
        'unassignedFaces': unassigned,
        'rejectedFalseFaces': rejected_false_faces,
        'deletedPeople': deleted_people,
        'rebuiltMetadataFiles': rebuild.get('updatedFiles', 0),
    })
    return result


def _unblock_low_confidence_faces(user_id: str, *, dry_run: bool = True) -> Dict:
    """Un-reject faces that were previously rejected as low-confidence but now
    meet the current FACE_LOW_CONFIDENCE_REJECT_BELOW / FACE_MIN_STORE_CONFIDENCE
    thresholds. This is the counterpart to _suppress_suspicious_faces and is
    needed when the operator *lowers* the rejection threshold to accept more faces.
    """
    if face_table_client is None:
        return {'success': False, 'error': 'People features not configured'}
    try:
        rows = list(face_table_client.query_entities(
            f"PartitionKey eq '{_escape_odata(user_id)}'"
        ))
    except Exception:
        rows = []

    candidates = []
    affected_files: set = set()
    for row in rows:
        # Only consider faces that were auto-rejected for low confidence reasons.
        # Leave user-confirmed rejections alone.
        if not _face_is_rejected(row):
            continue
        rejected_reason = str(row.get('rejectedReason') or '').strip()
        review_status = str(row.get('reviewStatus') or '').strip().lower()
        # Only un-reject faces that were auto-suppressed for low confidence,
        # not faces the user manually rejected.
        if review_status == 'rejected' and rejected_reason not in (
            'low_confidence_false_positive', 'low_confidence', ''
        ):
            continue
        if _face_is_confirmed(row):
            continue
        try:
            confidence = float(row.get('confidence', 0.0) or 0.0)
        except Exception:
            confidence = 0.0
        # This face would now pass quality — it should be un-rejected.
        normalized = _normalize_face_bbox(row)
        if not _face_passes_auto_store_quality(row, confidence, normalized):
            continue
        face_id = str(row.get('RowKey') or '')
        filename = str(row.get('filename') or '')
        if filename:
            affected_files.add(filename)
        candidates.append({
            'faceId': face_id,
            'filename': filename,
            'confidence': confidence,
            'newStatus': 'suspicious' if confidence < SUSPICIOUS_FACE_CONFIDENCE else 'pending',
        })

    result: Dict = {
        'success': True,
        'dryRun': dry_run,
        'rejectThreshold': FACE_LOW_CONFIDENCE_REJECT_BELOW,
        'minStoreThreshold': FACE_MIN_STORE_CONFIDENCE,
        'suspiciousThreshold': SUSPICIOUS_FACE_CONFIDENCE,
        'candidateFaces': len(candidates),
        'affectedFiles': len(affected_files),
        'faces': candidates[:100],
    }
    if dry_run or not candidates:
        return result

    snapshot_id = _create_people_repair_snapshot(
        user_id,
        snapshot_prefix='unblock-faces-snapshot',
        kind='unblock_faces_snapshot',
    )

    unblocked = 0
    for item in candidates:
        face_id = item['faceId']
        try:
            face = face_table_client.get_entity(partition_key=user_id, row_key=face_id)
        except Exception:
            continue
        face['rejected'] = False
        face.pop('rejectedReason', None)
        face.pop('rejectedAt', None)
        try:
            confidence = float(face.get('confidence', 0.0) or 0.0)
        except Exception:
            confidence = 0.0
        if confidence < SUSPICIOUS_FACE_CONFIDENCE:
            face['reviewStatus'] = 'suspicious'
            face['suspiciousReason'] = 'low_confidence'
        else:
            face.pop('reviewStatus', None)
            face.pop('suspiciousReason', None)
        try:
            face_table_client.upsert_entity(face)
            unblocked += 1
        except Exception:
            pass

    rebuild = _rebuild_metadata_faces_for_filenames(user_id, affected_files)

    result.update({
        'snapshotId': snapshot_id,
        'unblockedFaces': unblocked,
        'rebuiltMetadataFiles': rebuild.get('updatedFiles', 0),
    })
    return result


def _rebuild_photo_people_index(user_id: str, *, dry_run: bool = True) -> Dict:
    if metadata_table_client is None or face_table_client is None or person_table_client is None:
        return {'success': False, 'error': 'People features not configured'}
    try:
        # select= excludes 'embedding' -- only filename/rejected-status are
        # read below; actual metadata rebuilding happens via
        # _rebuild_metadata_faces_for_filenames, which has its own
        # (separately cached) read of the face rows it needs.
        rows = list(face_table_client.query_entities(f"PartitionKey eq '{_escape_odata(user_id)}'", select=FACE_SUMMARY_COLUMNS))
    except Exception:
        rows = []

    filenames = []
    seen = set()
    scanned_faces = 0
    skipped_rejected = 0
    for row in rows:
        if _face_is_rejected(row):
            skipped_rejected += 1
            continue
        scanned_faces += 1
        filename = str(row.get('filename') or '').strip()
        if filename and filename not in seen:
            filenames.append(filename)
            seen.add(filename)

    rebuild = _rebuild_metadata_faces_for_filenames(
        user_id,
        filenames,
        searchable_person_index=_load_searchable_person_name_index(user_id),
        dry_run=dry_run,
    )
    return {
        'success': True,
        'dryRun': dry_run,
        'scannedFaces': scanned_faces,
        'skippedRejectedFaces': skipped_rejected,
        'affectedFiles': rebuild.get('affectedFiles', 0),
        'changedFiles': rebuild.get('changedFiles', 0),
        'updatedFiles': rebuild.get('updatedFiles', 0),
        'missingMetadataFiles': rebuild.get('missingMetadataFiles', 0),
        'peopleIdsAdded': rebuild.get('peopleIdsAdded', 0),
        'peopleIdsRemoved': rebuild.get('peopleIdsRemoved', 0),
        'stalePeopleIdsRemoved': rebuild.get('stalePeopleIdsRemoved', 0),
        'files': rebuild.get('files', []),
    }


def _repair_face_memberships(user_id: str, *, dry_run: bool = True) -> Dict:
    if face_table_client is None or person_table_client is None:
        return {'success': False, 'error': 'People features not configured'}
    try:
        people_rows = list(person_table_client.query_entities(f"PartitionKey eq '{_escape_odata(user_id)}'"))
    except Exception:
        people_rows = []
    try:
        face_rows = list(face_table_client.query_entities(f"PartitionKey eq '{_escape_odata(user_id)}'"))
    except Exception:
        face_rows = []

    people_by_id = {str(row.get('RowKey') or ''): dict(row) for row in people_rows if row.get('RowKey')}
    faces_by_id = {str(row.get('RowKey') or ''): dict(row) for row in face_rows if row.get('RowKey')}
    planned_face_ids: Dict[str, List[str]] = {}
    changed_people = set()
    deleted_people = set()
    affected_files = set()
    removed_missing_faces = 0
    removed_rejected_faces = 0
    removed_stale_references = 0
    removed_duplicate_references = 0
    added_missing_owner_references = 0
    orphaned_face_owners_cleared = 0

    for person_id, person in people_by_id.items():
        try:
            face_ids = json.loads(person.get('faceIds', '[]') or '[]')
        except Exception:
            face_ids = []
        next_face_ids = []
        seen = set()
        for raw_face_id in face_ids:
            face_id = str(raw_face_id or '')
            if not face_id:
                continue
            if face_id in seen:
                removed_duplicate_references += 1
                changed_people.add(person_id)
                continue
            seen.add(face_id)
            face = faces_by_id.get(face_id)
            if not face:
                removed_missing_faces += 1
                changed_people.add(person_id)
                continue
            filename = str(face.get('filename') or '')
            if filename:
                affected_files.add(filename)
            if _face_is_rejected(face):
                removed_rejected_faces += 1
                changed_people.add(person_id)
                continue
            if not _face_is_owned_by_person(face, person_id):
                removed_stale_references += 1
                changed_people.add(person_id)
                continue
            next_face_ids.append(face_id)
        planned_face_ids[person_id] = next_face_ids

    faces_to_clear_owner = []
    for face_id, face in faces_by_id.items():
        if _face_is_rejected(face):
            continue
        owner_id = str(face.get('personId') or '')
        if not owner_id:
            continue
        filename = str(face.get('filename') or '')
        if filename:
            affected_files.add(filename)
        if owner_id not in people_by_id:
            faces_to_clear_owner.append(face_id)
            orphaned_face_owners_cleared += 1
            continue
        owner_face_ids = planned_face_ids.setdefault(owner_id, [])
        if face_id not in owner_face_ids:
            owner_face_ids.append(face_id)
            changed_people.add(owner_id)
            added_missing_owner_references += 1

    for person_id, face_ids in planned_face_ids.items():
        if face_ids or person_id not in people_by_id:
            continue
        # Keep user-named clusters even when they become empty so recluster/
        # repair passes never discard explicit naming work.
        if _person_entity_is_named(people_by_id[person_id]):
            continue
        deleted_people.add(person_id)

    result = {
        'success': True,
        'dryRun': dry_run,
        'scannedPeople': len(people_rows),
        'scannedFaces': len(face_rows),
        'changedPeople': len(changed_people),
        'deletedEmptyPeople': len(deleted_people),
        'removedStaleReferences': removed_stale_references,
        'removedMissingFaces': removed_missing_faces,
        'removedRejectedFaces': removed_rejected_faces,
        'removedDuplicateReferences': removed_duplicate_references,
        'addedMissingOwnerReferences': added_missing_owner_references,
        'orphanedFaceOwnersCleared': orphaned_face_owners_cleared,
        'affectedFiles': len(affected_files),
    }
    has_changes = any([
        changed_people,
        deleted_people,
        faces_to_clear_owner,
        removed_stale_references,
        removed_missing_faces,
        removed_rejected_faces,
        removed_duplicate_references,
        added_missing_owner_references,
    ])
    if dry_run:
        return result

    # Reconcile photopersonmembers against planned_face_ids -- the
    # authoritative final state this function just computed -- independent of
    # whether faceIds itself needed any change. cluster_user_faces and
    # _build_people_recluster_plan keep faceIds and actual face ownership
    # consistent with each other by construction, so the has_changes check
    # above (which only compares those two) can be False even when
    # photopersonmembers has drifted from both: that table is dual-written by
    # overwrite-style bulk writers that recompute a person's whole faceIds
    # list at once rather than calling _add_person_member/_remove_person_member
    # incrementally (see _person_member_ids' docstring). Runs on every
    # non-dry-run call once the table is configured, using data this function
    # already scanned -- no extra full-table scan, just one cheap
    # partition-scoped query per person.
    if person_members_table_client is not None:
        for person_id, face_ids in planned_face_ids.items():
            if person_id not in people_by_id:
                continue
            target_ids = set(face_ids)
            current_ids = _person_member_ids(person_id)
            if current_ids is None:
                continue
            for stale_fid in current_ids - target_ids:
                _remove_person_member(person_id, stale_fid)
            for new_fid in target_ids - current_ids:
                _add_person_member(user_id, person_id, new_fid)

    if not has_changes:
        return result

    snapshot_id = _create_people_repair_snapshot(
        user_id,
        snapshot_prefix='face-membership-snapshot',
        kind='face_membership_snapshot',
    )

    updated_people = 0
    for person_id, face_ids in planned_face_ids.items():
        if person_id not in people_by_id:
            continue
        try:
            if not face_ids:
                person = people_by_id[person_id]
                if _person_entity_is_named(person):
                    person['faceIds'] = json.dumps([])
                    person_table_client.upsert_entity(person)
                else:
                    person_table_client.delete_entity(partition_key=user_id, row_key=person_id)
                updated_people += 1
                continue
            person = people_by_id[person_id]
            person['faceIds'] = json.dumps(_dedupe_face_ids_preserving_order(face_ids))
            person_table_client.upsert_entity(person)
            _update_person_rep_embedding(user_id, person_id)
            updated_people += 1
        except Exception:
            pass

    cleared_owners = 0
    for face_id in faces_to_clear_owner:
        try:
            face = faces_by_id[face_id]
            stale_owner_id = str(face.get('personId') or '')
            face.pop('personId', None)
            face.pop('confirmedByUser', None)
            face_table_client.upsert_entity(face)
            # stale_owner_id isn't in people_by_id at all (that's exactly why
            # this face was orphaned), so the reconciliation loop above never
            # visits it -- clear any stray membership row directly.
            if stale_owner_id:
                _remove_person_member(stale_owner_id, face_id)
            cleared_owners += 1
        except Exception:
            pass

    rebuild = _rebuild_metadata_faces_for_filenames(user_id, affected_files)
    result.update({
        'snapshotId': snapshot_id,
        'updatedPeople': updated_people,
        'clearedOrphanedFaceOwners': cleared_owners,
        'rebuiltMetadataFiles': rebuild.get('updatedFiles', 0),
    })
    return result


def _cleanup_stale_people_state(user_id: str) -> Dict:
    """Remove stale person rows and orphaned face memberships after clustering work."""
    return _repair_face_memberships(user_id, dry_run=False)


def _people_features_available() -> bool:
    return face_table_client is not None and person_table_client is not None and merge_table_client is not None



FACE_SUMMARY_COLUMNS = [
    'RowKey',
    'filename',
    'bbox',
    'imageWidth',
    'imageHeight',
    'confidence',
    'reviewStatus',
    'suspiciousReason',
    'personId',
    'rejected',
    'confirmedByUser',
    # Read by _store_client_face_entities (storage_utils.py) via
    # face_summary_lookup to decide whether a re-detected face's
    # propagation-assigned personId should be preserved -- added when that
    # function switched from its own uncached full-table scan to this shared
    # cached summary, so this projection needs to carry everything that
    # decision already depended on.
    'assignedByPropagation',
    # Read by _face_payload_for_metadata via _rebuild_metadata_faces_for_filename
    # -- added when that function switched from its own uncached
    # filename-filtered full-partition scan (same bug class as
    # _store_client_face_entities's, just never fixed there) to this shared
    # cached summary. All small scalar/string fields, same as everything
    # else in this projection -- the point of this list is to exclude only
    # the large 'embedding' column, not to minimize row width further.
    'qualityScore',
    'detector',
    'alignmentMethod',
    'alignmentFailureReason',
    'model',
    'modelVersion',
    'embeddingVersion',
    'runtime',
]


def _is_not_found_error(exc: Exception) -> bool:
    message = str(exc)
    return '404' in message or 'ResourceNotFound' in message or 'does not exist' in message.lower()


def _load_user_face_summary_by_id(user_id: str) -> Dict[str, Dict]:
    if face_table_client is None:
        return {}

    def _fetch() -> List[Dict]:
        query = f"PartitionKey eq '{_escape_odata(user_id)}'"
        try:
            # A library can hold hundreds of thousands of faces; read the partition as several
            # RowKey ranges at once (table_scan.py).
            return list(table_scan.scan_partition(face_table_client.query_entities, query, select=FACE_SUMMARY_COLUMNS))
        except TypeError:
            try:
                return list(face_table_client.query_entities(query))
            except Exception:
                return []
        except Exception:
            return []

    rows = _face_summary_scan_cache.get(user_id, _fetch)
    return {str(row.get('RowKey') or ''): row for row in rows if row.get('RowKey')}


def _load_face_rows_by_ids(user_id: str, face_ids: List[str]) -> Dict[str, Dict]:
    """Fetch exactly these face rows via chunked RowKey-OR-filter queries -- a targeted
    multi-key fetch, not a partition scan -- for callers that already know their bounded
    face_id set (e.g. one person's faceIds). Unlike _load_user_face_summary_by_id, cost
    scales with len(face_ids), not with the account's total face count."""
    if face_table_client is None or not face_ids:
        return {}
    unique_ids = [str(fid) for fid in dict.fromkeys(face_ids) if str(fid)]
    out: Dict[str, Dict] = {}
    CHUNK = 100  # stay well under Table Storage's URL-length/filter-complexity ceiling
    for i in range(0, len(unique_ids), CHUNK):
        chunk = unique_ids[i:i + CHUNK]
        clauses = ' or '.join(f"RowKey eq '{_escape_odata(fid)}'" for fid in chunk)
        query = f"PartitionKey eq '{_escape_odata(user_id)}' and ({clauses})"
        try:
            rows = list(face_table_client.query_entities(query, select=FACE_SUMMARY_COLUMNS))
        except Exception:
            rows = []
        for row in rows:
            rk = str(row.get('RowKey') or '')
            if rk:
                out[rk] = row
    return out


def _face_thumbnail_url(filename: str, user_id: str = '') -> str:
    """Direct-blob thumbnail URL for a face's source photo, for the People page.

    A face tile renders the photo's thumbnail cropped to the face bbox, so it can
    load straight from storage via a read SAS instead of streaming through the
    backend proxy (the slow, memory-heavy path). Returns '' when no direct URL can
    be served — RAW/HEIC needs the server-side preview converter, and non-SAS mode
    yields a proxy path — so the frontend keeps its existing proxy fallback there.

    For anonymized photos the thumbnail blob lives under the anonymous UUID, so we
    resolve the physical blob name (O(1) via the warm reverse cache) before minting.
    """
    if not filename:
        return ''
    if _filename_requires_backend_preview(filename):
        return ''
    blob_name = resolve_physical_blob_name(user_id, filename, 'image') if user_id else filename
    url = make_media_url(filename, 'thumbnail', blob_name=blob_name)
    return url if url.startswith('http') else ''


def _face_summary_for_person_list(face_id: str, face: Dict, user_id: str = '') -> Dict:
    bbox_value = face.get('bbox', {})
    if isinstance(bbox_value, str):
        try:
            bbox_value = json.loads(bbox_value or '{}')
        except Exception:
            bbox_value = {}
    if not isinstance(bbox_value, dict):
        bbox_value = {}
    # Same list-comprehension exposure as _face_payload_for_metadata above:
    # one corrupted row must not take down the whole people-list response.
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
    return {
        'faceId': face_id,
        'filename': face.get('filename'),
        'thumbnailUrl': _face_thumbnail_url(str(face.get('filename') or ''), user_id),
        'bbox': bbox_value,
        'imageWidth': face_image_width,
        'imageHeight': face_image_height,
        'confidence': face_confidence,
        'reviewStatus': face.get('reviewStatus') or '',
        'suspiciousReason': face.get('suspiciousReason') or '',
    }


def _face_preview_priority(face: Dict) -> Tuple[int, float, int]:
    try:
        confidence = float(face.get('confidence', 0.0) or 0.0)
    except Exception:
        confidence = 0.0
    confirmed = 1 if _coerce_bool(face.get('confirmedByUser', False)) or str(face.get('reviewStatus') or '').lower() == 'confirmed' else 0
    rejected = 1 if _face_is_rejected(face) else 0
    return (confirmed, confidence, -rejected)


def _person_declined_face_ids(person: Dict) -> set:
    try:
        declined = json.loads(person.get('declinedFaceSuggestions', '[]') or '[]')
    except Exception:
        declined = []
    return {str(fid) for fid in declined} if isinstance(declined, list) else set()


def _add_declined_face_suggestions(user_id: str, person_id: str, face_ids: List[str]) -> int:
    """Record that ``face_ids`` should no longer be suggested for ``person_id``
    so a declined per-face suggestion stays hidden across future propagations."""
    if person_table_client is None or not person_id:
        return 0
    try:
        person = person_table_client.get_entity(partition_key=user_id, row_key=person_id)
    except Exception:
        return 0
    declined = _person_declined_face_ids(person)
    before = len(declined)
    for face_id in face_ids or []:
        value = str(face_id or '').strip()
        if value:
            declined.add(value)
    if len(declined) == before:
        return 0
    person['declinedFaceSuggestions'] = json.dumps(sorted(declined))
    try:
        person_table_client.upsert_entity(person)
    except Exception:
        return 0
    return len(declined) - before


def _propagate_person_identity(
    user_id: str,
    person_id: str,
    *,
    apply: bool = True,
    collect_suggestions: bool = True,
    auto_threshold: float = PEOPLE_PROPAGATE_AUTO_THRESHOLD,
    review_threshold: float = PEOPLE_PROPAGATE_REVIEW_THRESHOLD,
    margin: float = PEOPLE_PROPAGATE_MARGIN,
    max_suggestions: int = PEOPLE_PROPAGATE_MAX_SUGGESTIONS,
) -> Dict:
    """Use a named person's learned representative embedding to reclaim that
    person's faces from *unnamed* clusters (and truly unclustered faces).

    High-confidence matches (>= ``auto_threshold`` with a margin over the best
    rival named person) are moved in automatically when ``apply`` is set;
    borderline matches (>= ``review_threshold``) are returned as a per-face
    review queue. Faces confirmed to, or owned by, another *named* person are
    never touched."""
    empty = {'autoAssigned': [], 'autoAssignedCount': 0, 'repairedCount': 0, 'unfinishedFaces': 0,
             'suggestions': [], 'candidateFaces': 0}
    if face_table_client is None or person_table_client is None:
        return {**empty, 'error': 'People features not configured'}
    try:
        import numpy as np
    except Exception:
        return {**empty, 'error': 'clustering unavailable'}

    try:
        target = person_table_client.get_entity(partition_key=user_id, row_key=person_id)
    except Exception:
        return {**empty, 'error': 'person not found'}

    target_norm = _normalized_embedding(_parse_embedding(target.get('repEmbedding', '[]')), np)
    if target_norm is None:
        return {**empty, 'skipped': 'no representative embedding'}
    target_dim = len(target_norm)

    try:
        target_face_ids = json.loads(target.get('faceIds', '[]') or '[]')
    except Exception:
        target_face_ids = []
    if len(_active_face_ids_for_person(user_id, person_id, target_face_ids)) < PEOPLE_PROPAGATE_MIN_FACES:
        return {**empty, 'skipped': 'not enough anchor faces'}

    declined = _person_declined_face_ids(target)

    # Other named people: protect their faces and reject candidates that are a
    # better match for a different known person.
    try:
        person_rows = list(person_table_client.query_entities(f"PartitionKey eq '{_escape_odata(user_id)}'"))
    except Exception:
        person_rows = []
    named_person_ids = set()
    other_named_reps = []
    for row in person_rows:
        pid = str(row.get('RowKey') or '')
        if not pid or _is_unnamed_name(str(row.get('name') or '')):
            continue
        named_person_ids.add(pid)
        if pid == person_id:
            continue
        other_norm = _normalized_embedding(_parse_embedding(row.get('repEmbedding', '[]')), np)
        if other_norm is not None and len(other_norm) == target_dim:
            other_named_reps.append(other_norm)
    other_matrix = np.vstack(other_named_reps) if other_named_reps else None

    # Stream the face table and score it in bounded batches. Loading every row at
    # once (each with an inline embedding) plus the full numpy matrix was the OOM
    # driver; here peak memory is one PEOPLE_PROPAGATE_SCAN_BATCH chunk. Per-face
    # decisions are independent, so batching yields identical matches.
    dtype = _embedding_precision_dtype(np)
    # Cap the retained review queue so a magnet face can't grow it without bound;
    # we only ever surface the top ``max_suggestions`` anyway.
    review_retain_cap = max(max_suggestions * 4, max_suggestions)

    auto_face_ids: List[str] = []
    review_candidates: List[Tuple[str, Dict, float]] = []
    candidate_face_count = 0
    # Faces already pointing at this person but missing from its faceIds list
    # or its membership rows (which the person's photo page reads). A move sets
    # the face's owner first, so an earlier pass that stopped part-way, or one
    # from before the membership rows were written here, left these behind;
    # finishing them here is what lets a re-run repair the person. If the
    # membership rows can't be read, only the faceIds list is checked.
    listed_face_ids = {str(fid) for fid in target_face_ids}
    member_face_ids = _person_member_ids(person_id) if person_members_table_client is not None else None
    unfinished_files: Dict[str, str] = {}

    batch_ids: List[str] = []
    batch_rows: List[Optional[Dict]] = []
    batch_embeddings: List[List[float]] = []

    def _flush_batch() -> None:
        if not batch_embeddings:
            return
        X = np.asarray(batch_embeddings, dtype=dtype)
        Xn = X / (np.linalg.norm(X, axis=1, keepdims=True) + 1e-12)
        target_sim = Xn @ target_norm
        if other_matrix is not None:
            other_best = np.max(Xn @ other_matrix.T, axis=1)
        else:
            other_best = np.full(target_sim.shape, -1.0)
        for i in range(len(batch_ids)):
            sim = float(target_sim[i])
            if sim < review_threshold:
                continue
            rival = float(other_best[i])
            # A face closer to a different named person belongs to them.
            if rival >= sim:
                continue
            if sim >= auto_threshold and (sim - rival) >= margin:
                auto_face_ids.append(batch_ids[i])
            elif collect_suggestions:
                review_candidates.append((batch_ids[i], batch_rows[i], sim))
        # Release the chunk (and its embeddings) before scanning the next one.
        batch_ids.clear()
        batch_rows.clear()
        batch_embeddings.clear()
        if collect_suggestions and len(review_candidates) > review_retain_cap:
            review_candidates.sort(key=lambda item: item[2], reverse=True)
            del review_candidates[max_suggestions:]

    try:
        face_iter = face_table_client.query_entities(f"PartitionKey eq '{_escape_odata(user_id)}'")
    except Exception:
        face_iter = []

    # Same PEOPLE_PROPAGATE_SCAN_BATCH-bounded streaming this function was
    # already rewritten around (see the comment above _flush_batch) applies
    # to the embeddings-table join too: one chunked fetch per page of raw
    # rows, not a per-row point-read and NOT a full-partition preload into a
    # single dict (that would reintroduce the exact OOM this function exists
    # to avoid, just against FACE_EMBEDDINGS_TABLE instead of photofaces).
    page_rows: List[Dict] = []

    def _process_page() -> None:
        nonlocal candidate_face_count
        if not page_rows:
            return
        if face_embeddings_table_client is not None:
            missing_ids = [str(r.get('RowKey') or '') for r in page_rows if not r.get('embedding')]
            if missing_ids:
                fallback = get_face_embeddings_batch(user_id, missing_ids)
                for r in page_rows:
                    fid = str(r.get('RowKey') or '')
                    if not r.get('embedding') and fallback.get(fid):
                        r['embedding'] = json.dumps(fallback[fid])
        for row in page_rows:
            face_id = str(row.get('RowKey') or '')
            if not face_id or face_id in declined:
                continue
            owner_id = str(row.get('personId') or '')
            if owner_id == person_id:
                unlisted = face_id not in listed_face_ids
                unmembered = member_face_ids is not None and face_id not in member_face_ids
                if (unlisted or unmembered) and not _face_is_rejected(row):
                    unfinished_files[face_id] = str(row.get('filename') or '')
                continue
            # Only pull from unclustered faces or *unnamed* clusters; never steal a
            # face that already belongs to (or was confirmed for) another named person.
            if owner_id and owner_id in named_person_ids:
                continue
            if _face_is_confirmed(row):
                continue
            if not _face_is_clusterable(row):
                continue
            if not _face_embedding_allowed_for_clustering(row):
                continue
            emb = _face_embedding_from_entity(row)
            if not emb or len(emb) != target_dim:
                continue
            candidate_face_count += 1
            batch_ids.append(face_id)
            # Only retain the row when suggestions are collected (it feeds the review
            # summary); the apply path re-reads the live row, so drop it to save RAM.
            batch_rows.append(row if collect_suggestions else None)
            batch_embeddings.append(emb)
            if len(batch_embeddings) >= PEOPLE_PROPAGATE_SCAN_BATCH:
                _flush_batch()
        page_rows.clear()

    for row in face_iter:
        page_rows.append(row)
        if len(page_rows) >= PEOPLE_PROPAGATE_SCAN_BATCH:
            _process_page()
    _process_page()
    _flush_batch()

    if candidate_face_count == 0 and not unfinished_files:
        return {**empty, 'candidateFaces': 0}

    result = {
        'autoAssigned': [],
        'autoAssignedCount': len(auto_face_ids),
        'repairedCount': 0,
        'unfinishedFaces': len(unfinished_files),
        'suggestions': [],
        'candidateFaces': candidate_face_count,
    }

    if apply and (auto_face_ids or unfinished_files):
        affected_files = {name for name in unfinished_files.values() if name}
        applied: List[str] = []
        repaired = list(unfinished_files)
        for face_id in repaired:
            if face_id not in listed_face_ids:
                _remove_face_from_other_people(user_id, face_id, person_id, person_rows=person_rows)
            _add_person_member(user_id, person_id, face_id)
        for face_id in auto_face_ids:
            try:
                face_ent = face_table_client.get_entity(partition_key=user_id, row_key=face_id)
            except Exception:
                continue
            # Re-check against the live row: the bulk snapshot may be stale, and we
            # must never override a face confirmed/rejected in the meantime.
            if _face_is_confirmed(face_ent) or _face_is_rejected(face_ent):
                continue
            old_owner = str(face_ent.get('personId') or '')
            if old_owner and old_owner != person_id:
                _remove_face_from_person(user_id, old_owner, face_id)
            _remove_face_from_other_people(user_id, face_id, person_id)
            face_ent['personId'] = person_id
            face_ent['assignedByPropagation'] = True
            try:
                face_table_client.upsert_entity(face_ent)
            except Exception:
                continue
            # Per face, right after the owner changes: the photo page reads these
            # rows, so a pass that stops early still leaves every moved face visible.
            _add_person_member(user_id, person_id, face_id)
            filename = str(face_ent.get('filename') or '')
            if filename:
                affected_files.add(filename)
            applied.append(face_id)
        if applied or repaired:
            # Batch the target-person faceIds update so its rep embedding is
            # recomputed once, not once per newly attached face.
            try:
                target_entity = person_table_client.get_entity(partition_key=user_id, row_key=person_id)
                existing_ids = json.loads(target_entity.get('faceIds', '[]') or '[]')
            except Exception:
                existing_ids = []
            merged_ids = _dedupe_face_ids_preserving_order([*existing_ids, *repaired, *applied])
            _update_person_entity(user_id, person_id, {'faceIds': json.dumps(merged_ids)})
            _update_person_rep_embedding(user_id, person_id)
            _rebuild_metadata_faces_for_filenames(user_id, affected_files)
            # This runs asynchronously after the merge request that kicked it
            # off already returned, so without this hook a live album would
            # miss any face this propagation pass reclaims.
            _resync_person_rule_albums(user_id, person_id)
        # Repaired faces count as found: this pass is what makes them show up on the person.
        result['autoAssigned'] = [*repaired, *applied]
        result['autoAssignedCount'] = len(repaired) + len(applied)
        result['repairedCount'] = len(repaired)

    if collect_suggestions and review_candidates:
        review_candidates.sort(key=lambda item: item[2], reverse=True)
        for face_id, face_row, sim in review_candidates[:max_suggestions]:
            summary = _face_summary_for_person_list(face_id, face_row, user_id)
            summary['similarity'] = round(sim, 4)
            summary['currentPersonId'] = str(face_row.get('personId') or '')
            result['suggestions'].append(summary)

    return result


def _propagation_summary(propagation: Dict) -> Dict:
    """What a background "Find more faces" job records. A run that skipped or
    found no candidates must not read as a plain "added 0". (Not 'candidateFaces':
    the job feed reads that key as a recluster result.)"""
    summary = {
        'autoAssignedFaces': int(propagation.get('autoAssignedCount') or 0),
        'repairedFaces': int(propagation.get('repairedCount') or 0),
        'searchedFaces': int(propagation.get('candidateFaces') or 0),
    }
    for key in ('skipped', 'error'):
        if propagation.get(key):
            summary[key] = str(propagation[key])
    return summary


def _albums_feature_available() -> bool:
    return albums_table_client is not None and person_table_client is not None


def _albums_table_available() -> bool:
    return albums_table_client is not None


def _load_album_entity(user_id: str, album_id: str, *, strict: bool = False) -> Optional[Dict]:
    if albums_table_client is None:
        return None
    try:
        return albums_table_client.get_entity(partition_key=user_id, row_key=album_id)
    except ResourceNotFoundError:
        return None
    except Exception:
        if strict:
            raise
        return None


def _album_filenames(entity: Dict) -> List[str]:
    return album_store.all_names(entity)


def _mark_album_dirty(entity: Dict) -> None:
    _mark_album_dirty_index(entity)
    _sync_share_snapshot(entity)


def _mark_album_dirty_index(entity: Dict) -> None:
    partition_key = str(entity.get('PartitionKey') or '')
    touch_user_albums_index_state(partition_key)
    row_key = str(entity.get('RowKey') or '')
    if row_key:
        mark_albums_dirty(partition_key, [row_key])
    # The per-album dirty row above is durable, but without this the only
    # thing that ever rebuilds the albums index is an incidental GET landing
    # on the same process that holds the in-memory manifest-dirty flag
    # (touch_user_albums_index_state). If that GET never arrives, or arrives
    # on a different process, the dirty row can sit unindexed indefinitely
    # (see docs/audits/red-dress-album-incident-2026-10-22.md). Queuing a
    # durable rebuild here, mirroring publish_person_label_intent's
    # enqueue_index_build(..., scope='people') call, closes that gap. A
    # queue-send failure still leaves the dirty row for
    # reconcile_dirty_albums to pick up later, so this is best-effort.
    if partition_key:
        try:
            if dispatch_scoped_rebuild(partition_key, 'album-mutation', 'albums') == 'unavailable':
                worker_logger.warning('Album index enqueue unavailable for %s; dirty row retained for recovery', partition_key)
        except Exception:
            worker_logger.warning('Album index enqueue failed for %s; dirty row retained for recovery', partition_key, exc_info=True)


SHARE_SNAPSHOT_JOB_TYPE = 'share_snapshot'
# Coalesces a burst of edits (adding photos one by one) into one rebuild.
SHARE_SNAPSHOT_DEBOUNCE_SECONDS = int(os.getenv('SHARE_SNAPSHOT_DEBOUNCE_SECONDS', '20'))


def _share_snapshot_container():
    if blob_service_client is None:
        return None
    return blob_service_client.get_container_client(share_snapshot.WEB_CONTAINER)


_static_website_checked = False


def _ensure_static_website() -> None:
    """Switch the storage account's static website on (it creates $web) if it is off, once per process.
    The template cannot do this, so the worker does it with its Storage Account Contributor role."""
    global _static_website_checked
    if _static_website_checked or blob_service_client is None:
        return
    try:
        website = blob_service_client.get_service_properties().get('static_website')
        if not getattr(website, 'enabled', False):
            from azure.storage.blob import StaticWebsite
            blob_service_client.set_service_properties(static_website=StaticWebsite(
                enabled=True, index_document='index.html', error_document404_path='404.html'))
            worker_logger.info('Share snapshot: enabled the storage static website')
        _static_website_checked = True
    except Exception:
        worker_logger.warning('Share snapshot: could not enable the static website', exc_info=True)


def _prepare_share_snapshot_site() -> None:
    """Publish the static website's front-door page and album bundle without waiting for a first share."""
    if not share_snapshot.enabled():
        return
    container = _share_snapshot_container()
    if container is None:
        return
    _ensure_static_website()
    share_snapshot.ensure_app(container, SPA_BASE_URL)


def _enqueue_share_snapshot(action: str, user_id: str = '', album_id: str = '', token: str = '', delay: int = 0) -> bool:
    if not share_snapshot.enabled() or clustering_queue_client is None:
        return False
    job_id = f'share-snapshot:{uuid.uuid4().hex}'
    message = {'jobId': job_id, 'correlationId': job_id, 'user_id': user_id, 'type': SHARE_SNAPSHOT_JOB_TYPE,
               'action': action, 'albumId': album_id, 'token': token}
    try:
        body = json.dumps(message, separators=(',', ':'))
        if delay > 0:
            clustering_queue_client.send_message(body, visibility_timeout=delay)
        else:
            clustering_queue_client.send_message(body)
        return True
    except Exception:
        worker_logger.warning('Share snapshot %s enqueue failed for album %s', action, album_id, exc_info=True)
        return False


def _revoke_share_snapshot(token: str, user_id: str = '', album_id: str = '') -> None:
    """Take a snapshot's page and manifest down now (two blob deletes) and queue the removal of the
    rest, so unsharing is not at the mercy of the worker waking up."""
    if not token or not share_snapshot.enabled():
        return
    container = _share_snapshot_container()
    if container is not None:
        try:
            share_snapshot.revoke_page(container, token)
        except Exception:
            worker_logger.warning('Share snapshot revoke failed for album %s', album_id, exc_info=True)
    _enqueue_share_snapshot('delete', user_id, album_id, token)


def _sync_share_snapshot(entity: Dict) -> None:
    """Called after every album mutation: (re)build the snapshot for an eligible public album,
    otherwise remove any snapshot it still has."""
    if not share_snapshot.enabled():
        return
    try:
        user_id, album_id = str(entity.get('PartitionKey') or ''), str(entity.get('RowKey') or '')
        if not user_id or not album_id:
            return
        if share_snapshot.eligible(entity) and not _coerce_bool(entity.get('deleted')):
            # The first build is what the share screen is waiting on; later edits are debounced.
            first = str(entity.get('shareSnapshotToken') or '') != str(entity.get('publicToken') or '')
            _enqueue_share_snapshot('build', user_id, album_id, delay=0 if first else SHARE_SNAPSHOT_DEBOUNCE_SECONDS)
        else:
            stale = str(entity.get('shareSnapshotToken') or '')
            if stale:
                _revoke_share_snapshot(stale, user_id, album_id)
                # Forget it now, or the old static link keeps being handed out until the delete job runs.
                _set_share_snapshot_marker(entity, '', '')
                entity['shareSnapshotToken'] = entity['shareSnapshotAt'] = ''
    except Exception:
        worker_logger.warning('Share snapshot sync failed', exc_info=True)


def _refresh_share_snapshots(user_id: str) -> int:
    """Queue a rebuild of every snapshot this library already publishes, e.g. once
    new grid images exist (photos join albums before their grid image is made,
    and a snapshot is otherwise rebuilt only when its album changes). Builds
    re-upload only photos whose metadata changed. Never creates or revokes a
    snapshot; _sync_share_snapshot owns that. Returns the number queued."""
    if not share_snapshot.enabled() or albums_table_client is None or not user_id:
        return 0
    try:
        rows = albums_table_client.query_entities(
            f"PartitionKey eq '{_escape_odata(user_id)}'",
            select=['PartitionKey', 'RowKey', 'isPublic', 'publicToken', 'accessCode', 'publicExpiresAt',
                    'shareSnapshotToken', 'deleted'])
        queued = 0
        for row in rows:
            token = str(row.get('shareSnapshotToken') or '')
            if (token and token == str(row.get('publicToken') or '') and share_snapshot.eligible(row)
                    and not _coerce_bool(row.get('deleted'))):
                queued += _enqueue_share_snapshot('build', user_id, str(row.get('RowKey') or ''),
                                                  delay=SHARE_SNAPSHOT_DEBOUNCE_SECONDS)
        return queued
    except Exception:
        worker_logger.warning('Share snapshot refresh failed for %s', user_id, exc_info=True)
        return 0


def _share_snapshot_photos(entity: Dict) -> Tuple[List['share_snapshot.Photo'], int]:
    owner_id = str(entity.get('PartitionKey') or '')
    names, total = album_store.page(entity, 0, share_snapshot.PREVIEW_LIMIT + 50)   # slack for deleted rows
    metadata_by_name = _get_metadata_entities(owner_id, names) if names else {}
    photos: List[share_snapshot.Photo] = []
    for name in names:
        metadata = metadata_by_name.get(name)
        if (metadata or {}).get('processing_state') == 'deleted':
            continue
        physical = _blob_name_from_metadata(metadata, name)
        try:
            thumb_blob = _derivative_blob_from_metadata(metadata, name, 'thumbnail', physical=physical)
        except ValueError:
            thumb_blob = None
        etag = str(((getattr(metadata, 'metadata', None) or {}).get('etag')) or '')
        version = hashlib.sha1(f'{physical}|{thumb_blob}|{etag}'.encode('utf-8')).hexdigest()[:16]
        video = is_video_file(name)

        def read_thumbnail(blob=thumb_blob):
            return download_media_bytes('thumbnail', blob) if blob else None

        def read_grid(blob=grid_images.served_blob(metadata)):
            return download_media_bytes('thumbnail', blob) if blob else None

        def read_preview(name=name, physical=physical):
            try:
                cached = download_media_bytes('thumbnail', _preview_cache_blob_name(physical))
                if cached and _looks_like_jpeg(cached):
                    return cached
            except Exception:
                pass
            converted = convert_image_to_jpeg(download_media_bytes('image', physical), name)
            return converted if converted and _looks_like_jpeg(converted) else None

        photos.append(share_snapshot.Photo(
            name, version=version, is_video=video,
            rotation=_normalize_rotation((metadata or {}).get('rotation', 0)),
            thumbnail_rotation=_thumbnail_rotation_from_metadata(metadata),
            read_thumbnail=read_thumbnail, read_preview=None if video else read_preview,
            read_grid=None if video else read_grid))
        if len(photos) >= share_snapshot.PREVIEW_LIMIT:
            break
    return photos, total


def _set_share_snapshot_marker(entity: Dict, token: str, built_at: str) -> None:
    """Record (or clear) which token has a snapshot. Merges just these fields and marks only the
    albums index dirty -- going through _save_album_entity would re-queue another build."""
    if albums_table_client is None:
        return
    albums_table_client.update_entity(
        {'PartitionKey': entity['PartitionKey'], 'RowKey': entity['RowKey'],
         'shareSnapshotToken': token, 'shareSnapshotAt': built_at}, mode=UpdateMode.MERGE)
    _mark_album_dirty_index(entity)


def _share_snapshot_meta(entity: Dict, total: int) -> Dict[str, str]:
    return {
        'title': str(entity.get('name') or '').strip() or 'Shared album',
        'description': f'{total} photo{"s" if total != 1 else ""} shared on Keepsake.',
        'image': f"{SPA_BASE_URL.rstrip('/')}/og-image.png" if SPA_BASE_URL else '',
        'image_is_fallback': 'true',
    }


def _publish_share_snapshot_shell(entity: Dict) -> None:
    """Right after an album is shared: publish the static link at once (page + empty manifest, two small
    blob writes) so the link the user copies is the final one. The queued build backfills the photos."""
    if not share_snapshot.enabled() or not share_snapshot.eligible(entity):
        return
    token = str(entity.get('publicToken') or '')
    if str(entity.get('shareSnapshotToken') or '') == token and entity.get('shareSnapshotAt'):
        return
    container = _share_snapshot_container()
    if container is None:
        return
    try:
        total = album_store.count(entity)
        if share_snapshot.write_shell(entity, container, _share_snapshot_meta(entity, total), total,
                                      ARCHIVE_PUBLIC_BASE_URL, SPA_BASE_URL):
            built_at = datetime.now(timezone.utc).isoformat()
            _set_share_snapshot_marker(entity, token, built_at)
            entity['shareSnapshotToken'], entity['shareSnapshotAt'] = token, built_at
    except Exception:
        worker_logger.warning('Share snapshot shell failed for album %s', entity.get('RowKey'), exc_info=True)


def _run_share_snapshot_job(payload: Dict) -> None:
    container = _share_snapshot_container()
    if container is None:
        return
    user_id, album_id = str(payload.get('user_id') or ''), str(payload.get('albumId') or '')
    if payload.get('action') == 'delete':
        token = str(payload.get('token') or '')
        removed = share_snapshot.delete(container, token)
        entity = _load_album_entity(user_id, album_id) if user_id and album_id else None
        if entity and str(entity.get('shareSnapshotToken') or '') == token:
            _set_share_snapshot_marker(entity, '', '')
        worker_logger.info('share snapshot deleted: album=%s files=%d', album_id, removed)
        return
    entity = _load_album_entity(user_id, album_id)
    if (not entity or not share_snapshot.eligible(entity) or _coerce_bool(entity.get('deleted'))
            or _library_suspension(user_id, fresh=True) is not None):
        stale = str((entity or {}).get('shareSnapshotToken') or '')
        if stale:
            share_snapshot.delete(container, stale)
            _set_share_snapshot_marker(entity, '', '')
        return
    token = str(entity.get('publicToken') or '')
    previous = str(entity.get('shareSnapshotToken') or '')
    if previous and previous != token:
        share_snapshot.delete(container, previous)
    _ensure_static_website()
    try:
        share_snapshot.ensure_app(container, SPA_BASE_URL)
    except Exception:
        worker_logger.warning('Share snapshot app bundle check failed', exc_info=True)
    photos, total = _share_snapshot_photos(entity)
    meta = _share_snapshot_meta(entity, total)
    summary = share_snapshot.build(entity, container, photos, total, meta, ARCHIVE_PUBLIC_BASE_URL, SPA_BASE_URL)
    # The share may have been revoked while this ran; if so, don't leave the files behind.
    fresh = _load_album_entity(user_id, album_id)
    if not fresh or not share_snapshot.eligible(fresh) or str(fresh.get('publicToken') or '') != token:
        share_snapshot.delete(container, token)
        return
    _set_share_snapshot_marker(fresh, token, datetime.now(timezone.utc).isoformat())
    worker_logger.info('share snapshot built: album=%s cached=%d total=%d removed=%d',
                       album_id, summary['cached'], summary['total'], summary['removed'])


def _sweep_expired_share_snapshots() -> int:
    if not share_snapshot.enabled():
        return 0
    container = _share_snapshot_container()
    return len(share_snapshot.sweep_expired(container)) if container is not None else 0


def _save_album_entity(entity: Dict) -> None:
    if albums_table_client is None:
        return
    albums_table_client.upsert_entity(entity)
    # Single choke point every album mutation (create, rename, delete/restore,
    # add/remove photos, share/revoke, autocreate) already runs through -- see
    # routes/albums.py -- so hooking the albums index's dirty-marking in here
    # once covers all of them without scattering the call across every route.
    _mark_album_dirty(entity)


def _save_album_entity_if_unchanged(entity: Dict) -> bool:
    """Save ``entity`` only if the row still has the ETag it was loaded with.
    False means another writer got there first (nothing was written)."""
    if albums_table_client is None:
        return True
    try:
        albums_table_client.update_entity(
            entity, etag=entity.metadata['etag'], match_condition=MatchConditions.IfNotModified)
    except ResourceModifiedError:
        return False
    _mark_album_dirty(entity)
    return True


def _update_album_entity_with_retry(
    user_id: str, album_id: str, mutate_fn: Callable[[Dict], Optional[Dict]], *, max_attempts: int = 5,
) -> Optional[Dict]:
    """Read-modify-write an album entity using ETag optimistic concurrency --
    same reasoning as _update_person_entity_with_retry. The live-person-album
    resync/redirect/rename hooks run automatically and asynchronously off the
    person-mutation pipeline, so they can race an interactive user action on
    the very same album row (e.g. revoking a public share). An unconditional
    upsert_entity of a snapshot read earlier would silently restore that
    snapshot's stale isPublic/publicToken, undoing the user's concurrent
    change. mutate_fn(album_dict) -> mutated dict, or None to skip the write
    (the mutation turned out to be a no-op against the freshly-read row)."""
    if albums_table_client is None:
        return None
    for _ in range(max_attempts):
        try:
            entity = albums_table_client.get_entity(partition_key=user_id, row_key=album_id)
        except Exception:
            return None
        mutated = mutate_fn(dict(entity))
        if mutated is None:
            return None
        try:
            albums_table_client.update_entity(
                mutated, etag=entity.metadata['etag'], match_condition=MatchConditions.IfNotModified,
            )
            _mark_album_dirty(mutated)
            return mutated
        except ResourceModifiedError:
            continue  # someone else wrote first -- re-read and retry
        except Exception:
            return None
    app.logger.warning('album entity update retries exhausted for %s/%s', user_id, album_id)
    return None


def _store_album_token_index(token: str, user_id: str, album_id: str) -> None:
    """Record token -> (userId, albumId) so a public share view is an O(1)
    point read instead of an unscoped `publicToken eq '...'` scan of every
    account's albums."""
    if album_token_index_table_client is None or not token:
        return
    try:
        album_token_index_table_client.upsert_entity({
            'PartitionKey': token,
            'RowKey': 'owner',
            'userId': user_id,
            'albumId': album_id,
        })
    except Exception:
        pass


def _delete_album_token_index(token: str) -> None:
    _revoke_share_snapshot(token)
    if album_token_index_table_client is None or not token:
        return
    try:
        album_token_index_table_client.delete_entity(partition_key=token, row_key='owner')
    except Exception:
        pass


def _hard_delete_album_now(user_id: str, album_id: str, existing: Optional[Dict] = None) -> bool:
    """Permanently removes an album row (and its public-share token index, if
    any). Only the album grouping/name/share link is lost -- the photos
    inside it are untouched (see _album_filenames' callers). Shared by the
    explicit purge-forever endpoint and the retention sweep, mirroring
    _hard_delete_photos_now's role for photo trash."""
    if albums_table_client is None:
        return False
    if existing is None:
        existing = _load_album_entity(user_id, album_id)
    try:
        if existing:
            album_store.delete_members(existing)
        albums_table_client.delete_entity(partition_key=user_id, row_key=album_id)
    except Exception:
        app.logger.warning('Album purge failed for %s/%s', user_id, album_id)
        return False
    old_token = str((existing or {}).get('publicToken') or '')
    if old_token:
        _delete_album_token_index(old_token)
    # Unlike every other mutation (see _save_album_entity), a hard delete
    # never upserts the row, so it needs its own dirty-marking call.
    touch_user_albums_index_state(user_id)
    mark_albums_dirty(user_id, [album_id])
    return True


PERSON_ALBUM_NAME_TEMPLATE = 'Person: {}'

SMART_ALBUM_RULES = {
    'location': 'location',
    'by_location': 'location',
    'recent-upload': 'recent-upload',
    'recent_upload': 'recent-upload',
    'upload': 'recent-upload',
    'person': 'person',
    'by_person': 'person',
    'event-window': 'event-window',
    'event_time_window': 'event-window',
    'event': 'event-window',
    'time': 'event-window',
    'tag-object': 'tag-object',
    'tag_or_object': 'tag-object',
    'tag': 'tag-object',
    'object': 'tag-object',
}


def _smart_album_title(value: str) -> str:
    cleaned = re.sub(r'\s+', ' ', str(value or '').replace('_', ' ')).strip()
    return cleaned.title() if cleaned.islower() else cleaned


def _smart_album_group_push(groups: Dict[str, Dict], key: str, name: str, filename: str, date_value: datetime) -> None:
    if not key or not filename:
        return
    group = groups.setdefault(key, {
        'name': name,
        'filenames': [],
        'seen': set(),       # `filename in list` made a 28,000-photo day quadratic
        'latest': datetime.min.replace(tzinfo=timezone.utc),
    })
    if filename not in group['seen']:
        group['seen'].add(filename)
        group['filenames'].append(filename)
    if date_value > group['latest']:
        group['latest'] = date_value


def _smart_album_person_names(user_id: str) -> Dict[str, str]:
    if person_table_client is None:
        return {}
    try:
        rows = list(person_table_client.query_entities(f"PartitionKey eq '{_escape_odata(user_id)}'"))
    except Exception:
        rows = []
    names = {}
    for row in rows:
        person_id = str(row.get('RowKey') or '').strip()
        if not person_id:
            continue
        name = str(row.get('name') or '').strip()
        names[person_id] = name or f'Person {person_id[:8]}'
    return names


def _smart_album_candidates(user_id: str, rule: str, metadata_rows: List[Dict]) -> List[Dict]:
    groups: Dict[str, Dict] = {}
    person_names = _smart_album_person_names(user_id) if rule == 'person' else {}

    for row in metadata_rows:
        filename = row.get('RowKey')
        if not filename:
            continue
        # Rows read from the local library database carry precomputed datetimes.
        upload_dt = row.get('_upload_dt') or _metadata_upload_date(row)
        capture_dt = row.get('_capture_dt') or _metadata_capture_date(row)

        if rule == 'location':
            city = str(row.get('locationCity') or '').strip()
            country = str(row.get('locationCountry') or '').strip()
            address = str(row.get('address') or '').strip()
            latitude = str(row.get('latitude') or '').strip()
            longitude = str(row.get('longitude') or '').strip()
            # Local spelling ("Malmö, Sweden"), keyed so every stored spelling
            # of the same place ("Malmoe"/"Malmo") lands in one album.
            label = place_names.place_label(city, country) if (city or country) else address
            if not label and latitude and longitude:
                label = f'{latitude[:8]}, {longitude[:8]}'
            key = _normalize_search_phrase(label)
            if key:
                _smart_album_group_push(groups, f'location:{key}', f'Location: {_smart_album_title(label)}', filename, capture_dt)
        elif rule == 'recent-upload':
            if upload_dt == datetime.min.replace(tzinfo=timezone.utc):
                continue
            label = upload_dt.strftime('%b %-d, %Y') if os.name != 'nt' else upload_dt.strftime('%b %#d, %Y')
            key = upload_dt.strftime('%Y-%m-%d')
            _smart_album_group_push(groups, f'upload:{key}', f'Uploaded: {label}', filename, upload_dt)
        elif rule == 'person':
            try:
                people_ids = json.loads(row.get('peopleIds', '[]') or '[]')
            except Exception:
                people_ids = []
            for person_id in dict.fromkeys(str(pid).strip() for pid in people_ids if str(pid).strip()):
                label = person_names.get(person_id) or f'Person {person_id[:8]}'
                _smart_album_group_push(groups, f'person:{person_id}', PERSON_ALBUM_NAME_TEMPLATE.format(_smart_album_title(label)), filename, capture_dt)
                # Carried alongside the group so autocreate_albums can stamp a
                # live rule on the album it creates from this candidate --
                # _smart_album_group_push itself stays rule-agnostic.
                group = groups[f'person:{person_id}']
                group['personId'] = person_id
                group['personLabel'] = label
        elif rule == 'event-window':
            if capture_dt == datetime.min.replace(tzinfo=timezone.utc):
                continue
            label = capture_dt.strftime('%b %-d, %Y') if os.name != 'nt' else capture_dt.strftime('%b %#d, %Y')
            key = capture_dt.strftime('%Y-%m-%d')
            _smart_album_group_push(groups, f'event:{key}', f'Event: {label}', filename, capture_dt)
        elif rule == 'tag-object':
            terms = parse_tags(row.get('tags', '[]')) + parse_json_list(row.get('objects', '[]'))
            for term in dict.fromkeys(terms):
                key = _normalize_search_phrase(term)
                if key:
                    _smart_album_group_push(groups, f'term:{key}', f'Tag/Object: {_smart_album_title(term)}', filename, capture_dt)

    candidates = list(groups.values())
    if rule in {'recent-upload', 'event-window'}:
        candidates.sort(key=lambda item: (item['latest'], len(item['filenames']), item['name']), reverse=True)
    else:
        candidates.sort(key=lambda item: (len(item['filenames']), item['latest'], item['name']), reverse=True)
    return candidates


def _rule_albums_for_person(user_id: str, person_id: str) -> List[Dict]:
    """Person-rule ('live') albums currently following person_id, scoped by
    this user's partition. ruleType/deleted are filtered client-side since
    those properties may be sparse/absent on older or non-rule albums."""
    if albums_table_client is None or not person_id:
        return []
    try:
        rows = list(albums_table_client.query_entities(
            f"PartitionKey eq '{_escape_odata(user_id)}' and rulePersonId eq '{_escape_odata(person_id)}'"))
    except Exception:
        return []
    return [r for r in rows if str(r.get('ruleType') or '') == 'person' and not _coerce_bool(r.get('deleted', False))]


def _resync_person_rule_albums(user_id: str, person_id: str) -> None:
    """Make every live album following person_id match its CURRENT faceIds
    exactly (manual add/remove-photo edits are overridden by design -- "resync
    always wins"). Cheap no-op (one partition-scoped Table query) when no
    album follows this person, which is the common case for most people."""
    rule_albums = _rule_albums_for_person(user_id, person_id)
    if not rule_albums:
        return
    face_ids: List[str] = []
    if person_table_client is not None:
        try:
            person = person_table_client.get_entity(partition_key=user_id, row_key=person_id)
        except ResourceNotFoundError:
            face_ids = []   # the person is genuinely gone -- drain the album rather
                            # than leaving it stuck with stale filenames.
        except Exception:
            # A transient read failure (throttling, network blip) is NOT proof
            # the person is gone -- treating it as one would empty every live
            # album following this person on every passing glitch. Leave
            # membership untouched; the next trigger retries from scratch.
            return
        else:
            try:
                face_ids = json.loads(person.get('faceIds', '[]') or '[]')
            except Exception:
                face_ids = []
    target = set(_filenames_for_face_ids(user_id, face_ids))
    for album_row in rule_albums:
        album_id = str(album_row.get('RowKey') or '')
        if not album_id:
            continue

        def _mutate(entity: Dict, _album_id=album_id) -> Optional[Dict]:
            current = set(album_store.all_names(entity))
            to_remove, to_add = sorted(current - target), sorted(target - current)
            if not to_remove and not to_add:
                return None
            if to_remove:
                album_store.remove(entity, to_remove)
            if to_add:
                try:
                    album_store.add(entity, to_add)
                except album_store.AlbumTooLarge:
                    app.logger.warning('Live person album %s/%s exceeds capacity; some matches dropped',
                                        user_id, _album_id)
            entity['updatedAt'] = datetime.now(timezone.utc).isoformat()
            return entity

        _update_album_entity_with_retry(user_id, album_id, _mutate)


def _resync_person_rule_albums_for_many(user_id: str, person_ids) -> None:
    for pid in dict.fromkeys(str(p) for p in person_ids if p):
        _resync_person_rule_albums(user_id, pid)


def _apply_live_album_rename(user_id: str, person_id: str, new_name: str) -> None:
    """On a person rename, auto-update a live album's name to match -- but
    only if the user hasn't manually renamed the album away from its last
    auto-generated name (compared against the stored ruleLabelSnapshot).
    Membership itself never changes on rename (faceIds are unaffected), so
    there's no resync call here, just the name/snapshot update."""
    for album_row in _rule_albums_for_person(user_id, person_id):
        album_id = str(album_row.get('RowKey') or '')
        if not album_id:
            continue

        def _mutate(entity: Dict) -> Optional[Dict]:
            old_label = str(entity.get('ruleLabelSnapshot') or '')
            expected_name = PERSON_ALBUM_NAME_TEMPLATE.format(_smart_album_title(old_label)) if old_label else None
            if expected_name is not None and str(entity.get('name') or '') != expected_name:
                return None   # user renamed the album away from the auto name -- leave it
            entity['name'] = PERSON_ALBUM_NAME_TEMPLATE.format(_smart_album_title(new_name))
            entity['ruleLabelSnapshot'] = new_name
            entity['updatedAt'] = datetime.now(timezone.utc).isoformat()
            return entity

        _update_album_entity_with_retry(user_id, album_id, _mutate)


EXPLORE_MAX_GROUPS = 24

# Columns the smart-album rules (and the date helpers they call) actually read.
SMART_ALBUM_SELECT = [
    'RowKey', 'locationCity', 'locationCountry', 'address', 'latitude', 'longitude', 'tags', 'objects',
    'peopleIds', 'uploadDate', 'upload_started_at', 'last_processing_update', 'clientLastModified', 'userCaptureDate', 'exifData',
]
CORRUPTED_UPLOAD_SELECT = sorted(set(PHOTO_LIST_SELECT_FIELDS) | {
    'verification_status', 'verification_error', 'last_error', 'upload_sha256_match', 'mimeType', 'corrupted',
})


class ExploreAccumulator:
    """Streaming Places + Things grouping for the Explore page. Grouping and
    normalization mirror _smart_album_candidates's 'location' and 'tag-object'
    rules exactly, so the same city spelled two ways or the same tag in
    different case collapses into one group.

    Memory is bounded by the number of distinct places/tags, NOT by library
    size or row size: a group keeps only its count, label, coordinates and the
    first filename seen. Full metadata is point-read for just the winning
    groups at the end (<= 2 * EXPLORE_MAX_GROUPS photos) -- the old version kept
    a whole metadata row per group, which for thousands of distinct tags was
    thousands of full rows."""

    def __init__(self) -> None:
        self.place_groups: Dict[str, Dict] = {}
        self.thing_groups: Dict[str, Dict] = {}

    def add(self, row: Dict) -> None:
        filename = row.get('RowKey')
        if not filename:
            return
        # Place label/key and the Things allowlist live in explore_things so
        # this and summary_incremental.explore_memberships stay identical.
        import explore_things
        place = explore_things.explore_place(row)
        if place is not None:
            place_key, label = place
            group = self.place_groups.setdefault(place_key, {
                'label': label, 'count': 0, 'filename': filename,
                'latitude': str(row.get('latitude') or '').strip(),
                'longitude': str(row.get('longitude') or '').strip(),
            })
            group['count'] += 1
        for term in explore_things.explore_thing_tags(row):
            term_key = explore_things.normalize_key(term)
            if not term_key:
                continue
            group = self.thing_groups.setdefault(term_key, {
                'label': explore_things.title(term), 'count': 0, 'filename': filename,
            })
            group['count'] += 1

    def finalize(self, user_id: str) -> Dict[str, List[Dict]]:
        pid_to_name, _ = _load_people_name_index(user_id)

        def _top(groups: Dict[str, Dict]) -> List[Dict]:
            return sorted(groups.values(), key=lambda g: g['count'], reverse=True)[:EXPLORE_MAX_GROUPS]

        places, things = _top(self.place_groups), _top(self.thing_groups)
        filenames = list(dict.fromkeys(item['filename'] for item in places + things))
        with ThreadPoolExecutor(max_workers=min(8, max(1, len(filenames)))) as executor:
            fetched = dict(zip(filenames, executor.map(lambda name: _get_metadata_entity(user_id, name), filenames)))

        def _build(items: List[Dict], include_coords: bool) -> List[Dict]:
            results = []
            for item in items:
                metadata = fetched.get(item['filename'])
                if not metadata:
                    continue
                photo = _build_photo_summary(
                    user_id, item['filename'], metadata, include_props=False, pid_to_name=pid_to_name,
                )
                entry: Dict[str, object] = {'label': item['label'], 'count': item['count'], 'photo': photo}
                if include_coords:
                    entry['latitude'] = item['latitude']
                    entry['longitude'] = item['longitude']
                results.append(entry)
            return results

        return {'places': _build(places, True), 'things': _build(things, False)}


def _explore_places_and_things(user_id: str, rows=None) -> Dict[str, List[Dict]]:
    """Places + Things for the Explore page, streamed: ``rows`` is any iterable
    (default: a fresh bounded-memory pass over the library)."""
    accumulator = ExploreAccumulator()
    for row in (rows if rows is not None else iter_library_rows(user_id)):
        accumulator.add(row)
    return accumulator.finalize(user_id)


@catalog_publisher
def refresh_user_explore_summary(user_id: str) -> Optional[Dict[str, object]]:
    """Recompute the Explore Places/Things summary and persist it as a small
    blob (store_explore_summary). Runs on the `tools` role right after it
    (re)builds the lexical index (see routes/tools.py) -- tools is 2vCPU/4Gi
    and already has the freshly-built lexical snapshot cached, so the
    _explore_places_and_things groupBy here reuses that in-memory snapshot
    rather than forcing a reload. Deliberately NOT called from the `backend`
    role's request path: /explore there now only reads the stored summary
    (load_explore_summary), never this, so it never pulls the lexical blob
    into the 1Gi backend. Stamped with the lexical index's sourceVersion so a
    reader can tell which build produced it."""
    key = str(user_id or '').strip()
    if not key:
        return None
    summary = _explore_places_and_things(key)
    lexical_summary = get_index_manifest_summary(key, 'lexical')
    payload = {
        'sourceVersion': (lexical_summary or {}).get('source_version') or datetime.now(timezone.utc).isoformat(),
        'updatedAt': datetime.now(timezone.utc).isoformat(),
        'places': summary.get('places', []),
        'things': summary.get('things', []),
    }
    store_explore_summary(key, payload)
    return payload


@catalog_publisher
def refresh_user_timeline_summary(user_id: str) -> Optional[Dict[str, object]]:
    """Standalone timeline refresh (a bounded-memory pass over the library). The
    index build normally feeds the same accumulator in its single streaming
    pass (see _streaming_lexical_build) instead of calling this."""
    key = str(user_id or '').strip()
    if not key:
        return None
    with perf_instrumentation.span('timeline.refresh', user=key):
        summary = build_timeline_summary(iter_library_rows(key))
    store_timeline_summary(key, summary)
    return summary


@catalog_publisher
def _finalize_library_summaries(user_id: str, db) -> None:
    """Full-build finalization using indexed reduced-row Explore + SQL timeline.

    iter_smart_rows-only test/full-builder adapters remain supported here, not
    in incremental refresh. Real legacy DBs require explicit compaction first.
    """
    import summary_runtime
    explore, timeline = summary_runtime.finalized_payloads(
        db, user_id, accumulator_factory=ExploreAccumulator, allow_full_adapter=True)
    store_explore_summary(user_id, explore)
    store_timeline_summary(user_id, timeline)


@catalog_publisher
def _refresh_library_summaries(user_id: str) -> None:
    """Post-successful-search-drain hook, including drains without compaction.

    Maintenance owns serialization/retries. Never scan a missing legacy schema
    here; surface failure so its dirty work is retained until compaction.
    """
    import search_db
    import summary_runtime
    db = search_db.open_database(user_id)
    if db is None:
        raise RuntimeError('search database unavailable for summary refresh')
    explore, timeline = summary_runtime.finalized_payloads(
        db, user_id, accumulator_factory=ExploreAccumulator)
    summary_runtime.publish_indexed_payloads(
        user_id, explore, timeline, store_explore=store_explore_summary, store_timeline=store_timeline_summary,
        load_explore=load_explore_summary, load_timeline=load_timeline_summary, skip_unchanged=True)


@catalog_publisher
def _streaming_lexical_build(user_id: str, source_version: Optional[str] = None):
    """The 'lexical' step of the index build, replacing the old full-snapshot
    refresh: ONE streaming pass over the table feeding the listing blob, the
    SQLite search database, the Explore summary and the timeline summary (see
    storage_utils.stream_library_artifacts). Memory stays flat in library size."""
    import search_db
    import summary_runtime

    def _factory(version: str, workdir: str):
        return [
            ListingSink(user_id, version, workdir),
            search_db.SearchDbSink(user_id, version, workdir),
            summary_runtime.RawExploreSink(user_id, version, ExploreAccumulator(), store_explore_summary),
            summary_runtime.RawTimelineSink(user_id, version, TimelineAccumulator(), store_timeline_summary),
        ]
    return stream_library_artifacts(user_id, source_version, _factory)


storage_utils_module.LEXICAL_BUILD_HOOK = _streaming_lexical_build
storage_utils_module.SEARCH_SUMMARY_REFRESH_HOOK = _refresh_library_summaries
import library_build as _library_build_module
_library_build_module.FINALIZE_HOOK = _finalize_library_summaries
def _request_scoped_index_build(user_id: str, kind: Optional[str] = None):
    import index_updates
    scope = index_updates.scope_for_index(kind) if kind is not None else 'full'
    return enqueue_index_build(user_id, reason='serving-process', scope=scope)


storage_utils_module.INDEX_BUILD_REQUEST_HOOK = _request_scoped_index_build
storage_utils_module.METADATA_INDEX_REQUEST_HOOK = lambda user_id, scope: dispatch_scoped_rebuild(
    user_id, 'metadata-change', scope)
storage_utils_module.PEOPLE_EMBEDDING_MODEL_VERSION_HOOK = lambda: FACE_CLUSTER_EMBEDDING_VERSION


SUGGESTION_UNNAMED_FACE_THRESHOLD = int(os.getenv('SUGGESTION_UNNAMED_FACE_THRESHOLD', '10'))




def _public_album_share_meta(entity: Optional[Dict], token: str) -> Dict[str, str]:
    """Build the OG/Twitter preview values for a public album's share page.

    Crawlers (iMessage/WhatsApp/Slack link unfurlers) fetch this page without
    running JS, so an access-code-protected album must stay fully generic here
    -- a bot can never supply the code, so it must not learn the album's name
    or see a real photo either.
    """
    spa_base = _get_spa_base_url()
    fallback_image = f'{spa_base}/og-image.png'
    valid = bool(entity) and _coerce_bool(entity.get('isPublic', False)) and not _album_is_expired(entity)
    if not valid:
        return {
            'title': 'Shared album',
            'description': 'This shared album link is no longer available.',
            'image': fallback_image,
            'image_is_fallback': 'true',
        }
    if _album_access_code(entity):
        return {
            'title': 'Shared album (locked)',
            'description': 'This album is protected by an access code.',
            'image': fallback_image,
            'image_is_fallback': 'true',
        }
    name = str(entity.get('name') or '').strip() or 'Shared album'
    filenames = _album_filenames(entity)
    photo_count = len(filenames)
    description = f'{photo_count} photo{"s" if photo_count != 1 else ""} shared on Keepsake.'
    image = fallback_image
    image_is_fallback = True
    if filenames:
        # /public/photos/<token>/share-preview/<filename> always returns a
        # properly link-preview-sized JPEG (2048px/~3.9MB bound) regardless of
        # source format/resolution -- the raw thumbnail (120x120) is too small
        # for WhatsApp/Facebook's crawler and the full original can be 10MB+.
        first_name = filenames[0]
        image = f"{request.host_url.rstrip('/')}/public/photos/{token}/share-preview/{first_name}"
        image_is_fallback = False
    return {
        'title': name,
        'description': description,
        'image': image,
        'image_is_fallback': 'true' if image_is_fallback else '',
    }


def _render_public_album_share_page(meta: Dict[str, str], redirect_url: str) -> str:
    title = html.escape(meta['title'])
    description = html.escape(meta['description'])
    image = html.escape(meta['image'], quote=True)
    redirect = html.escape(redirect_url, quote=True)
    redirect_js = json.dumps(redirect_url)
    spa_base = redirect_url.split('/public/album/', 1)[0].rstrip('/')
    health_url = json.dumps(f'{spa_base}/health')
    # The branded fallback image is a fixed 1200x630 asset; a real photo
    # thumbnail's rendered size varies with its source aspect ratio (thumbnails
    # are generated bounded within 120x120, not cropped to a fixed box), so we
    # only advertise dimensions when we know them.
    dimensions_html = ''
    if meta.get('image_is_fallback'):
        dimensions_html = (
            '\n<meta property="og:image:width" content="1200" />'
            '\n<meta property="og:image:height" content="630" />'
        )
    return f'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>{title}</title>
<meta name="description" content="{description}" />
<meta property="og:type" content="website" />
<meta property="og:site_name" content="Keepsake" />
<meta property="og:title" content="{title}" />
<meta property="og:description" content="{description}" />
<meta property="og:image" content="{image}" />{dimensions_html}
<meta name="twitter:card" content="summary_large_image" />
<meta name="twitter:title" content="{title}" />
<meta name="twitter:description" content="{description}" />
<meta name="twitter:image" content="{image}" />
<style>
body {{
  min-height: 100vh;
  margin: 0;
  display: grid;
  place-items: center;
  background: #f5f1ea;
  color: #1d1a16;
  font: 15px -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
}}
main {{
  width: min(420px, calc(100vw - 48px));
  text-align: center;
}}
.mark {{
  position: relative;
  display: inline-grid;
  place-items: center;
  width: 72px;
  height: 72px;
  margin-bottom: 16px;
}}
.badge {{
  display: grid;
  place-items: center;
  width: 48px;
  height: 48px;
  border-radius: 15px;
  background: #2f5d82;
  color: #ffffff;
}}
.ring {{
  position: absolute;
  inset: 0;
  border-radius: 50%;
  border: 3px solid rgba(47, 93, 130, 0.12);
  border-top-color: #2f5d82;
  animation: spin 0.8s linear infinite;
}}
h1 {{
  margin: 0 0 8px;
  font-size: 22px;
}}
p {{
  margin: 0 0 18px;
  color: #555;
}}
a {{
  color: #2f5d82;
  font-weight: 700;
}}
@keyframes spin {{ to {{ transform: rotate(360deg); }} }}
@media (prefers-reduced-motion: reduce) {{ .ring {{ animation-duration: 2.4s; }} }}
@media (prefers-color-scheme: dark) {{
  body {{ background: #131316; color: #ede7da; }}
  p {{ color: #a39b8c; }}
  a {{ color: #7aaed3; }}
  .badge {{ background: #7aaed3; color: #0c1924; }}
  .ring {{ border-color: rgba(122, 174, 211, 0.16); border-top-color: #7aaed3; }}
}}
</style>
</head>
<body>
<main>
  <span class="mark" aria-hidden="true">
    <span class="badge"><svg width="27" height="27" viewBox="0 0 24 24" fill="currentColor"><path d="M12 19.5s-7-4.3-7-9.4A3.9 3.9 0 0 1 12 7.8a3.9 3.9 0 0 1 7 2.3c0 5.1-7 9.4-7 9.4z" /></svg></span>
    <span class="ring"></span>
  </span>
  <h1>Opening shared album</h1>
  <p id="status">Starting the album viewer...</p>
  <a href="{redirect}">Open album</a>
</main>
<script>
(function () {{
  var target = {redirect_js};
  var health = {health_url};
  var status = document.getElementById('status');
  var attempts = 0;
  function openAlbum() {{
    window.location.replace(target);
  }}
  function retry() {{
    attempts += 1;
    if (status && attempts === 2) {{
      status.textContent = 'Waking the album viewer...';
    }}
    fetch(health, {{ cache: 'no-store', mode: 'no-cors' }})
      .then(openAlbum)
      .catch(function () {{
        if (attempts >= 12) {{
          openAlbum();
          return;
        }}
        window.setTimeout(retry, Math.min(8000, 700 * Math.pow(1.6, attempts)));
      }});
  }}
  retry();
}}());
</script>
</body>
</html>'''


def _find_public_album_by_token(token: str) -> Optional[Dict]:
    """The public album a share token opens, or None. A stopped library's links
    show as unavailable until it is resumed; the tokens themselves are kept."""
    entity = _find_album_by_share_token(token)
    if entity is not None and _library_is_suspended(str(entity.get('PartitionKey') or '')):
        return None
    return entity


def _find_album_by_share_token(token: str) -> Optional[Dict]:
    if not albums_table_client or not token:
        return None
    index_row = None
    if album_token_index_table_client is not None:
        try:
            index_row = album_token_index_table_client.get_entity(partition_key=token, row_key='owner')
        except Exception:
            index_row = None
    if index_row is not None:
        entity = _load_album_entity(str(index_row.get('userId') or ''), str(index_row.get('albumId') or ''))
        if entity is not None and str(entity.get('publicToken') or '') == token:
            return entity
        # Stale index row: the album was deleted, un-shared, or re-shared with a
        # new token since this row was written. Self-heal instead of trusting it
        # forever, then fall through to the scan below in case the token is
        # actually valid but predates this index (pre-backfill).
        _delete_album_token_index(token)
    # Fallback: unscoped scan, for tokens created before this index existed and
    # not yet covered by backfill_album_token_index.py. Off by default: this
    # endpoint is unauthenticated, so every random token would otherwise cost a
    # full albums-table scan.
    if os.getenv('ALBUM_TOKEN_SCAN_FALLBACK', 'false').lower() not in ('1', 'true', 'yes'):
        return None
    safe = _escape_odata(token)
    try:
        rows = list(albums_table_client.query_entities(f"publicToken eq '{safe}'"))
    except Exception:
        rows = []
    if not rows:
        return None
    row = rows[0]
    _store_album_token_index(token, str(row.get('PartitionKey') or ''), str(row.get('RowKey') or ''))
    return row


def _public_photo_urls(token: str, filename: str, blob_name: Optional[str] = None,
                       thumbnail_blob: Optional[str] = None, grid_blob: Optional[str] = None) -> Dict[str, str]:
    # The shrunk preview is the default lightbox image for every non-video photo now
    # (see getMainMediaPath in PhotoViewer.tsx), not just RAW/HEIC/JXL. previewUrl must
    # therefore be populated here for every image, or the frontend falls back to its
    # hardcoded `/api/photos/preview/...` path -- an authenticated route anonymous
    # album visitors can't reach, which 404s and silently downgrades the lightbox to
    # the low-res thumbnail instead.
    preview_url = f'/public/photos/{token}/preview/{filename}' if not is_video_file(filename) else ''
    # Same reasoning as preview_url above, for the lightbox's FR button: for
    # RAW files it hardcodes a call to /api/photos/raw-full-preview/<filename>
    # (an authenticated-only route) unless this field is present -- see
    # getMainMediaPath/fetchFullResolution in PhotoViewer.tsx.
    ext = filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''
    is_raw = ext in RAW_EXTENSIONS_RAWPY or ext in RAW_EXTENSIONS_CINEMA
    raw_full_preview_url = f'/public/photos/{token}/raw-full-preview/{filename}' if is_raw else ''
    # Direct SAS URLs point at storage, so they must name the physical blob (the
    # anonymous UUID for anonymized photos). The proxy fallbacks keep the original
    # filename since the public routes resolve the anonymous id internally.
    physical_name = blob_name or filename
    # Day-stable SAS so shared-album thumbnails stay browser-cacheable; the
    # album link itself is the long-lived bearer secret, so a day-scoped blob
    # URL doesn't widen exposure.
    try:
        image_url, _ = _create_stable_read_sas_url(
            BLOB_IMAGE_CONTAINER, physical_name, download_filename=filename,
            content_type=_forced_media_content_type('image', filename),
        )
    except Exception:
        image_url = f'/public/photos/{token}/image/{filename}'
    try:
        # The thumbnail may live under a derivative name (artifact receipt), not the
        # original's physical name -- signing the latter yields a 404 blob URL.
        thumbnail_url, _ = _create_stable_read_sas_url(
            BLOB_THUMBNAIL_CONTAINER, thumbnail_blob or physical_name,
            content_type=_forced_media_content_type('thumbnail'),
        )
    except Exception:
        thumbnail_url = f'/public/photos/{token}/thumbnail/{filename}'
    # The sharp grid-tile image (grid_images.py), only for photos that have one:
    # the page lists it in srcset, which must never offer a missing size.
    grid_url = ''
    if grid_blob:
        try:
            grid_url, _ = _create_stable_read_sas_url(
                BLOB_THUMBNAIL_CONTAINER, grid_blob, content_type=_forced_media_content_type('grid'),
            )
        except Exception:
            grid_url = f'/public/photos/{token}/grid/{filename}'
    return {
        'url': image_url,
        'thumbnailUrl': thumbnail_url,
        'gridUrl': grid_url,
        'previewUrl': preview_url,
        'rawFullPreviewUrl': raw_full_preview_url,
    }


def _load_photos_for_filenames(user_id: str, filenames: List[str]) -> List[Dict]:
    """Photo summaries for ``filenames`` in the given order, trashed/missing ones skipped.

    Rows are read in batches (``RowKey eq .. or ..``, 15 per query, in parallel) and summarised in
    one pass -- this used to be one sequential point read per photo, so opening a 1,000-photo album
    was ~1,000 round trips."""
    names = [str(n) for n in filenames]
    if not names:
        return []
    pid_to_name, _ = _load_people_name_index(user_id)
    fetched = _get_metadata_entities(user_id, names)
    items = [
        (name, fetched[name]) for name in names
        if isinstance(fetched.get(name), dict) and fetched[name].get('processing_state') != 'deleted'
    ]
    return _build_photo_summaries_page(user_id, items, pid_to_name)


@app.after_request
def add_cors_headers(response):
    origin = request.headers.get('Origin')
    if origin:
        origin = origin.rstrip('/')
        if _origin_is_allowed(origin):
            response.headers['Access-Control-Allow-Origin'] = origin
            response.headers['Vary'] = 'Origin'
            # Required for the browser to honor a credentialed (withCredentials)
            # cross-origin request -- e.g. the public-album access-code POST,
            # which needs its Set-Cookie grant actually stored so the (also
            # cross-origin) <img src> preview/image/thumbnail routes can read
            # it back. Safe to pair with credentials here specifically because
            # the origin is echoed only after _origin_is_allowed, never '*'.
            response.headers['Access-Control-Allow-Credentials'] = 'true'
    response.headers['Access-Control-Allow-Methods'] = 'GET, POST, PUT, DELETE, OPTIONS'
    response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization, X-Upload-Id, X-Filename, Content-Range, X-Request-ID, X-Client-View, X-Client-Session'
    response.headers['Access-Control-Expose-Headers'] = 'X-Request-ID, Server-Timing'
    _apply_security_headers(response)
    return response


def _apply_security_headers(response):
    """Baseline hardening headers applied to every response."""
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('X-Frame-Options', 'DENY')
    response.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
    response.headers.setdefault('Cross-Origin-Resource-Policy', 'same-site')
    response.headers.setdefault('Permissions-Policy', 'camera=(), microphone=(), geolocation=(), payment=(), usb=()')
    mimetype = (response.mimetype or '').lower()
    # The API serves data, never documents: forbid script/frames outright so a
    # response that is ever rendered directly can't execute anything. Applies to
    # text/html too (a route that genuinely needs a looser policy, like the
    # public-album share page's inline style/script, sets its own header before
    # this runs -- setdefault leaves that alone).
    response.headers.setdefault('Content-Security-Policy', "default-src 'none'; frame-ancestors 'none'")
    if mimetype != 'text/html':
        # Authenticated JSON can hold personal data; keep it out of shared and
        # disk caches unless the route chose a caching policy (or ETag) itself.
        if (mimetype == 'application/json' and request.headers.get('Authorization')
                and 'Cache-Control' not in response.headers and 'ETag' not in response.headers):
            response.headers['Cache-Control'] = 'no-store'
    # Only advertise HSTS over genuinely secure (HTTPS) requests so local http
    # development is unaffected.
    if request.is_secure:
        response.headers.setdefault(
            'Strict-Transport-Security', 'max-age=31536000; includeSubDomains'
        )
    return response


# Body-size caps by content type. Upload chunks (octet-stream) are bounded by the
# upload routes themselves; JSON is never legitimately large, and the auth
# endpoints are reachable without a token.
MAX_JSON_BODY_BYTES = int(os.getenv('MAX_JSON_BODY_BYTES', str(16 * 1024 * 1024)))
MAX_AUTH_BODY_BYTES = int(os.getenv('MAX_AUTH_BODY_BYTES', str(64 * 1024)))


@app.before_request
def _limit_json_body_size():
    length = request.content_length
    if length is None or request.method not in ('POST', 'PUT', 'PATCH'):
        return None
    path = request.path
    if path.startswith(('/auth/', '/api/auth/', '/public/', '/api/library/invite')):
        limit = MAX_AUTH_BODY_BYTES
    elif request.mimetype == 'application/json':
        limit = MAX_JSON_BODY_BYTES
    else:
        return None
    if length > limit:
        return jsonify({'error': 'Request body too large'}), 413
    return None


# Per-client-IP request budgets for the routes reachable without a session.
# Counters are per replica and in memory (fixed one-minute window, bounded), so
# this is a backstop against scripted hammering, not an exact global quota; the
# login/invite throttles stay the authority for credential guessing.
_ANON_LIMIT_WINDOW_SECONDS = 60
_ANON_LIMITS = (
    (('/auth/', '/api/auth/'), 'auth', int(os.getenv('ANON_AUTH_RATE_PER_MINUTE', '40'))),
    (('/public/', '/api/public/'), 'public', int(os.getenv('ANON_PUBLIC_RATE_PER_MINUTE', '1500'))),
)
_ANON_MAX_TRACKED = 20000
_anon_counters: Dict[str, list] = {}
_anon_lock = threading.Lock()


def _anon_rate_limited(path: str, ip: str, now: Optional[float] = None) -> Optional[int]:
    """Return seconds until the window resets when ``ip`` is over budget, else None."""
    for prefixes, bucket, limit in _ANON_LIMITS:
        if limit > 0 and path.startswith(prefixes):
            break
    else:
        return None
    now = time.time() if now is None else now
    key = f'{bucket}:{ip}'
    with _anon_lock:
        entry = _anon_counters.get(key)
        if entry is None or now - entry[0] >= _ANON_LIMIT_WINDOW_SECONDS:
            if len(_anon_counters) >= _ANON_MAX_TRACKED:
                for stale in [k for k, v in _anon_counters.items() if now - v[0] >= _ANON_LIMIT_WINDOW_SECONDS]:
                    del _anon_counters[stale]
                if len(_anon_counters) >= _ANON_MAX_TRACKED:
                    return None  # fail open rather than grow without bound
            entry = _anon_counters[key] = [now, 0]
        entry[1] += 1
        if entry[1] > limit:
            return max(1, int(_ANON_LIMIT_WINDOW_SECONDS - (now - entry[0])))
    return None


@app.before_request
def _limit_anonymous_request_rate():
    if request.method == 'OPTIONS':
        return None
    retry = _anon_rate_limited(request.path, request.remote_addr or '', None)
    if retry is None:
        return None
    resp = jsonify({'error': 'Too many requests. Please slow down.'})
    resp.status_code = 429
    resp.headers['Retry-After'] = str(retry)
    return resp


@app.before_request
def handle_preflight():
    # Ensure CORS preflight requests get a successful response before route handling.
    if request.method == 'OPTIONS':
        origin = request.headers.get('Origin')
        resp = Response('', status=204)
        if origin:
            origin = origin.rstrip('/')
            if _origin_is_allowed(origin):
                resp.headers['Access-Control-Allow-Origin'] = origin
                resp.headers['Vary'] = 'Origin'
                resp.headers['Access-Control-Allow-Credentials'] = 'true'
        resp.headers['Access-Control-Allow-Methods'] = 'GET, POST, PUT, DELETE, OPTIONS'
        resp.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization, X-Upload-Id, X-Filename, Content-Range, X-Request-ID, X-Client-View, X-Client-Session'
        # Without this, the browser re-preflights every method+headers
        # combination on every call (observed live: OPTIONS was 39% of all
        # backend requests during a bulk upload), doubling load on the same
        # thread pool that's already contended. Browsers clamp this to their
        # own ceiling (Chromium 7200s, Firefox 86400s) regardless of the
        # value sent, so one high number is safe everywhere.
        resp.headers['Access-Control-Max-Age'] = '86400'
        return resp


# ---------------------------------------------------------------------------
# Single-owner password authentication endpoints (AUTH_MODE=password).
# ---------------------------------------------------------------------------
def _password_mode_guard():
    if AUTH_MODE != 'password':
        return jsonify({'error': 'Password authentication is not enabled on this deployment.'}), 400
    return None


# ---------------------------------------------------------------------------
# Shared-library membership: invites, acceptance, switching, and management.
# All owner-gated actions operate on the caller's *active* library and require
# the caller to be that library's owner.
# ---------------------------------------------------------------------------
def _require_owner_context(require_auth: bool = True):
    """(account_id, library_id, None) if the caller owns their active library,
    else (None, None, error_response)."""
    account_id, library_id, error = _require_library_context(require_auth=require_auth)
    if error:
        return None, None, error
    if library_store is None or not library_store.is_owner(account_id, library_id):
        return None, None, (jsonify({'error': 'Only the library owner can do that.'}), 403)
    return account_id, library_id, None


def _member_view(library_id: str, account_id: str) -> List[Dict]:
    members = library_store.list_library_members(library_id)
    out = []
    for m in members:
        account = library_store.get_user(m['userId']) or {}
        out.append({
            'userId': m['userId'],
            'email': str(account.get('email') or ''),
            'isOwner': m['isOwner'],
            'isSelf': m['userId'] == account_id,
        })
    out.sort(key=lambda m: (not m['isOwner'], m['email'].lower()))
    return out


def _cleanup_row_batches(rows, size=100):
    """Consume paged table results without retaining a library-wide list."""
    batch = []
    for row in rows:
        batch.append(row)
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch


def _cleanup_delete_row(client, row, *, quiesced_check=None) -> None:
    """Retry idempotent deletes; do not report a successful incomplete wipe."""
    for attempt in range(3):
        try:
            if quiesced_check is None:
                client.delete_entity(partition_key=row['PartitionKey'], row_key=row['RowKey'])
            else:
                from automatic_index_updates import quiesced_source_cleanup
                with quiesced_source_cleanup(row['PartitionKey'], quiesced_check):
                    client.delete_entity(partition_key=row['PartitionKey'], row_key=row['RowKey'])
            return
        except ResourceNotFoundError:
            return
        except Exception:
            if attempt == 2:
                app.logger.exception('Library cleanup failed deleting %s/%s', row['PartitionKey'], row['RowKey'])
                raise


def _cleanup_library_shadow_rows(library_id: str) -> None:
    """Delete derived lookups before the authoritative people are removed.

    The final userId query is deliberately a cleanup-only table scan: it also
    finds orphan membership partitions whose person was already deleted. Normal
    membership writes/reads must never use this library-wide fallback.
    """
    pk = _escape_odata(library_id)
    try:
        if filename_owners_table_client is not None:
            # Ownership partitions are filenames, with library IDs as RowKey.
            # Cleanup-only streamed scan also catches orphaned metadata names;
            # never use a library PartitionKey or remove another owner's row.
            from automatic_index_updates import current_cleanup_check
            check = current_cleanup_check(library_id)
            for row in filename_owners_table_client.query_entities(
                    f"RowKey eq '{pk}'", select=['PartitionKey', 'RowKey']):
                if check is not None:
                    check()
                _cleanup_delete_row(filename_owners_table_client, row)
                if check is not None:
                    check()
        if face_by_filename_table_client is not None:
            for row in face_by_filename_table_client.query_entities(
                    f"PartitionKey eq '{pk}'", select=['PartitionKey', 'RowKey']):
                _cleanup_delete_row(face_by_filename_table_client, row)
        if person_members_table_client is not None:
            if person_table_client is not None:
                for person in person_table_client.query_entities(
                        f"PartitionKey eq '{pk}'", select=['RowKey']):
                    for row in person_members_table_client.query_entities(
                            f"PartitionKey eq '{_escape_odata(person['RowKey'])}'",
                            select=['PartitionKey', 'RowKey']):
                        _cleanup_delete_row(person_members_table_client, row)
            for row in person_members_table_client.query_entities(
                    f"userId eq '{pk}'", select=['PartitionKey', 'RowKey']):
                _cleanup_delete_row(person_members_table_client, row)
    except Exception:
        app.logger.exception('Library shadow cleanup failed for %s; retry required', library_id)
        raise


@serialize_catalog
@quiesced_cleanup
def _purge_library_data(library_id: str) -> None:
    """Best-effort delete of every data row in a library's partition across the
    photo tables. Image/thumbnail blobs are content-addressed (and may be shared
    across libraries), so they are intentionally left to a separate GC pass.

    The image_names table is included so no anonymous_id -> original_filename
    mapping (which still holds the plaintext filename) outlives the library."""
    import processing_cleanup
    if storage_utils_module.DURABLE_INDEX_UPDATES:
        _require_quiesced_index_purge(library_id)
    processing_cleanup.begin_library_cleanup(jobs_table_client,metadata_table_client,library_id)
    pk = _escape_odata(library_id)
    _cleanup_library_shadow_rows(library_id)
    for client in (metadata_table_client, face_table_client, person_table_client,
                   albums_table_client, merge_table_client, image_names_table_client,
                   hash_index_table_client, embeddings_table_client):
        if client is None:
            continue
        try:
            for row in client.query_entities(f"PartitionKey eq '{pk}'", select=['PartitionKey', 'RowKey']):
                _cleanup_delete_row(client, row)
        except Exception as exc:
            app.logger.warning('Purge skipped a table for %s: %s', library_id, exc)
            if storage_utils_module.DURABLE_INDEX_UPDATES or _library_cut_over_to_waves(library_id):
                raise
    try:
        invalidate_image_names_cache(library_id)
    except Exception:
        pass

    processing_cleanup.collect_library_artifacts(jobs_table_client,storage_utils_module,metadata_table_client,library_id,purge=True)
    if storage_utils_module.DURABLE_INDEX_UPDATES:
        quiesced_user_index_artifact_purge(library_id)
    processing_cleanup.finish_library_cleanup(jobs_table_client,library_id,purged=True)


# ---------------------------------------------------------------------------
# Library "clean": wipe all photo/video content (metadata, faces, people,
# albums, merges, blobs, vector index) for a library while leaving the
# library, its membership, and every account intact. Distinct from
# `/api/library` DELETE above, which tears down the library + owner account.
#
# Gated behind an emailed, single-use token per required approver so a
# compromised session alone can't trigger it: the owner always confirms, and
# if the library has other members, one of them (picked at random) must also
# confirm before the wipe runs.
# ---------------------------------------------------------------------------
def _delete_cover_blobs_for_library(library_id: str) -> None:
    """Face-cover crops are namespaced under a per-library hash prefix (unlike
    image/thumbnail blobs, they are never content-shared across libraries), so
    the whole prefix can be safely deleted."""
    if blob_service_client is None or not BLOB_COVER_CONTAINER:
        return
    prefix = hashlib.sha256(str(library_id).encode('utf-8')).hexdigest()[:16] + '/'
    try:
        container = blob_service_client.get_container_client(BLOB_COVER_CONTAINER)
        for blob in container.list_blobs(name_starts_with=prefix):
            try:
                container.delete_blob(blob.name)
            except Exception:
                pass
    except Exception as exc:
        app.logger.warning('Cover blob cleanup skipped for %s: %s', library_id, exc)


def _notify_cleanup_completed(library_id: str, summary: Dict) -> None:
    """Send cleanup completion notifications to all library members."""
    try:
        if not email_utils.is_configured():
            return
        meta = library_store.get_library(library_id) or {}
        members = library_store.list_library_members(library_id) or []
        photos_deleted = summary.get('photosDeleted', 0)

        for member in members:
            try:
                member_email = str((library_store.get_user(member.get('userId')) or {}).get('email') or '')
                if not member_email:
                    continue
                email_utils.send_library_cleanup_complete_email(
                    member_email,
                    library_name=str(meta.get('name') or ''),
                    photos_deleted=photos_deleted,
                )
            except Exception as exc:
                app.logger.warning('Failed to send cleanup completion email to %s: %s', member.get('userId'), exc)
    except Exception as exc:
        app.logger.warning('Cleanup completion notification failed for %s: %s', library_id, exc)


def _reconcile_stale_library_cleanup(library_id: str, *, job_id: str = '', job_row: Optional[Dict] = None) -> Optional[str]:
    """Convert very old in-progress cleanup state into a failed terminal state.

    Returns the failure reason when a stale state is reconciled, else ``None``.
    """
    if library_store is None:
        return None
    meta = library_store.get_library(library_id) or {}
    if str(meta.get('lastCleanupStatus') or '') != 'in_progress':
        return None
    started_at = int(meta.get('lastCleanupStartTime') or 0)
    if started_at <= 0:
        # A row stuck 'in_progress' with no start time can never age out on the
        # elapsed check below, so it would block uploads forever. Fall back to the
        # last recorded cleanup time; if there is none either, treat it as stale
        # immediately — a genuinely running job always records a start time.
        started_at = int(meta.get('lastCleanupTime') or 0)
        if started_at <= 0:
            started_at = int(time.time()) - LIBRARY_CLEAN_MAX_IN_PROGRESS_SECONDS
    elapsed = int(time.time()) - started_at
    if elapsed < LIBRARY_CLEAN_MAX_IN_PROGRESS_SECONDS:
        return None
    reason = (
        'Cleanup timed out after '
        f'{LIBRARY_CLEAN_MAX_IN_PROGRESS_SECONDS} seconds. Please retry cleanup.'
    )
    library_store.set_cleanup_failed(library_id, reason)
    if job_id:
        try:
            row_user_id = str((job_row or {}).get('userId') or '')
            _upsert_job_status(
                job_id,
                row_user_id or str(meta.get('ownerUserId') or ''),
                'library_clean',
                'failed',
                error=reason,
                libraryId=library_id,
            )
        except Exception:
            app.logger.debug('Could not mark stale cleanup job %s as failed', job_id)
    return reason


def _active_library_cleanup_job(library_id: str) -> Optional[Dict]:
    """Return the active queued/running cleanup job row for a library, if any.

    library_clean jobs are partitioned by libraryId (see _job_partition_key)
    rather than the initiating user's userId, since any member of a shared
    library must be able to check this regardless of who started the job --
    so this is a scoped partition query, not a fleet-wide scan.
    """
    if jobs_table_client is None or not library_id:
        return None
    safe_library_id = str(library_id)
    try:
        rows = list(jobs_table_client.query_entities(f"PartitionKey eq '{_escape_odata(safe_library_id)}'"))
    except Exception:
        return None
    for row in rows:
        if str(row.get('jobType') or '') != 'library_clean':
            continue
        if str(row.get('status') or '').lower() not in {'queued', 'running'}:
            continue
        return row
    return None


def _reconcile_in_progress_from_job_row(library_id: str, meta: Dict) -> bool:
    """Self-correct a library cached as 'in_progress' that has no active job.

    Trusts the authoritative ``jobs`` row recorded in ``lastCleanupJobId``: if
    that job already finished (done/failed), the library row is moved to the
    matching terminal state and ``True`` is returned so the caller stops blocking
    uploads. Returns ``False`` when the job row is missing or not yet terminal,
    leaving the (conservative) time-based backstop in charge.

    This closes the window where a worker's terminal write lost a race with a
    stale in-progress write and left uploads blocked until the 4h timeout.
    """
    if library_store is None:
        return False
    job_id = str((meta or {}).get('lastCleanupJobId') or '')
    if not job_id:
        return False
    row = _get_job_row(library_id, job_id)
    if row is None:
        return False
    status = str(row.get('status') or '').lower()
    if status == 'done':
        result = row.get('result')
        if isinstance(result, str):
            try:
                result = json.loads(result)
            except Exception:
                result = {}
        if not isinstance(result, dict):
            result = {}
        library_store.set_cleanup_completed(
            library_id,
            int(result.get('photosDeleted') or 0),
            int(result.get('blobsDeleted') or 0),
        )
        return True
    if status == 'failed':
        library_store.set_cleanup_failed(library_id, str(row.get('error') or 'cleanup failed'))
        return True
    return False


def _library_cleanup_block_reason(library_id: str) -> Optional[str]:
    """Return a user-facing reason when uploads must be blocked for cleanup.

    Gated on the library's own lastCleanupStatus (one cheap point-read)
    before touching _active_library_cleanup_job's full 'jobs'-partition scan
    below: that scan pulls and deserializes every job-status row for the
    whole account (213k+ rows and growing on a long-running account,
    confirmed live via Log Analytics phase-timing logs to cost 17-33s per
    call), and this function ran on EVERY init-batch/finalize-batch/
    client-processing request -- dominating upload latency end to end, not
    any of the actual per-file work. set_cleanup_in_progress (the sole
    writer of 'in_progress') is called synchronously in the same request
    that enqueues a cleanup job, before that request returns, so this gate
    can't race a job that's genuinely active: lastCleanupStatus always
    reflects reality by the time any *other* request observes it.
    """
    meta = library_store.get_library(library_id) if library_store is not None else {}
    if str((meta or {}).get('lastCleanupStatus') or '') != 'in_progress':
        return None

    stale_reason = _reconcile_stale_library_cleanup(library_id)
    if stale_reason:
        return None

    active_job = _active_library_cleanup_job(library_id)
    if active_job is None:
        # Cached 'in_progress' but nothing is actually queued/running. Trust the
        # recorded job row and reconcile, rather than blocking uploads on a stale
        # flag until the timeout fires.
        if _reconcile_in_progress_from_job_row(library_id, meta or {}):
            return None
        return 'Cleanup is still running for this library. Please wait until it finishes before uploading.'

    updated_at = _parse_iso_date(str(active_job.get('updatedAt') or ''))
    if updated_at is None:
        reason = (
            'Cleanup timed out after '
            f'{LIBRARY_CLEAN_MAX_IN_PROGRESS_SECONDS} seconds. Please retry cleanup.'
        )
        try:
            row_library_id = str(active_job.get('libraryId') or library_id)
            _upsert_job_status(
                str(active_job.get('jobId') or ''),
                str(active_job.get('userId') or ''),
                'library_clean',
                'failed',
                error=reason,
                libraryId=row_library_id,
            )
            if library_store is not None:
                library_store.set_cleanup_failed(row_library_id, reason)
        except Exception:
            pass
        return None

    elapsed = (datetime.now(timezone.utc) - updated_at).total_seconds()
    if elapsed >= LIBRARY_CLEAN_MAX_IN_PROGRESS_SECONDS:
        reason = (
            'Cleanup timed out after '
            f'{LIBRARY_CLEAN_MAX_IN_PROGRESS_SECONDS} seconds. Please retry cleanup.'
        )
        try:
            row_library_id = str(active_job.get('libraryId') or library_id)
            _upsert_job_status(
                str(active_job.get('jobId') or ''),
                str(active_job.get('userId') or ''),
                'library_clean',
                'failed',
                error=reason,
                libraryId=row_library_id,
            )
            if library_store is not None:
                library_store.set_cleanup_failed(row_library_id, reason)
        except Exception:
            pass
        return None

    # NOTE: deliberately do NOT write cleanup state here. An upload attempt must
    # never move the library *into* in_progress: `_active_library_cleanup_job`
    # reads the jobs partition, so between that read and a write here the job can
    # finish, and re-stamping in_progress would clobber the worker's terminal
    # write (and re-arm the timeout), stranding uploads. The enqueue path is the
    # sole writer that sets in_progress.
    return 'Cleanup is still running for this library. Please wait until it finishes before uploading.'


@serialize_catalog
def _require_quiesced_index_purge(library_id):
    from index_artifact_cleanup import artifact_catalog_serialization
    import automatic_index_updates as automatic
    with artifact_catalog_serialization(library_id, storage=storage_utils_module) as guard:
        automatic.quiescence_check(library_id, guard=guard)()


@serialize_catalog
def quiesced_user_index_artifact_purge(library_id):
    from index_artifact_cleanup import artifact_catalog_serialization, purge_quiesced_library_artifacts
    import automatic_index_updates as automatic
    with artifact_catalog_serialization(library_id, storage=storage_utils_module) as guard:
        check = automatic.quiescence_check(library_id, guard=guard)
        return purge_quiesced_library_artifacts(storage_utils_module, jobs_table_client,
                                               library_id, quiesced_check=check)


@serialize_catalog
@quiesced_cleanup
def _execute_library_clean(library_id: str) -> Dict:
    """Delete every photo/video and its derived data for a library. Runs on the
    queue-scaled worker (see _enqueue_library_clean_job) since it walks the
    library's full metadata partition, mirroring the existing clustering jobs'
    "don't do full scans inline" rule. Both engines run under the same catalog
    lock and quiescence proof."""
    if LIBRARY_CLEAN_ENGINE == 'legacy':
        return _legacy_library_clean(library_id)
    return _dedicated_library_clean(library_id)


# The running clean's job id, so the dedicated clean can report progress on its job row.
_LIBRARY_CLEAN_JOB: ContextVar = ContextVar('library_clean_job', default='')


def _library_clean_stores(library_id: str, check) -> 'library_clean.Stores':
    import library_clean
    clients = {
        'metadata': metadata_table_client, 'embeddings': embeddings_table_client,
        'face_embeddings': face_embeddings_table_client, 'faces': face_table_client,
        'face_by_filename': face_by_filename_table_client, 'people': person_table_client,
        'person_members': person_members_table_client, 'albums': albums_table_client,
        'album_members': album_members_table_client, 'album_tokens': album_token_index_table_client,
        'merges': merge_table_client, 'image_names': image_names_table_client, 'hashes': hash_index_table_client,
        'filename_owners': filename_owners_table_client, 'trash': trash_index_table_client,
        'workbench': workbench_actions_table_client, 'jobs': jobs_table_client,
        'people_dirty': people_dirty_set_table_client, 'albums_dirty': albums_dirty_set_table_client,
        'upload_sessions': upload_sessions_table_client,
    }
    containers = {
        'images': BLOB_IMAGE_CONTAINER, 'thumbnails': BLOB_THUMBNAIL_CONTAINER, 'covers': BLOB_COVER_CONTAINER,
        'exports': BLOB_EXPORTS_CONTAINER, 'merge_payloads': BLOB_MERGE_PAYLOADS_CONTAINER,
        'people_embedding_index': BLOB_PEOPLE_EMBEDDING_INDEX_CONTAINER, 'web': share_snapshot.WEB_CONTAINER,
        'vector_index': BLOB_VECTOR_INDEX_CONTAINER, 'lexical_index': BLOB_LEXICAL_INDEX_CONTAINER,
        'tag_embedding_index': BLOB_TAG_EMBEDDING_INDEX_CONTAINER,
    }
    job_id = _LIBRARY_CLEAN_JOB.get()

    def progress(state):
        # Update only: a progress write must never create a job row the clean would then have to delete.
        if job_id and jobs_table_client is not None:
            try:
                jobs_table_client.update_entity({'PartitionKey': library_id, 'RowKey': job_id,
                                                 'progress': json.dumps(state, separators=(',', ':'))},
                                                mode=UpdateMode.MERGE)
            except ResourceNotFoundError:
                pass

    return library_clean.Stores(
        tables=clients, blobs=blob_service_client, containers=containers, check=check or (lambda: None),
        progress=progress, finish_indexes=lambda: _finish_library_clean_indexes(library_id),
        delete_snapshot=share_snapshot.delete)


def _finish_library_clean_indexes(library_id: str) -> None:
    """The index side of a clean, after the source rows are gone (phase 5 of library_clean)."""
    import processing_cleanup
    try:
        invalidate_image_names_cache(library_id)
    except Exception:
        pass
    _delete_cover_blobs_for_library(library_id)
    delete_user_vector_index_data(library_id)
    delete_user_lexical_index_data(library_id)
    delete_user_tag_embedding_index_data(library_id)
    storage_utils_module.delete_user_people_embedding_index_data(library_id)
    delete_user_sort_index_data(library_id)
    delete_user_access_index_data(library_id)
    delete_user_albums_index_data(library_id)
    delete_user_people_index_data(library_id)
    _invalidate_metadata_scan_cache(library_id)
    processing_cleanup.collect_library_artifacts(jobs_table_client, storage_utils_module, metadata_table_client,
                                                 library_id)
    if storage_utils_module.DURABLE_INDEX_UPDATES:
        quiesced_user_index_artifact_purge(library_id)


def _dedicated_library_clean(library_id: str) -> Dict:
    import library_clean
    import processing_cleanup
    if storage_utils_module.DURABLE_INDEX_UPDATES:
        _require_quiesced_index_purge(library_id)
    from automatic_index_updates import current_cleanup_check
    check = current_cleanup_check(library_id)
    processing_cleanup.begin_library_cleanup(jobs_table_client, metadata_table_client, library_id)
    summary = library_clean.run(library_id, _library_clean_stores(library_id, check))
    processing_cleanup.finish_library_cleanup(jobs_table_client, library_id)
    return summary


def _delete_library_lock_blobs(library_id: str) -> None:
    """The per-library lease blobs (catalog lock, FAISS assignment lock), once the clean has released them.
    A lease someone else holds makes the delete fail, which leaves it alone; the next acquire recreates it."""
    if blob_service_client is None:
        return
    name = hashlib.sha256(library_id.encode('utf-8')).hexdigest() + '.json'
    from index_publication import DEFERRED_DIRTY_SUFFIX
    for container, blob in ((BLOB_LEXICAL_INDEX_CONTAINER, 'catalog-publication-locks/' + name),
                            (BLOB_LEXICAL_INDEX_CONTAINER, 'catalog-publication-locks/' + name[:-len('.json')] + DEFERRED_DIRTY_SUFFIX),
                            (BLOB_PEOPLE_EMBEDDING_INDEX_CONTAINER, 'faiss-assignment-locks/' + name)):
        try:
            blob_service_client.get_blob_client(container=container, blob=blob).delete_blob()
        except Exception:
            pass


def _legacy_library_clean(library_id: str) -> Dict:
    import processing_cleanup
    if storage_utils_module.DURABLE_INDEX_UPDATES:
        _require_quiesced_index_purge(library_id)
    from automatic_index_updates import current_cleanup_check
    quiesced_check = current_cleanup_check(library_id)
    processing_cleanup.begin_library_cleanup(jobs_table_client,metadata_table_client,library_id)
    pk = _escape_odata(library_id)
    try:
        # _clean_one_photo below only reads RowKey/anonymousImageId per row --
        # narrow select= avoids pulling every photo's full metadata (tags,
        # embeddings, OCR text, etc.) just to delete it.
        metadata_rows = metadata_table_client.query_entities(
            f"PartitionKey eq '{pk}'", select=['PartitionKey', 'RowKey', 'anonymousImageId'],
        ) if metadata_table_client else []
    except Exception:
        app.logger.exception('Library cleanup metadata query failed for %s', library_id)
        raise

    # Was a per-photo call to _is_filename_shared, an *unscoped* `RowKey eq X`
    # query -- no PartitionKey means Table Storage can't restrict it to this
    # library, so it's a full scan of the entire multi-tenant metadata table,
    # repeated once per photo. On a large account this dwarfed every other
    # cost in this function. _shared_names_in_batch (added for bulk delete,
    # see its docstring) answers the same question from the filename_owners
    # index with one partition-scoped point query per name, run concurrently
    # -- reusing it here instead of re-deriving the same fix twice.
    shared_names = set()

    def _clean_one_photo(row: Dict) -> Tuple[int, int]:
        filename = str(row.get('RowKey') or '')
        if not filename:
            return (0, 0)
        _delete_upload_temp_files_for_filename(filename)
        # Drop this library's filename-ownership row regardless of the shared
        # check below -- it tracks "does THIS library have a row under this
        # name", which is going away here even when the underlying blob (and
        # its anonymous-id mapping) survives for another library that shares it.
        if filename_owners_table_client is not None:
            try:
                filename_owners_table_client.delete_entity(partition_key=filename, row_key=library_id)
            except Exception:
                pass
        anonymous_id = str(row.get('anonymousImageId') or '').strip()
        if filename in shared_names:
            # Another library still references this content-addressed blob.
            return (0, 0)
        # Anonymized photos are stored under the anonymous UUID; delete that blob
        # (plus the original name as a safety net) and drop the name mapping.
        physical_name = anonymous_id or filename
        extra = [filename] if anonymous_id else None
        errors = _delete_photo_blobs_if_present(physical_name, extra)
        if anonymous_id:
            try:
                delete_image_name_mapping(library_id, anonymous_id)
            except Exception:
                pass
        return (len(errors), 0) if errors else (0, 1)

    blobs_deleted = 0
    blob_errors = 0
    photos_deleted = 0
    for photo_batch in _cleanup_row_batches(metadata_rows):
        photos_deleted += len(photo_batch)
        filenames = {str(row.get('RowKey') or '') for row in photo_batch if row.get('RowKey')}
        shared_names = _shared_names_in_batch(filenames, library_id)
        # Each photo's cleanup is independent, pure network I/O wait (temp
        # files, a table delete, blob deletes) -- same reasoning as every
        # other DELETE_IO_CONCURRENCY call site in the delete path.
        with ThreadPoolExecutor(max_workers=DELETE_IO_CONCURRENCY) as executor:
            for errors, deleted in _bounded_io_map(executor, _clean_one_photo, photo_batch):
                blob_errors += errors
                blobs_deleted += deleted

    _cleanup_library_shadow_rows(library_id)
    for client in (metadata_table_client, face_table_client, person_table_client,
                   albums_table_client, merge_table_client, image_names_table_client,
                   hash_index_table_client, embeddings_table_client, jobs_table_client):
        if client is None:
            continue
        # select=[keys only] (+payloadBlobName for merges): merge_table_client's
        # partition can hold tens of thousands of face_membership_snapshot_chunk
        # rows carrying a ~24KB `payload` blob each (see
        # _create_people_repair_snapshot). Fetching full rows just to read
        # PartitionKey/RowKey materializes all of that into memory at once and
        # OOMs the worker (same bug class fixed for list_merges) -- adding the
        # small payloadBlobName string doesn't reintroduce that risk.
        select_fields = ['PartitionKey', 'RowKey']
        if client is merge_table_client:
            select_fields.append('payloadBlobName')
        elif client is jobs_table_client:
            select_fields.append('jobType')
        try:
            rows_to_delete = client.query_entities(f"PartitionKey eq '{pk}'", select=select_fields)
        except Exception as exc:
            app.logger.warning('Library clean skipped a table for %s: %s', library_id, exc)
            raise

        if client is jobs_table_client:
            # Leave library_clean's own job-history rows alone -- this run's
            # row is still 'running' until the caller writes 'done' after this
            # function returns, and past library_clean rows are the audit
            # trail for prior cleanups. Only ipwork/clustering job records are
            # stale noise once their photos are gone.
            rows_to_delete = (row for row in rows_to_delete if row.get('jobType') != 'library_clean')

        def _delete_row(row: Dict, client=client) -> None:
            if client is merge_table_client:
                blob_name = str(row.get('payloadBlobName') or '')
                if blob_name:
                    _delete_blob_if_present(BLOB_MERGE_PAYLOADS_CONTAINER, blob_name)
            _cleanup_delete_row(client, row, quiesced_check=quiesced_check)

        with ThreadPoolExecutor(max_workers=DELETE_IO_CONCURRENCY) as executor:
            for _ in _bounded_io_map(executor, _delete_row, rows_to_delete):
                pass

    try:
        invalidate_image_names_cache(library_id)
    except Exception:
        pass
    _delete_cover_blobs_for_library(library_id)
    delete_user_vector_index_data(library_id)
    delete_user_lexical_index_data(library_id)
    delete_user_tag_embedding_index_data(library_id)
    storage_utils_module.delete_user_people_embedding_index_data(library_id)
    delete_user_sort_index_data(library_id)
    delete_user_access_index_data(library_id)
    delete_user_albums_index_data(library_id)
    delete_user_people_index_data(library_id)
    _invalidate_metadata_scan_cache(library_id)

    processing_cleanup.collect_library_artifacts(jobs_table_client,storage_utils_module,metadata_table_client,library_id)
    if storage_utils_module.DURABLE_INDEX_UPDATES:
        quiesced_user_index_artifact_purge(library_id)
    processing_cleanup.finish_library_cleanup(jobs_table_client,library_id)
    return {'photosDeleted': photos_deleted, 'blobsDeleted': blobs_deleted, 'blobErrors': blob_errors}


def _run_library_clean(library_id: str, job_id: str) -> Dict:
    """_execute_library_clean behind the library's own index sign-off.

    The clean's quiesced cleanup needs proof that no index writer is mid-write.
    Nobody else gives it for a user-approved clean, so the clean fences the
    library, waits for writers to drain and records that itself, lifting the
    fence afterwards (automatic_index_updates.self_quiesced)."""
    import automatic_index_updates as automatic
    token = _LIBRARY_CLEAN_JOB.set(job_id or '')
    try:
        with automatic.self_quiesced(library_id, operation='library_clean', reason=job_id or 'library_clean'):
            summary = _execute_library_clean(library_id)
    finally:
        _LIBRARY_CLEAN_JOB.reset(token)
    if LIBRARY_CLEAN_ENGINE != 'legacy':
        _delete_library_lock_blobs(library_id)
    return summary


def _library_clean_failure_reason(error: BaseException) -> str:
    """What the job row and the library record say when a clean fails.

    The two refusals that come before anything is deleted get a reason a user
    can act on; anything else keeps the generic text."""
    from automatic_index_updates import OperatorFenced, QuiescenceTimeout, SourceBusy
    if isinstance(error, QuiescenceTimeout):
        return ('This library was still updating its indexes. Nothing was deleted; '
                'try again in a few minutes.')
    if isinstance(error, OperatorFenced):
        return 'An administrator has paused index updates for this library. Nothing was deleted.'
    if isinstance(error, SourceBusy):
        return ('An index update started while the clean was running, so it stopped early. '
                'Try again in a few minutes; the clean resumes where it left off.')
    return 'Library clean failed'


def _enqueue_library_clean_job(library_id: str, actor_user_id: str, request_id: str) -> Dict[str, str]:
    job_id = f"libclean:{library_id}:{uuid.uuid4().hex}"
    if library_ops_queue_client is None:
        # No queue configured (e.g. local dev) — run inline rather than silently
        # dropping a destructive action the caller believes is in progress.
        app.logger.warning('Library-ops queue client is unavailable; running library clean %s inline', job_id)
        try:
            library_store.set_cleanup_in_progress(library_id, job_id)
            summary = _run_library_clean(library_id, job_id)
            library_store.set_cleanup_completed(library_id, summary.get('photosDeleted', 0), summary.get('blobsDeleted', 0))
            _upsert_job_status(job_id, actor_user_id, 'library_clean', 'done', result=summary, libraryId=library_id)
            _notify_cleanup_completed(library_id, summary)
            return {'status': 'done', 'jobId': job_id}
        except Exception as exc:
            app.logger.exception('Inline library clean failed for %s', library_id)
            reason = _library_clean_failure_reason(exc)
            library_store.set_cleanup_failed(library_id, reason)
            _upsert_job_status(job_id, actor_user_id, 'library_clean', 'failed', error=reason, libraryId=library_id)
            return {'status': 'failed', 'jobId': job_id}
    message = {
        'jobId': job_id,
        'correlationId': job_id,
        'user_id': actor_user_id,
        'libraryId': library_id,
        'type': 'library_clean',
        'requestId': request_id,
    }
    try:
        library_store.set_cleanup_in_progress(library_id, job_id)
        library_ops_queue_client.send_message(json.dumps(message, separators=(',', ':')))
    except Exception:
        app.logger.exception('Failed to enqueue library clean job %s', job_id)
        library_store.set_cleanup_failed(library_id, 'Failed to queue cleanup job')
        return {'status': 'failed', 'jobId': job_id}
    _upsert_job_status(job_id, actor_user_id, 'library_clean', 'queued', libraryId=library_id)
    return {'status': 'queued', 'jobId': job_id}


def _library_export_part_blob_name(library_id: str, part_index: int) -> str:
    # Deterministic, library- and part-scoped path: overwriting on each
    # re-export means this container never accumulates more than the current
    # run's parts per library. A run that produces fewer parts than the
    # previous one has its extra stale parts swept by
    # _cleanup_stale_library_export_parts.
    return f'{library_id}/library-export-part-{part_index}.zip'


def _cleanup_stale_library_export_parts(library_id: str, keep_count: int) -> None:
    """Delete previously-uploaded export part blobs beyond keep_count -- a
    library whose export shrinks from e.g. 5 parts to 3 would otherwise leave
    stale, still-downloadable blobs from the prior run."""
    if blob_service_client is None:
        return
    prefix = f'{library_id}/library-export-part-'
    try:
        container_client = blob_service_client.get_container_client(BLOB_EXPORTS_CONTAINER)
        for blob in container_client.list_blobs(name_starts_with=prefix):
            name = str(getattr(blob, 'name', '') or '')
            suffix = name[len(prefix):]
            if not suffix.endswith('.zip'):
                continue
            try:
                index = int(suffix[:-len('.zip')])
            except ValueError:
                continue
            if index > keep_count:
                try:
                    container_client.delete_blob(name)
                except Exception:
                    app.logger.warning('Failed to delete stale export part %s for %s', name, library_id)
    except Exception:
        app.logger.warning('Failed to sweep stale export parts for %s', library_id)


def _execute_library_download(library_id: str, library_name: str, job_id: Optional[str] = None, user_id: Optional[str] = None) -> Dict:
    """Build one or more size-capped ZIP parts covering every photo/video in a
    library and upload them to BLOB_EXPORTS_CONTAINER. Runs on the
    queue-scaled worker, same as _execute_library_clean, since it walks the
    library's full metadata partition and reads every photo's full-size
    bytes.

    Splitting into LIBRARY_EXPORT_PART_MAX_BYTES-capped parts (instead of one
    ZIP) keeps a very large library from producing one impractically large
    file and bounds peak temp-disk usage to a single part. It also gives a
    resume point: if job_id identifies a job row from a PRIOR attempt (this
    queue message was redelivered after the worker died mid-run), rows
    already accounted for by that attempt's durably-uploaded parts
    (exportRowsProcessed/exportPartsSummary) are skipped rather than
    reprocessed. A fresh user-initiated re-export always gets a new job_id,
    so this never resumes across unrelated export runs -- only across
    retries of the same one.
    """
    pk = _escape_odata(library_id)
    try:
        # select=[the 2 fields actually read below]: a full row carries heavy
        # columns (exifData, backgroundTags, aiPersonLabel, ...) never touched
        # by this function -- materializing all of that for every row in a
        # 17k+-photo library is the same bug class already fixed in
        # _execute_library_clean/list_merges (see that comment), just never
        # applied here since this function was written later. Confirmed live
        # 2026-09-04: the unprojected version OOMKilled (exit 137) a 2vCPU/4Gi
        # worker repeatedly, well before the executor's own download buffers
        # could plausibly account for it.
        metadata_rows = list(metadata_table_client.query_entities(
            f"PartitionKey eq '{pk}'", select=['PartitionKey', 'RowKey', 'processing_state'],
        )) if metadata_table_client else []
    except Exception:
        metadata_rows = []

    # Stable order so part boundaries -- and the resume-skip count below --
    # are consistent across retries of the same job.
    metadata_rows.sort(key=lambda row: str(row.get('RowKey') or ''))
    candidate_rows = [
        row for row in metadata_rows
        if str(row.get('RowKey') or '') and str(row.get('processing_state') or '').strip().lower() != 'deleted'
    ]
    photos_total = len(candidate_rows)

    rows_processed = 0
    written_count = 0
    skipped_count = 0
    part_index = 0
    parts_summary: List[Dict] = []
    if job_id:
        prior_row = _get_job_row(library_id, job_id)
        if prior_row is not None:
            try:
                rows_processed = max(0, min(int(prior_row.get('exportRowsProcessed') or 0), photos_total))
                written_count = int(prior_row.get('exportPhotosWritten') or 0)
                skipped_count = int(prior_row.get('exportPhotosSkipped') or 0)
                part_index = int(prior_row.get('exportPartsCompleted') or 0)
                raw_summary = prior_row.get('exportPartsSummary')
                if isinstance(raw_summary, str) and raw_summary:
                    parts_summary = json.loads(raw_summary)
            except Exception:
                rows_processed, written_count, skipped_count, part_index, parts_summary = 0, 0, 0, 0, []

    def _durable_checkpoint() -> None:
        # Only called right after a part's ZIP has actually been uploaded --
        # this is what a retry's resume-skip logic above trusts, so it must
        # never advance past data that isn't safely in blob storage yet.
        if not job_id:
            return
        _upsert_job_status(
            job_id, user_id, 'library_download', 'running',
            libraryId=library_id,
            exportRowsProcessed=rows_processed,
            exportPhotosWritten=written_count,
            exportPhotosSkipped=skipped_count,
            exportPartsCompleted=part_index,
            exportPartsSummary=parts_summary,
            result={'photosCompleted': rows_processed, 'photosTotal': photos_total},
        )

    def _live_progress_heartbeat() -> None:
        # Refreshes updatedAt (so /api/jobs/status's 15-minute stale-job
        # cutoff doesn't flip a still-running export to 'failed') and lets the
        # UI show real counts. Deliberately does NOT touch the durable
        # exportRowsProcessed/exportPartsSummary checkpoint above -- a photo
        # counted here could still be lost if the worker dies before its part
        # finishes uploading, so advancing the resume pointer this early
        # would let a retry skip data that was never actually made durable.
        if not job_id:
            return
        _upsert_job_status(
            job_id, user_id, 'library_download', 'running', libraryId=library_id,
            result={'photosCompleted': rows_processed, 'photosTotal': photos_total},
        )

    def _download_row(row: Dict) -> Tuple[str, Optional[bytes], Optional[Exception]]:
        filename = str(row.get('RowKey') or '')
        try:
            blob_name = resolve_physical_blob_name(library_id, filename, 'image')
            return filename, download_media_bytes('image', blob_name), None
        except Exception as exc:
            return filename, None, exc

    tmp = tempfile.NamedTemporaryFile(prefix='libexport-', suffix='.zip', delete=False)
    tmp_path = tmp.name
    # ZIP_STORED, not ZIP_DEFLATED: JPEG/HEIC/RAW are already entropy-coded,
    # so DEFLATE spends real CPU compressing this content for near-zero size
    # reduction -- pure waste that would otherwise compete with the
    # network-bound downloads below for the same core.
    zip_file = zipfile.ZipFile(tmp, 'w', compression=zipfile.ZIP_STORED)
    photos_in_part = 0
    part_bytes = 0
    try:
        # Bounded read-ahead: a fixed-size sliding window of at most
        # LIBRARY_EXPORT_DOWNLOAD_CONCURRENCY in-flight-or-completed futures,
        # not executor.map(). map() submits every remaining row's download
        # up front -- with max_workers=8 that only bounds how many run
        # *concurrently*, not how many completed results can pile up waiting
        # to be consumed: one slow straggler (a large RAW/video) blocks
        # in-order consumption while the other 7 threads race ahead through
        # the rest of the list, each completed download's full bytes sitting
        # in memory until the straggler finally clears. A sliding window
        # only ever has LIBRARY_EXPORT_DOWNLOAD_CONCURRENCY outstanding
        # futures (submits the next one only after popping+consuming the
        # oldest), so peak memory is bounded regardless of file-size mix.
        # Submission/consumption order is still strictly FIFO, so the zip's
        # contents, size-cap part boundaries, and durable resume checkpoint
        # below stay exactly as deterministic as the sequential version.
        with ThreadPoolExecutor(max_workers=LIBRARY_EXPORT_DOWNLOAD_CONCURRENCY) as executor:
            remaining_rows = candidate_rows[rows_processed:]
            next_row_index = 0
            in_flight = []
            for _ in range(min(LIBRARY_EXPORT_DOWNLOAD_CONCURRENCY, len(remaining_rows))):
                in_flight.append(executor.submit(_download_row, remaining_rows[next_row_index]))
                next_row_index += 1

            while in_flight:
                future = in_flight.pop(0)
                if next_row_index < len(remaining_rows):
                    in_flight.append(executor.submit(_download_row, remaining_rows[next_row_index]))
                    next_row_index += 1
                filename, data_bytes, exc = future.result()
                if exc is not None:
                    skipped_count += 1
                    app.logger.warning('Skipping %s while building library export for %s: %s', filename, library_id, exc)
                else:
                    zip_file.writestr(filename, data_bytes)
                    written_count += 1
                    photos_in_part += 1
                    part_bytes += len(data_bytes)
                rows_processed += 1
                is_last_row = rows_processed >= photos_total

                if photos_in_part and (part_bytes >= LIBRARY_EXPORT_PART_MAX_BYTES or is_last_row):
                    zip_file.close()
                    tmp.close()
                    part_index += 1
                    part_size = os.path.getsize(tmp_path)
                    try:
                        with open(tmp_path, 'rb') as fh:
                            upload_file_to_blob(BLOB_EXPORTS_CONTAINER, _library_export_part_blob_name(library_id, part_index), fh, 'application/zip')
                    finally:
                        _remove_file_quietly(tmp_path)
                    parts_summary.append({'partIndex': part_index, 'photosIncluded': photos_in_part, 'sizeBytes': part_size})
                    _durable_checkpoint()
                    if not is_last_row:
                        tmp = tempfile.NamedTemporaryFile(prefix='libexport-', suffix='.zip', delete=False)
                        tmp_path = tmp.name
                        zip_file = zipfile.ZipFile(tmp, 'w', compression=zipfile.ZIP_STORED)
                        photos_in_part = 0
                        part_bytes = 0
                elif rows_processed % 25 == 0:
                    _live_progress_heartbeat()
    except Exception:
        try:
            zip_file.close()
        except Exception:
            pass
        try:
            tmp.close()
        finally:
            _remove_file_quietly(tmp_path)
        raise

    if photos_in_part == 0:
        # Either there was nothing left to process (a fully-resumed retry) or
        # the trailing row(s) all failed -- either way the currently-open part
        # is empty and was never uploaded above; discard it.
        try:
            zip_file.close()
        except Exception:
            pass
        tmp.close()
        _remove_file_quietly(tmp_path)

    if part_index == 0:
        # Nothing was ever produced (empty library, or every row failed) --
        # leave any blobs from a prior successful export alone, matching this
        # function's pre-chunking behavior.
        return {'photosIncluded': written_count, 'photosSkipped': skipped_count, 'sizeBytes': 0, 'parts': []}

    _cleanup_stale_library_export_parts(library_id, part_index)

    multi_part = len(parts_summary) > 1

    def _finalize_part(part: Dict) -> Dict:
        idx = part['partIndex']
        blob_name = _library_export_part_blob_name(library_id, idx)
        download_name = (
            f"{library_name or library_id}-export-part-{idx}.zip" if multi_part
            else f"{library_name or library_id}-export.zip"
        )
        download_url, expires_at = _create_stable_read_sas_url(BLOB_EXPORTS_CONTAINER, blob_name, download_filename=download_name)
        return {
            'partIndex': idx,
            'downloadUrl': download_url,
            'expiresAt': expires_at,
            'photosIncluded': part['photosIncluded'],
            'sizeBytes': part['sizeBytes'],
        }

    # Each call is independent (day-cached delegation key + local HMAC
    # signing, no shared mutable state beyond that already-thread-safe
    # cache), and results are tiny strings -- unlike the per-file download
    # loop above, there's no memory-buildup risk from running all of these
    # concurrently rather than with a bounded sliding window. Confirmed live
    # 2026-09-04: run sequentially, this loop over a few hundred parts
    # (large libraries at LIBRARY_EXPORT_PART_MAX_BYTES's smaller end) took
    # long enough to repeatedly get caught mid-loop by routine replica
    # restarts (deploys/scale-downs), and since this loop wasn't itself
    # checkpointed, every interruption meant redoing the whole thing from
    # part 1 again on redelivery.
    with ThreadPoolExecutor(max_workers=LIBRARY_EXPORT_DOWNLOAD_CONCURRENCY) as executor:
        parts_result = list(executor.map(_finalize_part, parts_summary))
    total_size = sum(int(part.get('sizeBytes') or 0) for part in parts_summary)

    return {
        'parts': parts_result,
        'photosIncluded': written_count,
        'photosSkipped': skipped_count,
        'sizeBytes': total_size,
    }


def _has_active_library_download_job(library_id: str) -> Optional[str]:
    """Return the jobId of an in-flight 'library_download' job for this
    library, if any -- de-dupes button-mash/multi-tab clicks. library_download
    jobs are partitioned by libraryId (see _job_partition_key), so this is a
    scoped partition query instead of the fleet-wide 'jobs'-partition scan
    this used to share with _has_active_clustering_job."""
    if jobs_table_client is None:
        return None
    try:
        rows = list(jobs_table_client.query_entities(f"PartitionKey eq '{_escape_odata(library_id)}'"))
    except Exception:
        return None
    stale_before = datetime.now(timezone.utc) - timedelta(minutes=CLUSTERING_ACTIVE_JOB_STALE_MINUTES)
    for row in rows:
        if str(row.get('jobType') or '') != 'library_download':
            continue
        if str(row.get('status') or '').lower() not in {'queued', 'running'}:
            continue
        updated = _parse_iso_date(str(row.get('updatedAt') or ''))
        if updated is not None and updated < stale_before:
            continue
        return str(row.get('jobId') or '')
    return None


def _enqueue_library_download_job(library_id: str, actor_user_id: str, library_name: str) -> Dict[str, str]:
    job_id = f"libdownload:{library_id}:{uuid.uuid4().hex}"
    if library_ops_queue_client is None:
        # No queue configured (e.g. local dev) — run inline rather than
        # silently dropping the request.
        app.logger.warning('Library-ops queue client is unavailable; running library download %s inline', job_id)
        try:
            summary = _execute_library_download(library_id, library_name, job_id=job_id, user_id=actor_user_id)
            _upsert_job_status(job_id, actor_user_id, 'library_download', 'done', result=summary, libraryId=library_id)
            return {'status': 'done', 'jobId': job_id}
        except Exception as exc:
            app.logger.exception('Inline library download failed for %s', library_id)
            _upsert_job_status(job_id, actor_user_id, 'library_download', 'failed', error='Library download failed', libraryId=library_id)
            return {'status': 'failed', 'jobId': job_id}
    message = {
        'jobId': job_id,
        'correlationId': job_id,
        'user_id': actor_user_id,
        'libraryId': library_id,
        'libraryName': library_name,
        'type': 'library_download',
    }
    try:
        library_ops_queue_client.send_message(json.dumps(message, separators=(',', ':')))
    except Exception:
        app.logger.exception('Failed to enqueue library download job %s', job_id)
        _upsert_job_status(job_id, actor_user_id, 'library_download', 'failed', error='Failed to queue download job', libraryId=library_id)
        return {'status': 'failed', 'jobId': job_id}
    _upsert_job_status(job_id, actor_user_id, 'library_download', 'queued', libraryId=library_id)
    return {'status': 'queued', 'jobId': job_id}


# ---------------------------------------------------------------------------
# Client-orchestrated library export: the browser downloads every original
# file directly from blob storage (see frontend/src/services/
# libraryExportDownloader.ts) instead of the server building a zip. This
# endpoint's only job is handing out {filename, url} pages -- no zipping, no
# queue, no worker -- which is what keeps it viable at up to ~500k photos
# where /api/library/download/* (kept only as a rollback path) would take
# multi-day, fully-serial worker time to build the equivalent zip parts.
# ---------------------------------------------------------------------------
LIBRARY_EXPORT_MANIFEST_PAGE_SIZE = int(os.getenv('LIBRARY_EXPORT_MANIFEST_PAGE_SIZE', '500'))


def _encode_export_manifest_cursor(token: Optional[Dict]) -> Optional[str]:
    # azure-data-tables' continuation_token is a {'PartitionKey', 'RowKey'}
    # dict, not the plain string azure.core.paging.PageIterator's own type
    # hint implies (confirmed live 2026-09-05: a bare token.encode() 500'd
    # every request with "'dict' object has no attribute 'encode'") -- JSON
    # round-trip it before base64ing so the opaque cursor stays a single
    # string for the client to carry in a query param.
    if not token:
        return None
    return base64.urlsafe_b64encode(json.dumps(token).encode('utf-8')).decode('ascii')


def _decode_export_manifest_cursor(cursor: str) -> Optional[Dict]:
    try:
        token = json.loads(base64.urlsafe_b64decode(cursor.encode('ascii')).decode('utf-8'))
        return token if isinstance(token, dict) else None
    except Exception:
        return None


def _preview_proxy_url(filename: str) -> str:
    return f'/api/photos/preview/{filename}'


def _filename_requires_backend_preview(filename: str) -> bool:
    ext = filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''
    return ext in BROWSER_UNVIEWABLE_EXTENSIONS


def _is_missing_media_error(exc: Exception) -> bool:
    text = str(exc).lower()
    return '404' in text or 'resourcenotfound' in text or 'does not exist' in text or 'not found' in text


def _media_container_for_kind(kind: str) -> str:
    if kind == 'thumbnail':
        return BLOB_THUMBNAIL_CONTAINER
    if kind == 'cover':
        return BLOB_COVER_CONTAINER
    return BLOB_IMAGE_CONTAINER


def _stream_media_response(
    kind: str,
    blob_name: str,
    *,
    content_type: str,
    cache_control: str,
    content_length: Optional[int] = None,
    download_filename: Optional[str] = None,
):
    """Stream blob bytes in chunks to avoid buffering whole files in RAM.

    ``download_filename`` sets an 'inline' Content-Disposition carrying the
    original name, so a proxied download of an anonymized (UUID) blob restores the
    real filename instead of exposing the UUID.
    """
    # content_type ultimately traces back to a blob's stored Content-Type
    # property, which the uploading browser set directly on a write-only SAS
    # PUT -- never re-validated server-side against the bytes. Narrow it to
    # something this app would itself serve before it becomes a response
    # header, so a blob stored with e.g. Content-Type "text/html" can never be
    # rendered (rather than downloaded) by a visitor's browser.
    content_type = _safe_media_content_type(content_type, download_filename or blob_name)
    container_name = _media_container_for_kind(kind)
    if not blob_service_client or not container_name:
        raise RuntimeError(f'{kind} storage is not configured')
    blob_client = blob_service_client.get_blob_client(container=container_name, blob=blob_name)

    # Browsers play and seek <video> through Range requests (Safari refuses to play
    # without them), so honour a single byte range with a 206 instead of always
    # replaying the whole blob.
    status = 200
    offset, length = None, None
    range_header = request.headers.get('Range')
    if range_header:
        if content_length is None:
            content_length = blob_client.get_blob_properties().size
        parsed = _parse_byte_range(range_header, int(content_length))
        if parsed == 'unsatisfiable':
            resp = Response(status=416)
            resp.headers['Content-Range'] = f'bytes */{int(content_length)}'
            resp.headers['Accept-Ranges'] = 'bytes'
            return resp
        if parsed:
            status = 206
            offset, length = parsed[0], parsed[1] - parsed[0] + 1

    if offset is None:
        downloader = blob_client.download_blob(max_concurrency=1)
    else:
        downloader = blob_client.download_blob(offset=offset, length=length, max_concurrency=1)

    def _iter_chunks():
        for chunk in downloader.chunks():
            if chunk:
                yield chunk

    resp = Response(
        stream_with_context(_iter_chunks()),
        status=status,
        mimetype=(content_type or 'application/octet-stream'),
    )
    resp.headers['Accept-Ranges'] = 'bytes'
    if status == 206:
        resp.headers['Content-Range'] = f'bytes {offset}-{offset + length - 1}/{int(content_length)}'
        resp.headers['Content-Length'] = str(length)
    elif content_length is not None:
        try:
            resp.headers['Content-Length'] = str(max(0, int(content_length)))
        except Exception:
            pass
    resp.headers['Cache-Control'] = cache_control
    if download_filename:
        resp.headers['Content-Disposition'] = _download_content_disposition(download_filename)
    # Belt-and-suspenders alongside the content-type narrowing above: media
    # responses never execute script even if some future caller's content_type
    # or mimetype guess slips past _safe_media_content_type.
    resp.headers['Content-Security-Policy'] = "default-src 'none'; frame-ancestors 'none'"
    return resp


def _parse_byte_range(header: str, total: int):
    """Parse a single ``bytes=start-end`` range against ``total``.

    Returns ``(start, end)`` inclusive, ``'unsatisfiable'``, or ``None`` when the
    header should be ignored (unsupported unit or multiple ranges) and the full
    body served.
    """
    match = re.fullmatch(r'\s*bytes=(\d*)-(\d*)\s*', header or '')
    if not match:
        return None
    first, last = match.groups()
    if not first and not last:
        return None
    if not first:
        suffix = int(last)
        if suffix == 0 or total == 0:
            return 'unsatisfiable'
        return max(0, total - suffix), total - 1
    start = int(first)
    end = min(int(last), total - 1) if last else total - 1
    if start >= total or end < start:
        return 'unsatisfiable'
    return start, end


def _media_content_type(stored: Optional[str], filename: str, default: str = 'image/jpeg') -> str:
    """Stored blob content type, replaced by a filename-derived one for videos
    uploaded as generic/absent types so the <video> element gets a usable MIME."""
    stored = (stored or '').strip()
    if stored and stored != 'application/octet-stream':
        return stored
    if filename and filename.rsplit('.', 1)[-1].lower() in VIDEO_EXTENSIONS:
        guessed = mimetypes.guess_type(filename)[0]
        return guessed or 'video/mp4'
    return stored or default


# Content types this app itself ever writes to an image/thumbnail/preview blob.
# Originals are direct-to-blob uploads (the browser PUTs straight to a write-only
# SAS URL), so the blob's stored Content-Type property is whatever the uploading
# client declared on that PUT -- independent of the filename extension the server
# validated. Serving that value back verbatim let an attacker store a photo whose
# blob Content-Type is e.g. "text/html" and have it rendered (not downloaded) by
# a victim's browser, same-origin, including via unauthenticated public share
# links. Anything outside this allow-list is therefore never trusted as-is.
_SAFE_MEDIA_CONTENT_TYPES = frozenset({
    'image/jpeg', 'image/png', 'image/webp', 'image/gif', 'image/bmp',
    'image/tiff', 'image/heic', 'image/heif', 'image/heic-sequence',
    'image/heif-sequence', 'image/jxl', 'image/avif', 'image/x-adobe-dng',
    'video/mp4', 'video/quicktime', 'video/webm', 'video/x-msvideo',
    'video/x-matroska', 'video/3gpp', 'video/3gpp2', 'video/mpeg',
    'video/x-ms-wmv', 'video/x-ms-asf', 'video/mp2t', 'video/ogg',
    'video/x-flv', 'video/x-ms-vob', 'video/x-m4v', 'application/mxf',
    'application/octet-stream',
})


def _safe_media_content_type(content_type: Optional[str], filename: str = '', default: str = 'application/octet-stream') -> str:
    """Narrow an (untrustworthy) stored blob content type to one this app would
    itself ever produce, before it becomes a response's Content-Type header.

    Falls back to a guess from the filename's extension (safe: the filename
    already passed the server's own image/video extension allow-list, see
    allowed_file()/_validate_media_filename) and, failing that, to ``default``
    -- never to the untrusted value itself.
    """
    candidate = (content_type or '').split(';', 1)[0].strip().lower()
    if candidate in _SAFE_MEDIA_CONTENT_TYPES:
        return content_type.strip()
    guessed = mimetypes.guess_type(filename)[0] if filename else None
    if guessed and guessed.split(';', 1)[0].strip().lower() in _SAFE_MEDIA_CONTENT_TYPES:
        return guessed
    return default


def _forced_media_content_type(kind: str, filename: str = '') -> Optional[str]:
    """Content-Type to force (``rsct``) on a direct-to-storage read SAS, instead
    of letting the blob's own stored property (attacker-settable on direct-to-
    blob uploads, see _create_direct_upload_blob_url) decide what a browser
    renders a share-album/photo-access URL as. ``thumbnail``/``preview``/
    ``cover`` blobs are always written by this app itself (JPEG), so those are
    hardcoded; ``image`` (the original) is derived from the filename's
    already-validated extension, never from anything stored on the blob.
    """
    if kind in ('thumbnail', 'preview', 'cover'):
        return 'image/jpeg'
    if kind == 'grid':
        return GRID_CONTENT_TYPE
    if kind == 'image':
        is_video = bool(filename) and filename.rsplit('.', 1)[-1].lower() in VIDEO_EXTENSIONS
        return _safe_media_content_type(None, filename, default='video/mp4' if is_video else 'image/jpeg')
    return None


def _looks_like_jpeg(data: bytes) -> bool:
    return bool(data) and data.startswith(b'\xff\xd8')


def _make_grid_image(user_id: str, row: Dict) -> bool:
    """Grid image for one photo, from its preview (see grid_images.py). The
    published derivative receipt is authoritative; older photos only have the
    preview/<physical>.jpg cache blob."""
    filename = str(row.get('RowKey') or '')
    physical = _blob_name_from_metadata(row, filename)
    sources = [_preview_cache_blob_name(physical)]
    try:
        published = _derivative_blob_from_metadata(row, filename, 'preview', physical=physical)
        if published and published not in sources:
            sources.insert(0, published)
    except ValueError:
        pass
    preview, source = None, ''
    for source in sources:
        try:
            preview = download_media_bytes('thumbnail', source)
            break
        except ResourceNotFoundError:
            continue
    if not preview:
        worker_logger.warning('Grid image skipped for %s/%s: no preview blob', user_id, filename)
        return False
    try:
        data, width, height = create_grid_image_data(preview)
    except Exception:
        worker_logger.warning('Grid image skipped for %s/%s: preview %s did not decode', user_id, filename, source)
        return False
    name = grid_images.blob_name(physical)
    upload_media_file('thumbnail', name, data, GRID_CONTENT_TYPE)
    stamp = grid_images.record(name, width, height, len(data), source)
    saved = _update_metadata_entity_fields(user_id, filename, {grid_images.FIELD: stamp},
                                           derive_updates=lambda entity: grid_images.stamp_updates(entity, stamp))
    return saved is not None


def _enqueue_grid_images(user_id: str, *, cursor: str = '', since: str = '', reason: str = '', made: int = 0) -> bool:
    """Queue a grid_images batch for a library (see grid_images.py). ``since``
    limits the scan to rows changed after that UTC time (an upload wave's
    start), so a finished wave doesn't rescan the whole library."""
    if not user_id or not grid_images.enabled() or clustering_queue_client is None:
        return False
    try:
        clustering_queue_client.send_message(grid_images.job_message(user_id, cursor=cursor, since=since, reason=reason, made=made))
        return True
    except Exception:
        worker_logger.warning('Grid image job enqueue failed for %s', user_id, exc_info=True)
        return False


def _run_grid_image_job(payload: Dict) -> None:
    user_id = str(payload.get('user_id') or '')
    if not user_id or metadata_table_client is None or not grid_images.enabled():
        return
    cursor = str(payload.get('cursor') or '')
    since = grid_images.valid_since(payload.get('since'))
    reason = str(payload.get('reason') or '')[:64]
    filters = ["preview_status eq 'done'"]
    if cursor:
        filters.append(f"RowKey gt '{_escape_odata(cursor)}'")
    if since:
        filters.append(f"Timestamp ge datetime'{since}'")
    rows = _iter_metadata_rows_for_user(user_id, select=list(grid_images.SOURCE_FIELDS),
                                        extra_filter=' and '.join(filters), purpose='grid_images.scan')
    # One index publication for the whole batch, not one per photo: the workers
    # would otherwise race each other and the index worker on the same manifests.
    with storage_utils_module.deferred_index_publication(user_id):
        result = grid_images.run_batch(rows, lambda row: _make_grid_image(user_id, row), limit=grid_images.BATCH_SIZE)
    try:
        made = max(0, int(payload.get('made') or 0)) + result['made']
    except (TypeError, ValueError):
        made = result['made']
    continued = bool(result['cursor']) and _enqueue_grid_images(user_id, cursor=result['cursor'], since=since,
                                                                reason=reason, made=made)
    if result['cursor'] and not continued:
        # Raise so the queue redelivers this batch; its finished photos are skipped next time.
        raise RuntimeError('Grid image continuation could not be queued')
    # A manual backfill refreshes them even when it made nothing new: snapshots
    # built before shared albums carried grid images still need theirs.
    refresh = not result['cursor'] and (made or reason in ('admin_backfill', 'script_backfill'))
    refreshed = _refresh_share_snapshots(user_id) if refresh else 0
    worker_logger.info('grid images batch: library=%s reason=%s scanned=%d made=%d failed=%d continued=%s snapshots=%d',
                       user_id, reason or '-', result['scanned'], result['made'], result['failed'], continued, refreshed)


PREVIEW_JOB_TYPE = 'media_preview'
# Per-user derived-index build job (sort/lexical/albums/people). Written by the
# tools role's /api/tools/indexes/build route as it runs
# prime_all_user_indexes_sequentially, so the frontend gate and the bell can
# see build progress. userId-partitioned (not library-scoped) via
# _job_partition_key, so it shows up in the initiating user's own bell feed.
INDEX_BUILD_JOB_TYPE = 'index_build'


def _index_build_job_id(user_id: str) -> str:
    """Deterministic per-user job id so repeated build triggers (session start
    plus every ipworker milestone/drain) update ONE row in place rather than
    spawning a new job row each time."""
    return f'index-build-{str(user_id or "").strip()}'


INDEX_BUILD_HEARTBEAT_SECONDS = float(os.getenv('INDEX_BUILD_HEARTBEAT_SECONDS', '30'))
INDEX_BUILD_MIN_INTERVAL_SECONDS = float(os.getenv('INDEX_BUILD_MIN_INTERVAL_SECONDS', '120'))
# The people/albums rebuild reads every cluster and face, so repeated clustering runs coalesce harder.
# Index bugs must not inherit the destructive library-clean retry budget.
INDEX_BUILD_MAX_RETRIES = max(1, int(os.getenv('INDEX_BUILD_MAX_RETRIES', '5')))
# Longer than scale-down cooldown; completion signals resume wave waits early.
INDEX_BARRIER_RECOVERY_SECONDS = max(300, int(os.getenv('INDEX_BARRIER_RECOVERY_SECONDS', '300')))
# Safety ceiling for progressive search-database maintenance. Each pass must
# either publish dirty rows or compact a non-empty delta log; reaching this
# limit means forward progress is not converging and should be queue-retried.
INDEX_BUILD_INCREMENTAL_MAX_PASSES = int(os.getenv('INDEX_BUILD_INCREMENTAL_MAX_PASSES', '100'))
# Scope-aware stale timeouts: slow scopes (people/full) can legitimately take
# longer than fast scopes (light/dedup). Prevents false "job dead" declarations.
INDEX_BUILD_STALE_MINUTES_BY_SCOPE = {
    'full': int(os.getenv('INDEX_BUILD_FULL_STALE_MINUTES', '45')),
    'people': int(os.getenv('INDEX_BUILD_PEOPLE_STALE_MINUTES', '45')),
    'light': int(os.getenv('INDEX_BUILD_LIGHT_STALE_MINUTES', '20')),
    'dedup': int(os.getenv('INDEX_BUILD_DEDUP_STALE_MINUTES', '20')),
}


def _job_row_fresh_active(key: str, job_id: str) -> bool:
    if jobs_table_client is None:
        return False
    row = _get_job_row(key, job_id)
    if not row or str(row.get('status') or '').lower() not in {'queued', 'running'}:
        return False
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=CLUSTERING_ACTIVE_JOB_STALE_MINUTES)).isoformat()
    return str(row.get('updatedAt') or '') >= cutoff


def _index_build_job_active(user_id: str) -> bool:
    """True if this library has an index_build job that is queued/running and
    fresh (not past scope-aware staleness cutoff). Slow scopes (full/people) get
    longer tolerance to avoid false "dead job" declarations on large libraries."""
    key = str(user_id or '').strip()
    if not key or jobs_table_client is None:
        return False
    row = _get_job_row(key, _index_build_job_id(key))
    if not row or str(row.get('status') or '').lower() not in {'queued', 'running'}:
        return False
    scope = str(row.get('indexScope') or 'full').lower()
    stale_minutes = INDEX_BUILD_STALE_MINUTES_BY_SCOPE.get(scope, 45)
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=stale_minutes)).isoformat()
    return str(row.get('updatedAt') or '') >= cutoff


def index_build_needed(user_id: str) -> bool:
    """True only when an index has never been built (cold library), the sort
    index is on an older schema, or the SQLite search database is missing.
    Dirtiness caused by uploads does NOT count: the heavy indexes are rebuilt
    after a clustering/tools run (see enqueue_index_build scope='full'), not on
    every upload burst. All cheap manifest reads."""
    import search_db
    key = str(user_id or '').strip()
    if INDEX_MAINTENANCE_QUEUE_NAME:
        return search_db.needs_build(key)
    if not get_user_index_build_state(key)['ready']:
        return True
    sort_manifest = _load_sort_index_manifest(key)
    if sort_manifest.get('schemaVersion') != SORT_INDEX_SCHEMA_VERSION:
        return True
    lexical_version = str(_load_lexical_index_manifest(key).get('sourceVersion') or '')
    return bool(lexical_version) and not search_db.is_current(key, lexical_version)


def light_index_build_needed(user_id: str) -> bool:
    """Sort/access indexes dirty after uploads (cheap incremental refresh)."""
    key = str(user_id or '').strip()
    return bool(_load_sort_index_manifest(key).get('dirty')) or access_index_is_dirty(key)


def enqueue_index_build(user_id: str, reason: str = '', scope: str = 'full', *, coalesce: bool = True,
                         capture: Optional[list] = None, delay_override: Optional[int] = None) -> str:
    """Persist scoped work for index-worker; missing configuration fails closed.

    Returns 'queued', 'already_active' or 'unavailable'. Library-ops and cluster
    are never a fallback for failed/missing index queue publication.

    capture: optional mutable list the caller passes in to receive the sent
    QueueMessage (id/pop_receipt) when a NEW message is actually sent this
    call -- used by inline_index_merge.py to cancel a now-redundant wakeup
    after an inline merge succeeds. Left untouched (stays empty) when the
    call coalesces into an already-pending intent ('already_active') or
    fails, since there's no new message to cancel in that case.

    delay_override: when set, replaces the normally-computed coalescing
    delay outright (still floored at >=1s) -- used by inline-attempting CRUD
    sites to give their inline attempt a longer head start before the
    durable backstop message would become visible.
    """
    from wave_policy import source_change_active
    if (source_change_active() or reason.startswith(('upload', 'ipwork', 'post-finalize'))) and _library_cut_over_to_waves(user_id):
        return 'wave_owned'
    key = str(user_id or '').strip()
    if not key:
        return 'unavailable'
    import index_updates
    if _library_cut_over_to_waves(user_id) and reason in index_updates.READ_REASONS:
        from upload_waves import ShadowWaves
        waves=ShadowWaves(jobs_table_client,user_id)
        control=waves._get('control')
        tail=waves._get(waves.wave_key(control['tailWaveId'])) if control and control.get('tailWaveId') else None
        if tail and tail['state'] not in ('complete','cancelled'):return 'wave_owned'
    scope = index_updates.validate_scope(scope)
    if INDEX_MAINTENANCE_QUEUE_NAME and scope == 'tag_embedding':
        # A model-only outbox wakes the EXISTING vision queue, never index-worker
        # and never a fabricated photo job. Persist before attempting publication.
        import automatic_index_updates as automatic
        import index_work
        if jobs_table_client is None:
            return 'unavailable'
        try:
            store = index_work.WorkStore(jobs_table_client, partition=automatic.TAG_PARTITION)
            delay = 2 if coalesce and reason not in index_updates.READ_REASONS else 0
            if delay_override is not None:
                delay = max(1, int(delay_override))
            token = store.request(key, scope, advance=reason not in index_updates.READ_REASONS, delay=delay)
            sent = store.notify(token, lambda library, kind, revision, wait: _send_tag_index_wakeup(
                library, kind, revision, wait, reason=reason, capture=capture))
            if not sent:
                current = store._get(token)
                if ipwork_queue_client is None or (current and current.get('failed')):
                    return 'unavailable'
            return 'queued' if sent else 'already_active'
        except Exception:
            worker_logger.exception('Tag maintenance intent unavailable for %s', key)
            return 'unavailable'
    if INDEX_MAINTENANCE_QUEUE_NAME:
        if index_maintenance_queue_client is None or jobs_table_client is None:
            return 'unavailable'
        import index_work
        store = index_work.WorkStore(jobs_table_client)
        try:
            delay = (max(1, int(UPLOAD_ACTIVITY_WINDOW_SECONDS)) if scope == 'dedup-idle'
                     else (2 if coalesce and reason not in index_updates.READ_REASONS else 0))
            if delay_override is not None:
                delay = max(1, int(delay_override))
            # Search dirty rows are the source of truth for repeated metadata
            # changes. Do not rewrite the same maintenance revision for every
            # processing-status callback; an existing wakeup already covers it.
            # However, while actively leased by a running worker, newer edits must
            # advance the revision so the worker's finish() does not delete the row.
            advance = reason not in index_updates.READ_REASONS
            if scope == 'search' and reason == 'metadata-change':
                current = store._get(store.key(key, scope))
                advance = bool(current and float(current.get('leaseUntil') or 0) > store.clock())
            # Inline's backstop visibility is not a work embargo: core may
            # claim immediately. An existing barrier retry still wins in request.
            inline_delay = delay if capture is not None else 0
            token = store.request(key, scope, advance=advance, delay=0 if inline_delay else delay)
            sent = store.notify(token, lambda library, kind, revision, wait: _send_index_wakeup(
                library, kind, revision, wait, reason=reason, capture=capture), minimum_delay=inline_delay)
            if not sent and reason in index_updates.READ_REASONS:
                current = store._get(token)
                if current and current.get('failed'):
                    return 'unavailable'
            return 'queued' if sent else 'already_active'
        except Exception:
            worker_logger.exception('Maintenance intent/queue publication failed for %s', key)
            return 'unavailable'
    worker_logger.error('INDEX_MAINTENANCE_QUEUE_NAME is required; index request not sent to cluster')
    return 'unavailable'


def dispatch_scoped_rebuild(user_id: str, reason: str, scope: str, *, coalesce: bool = True) -> str:
    """enqueue_index_build, plus a best-effort inline attempt in `core` for
    the bounded lexical scopes (see inline_index_merge.py). The durable
    queue call below is unchanged and always happens first; inline only
    ever cancels the resulting message on success, it never replaces it.
    Safe to call from any role/scope -- inline_index_merge.submit() is a
    no-op everywhere this doesn't apply.

    The longer delay_override is only applied when the local queue actually
    has room to accept the attempt (has_capacity(), a cheap in-process
    check) -- otherwise every bounded-scope mutation would have its durable
    backstop message's visibility stretched from ~2s to
    BACKSTOP_DELAY_SECONDS even when inline was never going to be attempted
    at all. Live-state eligibility (dirty-set size, schema/version match)
    is still only knowable inside _attempt, after submission, since that
    needs I/O this cheap pre-check deliberately avoids -- so a longer delay
    can still be paid on an attempt that later turns out ineligible; this
    only closes the no-chance-of-attempting-at-all case."""
    import index_updates
    import inline_index_merge
    attempt_inline = (scope in index_updates.INLINE_MERGE_SCOPES
                       and inline_index_merge.enabled() and inline_index_merge.has_capacity())
    capture = [] if attempt_inline else None
    status = enqueue_index_build(
        user_id, reason=reason, scope=scope, coalesce=coalesce, capture=capture,
        delay_override=inline_index_merge.BACKSTOP_DELAY_SECONDS if attempt_inline else None)
    if attempt_inline and status == 'queued':
        inline_index_merge.submit(user_id, scope, capture=capture)
    return status


def _send_index_wakeup(library, scope, revision, delay=0, *, reason='pending-recovery', capture=None):
    import index_work
    # Delayed (coalescing / dedup-idle / WorkStore retry-backoff) wakeups are
    # invisible-by-design -- route them off the main queue so KEDA's 'all'
    # strategy there doesn't treat a scheduled-but-not-due retry as live work
    # (see INDEX_MAINTENANCE_DEFERRED_QUEUE_NAME).
    queue = index_maintenance_deferred_queue_client if delay else index_maintenance_queue_client
    if queue is None:
        raise RuntimeError('Index maintenance queue unavailable')
    job = _index_build_job_id(library) + (f'-{scope}' if scope != 'full' else '')
    # Publish queued status first: a fast consumer must not have its terminal
    # status overwritten by the producer after receiving the wakeup.
    _upsert_job_status(job, library, INDEX_BUILD_JOB_TYPE, 'queued', indexScope=scope)
    sent = queue.send_message(json.dumps({
        'type': INDEX_BUILD_JOB_TYPE, 'userId': library, 'jobId': job,
        'scope': scope, 'reason': reason,
        'maintenanceKey': index_work.WorkStore.key(library, scope), 'intentRevision': revision,
        'operationId': f'{library}:{scope}:{revision}',
    }), visibility_timeout=delay or None)
    if capture is not None:
        capture.append((queue, sent))
    if isinstance(getattr(sent, 'id', None), str) and isinstance(getattr(sent, 'pop_receipt', None), str):
        return index_work.QueueWakeup(
            INDEX_MAINTENANCE_DEFERRED_QUEUE_NAME if delay else INDEX_MAINTENANCE_QUEUE_NAME,
            sent.id, sent.pop_receipt, _cancel_index_wakeup)


def _cancel_index_wakeup(receipt):
    from azure.core.exceptions import HttpResponseError, ResourceNotFoundError
    queues = {
        INDEX_MAINTENANCE_QUEUE_NAME: index_maintenance_queue_client,
        INDEX_MAINTENANCE_DEFERRED_QUEUE_NAME: index_maintenance_deferred_queue_client,
    }
    queue = queues.get(receipt.get('queueName'))
    if queue is None:
        raise ValueError('Index wake cancellation requires its configured queue')
    try:
        queue.delete_message(receipt['messageId'], receipt['popReceipt'])
    except ResourceNotFoundError:
        pass
    except HttpResponseError as error:
        # A consumer rotates the pop receipt on receive/renewal. Its in-flight
        # message must remain untouched; it no longer represents a future wake.
        if getattr(error, 'error_code', None) != 'PopReceiptMismatch':
            raise


_INDEX_ARTIFACT_RECOVERY = threading.local()


TAG_INDEX_MAINTENANCE_TYPE = 'tag_index_maintenance'


def _tag_index_payload(library, revision):
    import automatic_index_updates as automatic
    import index_work
    return {
        'type': TAG_INDEX_MAINTENANCE_TYPE, 'protocolVersion': 1,
        'userId': library, 'scope': 'tag_embedding',
        'jobId': _index_build_job_id(library) + '-tag_embedding',
        'maintenancePartition': automatic.TAG_PARTITION,
        'maintenanceKey': index_work.WorkStore.key(library, 'tag_embedding'),
        'intentRevision': revision,
        'operationId': f'{library}:tag_embedding:{revision}',
    }


def _send_tag_index_wakeup(library, scope, revision, delay=0, *, reason='pending-recovery', capture=None):
    import index_work
    if scope != 'tag_embedding':
        raise ValueError('Vision maintenance only accepts tag_embedding')
    queue = ipwork_deferred_queue_client if delay else ipwork_queue_client
    if queue is None:
        raise RuntimeError('Vision queue unavailable')
    payload = _tag_index_payload(library, revision)
    payload['reason'] = reason
    _upsert_job_status(payload['jobId'], library, INDEX_BUILD_JOB_TYPE, 'queued', indexScope=scope)
    sent = queue.send_message(json.dumps(payload), visibility_timeout=delay or None)
    if capture is not None:
        capture.append((queue, sent))
    if isinstance(getattr(sent, 'id', None), str) and isinstance(getattr(sent, 'pop_receipt', None), str):
        return index_work.QueueWakeup(
            IPWORKER_DEFERRED_QUEUE_NAME if delay else IPWORKER_QUEUE_NAME,
            sent.id, sent.pop_receipt, _cancel_tag_index_wakeup)


def _cancel_tag_index_wakeup(receipt):
    from azure.core.exceptions import HttpResponseError, ResourceNotFoundError
    queues = {IPWORKER_QUEUE_NAME: ipwork_queue_client,
              IPWORKER_DEFERRED_QUEUE_NAME: ipwork_deferred_queue_client}
    queue = queues.get(receipt.get('queueName'))
    if queue is None:
        raise ValueError('Tag wake cancellation requires its configured queue')
    try:
        queue.delete_message(receipt['messageId'], receipt['popReceipt'])
    except ResourceNotFoundError:
        pass
    except HttpResponseError as error:
        if getattr(error, 'error_code', None) != 'PopReceiptMismatch':
            raise


def _promote_deferred_ipwork(queue):
    """Move one due wake to the all-message queue before acknowledging it.

    Processing on the visible-only deferred queue would hide active work from
    its scaler. Transfer failure leaves the original delivery for retry.
    """
    deferred = ipwork_deferred_queue_client
    if deferred is None:
        return False
    for message in deferred.receive_messages(messages_per_page=1, max_messages=1,
            visibility_timeout=IPWORKER_VISIBILITY_TIMEOUT_SECONDS):
        queue.send_message(message.content)
        deferred.delete_message(message)
        return True
    return False


def recover_pending_index_work(library=None, *, retry_failed=False, cleanup=True):
    from bisect import insort
    import index_work
    if jobs_table_client is None or (index_maintenance_queue_client is None and ipwork_queue_client is None):
        return 0
    # Only the worker's unscoped periodic sweep may discover GC work. Reuse
    # the existing controls scan, not a metadata scan or another WorkStore scope.
    gc_limit = 0
    gc_enabled = cleanup and library is None and index_maintenance_queue_client is not None
    if gc_enabled and os.getenv('APP_ROLE', 'core').strip().lower() == 'index-worker':
        try:
            gc_limit = max(0, min(1000, int(os.getenv('INDEX_ARTIFACT_CLEANUP_LIBRARIES_PER_RECOVERY', '25'))))
        except ValueError:
            worker_logger.warning('Invalid INDEX_ARTIFACT_CLEANUP_LIBRARIES_PER_RECOVERY; using 25')
            gc_limit = 25
    cursor = getattr(_INDEX_ARTIFACT_RECOVERY, 'cursor', '')
    after, before = [], []
    store = index_work.WorkStore(jobs_table_client)
    import automatic_index_updates as automatic
    tags = index_work.WorkStore(jobs_table_client, partition=automatic.TAG_PARTITION)
    if retry_failed:
        # Explicit user repair only; poison jobs never restart on a polling read.
        for target in (store, tags):
            query = f"PartitionKey eq '{target.partition}' and libraryId eq '{_escape_odata(library)}'"
            for row in jobs_table_client.query_entities(query):
                if row.get('failed') and (target is store or row.get('scope') == 'tag_embedding'):
                    target.request(row['libraryId'], row['scope'])
    # Source coverage survives a failed post-write scheduler call. Do not
    # restart poison work automatically: request(advance=False) preserves it.
    if search_index_dirty_table_client is not None:
        query = "RowKey eq '!coverage'"
        if library:
            query += f" and libraryId eq '{_escape_odata(library)}'"
        for row in search_index_dirty_table_client.query_entities(query):
            user, kind = row.get('libraryId'), row.get('kind')
            # A malformed/cross-library control must not schedule either work
            # or cleanup for a library named only by its untrusted payload.
            if (not isinstance(user, str) or not user or user != user.strip()
                    or kind not in automatic.KINDS
                    or row.get('RowKey') != automatic.CONTROL
                    or row.get('PartitionKey') != automatic.partition(user, kind)
                    or (library is not None and user != library)
                    or type(row.get('coverageVersion')) is not int
                    or row['coverageVersion'] != automatic.VERSION):
                continue
            if gc_limit:
                # Any canonical family control can nominate its library. GC
                # independently certifies each output under the shared lock;
                # missing/unready hash coverage must not hide other families.
                # Stable library key + bounded-window dedup keeps one slot per
                # library without an unbounded all-library identity set.
                item = (automatic.partition(user, 'hash'), user)
                window = after if item[0] > cursor else before
                if item not in window:
                    insort(window, item)
                    if len(window) > gc_limit:
                        window.pop()
            if row.get('coveredRevision') == row.get('revision'):
                continue
            if automatic.wave_pending(user):
                continue
            if kind == 'vector' and not automatic.VECTOR_INDEX_AUTOMATIC:
                continue
            target = tags if kind == 'tag_embedding' else store
            target.request(user, automatic.SCOPES.get(kind, kind), advance=False)
    recovered = store.recover(_send_index_wakeup, library=library) if index_maintenance_queue_client is not None else 0
    # Recovery publishes only: index-worker must never claim/model-load tag jobs.
    recovered += tags.recover(_send_tag_index_wakeup, library=library)
    # Publish pending wakeups first. Even a failing/deferred cleanup consumes
    # its rotation slot so busy/broken first libraries cannot starve later ones.
    for key, user in (after + before)[:gc_limit]:
        _INDEX_ARTIFACT_RECOVERY.cursor = key
        try:
            _cleanup_completed_index_artifacts(user)
        except Exception:
            worker_logger.warning('Periodic index artifact cleanup failed for %s', user, exc_info=True)
    return recovered


def _run_tag_index_maintenance_payload(payload):
    """One exact-library vision job. Queue delivery counts aren't failure counts."""
    import automatic_index_updates as automatic
    import index_work
    from clustering_lease import RetryableLibraryLeaseError
    import index_publication
    library = payload.get('userId')
    revision = payload.get('intentRevision')
    if (not isinstance(library, str) or not library or library != library.strip()
            or not isinstance(revision, str) or not revision
            or type(payload.get('protocolVersion')) is not int or payload['protocolVersion'] != 1
            or any(payload.get(field) != value for field, value in _tag_index_payload(library, revision).items())
            or any(field in payload for field in ('filename', 'steps', 'user_id', 'correlationId'))):
        return 'tag_index_invalid'
    # Wrong-role consumption must not erase valid model work or alter job status.
    if (os.getenv('APP_ROLE', '').strip().lower() != 'vision'
            or jobs_table_client is None or not INDEX_MAINTENANCE_QUEUE_NAME
            or not vision_utils.image_encoder_available()):
        return 'tag_index_retry'
    store = index_work.WorkStore(jobs_table_client, partition=automatic.TAG_PARTITION)
    key = payload['maintenanceKey']
    claim = None
    try:
        current = store._get(key)
        if current is None:
            return 'tag_index_noop'
        if current.get('libraryId') != library or current.get('scope') != 'tag_embedding':
            return 'tag_index_invalid'
        if current.get('failed'):
            return 'tag_index_failed'
        if float(current.get('notBefore') or 0) > store.clock():
            # Coalesce early duplicates into one reserved delayed wake before
            # ACKing them. A failed send falls through to receipt retention.
            store.notify(key, _send_tag_index_wakeup)
            return 'tag_index_noop'
        # A fenced library (e.g. a library clean's self-quiesce) must not see a live lease
        # from this worker, even briefly: the clean's per-round proof fails on any lease.
        automatic.check_source_admission(library)
        # An old wake intentionally claims the latest revision of this SAME job.
        try:
            claim = store.claim(key)
        except index_work.WorkLeased:
            # The live owner or lease-expiry recovery covers this duplicate.
            return 'tag_index_noop'
        if claim is None:
            return 'tag_index_noop'
        exhausted = False
        def check_sources():
            automatic.check_source_admission(library)
            if automatic.wave_pending(library):
                raise automatic.SourceBusy('Active upload wave')
            control = automatic.configured_store().control(library, 'tag_embedding')
            if control and control.get('active'):
                raise automatic.SourceBusy('Active tag source reservation')
        with index_publication.publication(store, claim):
            # A known wave barrier must not acquire/wait for the catalog lease.
            check_sources()
            with index_publication.catalog_serialization(None, library,
                    storage_utils_module._CTX.get('blob_service_client'),
                    storage_utils_module._lexical_index_container_name(), require_real=True):
                # Check source barriers BEFORE the poison ceiling. A pre-write
                # wake may spend arbitrarily many queue deliveries waiting here.
                check_sources()  # Recheck after acquiring the real write fence.
                if claim.attempt > INDEX_BUILD_MAX_RETRIES:
                    if queue_service_client is None or not INDEX_MAINTENANCE_DEADLETTER_QUEUE_NAME:
                        raise RuntimeError('Tag maintenance deadletter queue unavailable')
                    queue_service_client.get_queue_client(INDEX_MAINTENANCE_DEADLETTER_QUEUE_NAME).send_message(
                        json.dumps({'originalPayload': payload, 'reason': 'Tag maintenance attempts exhausted',
                                    'intentRevision': claim.revision, 'attempts': claim.attempt - 1}))
                    exhausted = True
                else:
                    _run_index_build_job(library, payload['jobId'], 'tag_embedding')
        # Stop renewers/check ownership before releasing or deleting the intent.
        newer = store.finish(claim, failed=exhausted, cancel_wakeup=_cancel_tag_index_wakeup)
        claim = None
        if newer:
            store.notify(key, _send_tag_index_wakeup)
        if exhausted:
            if not newer:
                _upsert_job_status(payload['jobId'], library, INDEX_BUILD_JOB_TYPE, 'failed',
                    indexScope='tag_embedding', error='Tag maintenance attempts exhausted')
            return 'tag_index_failed'
        _notify_index_ready(library, payload['jobId'], 'tag_embedding')
        return 'tag_index_done'
    except (automatic.SourceBusy, RetryableLibraryLeaseError):
        if claim is not None:
            waiting_wave = automatic.wave_pending(library)
            if waiting_wave:
                store.release(claim, deferred=True, retry_reason='wave_wait')
                if not automatic.wave_pending(library):
                    resume_index_maintenance_after_wave(library)
                return 'tag_index_deferred'
            delay = INDEX_BARRIER_RECOVERY_SECONDS
            store.release(claim, deferred=True, retry_delay=delay, retry_reason='barrier_wait')
        try:
            # Without a claim nothing set notBefore, so delay the wake here or it redelivers at once.
            sent = store.notify(key, _send_tag_index_wakeup,
                                minimum_delay=0 if claim is not None else INDEX_BARRIER_RECOVERY_SECONDS)
            if not sent:
                current = store._get(key)
                if current and (float(current.get('wakeUntil') or 0) > store.clock() or current.get('wakeReceipt')):
                    return 'tag_index_deferred'
                return 'tag_index_retry'
        except Exception:
            worker_logger.warning('Tag barrier wakeup retained for recovery', exc_info=True)
            return 'tag_index_retry'  # Keep this receipt if replacement failed.
        return 'tag_index_deferred'  # ACK only after the delayed wake is durable.
    except Exception:
        if claim is not None:
            try:
                store.release(claim, retry_delay=30)
            except Exception:
                worker_logger.warning('Tag maintenance release failed', exc_info=True)
        worker_logger.exception('Tag maintenance failed; durable intent and queue receipt retained')
        return 'tag_index_retry'


def resume_index_maintenance_after_wave(library):
    """Deliver wave-waiting maintenance; failures retain the parent wave message."""
    import automatic_index_updates as automatic
    import index_work
    import index_updates
    if jobs_table_client is None or index_maintenance_queue_client is None:
        raise RuntimeError('Wave maintenance handoff storage/queue unavailable')
    if automatic.wave_pending(library):
        # The unfinished tail wave owns the eventual maintenance handoff.
        return 0
    store = index_work.WorkStore(jobs_table_client)
    resumed = store.resume_wave_waits(library, _send_index_wakeup,
        scopes=set(index_updates.SCOPE_KINDS) - {'tag_embedding'})
    tags = index_work.WorkStore(jobs_table_client, partition=automatic.TAG_PARTITION)
    resumed += tags.resume_wave_waits(library, _send_tag_index_wakeup, scopes={'tag_embedding'})
    return resumed + recover_pending_index_work(library)


def _run_index_maintenance_payload(payload):
    import index_work
    from clustering_lease import RetryableLibraryLeaseError
    import index_publication
    import automatic_index_updates as automatic
    store = index_work.WorkStore(jobs_table_client)
    library, scope = str(payload['userId']), str(payload['scope'])
    key = index_work.WorkStore.key(library, scope)
    if payload.get('maintenanceKey') != key:
        raise ValueError('Maintenance identity mismatch')
    try:
        # Refuse before claiming: a fenced library's clean fails its proof on any live lease.
        automatic.check_source_admission(library)
    except automatic.SourceBusy:
        try:
            if not store.notify(key, _send_index_wakeup, minimum_delay=INDEX_BARRIER_RECOVERY_SECONDS):
                return 'retry'
        except Exception:
            worker_logger.warning('Fenced maintenance wakeup retained for recovery', exc_info=True)
            return 'retry'
        return 'deferred'
    try:
        claim = store.claim(key)
    except index_work.WorkLeased:
        return 'obsolete'  # The live owner or lease recovery covers this wake.
    if claim is None:
        # An early/stale receipt can be ACKed. Reserve at most one delayed
        # replacement; failed sends remain durable for periodic recovery.
        current = store._get(key)
        if current and current.get('retryReason') == 'wave_wait':
            return 'obsolete'
        try:
            sent = store.notify(key, _send_index_wakeup)
            if not sent:
                if current and not current.get('failed') and float(current.get('notBefore') or 0) > store.clock():
                    return 'retry'
        except Exception:
            worker_logger.warning('Maintenance wakeup retained for recovery', exc_info=True)
            return 'retry'
        return 'obsolete'
    try:
        if claim.attempt > INDEX_BUILD_MAX_RETRIES:
            if scope in ('vector', 'lexical_artifact', 'people_embedding', 'dedup', 'dedup-idle'):
                # Like Vision's tag dispatcher, never poison a source barrier
                # even if earlier real failures used the entire retry budget.
                automatic.check_source_admission(library)
                if automatic.wave_pending(library):
                    raise automatic.SourceBusy('Active upload wave')
                kind = 'hash' if scope in ('dedup', 'dedup-idle') else scope
                control = automatic.configured_store().control(library, kind)
                if control and control.get('active'):
                    raise automatic.SourceBusy('Active source reservation')
            deadletter = queue_service_client.get_queue_client(INDEX_MAINTENANCE_DEADLETTER_QUEUE_NAME)
            deadletter.send_message(json.dumps({
                'originalPayload': payload, 'reason': 'Index maintenance attempts exhausted',
                'intentRevision': claim.revision, 'attempts': claim.attempt - 1,
            }))
            if store.finish(claim, failed=True):
                store.notify(key, _send_index_wakeup)
            else:
                _upsert_job_status(str(payload['jobId']), library, INDEX_BUILD_JOB_TYPE, 'failed',
                                   indexScope=scope, error='Index maintenance attempts exhausted')
            return
        with index_publication.publication(store, claim):
            _run_index_build_job(library, str(payload['jobId']), scope)
        newer = store.finish(claim, cancel_wakeup=_cancel_index_wakeup)
    except (automatic.SourceBusy, RetryableLibraryLeaseError):
        # A healthy source barrier wait does not consume the poison budget.
        waiting_wave = automatic.wave_pending(library)
        if waiting_wave:
            store.release(claim, deferred=True, retry_reason='wave_wait')
            _upsert_job_status(str(payload['jobId']), library, INDEX_BUILD_JOB_TYPE, 'queued', indexScope=scope,
                error='', result={'status': 'deferred', 'reason': 'barrier_wait', 'ready': False})
            if not automatic.wave_pending(library):
                resume_index_maintenance_after_wave(library)
            return 'deferred'
        delay = INDEX_BARRIER_RECOVERY_SECONDS
        store.release(claim, deferred=True, retry_delay=delay, retry_reason='barrier_wait')
        _upsert_job_status(str(payload['jobId']), library, INDEX_BUILD_JOB_TYPE, 'queued', indexScope=scope,
            error='', result={'status': 'deferred', 'reason': 'barrier_wait', 'ready': False})
        try:
            sent = store.notify(key, _send_index_wakeup)
            if not sent:
                return 'retry'
        except Exception:
            worker_logger.warning('Barrier wakeup retained for recovery', exc_info=True)
            return 'retry'
        return 'deferred'
    except Exception:
        try:
            store.release(claim)
        except Exception:
            worker_logger.warning('Maintenance lease could not be released', exc_info=True)
        raise
    if newer:
        store.notify(key, _send_index_wakeup)
    # GC is housekeeping, not publication work. Startup/periodic recovery
    # surveys it independently; do not re-survey every family after each edit.
    _notify_index_ready(library, str(payload['jobId']), scope)
    return 'intent_completed'


def _cleanup_completed_index_artifacts(library):
    # No publication/WorkStore claim is held here. GC must acquire the SAME
    # real all-library catalog lease as hash, model, full and wave publishers.
    if os.getenv('APP_ROLE', 'core').strip().lower() != 'index-worker':
        return None
    from contextlib import contextmanager
    import automatic_index_updates as automatic
    from index_artifact_cleanup import cleanup_user_index_artifacts, artifact_catalog_serialization

    def check_quiet(user):
        if automatic._quiescence_row(user) is not None:
            raise automatic.SourceBusy('Library is operator-quiesced')
        if automatic.wave_pending(user):
            raise automatic.SourceBusy('Library has an active upload wave')

    @contextmanager
    def serialization(user):
        with artifact_catalog_serialization(user, storage=storage_utils_module) as guard:
            check_quiet(user)
            yield guard

    try:
        check_quiet(library)
        report = cleanup_user_index_artifacts(library, storage=storage_utils_module,
            jobs=jobs_table_client, serialization=serialization)
    except automatic.SourceBusy as error:
        # Normal source/wave fencing is a quiet deferral, not a GC failure.
        return dict(status='deferred', deleted=0, examined=0, reason=str(error))
    except Exception as error:
        worker_logger.warning('Index artifact cleanup failed for %s', library, exc_info=True)
        report = dict(status='deferred', deleted=0, examined=0, reason=f'{type(error).__name__}: {error}')
    worker_logger.info('Index artifact cleanup library=%s report=%s', library, report)
    return report


def _notify_index_ready(library, job_id, scope):
    import index_events
    if not index_events.enabled():
        return
    # Deferred Search/quiet-window work is not a publication receipt.
    try:
        row = _get_job_row(library, job_id) or {}
        result = row.get('result') or {}
        if isinstance(result, str):
            result = json.loads(result)
        if row.get('status') == 'done' and result.get('status') not in ('deferred', 'no_base'):
            index_events.publish(library, scope, job_id)
    except Exception:
        worker_logger.warning('Index-ready notification unavailable', exc_info=True)


def _index_build_progress_callback(user_id: str):
    # Mirrors prime_all_user_indexes_sequentially's live progress into the single
    # per-user index_build jobs-table row (deterministic RowKey) so the build is
    # visible cross-replica and to the notification bell -- storage_utils can't
    # write this itself without importing app (circular), so it hands each step
    # out through this callback instead.
    job_id = _index_build_job_id(user_id)

    def _cb(indexes: dict, building: bool) -> None:
        ready = all(indexes.values())
        if building:
            _upsert_job_status(job_id, user_id, INDEX_BUILD_JOB_TYPE, 'running', result={'indexes': indexes, 'ready': ready})
            return
        _upsert_job_status(
            job_id, user_id, INDEX_BUILD_JOB_TYPE, 'done' if ready else 'failed',
            result={'indexes': indexes, 'ready': ready},
        )
    return _cb


def mark_people_dirty(user_id: str, person_ids: list) -> None:
    """Mark people as dirty for incremental rebuild. Call this when people are merged,
    faces reassigned, or person metadata changes. Use bulk writes for better efficiency."""
    if not person_ids or people_dirty_set_table_client is None:
        return
    key = str(user_id or '').strip()
    if not key:
        return
    try:
        for person_id in person_ids:
            people_dirty_set_table_client.upsert_entity({
                'PartitionKey': key,
                'RowKey': str(person_id or '').strip(),
                'op': 'modified',
            })
    except Exception:
        worker_logger.exception('Failed to mark people dirty for %s', key)


def _label_dirty_partition(user_id):
    return 'labels:' + hashlib.sha256(user_id.encode()).hexdigest()


def publish_person_label_intent(user_id, person_id, person):
    if not person.get('labelPending'):
        return True
    try:
        if people_dirty_set_table_client is None:
            raise RuntimeError('People dirty storage unavailable')
        people_dirty_set_table_client.upsert_entity({
            'PartitionKey': _label_dirty_partition(user_id), 'RowKey': person_id,
            'pendingToken': person['labelPending'],
        })
        mark_people_dirty(user_id, [person_id])
        # Note: inline_index_merge's eligibility check bails whenever
        # _pending_person_labels(user_id) is non-empty (label ack isn't
        # replicated inline) -- the pending token this call just wrote means
        # inline will always decline here. Routed through the shared
        # dispatcher anyway for uniformity; the durable enqueue is unaffected.
        if dispatch_scoped_rebuild(user_id, 'person-label', 'people') == 'unavailable':
            raise RuntimeError('People maintenance queue unavailable')
        return True
    except Exception:
        worker_logger.warning('Person label intent retained for recovery user=%s', user_id, exc_info=True)
        return False


def _pending_person_labels(user_id):
    from index_work import DirtySnapshot
    if people_dirty_set_table_client is None:
        if INDEX_MAINTENANCE_QUEUE_NAME:
            raise RuntimeError('Person label dirty storage unavailable')
        return DirtySnapshot()
    return DirtySnapshot(people_dirty_set_table_client.query_entities(
        f"PartitionKey eq '{_label_dirty_partition(user_id)}'"))


def _update_label_memberships(user_id, labels):
    import index_files
    import sqlite3
    # A label wave can touch many people sharing photos. Deduplicate on disk
    # and repair bounded pages instead of retaining the whole filename union.
    with index_files.workspace(sqlite=True) as directory:
        db = sqlite3.connect(os.path.join(directory, 'label-photos.sqlite'))
        try:
            db.execute('PRAGMA cache_size=-1024')
            db.execute('CREATE TABLE filenames (name TEXT PRIMARY KEY) WITHOUT ROWID')
            for person_id in labels:
                try:
                    person = person_table_client.get_entity(user_id, person_id)
                except ResourceNotFoundError:
                    continue
                if not person.get('labelMembershipPending'):
                    continue
                ids = json.loads(person.get('faceIds') or '[]')
                faces = _load_face_rows_by_ids(user_id, ids)
                for face_id in ids:
                    if str(face_id) not in faces:
                        try:
                            faces[str(face_id)] = face_table_client.get_entity(user_id, str(face_id))
                        except ResourceNotFoundError:
                            continue
                db.executemany('INSERT OR IGNORE INTO filenames VALUES (?)',
                    ((str(face['filename']),) for face in faces.values() if face.get('filename')))
                del faces, ids, person
            db.commit()
            cursor = db.execute('SELECT name FROM filenames ORDER BY name')
            batch = cursor.fetchmany(128)
            if batch:
                _person_scan_cache.invalidate(user_id)
            while batch:
                _rebuild_metadata_faces_for_filenames(user_id, {row[0] for row in batch}, strict=True)
                batch = cursor.fetchmany(128)
        finally:
            db.close()


def _ack_person_labels(user_id, labels):
    from index_work import acknowledge_dirty
    import index_publication
    index_publication.check()
    table = getattr(person_table_client, '_table_client', person_table_client)
    for person_id, intent in labels.rows.items():
        try:
            person = table.get_entity(user_id, person_id)
            if person.get('labelPending') == intent.get('pendingToken'):
                table.update_entity({
                    'PartitionKey': user_id, 'RowKey': person_id,
                    'labelPending': '', 'labelMembershipPending': False,
                }, mode=UpdateMode.MERGE, etag=person.metadata['etag'],
                    match_condition=MatchConditions.IfNotModified)
        except (ResourceNotFoundError, ResourceModifiedError):
            pass
    acknowledge_dirty(people_dirty_set_table_client, labels)


def recover_person_label_intents(user_id):
    if person_table_client is None:
        return 0
    failed = 0
    for row in person_table_client.query_entities(
            f"PartitionKey eq '{_escape_odata(user_id)}'", select=[
                'PartitionKey', 'RowKey', 'labelPending', 'labelMembershipPending']):
        if row.get('labelPending'):
            failed += int(not publish_person_label_intent(user_id, row['RowKey'], row))
    return failed


def mark_albums_dirty(user_id: str, album_ids: list) -> None:
    """Mark albums as dirty for incremental rebuild. Call this when photos are moved
    to albums or album properties change."""
    if not album_ids or albums_dirty_set_table_client is None:
        return
    key = str(user_id or '').strip()
    if not key:
        return
    try:
        for album_id in album_ids:
            albums_dirty_set_table_client.upsert_entity({
                'PartitionKey': key,
                'RowKey': str(album_id or '').strip(),
                'op': 'modified',
            })
    except Exception:
        worker_logger.exception('Failed to mark albums dirty for %s', key)


def get_dirty_people(user_id: str) -> set:
    """Get all dirty people IDs for incremental rebuild."""
    if people_dirty_set_table_client is None:
        if INDEX_MAINTENANCE_QUEUE_NAME:
            raise RuntimeError('People dirty storage unavailable')
        return set()
    key = str(user_id or '').strip()
    if not key:
        return set()
    try:
        from index_work import DirtySnapshot
        return DirtySnapshot(people_dirty_set_table_client.query_entities(f"PartitionKey eq '{_escape_odata(key)}'"))
    except Exception:
        worker_logger.exception('Failed to get dirty people for %s', key)
        raise RuntimeError('People dirty state unavailable')


def get_dirty_albums(user_id: str) -> set:
    """Get all dirty album IDs for incremental rebuild."""
    if albums_dirty_set_table_client is None:
        if INDEX_MAINTENANCE_QUEUE_NAME:
            raise RuntimeError('Albums dirty storage unavailable')
        return set()
    key = str(user_id or '').strip()
    if not key:
        return set()
    try:
        from index_work import DirtySnapshot
        return DirtySnapshot(albums_dirty_set_table_client.query_entities(f"PartitionKey eq '{_escape_odata(key)}'"))
    except Exception:
        worker_logger.exception('Failed to get dirty albums for %s', key)
        raise RuntimeError('Albums dirty state unavailable')


def clear_dirty_people(user_id: str, snapshot) -> None:
    from index_work import acknowledge_dirty
    import index_publication
    index_publication.check()
    if people_dirty_set_table_client is not None:
        acknowledge_dirty(people_dirty_set_table_client, snapshot)


def clear_dirty_albums(user_id: str, snapshot) -> None:
    from index_work import acknowledge_dirty
    import index_publication
    index_publication.check()
    if albums_dirty_set_table_client is not None:
        acknowledge_dirty(albums_dirty_set_table_client, snapshot)


def reconcile_dirty_albums(user_id: str) -> bool:
    """Catch albumsdirtyset rows left behind with no durable rebuild intent
    to consume them -- e.g. rows written before enqueue_index_build was
    wired into _mark_album_dirty, or a queue-send failure that still left
    the dirty row (see docs/audits/red-dress-album-incident-2026-10-22.md).
    Returns True if a rebuild was (re)scheduled, False if there was nothing
    stranded. Never clears dirty rows itself -- only the actual rebuild
    (clear_dirty_albums) does that -- so this is safe to call repeatedly."""
    try:
        dirty = get_dirty_albums(user_id)
    except RuntimeError:
        return False
    if not dirty:
        return False
    if INDEX_MAINTENANCE_QUEUE_NAME and jobs_table_client is not None:
        import index_work
        store = index_work.WorkStore(jobs_table_client)
        existing = store._get(store.key(user_id, 'albums'))
        if existing is not None and not existing.get('failed'):
            return False  # a live or recoverable intent already covers this
    if enqueue_index_build(user_id, reason='stranded-dirty-reconcile', scope='albums', coalesce=False) == 'unavailable':
        raise RuntimeError('Could not schedule stranded albums reconciliation')
    return True


def _drain_incremental_search_db(user_id: str, scope: str, *, max_names: Optional[int] = None,
                                 max_passes: Optional[int] = None) -> Dict[str, object]:
    """Consume all currently dirty search rows using bounded delta periods."""
    import search_db

    pass_limit = INDEX_BUILD_INCREMENTAL_MAX_PASSES if max_passes is None else max(1, int(max_passes))
    for pass_number in range(1, pass_limit + 1):
        if max_names is None:
            outcome = refresh_user_search_db_incremental(user_id)
        else:
            outcome = refresh_user_search_db_incremental(user_id, max_names=max_names)
        perf_instrumentation.log_event('search_db_incremental', user=user_id, scope=scope, pass_number=pass_number, **{
            k: v for k, v in outcome.items() if isinstance(v, (int, str))})
        status = str(outcome.get('status') or '')
        if status in ('noop', 'delta'):
            # A prior delta may already be durable when summary publication
            # fails. The claim/dirty dependency work stays retryable, and even
            # noop replay MUST republish from the committed SQLite snapshot.
            from summary_incremental import SummarySchemaMissing
            try:
                _refresh_library_summaries(user_id)
            except SummarySchemaMissing:
                if INDEX_MAINTENANCE_QUEUE_NAME:
                    if enqueue_index_build(user_id, reason='summary-schema-upgrade', scope='compact') == 'unavailable':
                        raise RuntimeError('Could not schedule summary schema compaction')
                raise
            return outcome
        if status == 'more':
            continue
        if status == 'needs_full':
            if INDEX_MAINTENANCE_QUEUE_NAME:
                search_db.invalidate_manifest_cache(user_id)
                manifest = search_db.load_manifest(user_id)
                if search_db.compaction_cannot_free_room(manifest, storage_utils_module.SEARCH_DB_DELTA_CHUNK):
                    # The last compaction already folded in every delta and capacity is still 0: another
                    # compact would just re-enqueue this search pass and keep the index worker awake forever.
                    worker_logger.warning(
                        'Search compaction cannot free delta capacity for %s; not re-enqueueing compact '
                        '(deltaSeq=%s baseSeq=%s deltaRows=%s rowCount=%s)', user_id,
                        manifest.get('deltaSeq'), manifest.get('baseSeq'), manifest.get('deltaRows'),
                        manifest.get('rowCount'))
                    return {'status': 'stalled', 'reason': 'compaction-cannot-free-capacity'}
                if enqueue_index_build(user_id, reason='search-delta-capacity', scope='compact') == 'unavailable':
                    raise RuntimeError('Could not schedule search compaction')
                return {'status': 'deferred', 'nextScope': 'compact'}
            if search_db.compact_database(user_id) is None:
                raise RuntimeError('search database compaction made no progress')
            continue
        if status == 'no_base':
            # Documented, expected outcome for a library with no search database
            # yet (new, or a schema upgrade) -- NOT an error. This light-scope
            # pass only maintains an EXISTING base incrementally; building one
            # from scratch is the 'full' scope job's chunked, resumable bootstrap
            # (see _run_index_build_job's else branch). Queue that instead of
            # raising, so the light job still completes (sort/access, which it
            # handles regardless) instead of crash-looping on every light pass
            # until something else happens to trigger a full rebuild.
            if INDEX_MAINTENANCE_QUEUE_NAME:
                if enqueue_index_build(user_id, reason='search-db-no-base', scope='full') == 'unavailable':
                    raise RuntimeError('Could not schedule search bootstrap')
            else:
                _trigger_indexer_rebuild(user_id, reason='search-db-no-base', scope='full')
            return outcome
        if status in ('unavailable', 'conflict'):
            if INDEX_MAINTENANCE_QUEUE_NAME:
                raise RuntimeError(f'Search maintenance must retry: {status}')
            # Both are expected transients (a storage read blip / a concurrent
            # rebuild winning a race) that self-resolve on the next light pass --
            # not a reason to mark this job failed.
            return outcome
        raise RuntimeError(f'incremental search database refresh returned {status or "an empty status"}')
    if max_passes is not None:
        return {'status': 'deferred', 'nextScope': 'search'}
    raise RuntimeError(
        f'incremental search database refresh did not converge after {INDEX_BUILD_INCREMENTAL_MAX_PASSES} passes')


@serialize_catalog
def _run_index_build_job(user_id: str, job_id: str, scope: str = 'full') -> None:
    """Worker-side body of an index_build message. A heartbeat thread keeps the
    job row's updatedAt fresh while a long single step (full table scan,
    search-database build) runs, so /jobs/status never declares a live build
    dead -- and if the process really dies the heartbeat stops and the normal
    staleness sweep (plus queue redelivery) takes over."""
    from index_ownership import require_catalog_owner
    require_catalog_owner(model_owned_tag=scope == 'tag_embedding')
    import index_updates
    from clustering_lease import RetryableLibraryLeaseError
    from automatic_index_updates import SourceBusy
    scope = index_updates.validate_scope(scope)
    started = time.monotonic()
    stop = threading.Event()

    def _heartbeat() -> None:
        # Scope-aware heartbeat frequency: slow scopes get more frequent updates
        # to prevent false staleness timeouts on large libraries.
        heartbeat_intervals = {
            'full': 30,   # Slow: full table scan, may have long pauses
            'people': 60, # Slow: people index reads full cluster/face tables
            'light': 30,  # Fast: incremental sort/access refresh
            'dedup': 30,  # Fast: small hash snapshot
        }
        heartbeat_interval = min(INDEX_BUILD_HEARTBEAT_SECONDS, heartbeat_intervals.get(scope, 30))

        while not stop.wait(heartbeat_interval):
            try:
                _upsert_job_status(
                    job_id, user_id, INDEX_BUILD_JOB_TYPE, 'running',
                    result={'indexes': get_user_index_readiness(user_id), 'ready': False,
                            'elapsedSeconds': int(time.monotonic() - started)},
                )
            except Exception:
                worker_logger.exception('Index build heartbeat failed for %s', user_id)

    _upsert_job_status(job_id, user_id, INDEX_BUILD_JOB_TYPE, 'running', indexScope=scope)
    heartbeat = threading.Thread(target=_heartbeat, name='index-build-heartbeat', daemon=True)
    heartbeat.start()
    try:
        with perf_instrumentation.scope(f'index.build.{scope}', user=user_id, job=job_id):
            import upload_hash_snapshot
            if scope == 'dedup-idle':
                if _is_upload_active(user_id):
                    # Durable delayed check survives browser crashes and worker restarts.
                    if enqueue_index_build(user_id, reason='upload-quiet', scope=scope) == 'unavailable':
                        raise RuntimeError('Could not defer upload hash maintenance')
                    _upsert_job_status(job_id, user_id, INDEX_BUILD_JOB_TYPE, 'queued')
                    return
                activity = {}
                if metadata_table_client is not None:
                    try:
                        activity = metadata_table_client.get_entity('clustering_maintenance', user_id)
                    except ResourceNotFoundError:
                        pass
                if (not INDEX_MAINTENANCE_QUEUE_NAME and
                    upload_hash_snapshot.covers_upload_activity(user_id, activity.get('lastUploadActivityAt'))):
                    _upsert_job_status(job_id, user_id, INDEX_BUILD_JOB_TYPE, 'done')
                    return
            if scope in ('dedup', 'dedup-idle'):
                if INDEX_MAINTENANCE_QUEUE_NAME:
                    import automatic_index_updates as automatic
                    result = automatic.run(user_id, 'hash', people_model=FACE_CLUSTER_EMBEDDING_VERSION)
                elif upload_hash_snapshot.rebuild_snapshot(user_id) is None:
                    raise RuntimeError('upload hash index is not configured')
                else:
                    result = None
                _upsert_job_status(job_id, user_id, INDEX_BUILD_JOB_TYPE, 'done', result=result)
                return
            if scope in ('compact', 'reconcile'):
                if scope == 'compact':
                    import search_db
                    if search_db.compact_database(user_id) is None:
                        raise RuntimeError('Search compaction could not publish')
                else:
                    result = storage_utils_module.reconcile_search_db(user_id, force=True)
                    if result.get('status') == 'no_db':
                        if enqueue_index_build(user_id, reason='search-db-no-base', scope='full') == 'unavailable':
                            raise RuntimeError('Could not schedule reconciliation bootstrap')
                        raise RuntimeError('Reconciliation must retry after bootstrap')
                    if result.get('status') not in ('ok', 'skipped'):
                        raise RuntimeError('Library reconciliation unavailable')
                    if recover_person_label_intents(user_id):
                        raise RuntimeError('Person label recovery unavailable')
                    reconcile_dirty_albums(user_id)
                if enqueue_index_build(user_id, reason='post-' + scope, scope='search', coalesce=False) == 'unavailable':
                    raise RuntimeError('Could not schedule catalog catch-up')
                _upsert_job_status(job_id, user_id, INDEX_BUILD_JOB_TYPE, 'done')
                return
            if scope in ('full', 'light', 'sort'):
                storage_utils_ensure_sort_current(user_id)
            if scope in ('vector', 'tag_embedding', 'people_embedding', 'lexical_artifact'):
                if (scope == 'tag_embedding' and INDEX_MAINTENANCE_QUEUE_NAME
                        and (os.getenv('APP_ROLE', '').strip().lower() != 'vision'
                             or not vision_utils.image_encoder_available())):
                    raise RuntimeError('Tag embedding maintenance requires the vision model owner')
                if INDEX_MAINTENANCE_QUEUE_NAME:
                    import automatic_index_updates as automatic
                    # The configured face/person lineage, not a fabricated
                    # schema number, identifies the representative space.
                    result = automatic.run(user_id, scope, people_model=FACE_CLUSTER_EMBEDDING_VERSION)
                    _upsert_job_status(job_id, user_id, INDEX_BUILD_JOB_TYPE, 'done', result=result)
                    return
                refresher = getattr(storage_utils_module,
                    'refresh_user_lexical_index' if scope == 'lexical_artifact' else f'refresh_user_{scope}_index')
                snapshot = refresher(user_id)
                if snapshot is None:
                    raise RuntimeError(f'index build produced no {scope} index')
                result = None
                if scope == 'vector':
                    result = {
                        'status': 'rebuilt' if snapshot.row_keys else 'empty',
                        'userId': user_id, 'rowCount': len(snapshot.row_keys),
                        'sourceVersion': snapshot.source_version,
                        'embeddingVersion': snapshot.embedding_version,
                        'updatedAt': snapshot.updated_at,
                    }
                _upsert_job_status(job_id, user_id, INDEX_BUILD_JOB_TYPE, 'done', result=result)
                return
            if scope != 'full':
                kinds = index_updates.SCOPE_KINDS[scope]
                labels = _pending_person_labels(user_id) if scope == 'people' else None
                if labels:
                    _update_label_memberships(user_id, labels)

                # For scope='people', read dirty-sets to enable incremental rebuilds.
                # Passed as explicit call arguments (not through shared module
                # state) since this job may run in the same process as another
                # user's -- or another job's -- index build.
                dirty_people = get_dirty_people(user_id) if scope == 'people' else None
                dirty_albums = get_dirty_albums(user_id) if scope in ('people', 'albums') else None
                # Legacy clustering producers mark both sets. A name-only
                # refresh must not rebuild an unrelated albums snapshot.
                if scope == 'people' and dirty_albums:
                    kinds += ('albums',)

                bad = prime_all_user_indexes_sequentially(
                    user_id, wait=True, kinds=kinds,
                    affected_person_ids=(set(dirty_people or ()) | set(labels or ())) or None,
                    affected_album_ids=dirty_albums or None,
                )

                if bad:
                    raise RuntimeError(f'index build produced no {", ".join(bad)} index')
                result = _drain_incremental_search_db(user_id, scope) if scope in index_updates.SEARCH_SCOPES else {}
                if result.get('status') == 'stalled':
                    # Dirty ids stay set; the next real change or an explicit retry may try again.
                    _upsert_job_status(job_id, user_id, INDEX_BUILD_JOB_TYPE, 'failed',
                                       error='Search compaction cannot free delta capacity; not retrying automatically')
                    return
                # Keep IDs until every dependency succeeds: losing them on a
                # Search retry would turn a targeted People repair into a scan.
                if dirty_people:
                    clear_dirty_people(user_id, dirty_people)
                if dirty_albums:
                    clear_dirty_albums(user_id, dirty_albums)
                if labels:
                    _ack_person_labels(user_id, labels)
                _upsert_job_status(job_id, user_id, INDEX_BUILD_JOB_TYPE, 'done', result=result)
                # Conditional acknowledgement preserves edits newer than our
                # input snapshot. The maintenance ledger handles revisions of
                # this scope; recheck both sets too, since legacy People
                # producers can leave album work requiring a separate scope.
                try:
                    if scope == 'people' and get_dirty_people(user_id):
                        enqueue_index_build(user_id, reason='dirty-recheck', scope='people', coalesce=False)
                    if scope in ('people', 'albums') and get_dirty_albums(user_id):
                        enqueue_index_build(user_id, reason='dirty-recheck', scope='albums', coalesce=False)
                except Exception:
                    worker_logger.warning('Dirty recheck after index build failed for %s/%s', user_id, scope, exc_info=True)
            else:
                # Full scope = a library with no usable database (new, or a schema upgrade). The
                # chunked, resumable build makes the search/sort/access indexes in ONE scan; the
                # remaining kinds are the small ones.
                import library_build
                callback = _index_build_progress_callback(user_id)
                if library_build.bootstrap_needed(user_id):
                    def _bootstrap_progress(progress: dict) -> None:
                        _upsert_job_status(
                            job_id, user_id, INDEX_BUILD_JOB_TYPE, 'running',
                            result={'indexes': get_user_index_readiness(user_id), 'ready': False, 'bootstrap': progress,
                                    'elapsedSeconds': int(time.monotonic() - started)})
                    built = library_build.bootstrap_library_build(user_id, on_progress=_bootstrap_progress)
                    if built.get('status') == 'conflict':
                        raise RuntimeError('library build lost a race with another writer; retrying')
                bad = prime_all_user_indexes_sequentially(
                    user_id, on_progress=callback, wait=True, kinds=('sort', 'access', 'albums', 'people'))
                if bad:
                    raise RuntimeError(f'index build produced no {", ".join(bad)} index')
                if INDEX_MAINTENANCE_QUEUE_NAME:
                    if enqueue_index_build(user_id, reason='post-bootstrap', scope='search') == 'unavailable':
                        raise RuntimeError('Could not schedule post-bootstrap catalog updates')
                _upsert_job_status(job_id, user_id, INDEX_BUILD_JOB_TYPE, 'done')
    except (SourceBusy, RetryableLibraryLeaseError):
        # Stop any in-flight heartbeat before publishing the waiting state.
        # The outer owner releases/debits the claim and schedules recovery.
        stop.set()
        heartbeat.join(timeout=5)
        _upsert_job_status(job_id, user_id, INDEX_BUILD_JOB_TYPE, 'queued', indexScope=scope,
            error='', result={'status': 'deferred', 'reason': 'barrier_wait', 'ready': False})
        raise
    except Exception:
        worker_logger.exception('Index build failed for %s', user_id)
        _upsert_job_status(job_id, user_id, INDEX_BUILD_JOB_TYPE, 'failed', error='Index build failed')
        raise  # let the queue's bounded retry / dead-letter handling see it
    finally:
        stop.set()
        heartbeat.join(timeout=5)


def _preview_cache_blob_name(blob_name: str) -> str:
    # Keyed on the physical blob name (the anonymous UUID for anonymized photos),
    # so the derived preview blob never embeds the original filename either.
    return f'preview/{blob_name}.jpg'


def _stream_cached_preview(filename: str, *, cache_control: str, blob_name: Optional[str] = None, metadata=None):
    preview_blob = (_derivative_blob_from_metadata(metadata, filename, 'preview', physical=blob_name) if metadata is not None
                    else _preview_cache_blob_name(blob_name or filename))
    try:
        props = get_media_properties('thumbnail', preview_blob)
    except Exception as exc:
        if _is_missing_media_error(exc):
            return None
        raise
    content_type = props.get('content_type') or 'image/jpeg'
    return _stream_media_response(
        'thumbnail',
        preview_blob,
        content_type=content_type,
        cache_control=cache_control,
        content_length=props.get('size'),
    )


def _active_preview_job_for_file(user_id: str, filename: str) -> Optional[str]:
    """Called on every proxy_preview cache-miss (i.e. every first view of a
    RAW/CR3 or other backend-preview-required file) -- a hot, user-facing read
    path. media_preview jobs are partitioned by userId (see
    _job_partition_key), so this is a scoped partition query instead of the
    (213k+ row and growing) fleet-wide 'jobs'-partition scan this used to
    share with _has_active_clustering_job."""
    if jobs_table_client is None:
        return None
    try:
        rows = list(jobs_table_client.query_entities(
            f"PartitionKey eq '{_escape_odata(user_id)}' and (status eq 'queued' or status eq 'running')"
        ))
    except Exception:
        return None
    for row in rows:
        if str(row.get('jobType') or '') != PREVIEW_JOB_TYPE:
            continue
        if str(row.get('filename') or '') != filename:
            continue
        if str(row.get('status') or '').lower() in {'queued', 'running'}:
            return str(row.get('jobId') or '')
    return None


def _enqueue_preview_generation_job(user_id: str, filename: str) -> Dict[str, str]:
    if is_video_file(filename):
        return {'status': 'skipped', 'reason': 'video_browser_only'}
    if filename.startswith('rawbench-'):
        entity = _get_metadata_entity(user_id, filename)
        if not entity or entity.get('processingIsolated') is True:
            return {'status': 'skipped', 'reason': 'upload_only_benchmark'}
    existing_job_id = _active_preview_job_for_file(user_id, filename)
    if existing_job_id:
        return {'status': 'already_queued', 'jobId': existing_job_id}
    if clustering_queue_client is None:
        return {'status': 'unavailable', 'jobId': ''}
    job_id = f'preview:{user_id}:{uuid.uuid4().hex}'
    payload = {
        'jobId': job_id,
        'correlationId': job_id,
        'user_id': user_id,
        'type': PREVIEW_JOB_TYPE,
        'filename': filename,
    }
    try:
        clustering_queue_client.send_message(json.dumps(payload, separators=(',', ':')))
        _upsert_job_status(job_id, user_id, PREVIEW_JOB_TYPE, 'queued', filename=filename)
        _update_metadata_entity_fields(user_id, filename, {'preview_status': 'queued'})
        return {'status': 'queued', 'jobId': job_id}
    except Exception:
        app.logger.exception('Failed to enqueue preview generation for %s', filename)
        return {'status': 'failed', 'jobId': job_id}


def _preview_failure_payload(filename: str) -> dict:
    """Build a structured, user-facing explanation for why a preview could not be made."""
    ext = filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''
    if ext in {'heic', 'heif', 'hif'}:
        reason = 'heic_decode_failed'
        detail = ('This HEIC/HEIF image could not be converted into a viewable preview. '
                  'It may be damaged or use an unsupported variant.')
    elif ext == 'jxl':
        reason = 'jxl_decode_failed'
        detail = ('This JPEG XL image could not be converted into a viewable preview. '
                  'It may be damaged or use an unsupported variant.')
    elif ext in RAW_EXTENSIONS_RAWPY or ext in RAW_EXTENSIONS_CINEMA:
        reason = 'raw_decode_failed'
        detail = (f'This .{ext.upper()} file is a RAW format with no usable embedded preview, and it '
                  'could not be decoded on the server, so a preview could not be generated.')
    else:
        reason = 'preview_failed'
        detail = 'This image could not be converted into a viewable preview.'
    return {
        'error': 'Preview not available',
        'reason': reason,
        'detail': detail,
        'canDownloadOriginal': True,
    }


PHOTO_ACCESS_KINDS = {'thumbnail', 'image', 'preview'}


def _is_supported_photo_access_kind(kind: str) -> bool:
    return kind in PHOTO_ACCESS_KINDS


def _photo_access_container(kind: str) -> Optional[str]:
    if kind == 'image':
        return BLOB_IMAGE_CONTAINER
    if kind in ('thumbnail', 'preview'):
        # Preview blobs live in the same container as thumbnails, under a
        # preview/{blob}.jpg key -- see _preview_cache_blob_name.
        return BLOB_THUMBNAIL_CONTAINER
    return None


def _thumbnail_access_response(safe_name: str, metadata: Optional[Dict]) -> Optional[Dict]:
    """Route to preview/proxy when no real thumbnail blob exists yet.

    Decided from metadata already in hand (thumbnail_status) rather than a blob
    HEAD per file — the HEAD round-trips were the bulk of the cost of the
    access endpoints on large grids.
    """
    if str((metadata or {}).get('thumbnail_status') or '').strip().lower() == 'done':
        return None
    return {
        'url': make_proxy_url(safe_name, 'thumbnail'),
        'expiresAt': '',
        'filename': safe_name,
        'kind': 'thumbnail',
    }


def _preview_access_response(safe_name: str, metadata: Optional[Dict]) -> Optional[Dict]:
    """Route to the proxy (which caches + enqueues generation on a miss) when
    no real preview blob exists yet, same shape as _thumbnail_access_response.

    Every photo view used to always proxy through proxy_preview for RAW/HEIC
    only; now that preview is the default lightbox image for every photo,
    minting a real SAS whenever one's ready (like thumbnail already does)
    matters a lot more -- otherwise every single photo view round-trips
    through the Flask app instead of hitting blob storage directly.
    """
    if str((metadata or {}).get('preview_status') or '').strip().lower() == 'done':
        return None
    return {
        'url': _preview_proxy_url(safe_name),
        'expiresAt': '',
        'filename': safe_name,
        'kind': 'preview',
    }


def _access_url_response(url: str, expires_at: str, filename: str, kind: str) -> Dict:
    return {
        'url': url,
        'expiresAt': expires_at,
        'filename': filename,
        'kind': kind,
    }


 
# Helper to return backend proxy URLs instead of SAS URLs when using managed identity
def make_proxy_url(filename: str, kind: str = 'thumbnail') -> str:
    """Return a backend proxy URL instead of a SAS URL."""
    return f'/api/photos/{kind}/{_urlquote(filename, safe="")}'


# ---------------------------------------------------------------------------
# Direct-to-blob media URLs (MEDIA_URL_MODE='sas').
#
# Streaming media bytes through this container dominated its compute bill, so
# in 'sas' mode the browser gets read SAS URLs pointing straight at blob
# storage. Two properties keep this cheap:
#   - the user-delegation key is minted once per UTC day and cached (in-process
#     plus a shared row in the metadata table so every worker/replica signs
#     with the SAME key), instead of one key round-trip per URL;
#   - SAS start/expiry are day-aligned, so a given blob's URL is byte-identical
#     across requests all day and the browser HTTP cache keeps working.
# The window is [day start - 15min, day start + 48h]: a URL minted just before
# midnight is still valid for a full day after.
# ---------------------------------------------------------------------------

_MEDIA_DELEGATION_KEY_PARTITION = '__system__'
_delegation_key_lock = threading.Lock()
_delegation_key_cached: Optional[Tuple[datetime, 'UserDelegationKey', datetime, datetime]] = None
# After a mint failure (e.g. Azurite has no user-delegation keys), fall back to
# proxy URLs without re-attempting SAS on every single URL for a while.
_media_sas_retry_after = 0.0


def _delegation_key_to_row(key: 'UserDelegationKey') -> Dict[str, str]:
    return {
        'signed_oid': key.signed_oid,
        'signed_tid': key.signed_tid,
        'signed_start': key.signed_start,
        'signed_expiry': key.signed_expiry,
        'signed_service': key.signed_service,
        'signed_version': key.signed_version,
        'value': key.value,
    }


def _delegation_key_from_row(entity: Dict) -> 'UserDelegationKey':
    key = UserDelegationKey()
    for field in ('signed_oid', 'signed_tid', 'signed_start', 'signed_expiry',
                  'signed_service', 'signed_version', 'value'):
        setattr(key, field, entity[field])
    return key


def _stable_delegation_key() -> Tuple['UserDelegationKey', datetime, datetime]:
    """Return (key, starts_on, expires_on) for the current UTC day, cached."""
    global _delegation_key_cached
    if blob_service_client is None:
        raise RuntimeError('Blob storage is not configured')
    now = datetime.now(timezone.utc)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    cached = _delegation_key_cached
    if cached and cached[0] == day_start:
        return cached[1], cached[2], cached[3]
    with _delegation_key_lock:
        cached = _delegation_key_cached
        if cached and cached[0] == day_start:
            return cached[1], cached[2], cached[3]
        starts_on = day_start - timedelta(minutes=15)
        expires_on = day_start + timedelta(hours=48)
        row_key = f"media_delegation_key_{day_start.strftime('%Y%m%d')}"
        key = None
        if metadata_table_client is not None:
            try:
                entity = metadata_table_client.get_entity(_MEDIA_DELEGATION_KEY_PARTITION, row_key)
                key = _delegation_key_from_row(entity)
            except Exception:
                key = None
        if key is None:
            key = blob_service_client.get_user_delegation_key(starts_on, expires_on)
            if metadata_table_client is not None:
                try:
                    metadata_table_client.create_entity({
                        'PartitionKey': _MEDIA_DELEGATION_KEY_PARTITION,
                        'RowKey': row_key,
                        **_delegation_key_to_row(key),
                    })
                except ResourceExistsError:
                    # Another replica won the race; sign with its key so URLs
                    # stay identical cluster-wide.
                    try:
                        entity = metadata_table_client.get_entity(_MEDIA_DELEGATION_KEY_PARTITION, row_key)
                        key = _delegation_key_from_row(entity)
                    except Exception:
                        pass
                except Exception:
                    app.logger.warning('Could not persist shared media delegation key', exc_info=True)
        _delegation_key_cached = (day_start, key, starts_on, expires_on)
        return key, starts_on, expires_on


def _download_content_disposition(original_filename: str, *, attachment: bool = False) -> str:
    """Build an 'inline' Content-Disposition that carries the ORIGINAL filename.

    Anonymized blobs are named with an opaque UUID, so a direct 'Save As' would
    otherwise suggest the UUID (bad UX and it leaks the internal name). 'inline'
    keeps <img> display working while giving the real filename to an explicit
    download. Emits both a plain-ASCII filename and an RFC 5987 filename* so
    non-ASCII names survive. ``attachment=True`` makes the browser save the file
    instead of displaying it (the explicit Download action).
    """
    safe = re.sub(r'[\r\n"\\]', '_', str(original_filename or '')).strip() or 'photo'
    ascii_fallback = safe.encode('ascii', 'ignore').decode('ascii') or 'photo'
    disposition = 'attachment' if attachment else 'inline'
    return f"{disposition}; filename=\"{ascii_fallback}\"; filename*=UTF-8''{_urlquote(safe, safe='')}"


def _create_stable_read_sas_url(
    container_name: str,
    filename: str,
    *,
    download_filename: Optional[str] = None,
    attachment: bool = False,
    content_type: Optional[str] = None,
) -> Tuple[str, str]:
    """Read-only SAS with day-aligned validity, deterministic for the whole day.

    When ``download_filename`` is given, the SAS carries a Content-Disposition
    response override (``rscd``) so a direct download of an anonymized blob
    restores the original filename instead of exposing the UUID.

    ``content_type``, when given, overrides (``rsct``) whatever Content-Type is
    actually stored on the blob. These URLs point straight at blob storage (a
    different origin than the app), so a browser that navigates to one would
    otherwise render the blob's *stored* Content-Type -- which, for direct-to-
    blob uploads, the uploading client set itself and isn't re-validated
    server-side. Callers that know what they're serving (an image, a
    server-generated JPEG thumbnail, ...) should always pass this rather than
    trust the stored value.
    """
    if not account_name:
        raise RuntimeError('Storage account name is not configured')
    key, starts_on, expires_on = _stable_delegation_key()
    extra_sas_kwargs = {}
    if download_filename:
        extra_sas_kwargs['content_disposition'] = _download_content_disposition(download_filename, attachment=attachment)
    if content_type:
        extra_sas_kwargs['content_type'] = content_type
    sas = generate_blob_sas(
        account_name=account_name,
        container_name=container_name,
        blob_name=filename,
        user_delegation_key=key,
        permission=BlobSasPermissions(read=True),
        start=starts_on,
        expiry=expires_on,
        **extra_sas_kwargs,
    )
    blob_client = blob_service_client.get_blob_client(container=container_name, blob=filename)
    return f'{blob_client.url}?{sas}', expires_on.isoformat()


def _stable_container_read_sas(container_name: str, *, ttl_seconds: Optional[int] = None) -> Tuple[str, str, str]:
    """One read-only SAS scoped to the whole container -- day-aligned and
    deterministic like _create_stable_read_sas_url above, but signed ONCE per
    call instead of once per blob. Returns (base_url, sas_query_string,
    expires_at_iso); the caller builds each blob's URL as
    f'{base_url}/{quote(blob_name)}?{sas}'.

    generate_container_sas is a pure local HMAC computation against the
    already-cached user-delegation-key (see _stable_delegation_key), so this
    costs the same as signing one blob URL -- the saving comes from
    library_export_manifest_page calling it once per page instead of once per
    row, which is what actually matters at up to ~500k files per library.

    ttl_seconds, when given, mints a SAS valid only for that short window from
    now instead of the day-long default -- still a pure local HMAC against the
    same cached delegation key (no extra Azure call), just a shorter expiry
    baked into the signature. Used for the browser's media token (see
    MEDIA_TOKEN_SAS_TTL_SECONDS) so a token an idle tab cached stops working
    once the backend naturally scales to zero on inactivity, without needing
    to revoke anything -- revoking a user-delegation key kills every
    outstanding SAS for the whole storage account at once, not just one
    session's. Library export deliberately omits this (its SAS has to outlive
    a potentially long-running, resumable, many-hundred-thousand-file
    download), so this is opt-in per caller, not a change to the default.
    """
    if not account_name:
        raise RuntimeError('Storage account name is not configured')
    key, key_starts_on, key_expires_on = _stable_delegation_key()
    if ttl_seconds is not None:
        now = datetime.now(timezone.utc)
        starts_on = max(key_starts_on, now - timedelta(minutes=5))  # clock-skew buffer
        expires_on = min(key_expires_on, now + timedelta(seconds=ttl_seconds))
    else:
        starts_on, expires_on = key_starts_on, key_expires_on
    sas = generate_container_sas(
        account_name=account_name,
        container_name=container_name,
        user_delegation_key=key,
        permission=ContainerSasPermissions(read=True),
        start=starts_on,
        expiry=expires_on,
    )
    container_client = blob_service_client.get_container_client(container_name)
    return container_client.url, sas, expires_on.isoformat()


_MEDIA_KIND_CONTAINERS = {
    'thumbnail': lambda: BLOB_THUMBNAIL_CONTAINER,
    'image': lambda: BLOB_IMAGE_CONTAINER,
    'cover': lambda: BLOB_COVER_CONTAINER,
}


def make_media_url(filename: str, kind: str = 'thumbnail', blob_name: Optional[str] = None) -> str:
    """Best URL for the browser to fetch a media blob: direct SAS, else proxy.

    ``filename`` is always the original (user-facing) name; the proxy route keys
    off it and resolves the physical blob internally. ``blob_name`` is the physical
    blob (the anonymous UUID for anonymized photos) and is used only when minting a
    direct SAS URL, which points at storage and therefore must name the real blob.
    """
    global _media_sas_retry_after
    if MEDIA_URL_MODE == 'sas' and blob_service_client is not None and account_name:
        container_getter = _MEDIA_KIND_CONTAINERS.get(kind)
        if container_getter and time.monotonic() >= _media_sas_retry_after:
            try:
                # Only full images are "saved"/downloaded by users; give those the
                # original filename via the SAS Content-Disposition override so an
                # anonymized (UUID) blob doesn't surface its UUID on Save As.
                download_filename = filename if kind == 'image' else None
                url, _ = _create_stable_read_sas_url(
                    container_getter(),
                    blob_name or filename,
                    download_filename=download_filename,
                    content_type=_forced_media_content_type(kind, filename),
                )
                return url
            except Exception as exc:
                _media_sas_retry_after = time.monotonic() + 300
                app.logger.warning('SAS media URL minting failed; serving proxy URLs for 5 minutes: %s', exc)
    return make_proxy_url(filename, kind)


def _delete_person_cluster(user_id: str, person_id: str, *, rebuild_metadata: bool = True,
                          _shards: bool = True) -> Dict:
    if person_table_client is None:
        return {'deleted': False, 'facesUpdated': 0, 'filenames': []}
    try:
        person = person_table_client.get_entity(partition_key=user_id, row_key=person_id)
    except Exception:
        return {'deleted': False, 'facesUpdated': 0, 'filenames': []}
    if _shards:
        # A grouped person is one person: its overflow rows go with it.
        # From the 20 s scan cache, not a fresh query: a bulk delete runs this once per selected person.
        shard_ids = sorted(sid for sid, root in _person_group_roots(user_id).items() if root == person_id)
        if shard_ids:
            result = _delete_person_cluster(user_id, person_id, rebuild_metadata=False, _shards=False)
            names = set(result['filenames'])
            updated = int(result['facesUpdated'])
            for shard_id in shard_ids:
                shard = _delete_person_cluster(user_id, shard_id, rebuild_metadata=False, _shards=False)
                names.update(shard['filenames'])
                updated += int(shard['facesUpdated'])
            if rebuild_metadata:
                _rebuild_metadata_faces_for_filenames(user_id, names)
            return {'deleted': result['deleted'], 'facesUpdated': updated, 'filenames': sorted(names)}
    try:
        face_ids = json.loads(person.get('faceIds', '[]') or '[]')
    except Exception:
        face_ids = []

    def _release_face(face_id):
        """Returns the face's filename (or '') when the face was released."""
        try:
            face = face_table_client.get_entity(partition_key=user_id, row_key=face_id)
            filename = face.get('filename')
            if face.get('personId') == person_id:
                face.pop('personId', None)
            face.pop('confirmedByUser', None)
            # Deleting a cluster is explicit user intent to stop tracking these
            # faces. Without marking them rejected, they're simply "unclustered"
            # and the next upload's auto-cluster pass (or a manual recluster)
            # regroups them by embedding similarity -- silently resurrecting the
            # deleted cluster under a new personId. Reuse the existing
            # rejected/reviewStatus mechanism (already respected by
            # _face_is_clusterable) so released faces stay out of clustering
            # for good, same as a manually-rejected face.
            face.pop('suspiciousReason', None)
            face['reviewStatus'] = 'rejected'
            face['rejected'] = True
            face['rejectedReason'] = 'person_cluster_deleted'
            face['rejectedAt'] = datetime.now(timezone.utc).isoformat()
            # upsert_entity defaults to MERGE mode, which only writes fields
            # present in the payload -- popping a key above only affects this
            # local dict, not the stored row. REPLACE actually clears the
            # popped fields server-side since `face` is the full entity we
            # just fetched, not a partial payload.
            face_table_client.upsert_entity(face, mode=UpdateMode.REPLACE)
            return str(filename or '') or True
        except Exception:
            return None

    filenames = set()
    faces_updated = 0
    # One round trip per face used to run strictly one after another; clusters hold up to thousands.
    for outcome in _io_pool_map(_release_face, face_ids, workers=12):
        if outcome is None:
            continue
        faces_updated += 1
        if isinstance(outcome, str) and outcome:
            filenames.add(outcome)
    try:
        person_table_client.delete_entity(partition_key=user_id, row_key=person_id)
        _io_pool_map(lambda fid: _remove_person_member(person_id, fid), face_ids, workers=12)
    except Exception:
        pass
    # The person row is gone, so _resync_person_rule_albums's not-found
    # branch drains (rather than leaves stale) any live album that was
    # following it -- otherwise nothing would ever touch person_id again to
    # clear its membership.
    _resync_person_rule_albums(user_id, person_id)
    if rebuild_metadata:
        _rebuild_metadata_faces_for_filenames(user_id, filenames)
    return {'deleted': True, 'facesUpdated': faces_updated, 'filenames': sorted(filenames)}


def _merge_persons_core(
    user_id: str, person_id: str, merge_ids: List, *, face_summary: Optional[Dict[str, Dict]] = None,
) -> Optional[Dict]:
    """Reassign faces from ``merge_ids`` into ``person_id`` and delete the source
    person rows. Returns ``{'mergeId': ...}``, or ``None`` if the base person
    doesn't exist.

    This is the data-mutation half of a merge only; callers own triggering
    identity propagation afterwards (the single-merge route does one propagate
    job immediately, the batch route coalesces one job across the whole batch)
    since that's the part worth doing once instead of once per pair.
    """
    try:
        base = person_table_client.get_entity(partition_key=user_id, row_key=person_id)
    except Exception:
        return None

    base_snapshot = dict(base)
    face_map = {}
    try:
        base_face_ids = set(json.loads(base.get('faceIds', '[]')))
    except Exception:
        base_face_ids = set()

    # Capture restore snapshots and persist an undo record BEFORE any destructive
    # change. merge_persons reassigns faces and deletes the merged person rows
    # in-place; if the worker is killed mid-merge (e.g. an OOM kill) after a
    # delete, a named cluster would be gone with no undo record to restore it.
    # Writing base + merged snapshots up front guarantees undo_merge can always
    # bring the original people (and their names) back; the record is finalised
    # with the real faceMap once reassignment completes.
    merge_id = str(uuid.uuid4())
    merged_snapshots = []
    for mid in merge_ids:
        try:
            merged_snapshots.append(dict(person_table_client.get_entity(partition_key=user_id, row_key=mid)))
        except Exception:
            continue

    if _merge_needs_group_mode(user_id, [base_snapshot, *merged_snapshots]):
        return _merge_persons_group(user_id, person_id, merge_ids, base_snapshot, merged_snapshots)

    merge_payload_blob_name = f'{user_id}/{merge_id}.json'

    def _write_merge_record(final_face_map, final_target_name):
        merged_names = [s['name'] for s in merged_snapshots if isinstance(s, dict) and s.get('name')]
        payload_json = json.dumps({
            'base': base_snapshot,
            'merged': merged_snapshots,
            'faceMap': final_face_map,
        })
        try:
            # Base+merged person snapshots can run large enough to threaten
            # Table Storage's 64KB-per-property/1MB-per-entity caps -- store
            # the payload in Blob Storage and keep only a reference on the row
            # (called twice per merge -- safety-net then final -- overwriting
            # the same blob each time is fine, it's keyed by merge_id).
            upload_file_to_blob(
                BLOB_MERGE_PAYLOADS_CONTAINER, merge_payload_blob_name,
                payload_json.encode('utf-8'), 'application/json',
            )
            merge_table_client.upsert_entity({
                'PartitionKey': user_id,
                'RowKey': merge_id,
                'targetPersonId': person_id,
                'mergedIds': json.dumps(merge_ids),
                'targetName': final_target_name or '',
                'mergedNames': json.dumps(merged_names),
                'payloadBlobName': merge_payload_blob_name,
                'createdAt': datetime.now(timezone.utc).isoformat(),
            })
        except Exception:
            pass

    # Safety-net write before the destructive phase (faceMap filled in later).
    _write_merge_record({}, str(base_snapshot.get('name') or ''))

    # Collect every reassignment first, then flush the face writes in transactional
    # batches (all faces share the user's partition) rather than one round-trip per
    # face. Two things dominated the old per-face loop and are removed here:
    #   * unlinking faces from the source clusters via _remove_face_from_person,
    #     which recomputed each shrinking source's representative embedding once per
    #     face — O(faces^2) work on clusters that are deleted moments later;
    #   * a synchronous upsert per face.
    merge_id_set = set(str(mid) for mid in merge_ids)
    face_updates: Dict[str, Dict] = {}
    external_removals: List[Tuple[str, str]] = []

    owner_face_ids_by_person: Dict[str, set] = {}
    face_snapshot: Dict[str, Dict] = {}
    if face_table_client is not None:
        # The shared cached face summary (one scan per cache window, however many merges run --
        # a 50-pair batch used to do 50 full-table scans) supplies who owns which face. Only
        # RowKey/personId are read here; each face is re-read fresh below before it is changed.
        # A caller merging several pairs passes one snapshot: each merge's own face writes
        # invalidate the shared cache, so without it every pair would rescan the table.
        face_snapshot = face_summary if face_summary is not None else _load_user_face_summary_by_id(user_id)
        for fid, face_row in face_snapshot.items():
            owner = str(face_row.get('personId') or '')
            if fid and owner in merge_id_set:
                owner_face_ids_by_person.setdefault(owner, set()).add(fid)

    # Captured per source person before its row is deleted below, so the old
    # (mid, faceId) membership rows can be cleared once the merge actually
    # commits -- not just the faces that ended up in face_updates, since a
    # face already rejected/unmatched by the loop below is still leaving mid.
    mid_face_ids_before_delete: Dict[str, List[str]] = {}
    for mid in merge_ids:
        try:
            merged = person_table_client.get_entity(partition_key=user_id, row_key=mid)
        except Exception:
            continue
        try:
            merged_face_ids = json.loads(merged.get('faceIds', '[]'))
        except Exception:
            merged_face_ids = []
        # Merge must include every currently-owned face. If memberships were
        # stale, relying only on merged.faceIds can miss faces and let a later
        # recluster resurrect pre-merge clusters.
        merged_face_ids = list(dict.fromkeys([
            *[str(fid) for fid in merged_face_ids if fid],
            *sorted(owner_face_ids_by_person.get(str(mid), set())),
        ]))
        mid_face_ids_before_delete[str(mid)] = merged_face_ids

    # Fresh read of every face being moved, fanned out (this was one sequential round trip per face).
    def _read_face(fid: str):
        try:
            return fid, face_table_client.get_entity(partition_key=user_id, row_key=fid)
        except Exception:
            return fid, None

    ordered_fids = list(dict.fromkeys(str(f) for ids in mid_face_ids_before_delete.values() for f in ids))
    fresh_faces = dict(_io_pool_map(_read_face, ordered_fids, workers=16))
    for mid in merge_ids:
        for fid in mid_face_ids_before_delete.get(str(mid), []):
            fid = str(fid)
            if fid in face_updates:
                continue
            face_ent = fresh_faces.get(fid)
            if face_ent is None:
                continue
            if _face_is_rejected(face_ent):
                continue
            current_owner = str(face_ent.get('personId') or '')
            face_map[fid] = mid
            base_face_ids.add(fid)
            # Only unlink faces that belong to some *other* person outside this
            # merge. The source clusters (merge_id_set) are deleted wholesale below,
            # so stripping faces off them individually is wasted work.
            if current_owner and current_owner != person_id and current_owner not in merge_id_set:
                external_removals.append((current_owner, fid))
            face_ent['personId'] = person_id
            face_ent['confirmedByUser'] = True
            face_ent['reviewStatus'] = 'confirmed'
            face_ent['rejected'] = False
            face_ent.pop('suspiciousReason', None)
            face_ent.pop('rejectedReason', None)
            face_ent.pop('rejectedAt', None)
            try:
                existing_confidence = float(face_ent.get('confidence', 0.0) or 0.0)
            except Exception:
                existing_confidence = 0.0
            face_ent['confidence'] = max(existing_confidence, 1.0)
            face_updates[fid] = face_ent

    for owner_id, fid in external_removals:
        _remove_face_from_person(user_id, owner_id, fid)

    _batch_upsert_entities(face_table_client, list(face_updates.values()))
    _io_pool_map(lambda fid: _add_person_member(user_id, person_id, fid), list(face_updates), workers=16)

    for mid in merge_ids:
        try:
            person_table_client.delete_entity(partition_key=user_id, row_key=mid)
        except Exception:
            continue
        _io_pool_map(lambda fid, _m=str(mid): _remove_person_member(_m, fid),
                     mid_face_ids_before_delete.get(str(mid), []), workers=16)

    base_name = str(base.get('name') or '').strip()
    if _is_unnamed_name(base_name):
        best_name = ''
        best_count = -1
        for merged in merged_snapshots:
            merged_name = str(merged.get('name') or '').strip()
            if not merged_name or _is_unnamed_name(merged_name):
                continue
            try:
                merged_faces = json.loads(merged.get('faceIds', '[]'))
            except Exception:
                merged_faces = []
            merged_count = len(merged_faces)
            if merged_count > best_count:
                best_count = merged_count
                best_name = merged_name
        if best_name:
            _update_person_entity(user_id, person_id, {'name': best_name})

    _update_person_entity(user_id, person_id, {
        'faceIds': json.dumps(list(base_face_ids)),
    })
    _update_person_rep_embedding(user_id, person_id)
    _rebuild_metadata_faces_for_filenames(
        user_id,
        _filenames_for_face_ids(user_id, list(base_face_ids), summary={**face_snapshot, **face_updates}),
    )

    # Finalise the restore record written before the destructive phase: same
    # RowKey (merge_id), now carrying the real faceMap so undo can revert face
    # ownership exactly, and the base's possibly-adopted name.
    try:
        final_base = person_table_client.get_entity(partition_key=user_id, row_key=person_id)
        final_target_name = str(final_base.get('name') or '')
    except Exception:
        final_target_name = str(base_snapshot.get('name') or '')
    _write_merge_record(face_map, final_target_name)

    # One hook covers both merge directions: person_id is always the
    # survivor regardless of which side the caller named "target", and the
    # face-reassignment loop above has already moved every merged-in face
    # onto person_id by this point, so the resync below reflects the
    # combined set either way (see the plan's §4.1 for the full reasoning).
    # merge_ids were already deleted above, so this drains (rather than
    # redirects) any live album that was following a merged-away person --
    # the survivor's own live album, if it has one, picks up the combined
    # faces via the resync call right after. Two people each having their
    # own live album is not collapsed into one; the merged-away one just
    # goes empty.
    _resync_person_rule_albums_for_many(user_id, [str(m) for m in merge_ids])
    _resync_person_rule_albums(user_id, person_id)

    return {'mergeId': merge_id}


def _person_is_named(user_id: str, person_id: str) -> bool:
    try:
        person = person_table_client.get_entity(partition_key=user_id, row_key=person_id)
    except Exception:
        return False
    return bool(str(person.get('name') or '').strip()) and not _is_unnamed_name(str(person.get('name') or ''))


# Sane upper bound on how many merge pairs one bulk-approve request can carry —
# each pair does a full per-user face-table query, so an unbounded batch is a
# single request doing unbounded work.
PEOPLE_MERGE_BATCH_MAX = 50


def _mark_face_not_a_face(user_id: str, person_id: str, face_id: str) -> Dict:
    person_id = _group_row_for_face(user_id, person_id, face_id)
    try:
        person = person_table_client.get_entity(partition_key=user_id, row_key=person_id)
    except Exception:
        return {'success': False, 'error': 'person not found', 'status': 404}
    try:
        face = face_table_client.get_entity(partition_key=user_id, row_key=face_id)
    except Exception:
        return {'success': False, 'error': 'face not found', 'status': 404}
    if str(face.get('personId') or '') != person_id:
        return {'success': False, 'error': 'face not in person', 'status': 400}

    try:
        face_ids = json.loads(person.get('faceIds', '[]') or '[]')
    except Exception:
        face_ids = []
    if face_id not in face_ids:
        return {'success': False, 'error': 'face not in person', 'status': 400}

    filename = str(face.get('filename') or '')
    next_face_ids = [fid for fid in face_ids if fid != face_id]
    face['reviewStatus'] = 'rejected'
    face['rejected'] = True
    face['rejectedReason'] = 'not_a_face'
    face['rejectedAt'] = datetime.now(timezone.utc).isoformat()
    face.pop('personId', None)
    face.pop('confirmedByUser', None)
    face_table_client.upsert_entity(face)

    person_deleted = False
    if next_face_ids:
        person['faceIds'] = json.dumps(next_face_ids)
        person_table_client.upsert_entity(person)
        _update_person_rep_embedding(user_id, person_id)
    else:
        person_table_client.delete_entity(partition_key=user_id, row_key=person_id)
        person_deleted = True
    _remove_person_member(person_id, face_id)
    # This mutates person.faceIds directly rather than going through
    # _remove_face_from_person/_add_face_to_person, so it needs its own hook.
    _resync_person_rule_albums(user_id, person_id)

    if filename:
        _rebuild_metadata_faces_for_filename(user_id, filename)

    return {
        'success': True,
        'personId': person_id,
        'faceId': face_id,
        'filename': filename,
        'personDeleted': person_deleted,
    }


def _delete_faces_bulk(user_id: str, face_ids: List[str]) -> Dict:
    """Reject a batch of faces in one pass.

    Mirrors _mark_face_not_a_face for each face but batches the per-person
    faceIds update, representative-embedding refresh, empty-person cleanup and
    metadata rebuild so a bulk delete costs one rebuild pass instead of one per
    face.
    """
    if face_table_client is None or person_table_client is None:
        return {'deleted': [], 'errors': [], 'deletedPersonIds': [], 'status': 503}

    deleted: List[str] = []
    errors: List[Dict] = []
    affected_filenames = set()
    # person_id -> set(faceId) removed from that person in this batch
    person_face_removals: Dict[str, set] = {}
    now = datetime.now(timezone.utc).isoformat()

    seen = set()
    for raw_face_id in face_ids:
        face_id = str(raw_face_id or '').strip()
        if not face_id or face_id in seen:
            continue
        seen.add(face_id)
        try:
            face = face_table_client.get_entity(partition_key=user_id, row_key=face_id)
        except Exception:
            errors.append({'faceId': face_id, 'error': 'face not found'})
            continue
        person_id = str(face.get('personId') or '')
        filename = str(face.get('filename') or '')
        face['reviewStatus'] = 'rejected'
        face['rejected'] = True
        face['rejectedReason'] = 'not_a_face'
        face['rejectedAt'] = now
        face.pop('personId', None)
        face.pop('confirmedByUser', None)
        try:
            face_table_client.upsert_entity(face)
        except Exception as exc:
            app.logger.warning('Face reject upsert failed for %s: %s', face_id, exc)
            errors.append({'faceId': face_id, 'error': 'update failed'})
            continue
        deleted.append(face_id)
        if filename:
            affected_filenames.add(filename)
        if person_id:
            person_face_removals.setdefault(person_id, set()).add(face_id)

    deleted_person_ids: List[str] = []
    for person_id, removed in person_face_removals.items():
        try:
            person = person_table_client.get_entity(partition_key=user_id, row_key=person_id)
        except Exception:
            continue
        try:
            existing = json.loads(person.get('faceIds', '[]') or '[]')
        except Exception:
            existing = []
        next_face_ids = [fid for fid in existing if fid not in removed]
        if next_face_ids:
            person['faceIds'] = json.dumps(next_face_ids)
            try:
                person_table_client.upsert_entity(person)
                _update_person_rep_embedding(user_id, person_id)
            except Exception:
                pass
        else:
            try:
                person_table_client.delete_entity(partition_key=user_id, row_key=person_id)
                deleted_person_ids.append(person_id)
            except Exception:
                pass

    # Mirrors _mark_face_not_a_face per the module comment above; same reason
    # it needs its own hook -- person.faceIds is mutated directly here, not
    # through _remove_face_from_person.
    _resync_person_rule_albums_for_many(user_id, person_face_removals.keys())

    if affected_filenames:
        _rebuild_metadata_faces_for_filenames(user_id, affected_filenames)

    return {
        'deleted': deleted,
        'errors': errors,
        'deletedPersonIds': deleted_person_ids,
    }


def _split_face_into_new_person(user_id: str, person_id: str, face_id: str) -> Dict:
    if person_table_client is None or face_table_client is None:
        return {'success': False, 'error': 'People features not configured', 'status': 503}
    person_id = _group_row_for_face(user_id, person_id, face_id)
    try:
        person = person_table_client.get_entity(partition_key=user_id, row_key=person_id)
    except Exception:
        return {'success': False, 'error': 'person not found', 'status': 404}
    try:
        face = face_table_client.get_entity(partition_key=user_id, row_key=face_id)
    except Exception:
        return {'success': False, 'error': 'face not found', 'status': 404}
    if str(face.get('personId') or '') != person_id:
        return {'success': False, 'error': 'face not in person', 'status': 400}

    try:
        face_ids = json.loads(person.get('faceIds', '[]') or '[]')
    except Exception:
        face_ids = []
    if face_id not in face_ids:
        return {'success': False, 'error': 'face not in person', 'status': 400}

    # Keep the removed face visible by promoting it into a fresh singleton person.
    allocator = _make_unnamed_person_name_allocator(user_id)
    new_person_name = allocator()
    embedding = _face_embedding_from_entity(face)
    new_person_id = _create_person_entity(user_id, [face_id], embedding, name=new_person_name)
    if not new_person_id:
        return {'success': False, 'error': 'failed to create person', 'status': 500}

    face['personId'] = new_person_id
    face['confirmedByUser'] = True
    face['reviewStatus'] = 'confirmed'
    face['rejected'] = False
    face.pop('suspiciousReason', None)
    face.pop('rejectedReason', None)
    face.pop('rejectedAt', None)
    try:
        confidence = float(face.get('confidence', 0.0) or 0.0)
    except Exception:
        confidence = 0.0
    face['confidence'] = max(confidence, 1.0)
    try:
        face_table_client.upsert_entity(face)
    except Exception as exc:
        app.logger.exception('Face split upsert failed for %s', face_id)
        try:
            person_table_client.delete_entity(partition_key=user_id, row_key=new_person_id)
        except Exception:
            pass
        return {'success': False, 'error': 'Failed to split face into new person', 'status': 500}

    _remove_face_from_other_people(user_id, face_id, new_person_id)
    _update_person_rep_embedding(user_id, new_person_id)

    filename = str(face.get('filename') or '')
    if filename:
        _rebuild_metadata_faces_for_filename(user_id, filename)

    try:
        person_table_client.get_entity(partition_key=user_id, row_key=person_id)
        old_person_deleted = False
    except Exception:
        old_person_deleted = True

    return {
        'success': True,
        'personId': new_person_id,
        'previousPersonId': person_id,
        'faceId': face_id,
        'name': new_person_name,
        'oldPersonDeleted': old_person_deleted,
    }


#  2026-10-31: raised 20->40 alongside frontend's INIT_BATCH_MAX_SIZE/
# FINALIZE_BATCH_MAX_SIZE (12->24, see AppServicesProvider.tsx) -- finalize's
# sequential per-file loop does real I/O (Table Storage), not CPU-bound work,
# so a bigger batch means a longer-held thread, not GIL contention (see the
# `upload` app's GUNICORN_THREADS comment in resources.bicep for the
# CPU-bound case this doesn't apply to).
MAX_INIT_BATCH_FILES = 40


def _create_blob_sas_url(
    container_name: str,
    filename: str,
    *,
    minutes: int,
    permissions: BlobSasPermissions,
) -> Tuple[str, str]:
    if blob_service_client is None or not container_name:
        raise RuntimeError('Blob storage is not configured')
    if not account_name:
        raise RuntimeError('Storage account name is not configured')
    starts_on = datetime.now(timezone.utc) - timedelta(minutes=5)
    expires_on = datetime.now(timezone.utc) + timedelta(minutes=minutes)
    # Reuse the cached day key when it covers the requested window (it always
    # extends >=24h out, so every standard lifetime fits); only unusually long
    # expiries pay for a dedicated key round-trip.
    try:
        delegation_key, _, key_expires_on = _stable_delegation_key()
        if expires_on > key_expires_on:
            delegation_key = blob_service_client.get_user_delegation_key(starts_on, expires_on)
    except Exception:
        delegation_key = blob_service_client.get_user_delegation_key(starts_on, expires_on)
    sas = generate_blob_sas(
        account_name=account_name,
        container_name=container_name,
        blob_name=filename,
        user_delegation_key=delegation_key,
        permission=permissions,
        start=starts_on,
        expiry=expires_on,
    )
    blob_client = blob_service_client.get_blob_client(container=container_name, blob=filename)
    return f'{blob_client.url}?{sas}', expires_on.isoformat()


def _create_direct_upload_blob_url(filename: str) -> Tuple[str, str]:
    # Write-only: an upload SAS must not be usable to read back arbitrary blobs.
    return _create_blob_sas_url(
        BLOB_IMAGE_CONTAINER,
        filename,
        minutes=DIRECT_UPLOAD_SAS_MINUTES,
        permissions=BlobSasPermissions(write=True, create=True),
    )


def _create_direct_thumbnail_upload_blob_url(filename: str) -> Tuple[str, str]:
    # Write-only: an upload SAS must not be usable to read back arbitrary blobs.
    return _create_blob_sas_url(
        BLOB_THUMBNAIL_CONTAINER,
        filename,
        minutes=DIRECT_UPLOAD_SAS_MINUTES,
        permissions=BlobSasPermissions(write=True, create=True),
    )


def _create_scoped_blob_url(container_name: str, filename: str, *, minutes: int = 15) -> Tuple[str, str]:
    return _create_blob_sas_url(
        container_name,
        filename,
        minutes=minutes,
        permissions=BlobSasPermissions(read=True),
    )


def _queue_ipwork_processing(user_id: str, filename: str, steps: Optional[List[str]] = None, *, use_original: bool = False) -> Dict[str, str]:
    """Send a real queue message so ipworker processes this upload.

    `steps` defaults to every step ipworker owns (IPWORK_STEPS); callers that
    only want a subset re-processed (e.g. the admin backfill endpoint scoped
    to `{"steps": ["ocr"]}`) can pass it explicitly so ipworker doesn't
    silently redo more than was asked.
    """
    if _library_cut_over_to_waves(user_id): return {'status': 'wave_owned'}
    if is_video_file(filename):
        processing_diagnostics.file_event('vision_excluded', user_id, filename, reason='video_browser_only')
        return {'status': 'skipped', 'reason': 'video_browser_only'}
    if filename.startswith('rawbench-'):
        entity = _get_metadata_entity(user_id, filename)
        if not entity or entity.get('processingIsolated') is True:
            return {'status': 'skipped', 'reason': 'upload_only_benchmark'}
    requested_steps = [s for s in (steps if steps is not None else IPWORK_STEPS) if s in IPWORK_STEPS]
    if not requested_steps:
        return {'status': 'skipped', 'reason': 'no_ipwork_steps_requested'}
    job_id = f'ipwork:{user_id}:{uuid.uuid4().hex}'
    if ipwork_queue_client is None:
        app.logger.warning('ipwork queue client is unavailable; job %s was not enqueued', job_id)
        return {'status': 'unavailable', 'jobId': job_id}
    message = {
        'jobId': job_id,
        'correlationId': job_id,
        'user_id': user_id,
        'filename': filename,
        'steps': requested_steps,
    }
    if use_original:
        message['imageSource'] = 'original'
    if processing_diagnostics.current_batch():
        message['uploadBatchId'] = processing_diagnostics.current_batch()
    try:
        ipwork_queue_client.send_message(json.dumps(message, separators=(',', ':')))
    except Exception:
        app.logger.exception('Failed to enqueue ipwork job %s', job_id)
        return {'status': 'failed', 'jobId': job_id}
    _upsert_job_status(job_id, user_id, 'ipwork', 'queued')
    processing_diagnostics.file_event('vision_enqueued', user_id, filename,
        batch_id=processing_diagnostics.current_batch(), role='vision')
    return {'status': 'queued', 'jobId': job_id}


def _queue_upload_processing(user_id: str, final_name: str) -> None:
    if is_video_file(final_name):
        processing_diagnostics.file_event('vision_excluded', user_id, final_name,
            batch_id=processing_diagnostics.current_batch(), reason='video_browser_only')
        return
    _enqueue_processing_steps(user_id, final_name, ['face'])
    if IPWORK_DEFER_UNTIL_UPLOAD_END:
        # The row already records which steps are pending; _release_deferred_ipwork
        # enqueues them once the upload ends, so vision isn't kept awake by a trickle.
        processing_diagnostics.file_event('vision_deferred', user_id, final_name,
            batch_id=processing_diagnostics.current_batch(), role='vision')
        return
    _queue_ipwork_processing(user_id, final_name)


IPWORK_DEFER_UNTIL_UPLOAD_END = os.getenv('IPWORK_DEFER_UNTIL_UPLOAD_END', 'true').lower() == 'true'
# Own setting, deliberately not UPLOAD_ACTIVITY_WINDOW_SECONDS: that value is
# tuned for the clustering worker's incremental-flush tradeoff (batch latency
# vs. re-clustering cost), not for "how long since the last upload byte before
# vision should wake up". Sharing it meant retuning one silently changed the
# other, and a single slow/large file's init-to-finalize gap (no heartbeat
# touches the backend mid-transfer -- bytes go straight to blob via SAS) could
# trip whichever threshold was smaller. Decoupled so each can be tuned for its
# own cost: a short window wakes vision sooner after a real stop but risks an
# extra replica cycle on a slow single file; a long one avoids that at the
# cost of slower pickup after a genuine stop.
IPWORK_RELEASE_IDLE_SECONDS = float(os.getenv('IPWORK_RELEASE_IDLE_SECONDS', '300'))


def _ipwork_release_check_job_id(user_id: str) -> str:
    return f'ipwork-release-check:{user_id}'


def _queue_ipwork_release_check(user_id: str) -> None:
    # One finalize call per uploaded file would otherwise each schedule their own
    # independent self-rescheduling poll chain -- 664 files, 664 redundant chains
    # all converging on the same (idempotent, so harmless) release. Dedupe the
    # same way _run_index_build_job's dedup-idle job does: a deterministic job_id,
    # skip scheduling a second chain while one is already fresh/in flight.
    if _library_cut_over_to_waves(user_id): return
    job_id = _ipwork_release_check_job_id(user_id)
    if _job_row_fresh_active(user_id, job_id):
        return
    if library_ops_queue_client is None:
        return
    _upsert_job_status(job_id, user_id, 'ipwork_release_check', 'queued')
    try:
        library_ops_queue_client.send_message(json.dumps(
            {'type': 'ipwork_release_check', 'userId': user_id, 'jobId': job_id}, separators=(',', ':')),
            visibility_timeout=max(1, int(IPWORK_RELEASE_IDLE_SECONDS)))
    except Exception:
        app.logger.exception('Could not schedule ipwork release check for %s', user_id)
        _upsert_job_status(job_id, user_id, 'ipwork_release_check', 'failed')


def _run_ipwork_release_check_job(user_id: str, job_id: str) -> None:
    """Durable delayed check, independent of the clustering worker's own idle
    timer: survives browser crashes/tab closes/worker restarts the same way
    _run_index_build_job's dedup-idle check does, by re-scheduling itself
    rather than depending on the client to come back."""
    if metadata_table_client is None:
        return
    try:
        activity = metadata_table_client.get_entity('clustering_maintenance', user_id)
    except Exception:
        activity = {}
    last = _parse_iso_date(str(activity.get('lastUploadActivityAt') or ''))
    age = (datetime.now(timezone.utc) - last).total_seconds() if last is not None else None
    if age is not None and age < IPWORK_RELEASE_IDLE_SECONDS:
        _upsert_job_status(job_id, user_id, 'ipwork_release_check', 'running')
        library_ops_queue_client.send_message(json.dumps(
            {'type': 'ipwork_release_check', 'userId': user_id, 'jobId': job_id}, separators=(',', ':')),
            visibility_timeout=max(1, int(IPWORK_RELEASE_IDLE_SECONDS)))
        return
    _upsert_job_status(job_id, user_id, 'ipwork_release_check', 'done')
    enqueue_ipwork_release(user_id, 'upload-quiet')


def _claim_ipwork_release(user_id: str) -> bool:
    """True if this caller should run the release. Many quiet-check messages (one per
    finalized file) and explicit end events can all ask for it; only the first since
    the library's last upload activity wins."""
    if metadata_table_client is None:
        return False
    try:
        row = metadata_table_client.get_entity('clustering_maintenance', user_id)
    except Exception:
        return True  # no activity row to arbitrate on; release is idempotent anyway
    released = _parse_iso_date(str(row.get('ipworkReleasedAt') or ''))
    activity = _parse_iso_date(str(row.get('lastUploadActivityAt') or ''))
    if released is not None and (activity is None or released >= activity):
        return False
    try:
        metadata_table_client.update_entity(
            {'PartitionKey': 'clustering_maintenance', 'RowKey': user_id,
             'ipworkReleasedAt': datetime.now(timezone.utc).isoformat()},
            mode=UpdateMode.MERGE, etag=row.metadata['etag'], match_condition=MatchConditions.IfNotModified)
        return True
    except Exception:
        return False


def _unclaim_ipwork_release(user_id: str) -> None:
    try:
        metadata_table_client.update_entity(
            {'PartitionKey': 'clustering_maintenance', 'RowKey': user_id, 'ipworkReleasedAt': ''},
            mode=UpdateMode.MERGE)
    except Exception:
        worker_logger.warning('Could not clear ipwork release claim for %s', user_id, exc_info=True)


def _release_deferred_ipwork(user_id: str, *, force: bool = False) -> Dict[str, int]:
    """Enqueue vision work for photos whose enqueue was deferred at finalize. Idempotent:
    photos already enqueued carry ipworkEnqueuedAt (see _ipwork_sweep_eligible_steps)."""
    stats = {'photosQueued': 0, 'stepsQueued': 0, 'failed': 0}
    for row in _iter_metadata_rows_for_user(user_id, select=BROWSER_PROCESSING_PENDING_SELECT, purpose='ipwork_release'):
        filename = str(row.get('RowKey') or '').strip()
        if not filename or is_video_file(filename):
            continue
        steps = _ipwork_sweep_eligible_steps(row, ignore_recent_enqueue=force)
        if not steps:
            continue
        result = _queue_ipwork_processing(user_id, filename, steps=steps)
        if result.get('status') != 'queued':
            if result.get('status') in ('failed', 'unavailable'):
                stats['failed'] += 1
            continue
        stats['photosQueued'] += 1
        stats['stepsQueued'] += len(steps)
        try:
            metadata_table_client.update_entity(
                {'PartitionKey': user_id, 'RowKey': filename, 'ipworkEnqueuedAt': datetime.now(timezone.utc).isoformat()},
                mode=UpdateMode.MERGE)
        except Exception:
            worker_logger.warning('Could not mark %s/%s as enqueued for vision', user_id, filename, exc_info=True)
    return stats


def _run_ipwork_release_job(user_id: str, reason: str, force: bool = False) -> None:
    if not force and not _claim_ipwork_release(user_id):
        worker_logger.info('ipwork release skipped user=%s reason=%s (already released since last upload)', user_id, reason)
        return
    try:
        stats = _release_deferred_ipwork(user_id, force=force)
        if stats['failed']:
            raise RuntimeError(f"{stats['failed']} photo(s) could not be enqueued for vision")
    except Exception:
        if not force:
            _unclaim_ipwork_release(user_id)
        raise
    worker_logger.info('ipwork release user=%s reason=%s photos=%d steps=%d',
                       user_id, reason, stats['photosQueued'], stats['stepsQueued'])


def enqueue_ipwork_release(user_id: str, reason: str, force: bool = False) -> str:
    if _library_cut_over_to_waves(user_id): return 'wave_owned'
    if library_ops_queue_client is None:
        return 'unavailable'
    try:
        library_ops_queue_client.send_message(json.dumps(
            {'type': 'ipwork_release', 'userId': user_id, 'reason': reason, 'force': bool(force)}, separators=(',', ':')))
    except Exception:
        app.logger.exception('Failed to enqueue ipwork release for %s', user_id)
        return 'unavailable'
    return 'queued'


def _verify_face_filename_indexes(user_id: str, filenames: List[str]) -> Dict:
    """Force a real partition-scan re-check of specific filenames' lookup
    rows, bypassing the normal "trust what's already complete" shortcut.

    Operator-invoked safety net (Tools > Verify/repair face index): run this
    against filenames you suspect may have a stale or wrongly-empty
    photofacebyfilename row (e.g. a person's photos that should show a face
    but don't). Reports a mismatch wherever the real scan disagrees with
    what the lookup claimed before this call -- those are the ones that
    were actually broken; everything else is confirmed already correct.
    """
    results = []
    mismatches = 0
    errors = 0
    for start in range(0, len(filenames), 32):
        chunk = filenames[start:start + 32]
        before = {name: get_face_ids_for_filename(user_id, name) for name in chunk}
        try:
            reconcile_face_filename_indexes_batch(user_id, chunk, force=True)
        except Exception as exc:
            for name in chunk:
                results.append({'filename': name, 'error': str(exc)})
                errors += 1
            continue
        for name in chunk:
            before_ids = before.get(name)
            after_ids = get_face_ids_for_filename(user_id, name)
            mismatch = sorted(before_ids or []) != sorted(after_ids or [])
            if mismatch:
                mismatches += 1
            results.append({
                'filename': name,
                'beforeFaceIds': before_ids,
                'afterFaceIds': after_ids,
                'mismatch': mismatch,
            })
    return {
        'success': True,
        'checked': len(filenames),
        'mismatches': mismatches,
        'errors': errors,
        'results': results,
    }


def _face_ids_awaiting_person_assignment(user_id: str, filename: str) -> List[str]:
    """Face rows for one photo that don't have a personId yet. metadata's own
    'faces' list never carries the server-assigned Table RowKey (it's built
    from the client-reported payload with the embedding stripped), so this is
    the only way to get face_ids for the incremental matcher below.

    Was an uncached query_entities("PartitionKey eq user and filename eq X")
    -- Table Storage has no secondary index on filename, so that scanned
    every face row the account has EVER stored, on every single
    people_incremental_assign message (same bug class already fixed for
    _store_client_face_entities in storage_utils.py, just never ported to
    this call site). Invisible at small scale, ruinous once the face table
    is large: confirmed live 2026-10-01 on microsvcpoc-dev, clustering
    throughput regressed from ~10k/hr to under 1k/hr as this account's face
    partition grew to 99k+ rows -- this single query was the dominant cost
    of every incremental-assign message.

    Complete filename lookups use fresh point reads for ownership. Legacy,
    missing or dirty lookups use a fresh filename-filtered query instead of
    a potentially stale whole-library cache. Transport failures propagate
    so queue work is retried rather than acknowledged with missing faces.
    """
    if face_table_client is None:
        return []
    filename_face_ids = get_face_ids_for_filename(user_id, filename)
    if filename_face_ids is not None:
        awaiting = []
        for fid in filename_face_ids:
            try:
                face = face_table_client.get_entity(partition_key=user_id, row_key=fid)
            except ResourceNotFoundError:
                continue
            if str(face.get('filename') or '') != filename:
                raise RuntimeError('Filename lookup references another photo')
            if not face.get('personId'):
                awaiting.append(fid)
        return awaiting
    user_filter = str(user_id).replace("'", "''")
    filename_filter = str(filename).replace("'", "''")
    return [
        str(row['RowKey']) for row in face_table_client.query_entities(
            f"PartitionKey eq '{user_filter}' and filename eq '{filename_filter}'",
            select=['RowKey', 'personId'],
        ) if not row.get('personId')
    ]


def _incremental_assignment_skip_reason(metadata) -> Optional[str]:
    """Shared producer/consumer eligibility; only persisted partial results qualify."""
    if not isinstance(metadata, dict):
        return 'metadata_missing'
    if metadata.get('processingIsolated') is True:
        return 'processing_isolated'
    if str(metadata.get('processing_state') or '').strip().lower() == 'deleted':
        return 'deleted'
    status = str(metadata.get('face_status') or '').strip().lower()
    if status == 'done':
        return None
    if status == 'failed':
        try:
            processing = json.loads(metadata.get('processing_metadata') or '{}')
            accepted = processing.get('client_face') or {}
            ids = accepted.get('storedFaceIds')
            if isinstance(ids, list) and ids and accepted.get('embeddingsReady'):
                return None
        except (ValueError, TypeError, AttributeError):
            pass
        return 'failed_without_persisted_embeddings'
    return 'face_not_ready'


def _capture_upload_artifacts(user_id, metadata):
    import storage_utils
    from processing_receipts import ArtifactReceipts
    return ArtifactReceipts(jobs_table_client, user_id).capture(storage_utils, metadata)


def _accept_upload_source_completion(user_id, intent):
    from upload_waves import ShadowWaves
    if jobs_table_client is None:
        raise RuntimeError('Source completion inbox storage unavailable')
    return ShadowWaves(jobs_table_client, user_id).accept_source_completion(intent)


def _library_cut_over_to_waves(user_id: str) -> bool:
    """Durable library ownership; pausing execution never restores legacy work."""
    from wave_policy import owned
    return owned(jobs_table_client, user_id)


def _queue_people_clustering_after_face_processing(user_id: str, filename: str, metadata: Optional[Dict]) -> Optional[Dict[str, str]]:
    """Queue face-to-person assignment for newly-detected faces, then queue a
    maintenance recluster if one's due.

    2026-08-19 (6696f27) promoted the incremental matcher from a
    worker-only fallback to running synchronously, in-process, right here --
    fixing a real bug (a runaway full-library DBSCAN loop that kept
    ownphotostore-worker alive re-reclustering every ~2 minutes during a
    backfill) by moving the work onto the request path instead. That traded
    one bug for another: the unvectorized per-photo embedding-index rebuild
    (see _load_people_embedding_index) now competes for the same
    GUNICORN_THREADS/GIL as every other concurrent upload request, which is
    what made /upload/finalize and /upload/client-processing responses
    balloon from ms to tens-of-seconds under a large burst. Back to queuing
    it for the standalone clustering worker (see
    _enqueue_incremental_assign_job) -- the maintenance-cooldown gate below,
    which is what actually fixed the runaway-loop bug, is untouched.
    """
    if not _people_features_available() or _incremental_assignment_skip_reason(metadata):
        return None
    if _library_cut_over_to_waves(user_id):
        # Automatic clustering for this library is now wave-owned (step 4);
        # the legacy per-photo incremental buffer/maintenance trigger must
        # not also claim these faces -- see the regression register's "old
        # and new paths must never own the same work".
        return {'status': 'wave_owned'}

    try:
        face_count = int(metadata.get('faceCount') or 0)
    except Exception:
        face_count = 0
    if face_count <= 0:
        faces_value = metadata.get('faces')
        if isinstance(faces_value, str):
            try:
                faces_value = json.loads(faces_value)
            except Exception:
                faces_value = []
        if isinstance(faces_value, list):
            face_count = sum(1 for face in faces_value if isinstance(face, dict))
    if face_count <= 0:
        return None

    try:
        _buffer_incremental_assign_filename(user_id, filename, face_count)
    except Exception:
        app.logger.exception('Failed to queue incremental face-to-person assignment for %s/%s', user_id, filename)

    if PEOPLE_ASSIGNMENT_ENGINE == 'faiss':
        return {'status': 'incremental_only'}
    if not _clustering_maintenance_due(user_id):
        return {'status': 'cooldown_skipped'}

    return _enqueue_clustering_job(
        user_id,
        job_type='people_cluster',
        payload={
            'trigger': 'upload_face_ready',
            'filename': filename,
            'faceCount': face_count,
        },
        # A big upload calls this once per photo; if a clustering job is
        # already in flight for the user (e.g. from an earlier photo in the
        # same batch), coalesce into a single rerun after it finishes instead
        # of enqueueing a new job per photo.
        coalesce_on_conflict=True,
    )


_ANONYMOUS_BLOB_NAME_RE = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', re.IGNORECASE)


def _validate_client_blob_name(value: object) -> Optional[str]:
    """Validate a client-echoed blobName from /upload/init's own response.

    Only accepts the exact UUID shape _generate_anonymous_id() produces --
    anything else (missing, malformed, or an attempt to point finalize at an
    arbitrary blob name) is rejected and the caller falls back to the
    metadata-row lookup instead.
    """
    candidate = str(value or '').strip()
    return candidate if _ANONYMOUS_BLOB_NAME_RE.match(candidate) else None


def _owned_client_blob_name(value: object, library_id: str) -> Optional[str]:
    """_validate_client_blob_name plus proof the name was reserved for ``library_id``."""
    candidate = _validate_client_blob_name(value)
    if candidate and not storage_utils_module.blob_name_belongs_to_library(library_id, candidate):
        return None
    return candidate


BROWSER_PROCESSING_STATUS_FIELDS = (
    ('thumbnail_status', 'thumbnail'),
    ('exif_status', 'exif'),
    ('ocr_status', 'ocr'),
    ('ai_vision_status', 'aiVision'),
    ('map_detection_status', 'mapDetection'),
    ('face_status', 'face'),
)
BROWSER_PROCESSING_TERMINAL_STATUSES = {'done', 'no_data', 'deleted', 'skipped', 'unsupported', 'failed', 'timeout', 'unrecoverable'}
BROWSER_PROCESSING_PENDING_SELECT = [
    'RowKey',
    'processingIsolated',
    'rotation',
    'processing_state',
    'processing_lease_owner',
    'processing_lease_expires_at',
    'last_processing_update',
    'processing_metadata',
    'ipworkEnqueuedAt',
    # Required so the source-image / thumbnail-upload SAS URLs resolve to the
    # anonymized (UUID) blob. Without it the projection drops anonymousImageId,
    # _blob_name_from_metadata falls back to the original filename, and the
    # browser's reprocessing fetch 404s on a blob that doesn't exist.
    'anonymousImageId',
] + [field for field, _key in BROWSER_PROCESSING_STATUS_FIELDS]


def _browser_processing_lease_expired(entity: Dict) -> bool:
    expires_at = str(entity.get('processing_lease_expires_at') or '').strip()
    if not expires_at:
        return True
    try:
        return datetime.fromisoformat(expires_at.replace('Z', '+00:00')) <= datetime.now(timezone.utc)
    except Exception:
        return True


def _browser_processing_face_background_throttled(entity: Dict) -> bool:
    try:
        processing_metadata = json.loads(entity.get('processing_metadata') or '{}')
    except Exception:
        return False
    if not isinstance(processing_metadata, dict):
        return False

    client_face = processing_metadata.get('client_face')
    if isinstance(client_face, dict) and str(client_face.get('deferredReason') or '').strip().lower() == 'background_throttled':
        return True

    client_processing_report = processing_metadata.get('clientProcessingReport')
    report_items = client_processing_report.get('items') if isinstance(client_processing_report, dict) else client_processing_report
    if isinstance(report_items, list):
        for item in report_items:
            if str(item.get('step') or '').strip() == 'face' and str(item.get('reason') or '').strip().lower() == 'background_throttled':
                return True
    return False


RAW_AI_VISION_RETRY_REASONS = {
    'inference_timeout',
    'model_budget_exceeded',
    'model_download_timeout',
    'model_load_failed',
    'model_unavailable',
    'raw_container_unsupported',
    'raw_preview_invalid',
    'raw_preview_missing',
    'upstream_incomplete',
}


def _is_local_vision_fallback_metadata(value: Dict) -> bool:
    if not isinstance(value, dict):
        return False
    return (
        str(value.get('model') or '').strip() == LOCAL_VISION_FALLBACK_MODEL
        or str(value.get('modelTaxonomyVersion') or '').strip() == LOCAL_VISION_FALLBACK_TAXONOMY_VERSION
        or str(value.get('runtime') or '').strip() == LOCAL_VISION_FALLBACK_RUNTIME
        or str(value.get('rejectedReason') or '').strip() == 'local_vision_fallback_non_authoritative'
    )


def _raw_ai_vision_no_data_should_retry(entity: Dict) -> bool:
    filename = str(entity.get('RowKey') or '').strip()
    ext = filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''
    if ext not in RAW_EXTENSIONS_RAWPY and ext not in RAW_EXTENSIONS_CINEMA:
        return False
    try:
        processing_metadata = json.loads(entity.get('processing_metadata') or '{}')
    except Exception:
        processing_metadata = {}
    if not isinstance(processing_metadata, dict):
        return False

    accepted_ai = processing_metadata.get('client_ai_vision')
    if isinstance(accepted_ai, dict) and str(accepted_ai.get('source') or '') == 'browser':
        if _is_local_vision_fallback_metadata(accepted_ai):
            return True
        return False

    report = processing_metadata.get('clientProcessingReport')
    report_items = report.get('items') if isinstance(report, dict) else report
    if not isinstance(report_items, list):
        return False

    for item in report_items:
        if str(item.get('step') or '').strip() != 'ai_vision':
            continue
        status = str(item.get('status') or '').strip().lower()
        reason = str(item.get('reason') or '').strip().lower()
        if status in {'failed', 'skipped', 'timeout'} and reason in RAW_AI_VISION_RETRY_REASONS:
            return True
    return False


def _browser_processing_face_version_stale(entity: Dict) -> bool:
    """True when this photo's faces were embedded under an older embedding
    version than the one currently in force, so they should be recomputed."""
    if not FACE_REEMBED_STALE_VERSION:
        return False
    try:
        processing_metadata = json.loads(entity.get('processing_metadata') or '{}')
    except Exception:
        return False
    client_face = processing_metadata.get('client_face') if isinstance(processing_metadata, dict) else None
    if not isinstance(client_face, dict):
        return False
    # Only photos that actually stored faces carry a corrupt/stale embedding;
    # a 'no_data' result (no faces detected) has nothing to re-embed and the
    # detector output is independent of the embedding model.
    if not client_face.get('hasData'):
        return False
    stored_version = str(client_face.get('modelTaxonomyVersion') or '').strip()
    # Browser and ipworker tag faces with their own distinct version strings
    # for the same underlying AdaFace model (see IPWORKER_FACE_CLUSTER_EMBEDDING_VERSION's
    # definition) -- comparing only against FACE_CLUSTER_EMBEDDING_VERSION would
    # mark every ipworker-processed face permanently stale even right after a
    # successful re-embed, since it's never tagged with the browser's string.
    return stored_version not in _face_embedding_allowed_versions()


def _browser_processing_pending_item(entity: Dict) -> Optional[Dict]:
    filename = str(entity.get('RowKey') or '').strip()
    if is_video_file(filename):
        return None
    if entity.get('processingIsolated') is True:
        return None
    if not filename:
        return None
    if str(entity.get('processing_state') or '').strip().lower() == 'deleted':
        return None

    statuses = {}
    has_pending_status = False
    lease_expired = _browser_processing_lease_expired(entity)
    face_version_stale = _browser_processing_face_version_stale(entity)
    for field, payload_key in BROWSER_PROCESSING_STATUS_FIELDS:
        raw_status = entity.get(field)
        status = str(raw_status or '').strip().lower()
        if status == 'running' and not lease_expired:
            statuses[payload_key] = raw_status
            continue
        if status == 'running' and lease_expired:
            raw_status = 'pending'
            status = 'pending'
        if field == 'ai_vision_status' and status in {'failed', 'no_data', 'skipped', 'timeout'} and _raw_ai_vision_no_data_should_retry(entity):
            raw_status = 'pending'
            status = 'pending'
        # Re-queue face processing when the stored embeddings are on an older
        # model version so a version bump recomputes them across the library.
        if field == 'face_status' and face_version_stale and status in BROWSER_PROCESSING_TERMINAL_STATUSES:
            raw_status = 'pending'
            status = 'pending'
        if status:
            statuses[payload_key] = raw_status
            if status not in BROWSER_PROCESSING_TERMINAL_STATUSES:
                has_pending_status = True

    if _browser_processing_face_background_throttled(entity):
        face_status = str(statuses.get('face') or '').strip().lower()
        if face_status != 'done':
            statuses['face'] = 'pending'
            has_pending_status = True

    if not has_pending_status:
        return None
    return {
        'filename': filename,
        # Physical blob name (anonymous UUID for anonymized photos) for minting the
        # reprocessing source-read / thumbnail-upload SAS URLs. Kept internal —
        # stripped from the item before it's returned to the browser.
        '_blobName': _blob_name_from_metadata(entity, filename),
        'statuses': statuses,
        'lastProcessingUpdate': entity.get('last_processing_update') or '',
        'rotation': _normalize_rotation(entity.get('rotation', 0)),
    }


IPWORK_SWEEP_INTERVAL_SECONDS = int(os.getenv('IPWORK_SWEEP_INTERVAL_SECONDS', '1200'))
IPWORK_SWEEP_STALE_QUEUED_SECONDS = int(os.getenv('IPWORK_SWEEP_STALE_QUEUED_SECONDS', '1800'))
_IPWORK_SWEEP_LOCK_ROW_KEY = 'ipwork_sweep_lock'


def _try_claim_ipwork_sweep_lock(owner_id: str, ttl_seconds: int) -> bool:
    """Every ipworker replica runs its own copy of _ipwork_sweep_loop on an
    independent timer -- without this, N replicas redundantly re-enqueue the
    same "stale" backlog on every cycle. Confirmed live 2026-08-28: with 4
    replicas this produced a ~5x queue-depth blowup during a single backfill
    (see docs/ipworker-architecture.md). Only the replica that wins this
    claim actually runs the sweep for a given cycle; the
    create-then-steal-if-expired shape mirrors the delegation-key claim
    above (_MEDIA_DELEGATION_KEY_PARTITION) so a crashed lock holder doesn't
    block the sweep forever.
    """
    if metadata_table_client is None:
        return False
    now = datetime.now(timezone.utc)
    lock_row = {
        'PartitionKey': _MEDIA_DELEGATION_KEY_PARTITION,
        'RowKey': _IPWORK_SWEEP_LOCK_ROW_KEY,
        'lease_owner': owner_id,
        'lease_expires_at': (now + timedelta(seconds=ttl_seconds)).isoformat(),
    }
    try:
        metadata_table_client.create_entity(dict(lock_row))
        return True
    except ResourceExistsError:
        pass
    except Exception:
        return False

    try:
        existing = metadata_table_client.get_entity(_MEDIA_DELEGATION_KEY_PARTITION, _IPWORK_SWEEP_LOCK_ROW_KEY)
    except Exception:
        return False

    expires_at = str(existing.get('lease_expires_at') or '')
    try:
        still_held = bool(expires_at) and datetime.fromisoformat(expires_at.replace('Z', '+00:00')) > now
    except Exception:
        still_held = False
    if still_held and str(existing.get('lease_owner') or '') != owner_id:
        return False  # another replica holds a live lease

    try:
        metadata_table_client.update_entity(
            lock_row, etag=existing.metadata['etag'], match_condition=MatchConditions.IfNotModified,
        )
        return True
    except Exception:
        return False  # lost the race to steal an expired lease


def _ipwork_sweep_eligible_steps(entity: Dict, *, ignore_recent_enqueue: bool = False) -> List[str]:
    """Which IPWORK_STEPS on this photo are safe to hand ipworker right now.

    Mirrors _browser_processing_pending_item's notion of "not done yet"
    (same terminal-status set, same lease-expiry check, same ai_vision
    no-data retry case, same stale-face-embedding-version retry case) but
    adds one more guard that only matters for an *active* re-enqueue
    (unlike the browser poll, which is read-only): a 'queued' step is
    skipped unless it's been stuck long enough (IPWORK_SWEEP_STALE_QUEUED_SECONDS)
    that its original queue message was plausibly lost (ipworker was
    stopped, queue purged, etc.) rather than still legitimately in flight
    -- otherwise every sweep interval would pile a fresh duplicate message
    onto a perfectly healthy backlog.
    """
    if (is_video_file(str(entity.get('RowKey') or '')) or entity.get('processingIsolated') is True
            or str(entity.get('processing_state') or '').strip().lower() == 'deleted'):
        return []
    enqueued_at = _parse_iso_date(str(entity.get('ipworkEnqueuedAt') or ''))
    if (enqueued_at is not None and not ignore_recent_enqueue
            and (datetime.now(timezone.utc) - enqueued_at).total_seconds() < IPWORK_SWEEP_STALE_QUEUED_SECONDS):
        return []  # a release/sweep message is plausibly still in flight
    lease_expired = _browser_processing_lease_expired(entity)
    face_version_stale = _browser_processing_face_version_stale(entity)
    last_update = str(entity.get('last_processing_update') or '').strip()
    stale_enough = True
    if last_update:
        try:
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(last_update.replace('Z', '+00:00'))).total_seconds()
            stale_enough = age >= IPWORK_SWEEP_STALE_QUEUED_SECONDS
        except Exception:
            stale_enough = True

    eligible = []
    for step in IPWORK_STEPS:
        status = str(entity.get(f'{step}_status') or '').strip().lower()
        retryable_no_data = (
            step == 'ai_vision'
            and status in {'failed', 'no_data', 'skipped', 'timeout'}
            and _raw_ai_vision_no_data_should_retry(entity)
        )
        # A 'done' face_status doesn't mean this photo is actually done if
        # its stored embedding predates the current FACE_CLUSTER_EMBEDDING_VERSION
        # -- _browser_processing_pending_item already re-queues these for the
        # browser (see _browser_processing_face_version_stale); without this,
        # an embedding-version bump would only ever get re-embedded by
        # whichever browser tabs happen to be open, and ipworker's sweep
        # would silently skip this entire class of "pending" work forever.
        face_version_retry = step == 'face' and face_version_stale
        # Same reasoning as _handle_ipwork_queue_payload's runnable_steps carve-out:
        # a browser-reported 'skipped'/'no_data'/'unsupported' thumbnail only means
        # its lightweight embedded-preview scan gave up, not that no real thumbnail
        # exists -- ipworker's own exiftool-based extraction is strictly more
        # capable and must still get a chance via this safety-net sweep too.
        thumbnail_retry = step == 'thumbnail' and status in {'skipped', 'no_data', 'unsupported'}
        if status in BROWSER_PROCESSING_TERMINAL_STATUSES and not retryable_no_data and not face_version_retry and not thumbnail_retry:
            continue
        if status == 'running' and not lease_expired:
            continue
        if status == 'queued' and not stale_enough:
            continue
        eligible.append(step)
    return eligible


def _deleted_at_past_cutoff(deleted_at: str, cutoff: datetime) -> bool:
    if not deleted_at:
        return False
    try:
        parsed = datetime.fromisoformat(deleted_at)
    except ValueError:
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed <= cutoff


def _run_trash_purge_sweep() -> Dict[str, int]:
    """Hard-purges trashed photos AND trashed albums past TRASH_RETENTION_DAYS,
    across every library. Same "enumerate library_store, point-select just
    what's needed" shape as _sweep_tag_embedding_indexes -- runs
    from the same loop, under the same cluster-wide lock, so this reuses that
    guarantee rather than needing its own. Albums are a per-library partition
    query same as photos, but cheap -- album counts per user are nowhere near
    photo-library scale."""
    stats = {'libraries': 0, 'photosPurged': 0, 'albumsPurged': 0}
    if library_store is None:
        return stats
    try:
        library_ids = library_store.list_all_library_ids()
    except Exception:
        worker_logger.exception('trash sweep: failed to list libraries')
        return stats

    cutoff = datetime.now(timezone.utc) - timedelta(days=TRASH_RETENTION_DAYS)
    for library_id in library_ids:
        stats['libraries'] += 1

        if metadata_table_client is not None:
            try:
                rows = _query_metadata_rows_for_user(
                    library_id, select=['RowKey', 'processing_state', 'deletedAt'],
                    purpose='trash_sweep', include_deleted=True,
                )
            except Exception:
                worker_logger.warning('trash sweep: metadata scan failed for library %s', library_id, exc_info=True)
                rows = []
            purge_eligible = [
                str(row.get('RowKey') or '').strip()
                for row in rows
                if row.get('processing_state') == 'deleted' and _deleted_at_past_cutoff(str(row.get('deletedAt') or ''), cutoff)
            ]
            purge_eligible = [f for f in purge_eligible if f]
            if purge_eligible:
                try:
                    purged, errors = _hard_delete_photos_now(library_id, purge_eligible)
                    stats['photosPurged'] += len(purged)
                    if errors:
                        worker_logger.warning('trash sweep: %d error(s) purging library %s: %s', len(errors), library_id, errors[:5])
                except Exception:
                    worker_logger.exception('trash sweep: photo purge failed for library %s', library_id)

        if albums_table_client is not None:
            try:
                album_rows = list(albums_table_client.query_entities(f"PartitionKey eq '{_escape_odata(library_id)}'"))
            except Exception:
                worker_logger.warning('trash sweep: album scan failed for library %s', library_id, exc_info=True)
                album_rows = []
            for row in album_rows:
                if not _coerce_bool(row.get('deleted')) or not _deleted_at_past_cutoff(str(row.get('deletedAt') or ''), cutoff):
                    continue
                album_id = str(row.get('RowKey') or '').strip()
                if not album_id:
                    continue
                try:
                    if _hard_delete_album_now(library_id, album_id, existing=row):
                        stats['albumsPurged'] += 1
                except Exception:
                    worker_logger.exception('trash sweep: album purge failed for %s/%s', library_id, album_id)
    return stats


def _sweep_tag_embedding_indexes() -> Dict[str, int]:
    """Rebuild any library's tag-embedding index (see storage_utils.py's
    "Per-user tag-embedding index" section) that a tag-affecting write has
    marked dirty since the last rebuild. Only meaningful here: this loop only
    runs inside run_ipworker(), the one role that actually has real CLIP
    loaded (see docs/ipworker-architecture.md) -- the plain backend role that
    serves /photos/search deliberately never triggers this rebuild inline
    (get_user_tag_embedding_index(..., allow_refresh=False) there), the same
    reason its lexical/vector-index siblings avoid an expensive synchronous
    rebuild during an interactive request."""
    stats = {'librariesChecked': 0, 'indexesAvailable': 0}
    if INDEX_MAINTENANCE_QUEUE_NAME:
        # Durable model-only jobs share the existing jobs table. Do not claim
        # any other maintenance scope from vision, even if a malformed row is
        # inserted into the model partition.
        import automatic_index_updates as automatic
        import index_work
        import index_publication
        if (jobs_table_client is None or os.getenv('APP_ROLE', '').strip().lower() != 'vision'
                or not vision_utils.image_encoder_available()):
            return stats
        store = index_work.WorkStore(jobs_table_client, partition=automatic.TAG_PARTITION)
        for row in jobs_table_client.query_entities(f"PartitionKey eq '{automatic.TAG_PARTITION}'"):
            if row.get('scope') != 'tag_embedding' or row.get('failed') or float(row.get('notBefore') or 0) > time.time():
                continue
            claim = None
            try:
                claim = store.claim(row['RowKey'])
                if claim is None:
                    continue
                stats['librariesChecked'] += 1
                if claim.attempt > INDEX_BUILD_MAX_RETRIES:
                    store.finish(claim, failed=True)
                    continue
                with index_publication.publication(store, claim):
                    _run_index_build_job(claim.library,
                        _index_build_job_id(claim.library) + '-tag_embedding', 'tag_embedding')
                store.finish(claim)
                stats['indexesAvailable'] += 1
            except automatic.SourceBusy:
                if claim is not None:
                    delay = INDEX_BARRIER_RECOVERY_SECONDS
                    store.release(claim, deferred=True, retry_delay=delay, retry_reason='barrier_wait')
                    try:
                        store.notify(row['RowKey'], _send_tag_index_wakeup)
                    except Exception:
                        worker_logger.warning('Sweep tag barrier wakeup could not be reserved', exc_info=True)
            except Exception:
                if claim is not None:
                    store.release(claim, retry_delay=30)
                worker_logger.exception('Durable tag maintenance failed for %s', row.get('libraryId'))
        return stats
    if library_store is None or not vision_utils.image_encoder_available():
        return stats
    try:
        library_ids = library_store.list_all_library_ids()
    except Exception:
        worker_logger.exception('tag-embedding sweep: failed to list libraries')
        return stats

    for library_id in library_ids:
        stats['librariesChecked'] += 1
        try:
            # Only actually re-embeds when the manifest is dirty or missing --
            # otherwise this is one cheap manifest blob read per library, same
            # cost shape as get_user_lexical_index's own lazy-rebuild check.
            index = get_user_tag_embedding_index(library_id, allow_refresh=True)
        except Exception:
            worker_logger.exception('tag-embedding sweep: rebuild failed for library %s', library_id)
            continue
        if index is not None:
            stats['indexesAvailable'] += 1
    return stats


def _timed_ipwork_sweep_phase(phase, function, *args, **kwargs):
    started = time.monotonic()
    outcome = 'error'
    try:
        result = function(*args, **kwargs)
        outcome = 'done'
        return result
    finally:
        worker_logger.info('ipwork sweep timings phase=%s outcome=%s duration_ms=%.3f',
                           phase, outcome, (time.monotonic() - started) * 1000)


def _ipwork_sweep_loop() -> None:
    """Runs for the lifetime of the ipworker process on its own daemon
    thread, independent of the queue-polling loop in run_ipworker, so a
    slow/large sweep never delays picking up fresh queue messages.

    Every replica runs this same loop, so each iteration first claims a
    cluster-wide lock (_try_claim_ipwork_sweep_lock) and skips the actual
    scan entirely if another replica already holds it -- see that
    function's docstring for why this matters."""
    owner_id = uuid.uuid4().hex
    time.sleep(min(60, IPWORK_SWEEP_INTERVAL_SECONDS))
    while True:
        try:
            if _timed_ipwork_sweep_phase('claim_lock', _try_claim_ipwork_sweep_lock,
                                         owner_id, ttl_seconds=IPWORK_SWEEP_INTERVAL_SECONDS):
                tag_embedding_stats = _timed_ipwork_sweep_phase('tag_embedding_indexes', _sweep_tag_embedding_indexes)
                if tag_embedding_stats['librariesChecked']:
                    worker_logger.info(
                        'tag-embedding sweep: %d/%d librar(y/ies) have a usable index',
                        tag_embedding_stats['indexesAvailable'], tag_embedding_stats['librariesChecked'],
                    )
                expired_snapshots = _timed_ipwork_sweep_phase('share_snapshot_expiry', _sweep_expired_share_snapshots)
                if expired_snapshots:
                    worker_logger.info('share snapshot sweep: removed %d expired snapshot(s)', expired_snapshots)
                trash_stats = _timed_ipwork_sweep_phase('trash_purge', _run_trash_purge_sweep)
                if trash_stats['photosPurged'] or trash_stats['albumsPurged']:
                    worker_logger.info(
                        'trash sweep: purged %d photo(s) and %d album(s) past the %d-day retention window across %d librar(y/ies)',
                        trash_stats['photosPurged'], trash_stats['albumsPurged'], TRASH_RETENTION_DAYS, trash_stats['libraries'],
                    )
        except Exception:
            worker_logger.exception('ipwork sweep iteration failed')
        time.sleep(IPWORK_SWEEP_INTERVAL_SECONDS)


def _claim_processing_lease_response(
    user_id: str,
    filename: str,
    lease_owner: str,
    steps: Optional[List[str]],
    client_blob_name: Optional[str] = None,
) -> Tuple[Dict, int]:
    """Shared body of upload_processing_claim, also used per-item by the
    batch route below -- same lease semantics either way, just fewer HTTP
    round trips when claiming several photos at once."""
    try:
        lease = claim_processing_lease(user_id, filename, lease_owner, lease_seconds=120, steps=steps)
    except Exception as exc:
        message = str(exc)
        app.logger.warning('Processing lease claim failed for %s: %s', filename, exc)
        if 'already held by another client' in message.lower() or 'lease is already held' in message.lower():
            return {'claimed': False, 'reason': 'lease_active'}, 200
        return {'claimed': False, 'reason': 'lease_active'}, 409
    response = {
        'claimed': True,
        'leaseId': lease_owner,
        'processingRevision': lease.get('processingRevision') or '',
        'processingFence': lease.get('processingFence') or '',
        'expiresAt': lease.get('leaseExpiresAt') or '',
    }
    try:
        # Thumbnail upload must target the same physical (anonymous) blob as the
        # image. Prefer a validated client-echoed blobName (the caller's own
        # /upload/init response, just like finalize's _validate_client_blob_name
        # use) over re-deriving it from the shared (user, filename) metadata row:
        # this claim call fires right after finalizeUploadedFile, and when several
        # in-flight files share an original filename (e.g. many photos named
        # "IMG_8771.jpeg" from different devices merged into one library), the row
        # lookup can return whichever same-named file's row state landed last --
        # not necessarily this one -- so the direct thumbnail PUT below would
        # silently overwrite a different, already-correct photo's thumbnail blob
        # (the image itself is untouched since that upload path already uses the
        # client-echoed blobName; only this thumbnail-claim path still had the gap).
        physical_name = _owned_client_blob_name(client_blob_name, user_id) or _resolve_media_blob_name(user_id, filename)
        from processing_completion import completion_capture_enabled
        if completion_capture_enabled():
            from processing_artifacts import staging_name
            source = lease['entity']
            physical_name = staging_name(user_id, source['anonymousImageId'], source['processingRevision'],
                                         source['processingFence'], 'thumbnail')
        thumbnail_url, thumbnail_expires_at = _create_direct_thumbnail_upload_blob_url(physical_name)
        response['thumbnailUploadUrl'] = thumbnail_url
        response['thumbnailUploadExpiresAt'] = thumbnail_expires_at
    except Exception:
        app.logger.warning('Failed to mint browser thumbnail upload URL for claimed photo %s', filename, exc_info=True)
    return response, 200


MAX_CLAIM_BATCH_ITEMS = 60


UPLOAD_TRACKING_FIELDS = (
    'received_ranges',
    'upload_total_size',
    'upload_started_at',
    'upload_last_chunk_at',
    'upload_sha256_expected',
    'upload_sha256_actual',
    'upload_sha256_match',
    # The anonymous-blob reservation is transient upload state: it is promoted to
    # anonymousImageId at finalize, so any leftover reservation should be cleared
    # alongside the other tracking fields.
    'pendingAnonymousBlob',
    'uploadCleanupBlobs',
)



def _is_not_found_storage_error(exc: Exception) -> bool:
    message = str(exc)
    return (
        '404' in message
        or 'ResourceNotFound' in message
        or 'BlobNotFound' in message
        or 'does not exist' in message.lower()
        or 'not found' in message.lower()
    )


def _batch_delete_blobs(container_name: str, blob_names: List[str]) -> List[str]:
    """Delete many blobs from one container via the Blob Batch API (up to 256
    per HTTP request) instead of one request per blob. Returns the subset of
    blob_names whose delete failed; a not-found blob counts as already gone,
    not a failure."""
    if not container_name or blob_service_client is None or not blob_names:
        return []
    failed: List[str] = []
    http_calls = 0
    container_client = blob_service_client.get_container_client(container_name)
    for start in range(0, len(blob_names), 256):
        batch = blob_names[start:start + 256]
        http_calls += 1
        try:
            responses = list(container_client.delete_blobs(*batch, raise_on_any_failure=False))
        except Exception as exc:
            app.logger.warning('Batch blob delete failed for container %s: %s', container_name, exc)
            failed.extend(batch)
            continue
        for name, resp in zip(batch, responses):
            if getattr(resp, 'status_code', None) not in (202, 404):
                failed.append(name)
    # Evidence for the "batch delete internals" perf work: this used to be one
    # delete_blob() HTTP call per blob -- http_calls vs len(blob_names) is the
    # directly-measured reduction (up to 256x) from switching to Batch API.
    perf_instrumentation.log_event(
        'batch_blob_delete', container=container_name, blobs=len(blob_names),
        http_calls=http_calls, failed=len(failed),
    )
    return failed


def _batch_delete_table_entities(table_client, partition_key: str, row_keys: List[str]) -> set:
    """Delete many rows sharing one partition via submit_transaction (up to 100
    per request) instead of one delete_entity call per row. A transaction is
    all-or-nothing, so a batch containing an already-gone row falls back to
    one-by-one deletes for just that batch. Returns the set of row_keys that
    failed to delete (already-gone rows count as deleted, not a failure)."""
    if table_client is None or not row_keys:
        return set()
    failed: set = set()
    transactions = 0
    fallback_batches = 0
    for start in range(0, len(row_keys), 100):
        batch = row_keys[start:start + 100]
        transactions += 1
        try:
            table_client.submit_transaction([
                ('delete', {'PartitionKey': partition_key, 'RowKey': row_key}) for row_key in batch
            ])
        except Exception:
            fallback_batches += 1
            for row_key in batch:
                try:
                    table_client.delete_entity(partition_key=partition_key, row_key=row_key)
                except ResourceNotFoundError:
                    pass
                except Exception as exc:
                    app.logger.warning('Row delete failed for %s/%s: %s', partition_key, row_key, exc)
                    failed.add(row_key)
    # fallback_batches > 0 means a transaction hit an already-gone (or
    # otherwise conflicting) row and that whole 100-row batch paid the
    # one-by-one cost instead of one request -- worth watching if it becomes
    # common, since it erodes the batching win this helper exists for.
    if row_keys:
        perf_instrumentation.log_event(
            'batch_table_delete', table=getattr(table_client, 'table_name', ''), rows=len(row_keys),
            transactions=transactions, fallback_batches=fallback_batches, failed=len(failed),
        )
    return failed


def _delete_blob_if_present(container_name: str, blob_name: str) -> Optional[str]:
    if not container_name or blob_service_client is None:
        return None
    try:
        blob_service_client.get_blob_client(container=container_name, blob=blob_name).delete_blob()
    except Exception as exc:
        if _is_not_found_storage_error(exc):
            return None
        app.logger.warning('Blob delete failed for %s/%s: %s', container_name, blob_name, exc)
        return 'delete failed'
    return None


def _delete_photo_blobs_if_present(blob_name: str, extra_blob_names: Optional[List[str]] = None) -> List[str]:
    """Delete the image + thumbnail blobs for a photo. ``blob_name`` is the physical
    blob (the anonymous UUID for anonymized photos, else the original filename);
    ``extra_blob_names`` lets callers also clear the original-filename blobs as a
    belt-and-suspenders cleanup when unsure which naming a photo used."""
    names = [blob_name]
    for extra in (extra_blob_names or []):
        if extra and extra not in names:
            names.append(extra)
    errors: List[str] = []
    for label, container_name in (('blob image', BLOB_IMAGE_CONTAINER), ('blob thumbnail', BLOB_THUMBNAIL_CONTAINER)):
        for name in names:
            error = _delete_blob_if_present(container_name, name)
            if error:
                errors.append(f'{label}: {error}')
    for name in names:
        error = _delete_blob_if_present(BLOB_THUMBNAIL_CONTAINER, f'metadata/{name}.bin')
        if error:
            errors.append(f'blob metadata: {error}')
        error = _delete_blob_if_present(BLOB_THUMBNAIL_CONTAINER, grid_images.blob_name(name))
        if error:
            errors.append(f'blob grid: {error}')
    return errors


def _compute_trash_purge_at(deleted_at: str, retention_days: int = TRASH_RETENTION_DAYS) -> str:
    """ISO timestamp of when a trashed photo becomes eligible for the
    retention sweep, for the Recently Deleted UI's countdown."""
    if not deleted_at:
        return ''
    try:
        parsed = datetime.fromisoformat(deleted_at)
    except ValueError:
        return ''
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return (parsed + timedelta(days=retention_days)).isoformat()


# --- trash index -------------------------------------------------------------------------
_TRASH_INDEX_INIT_KEY = '__init__'


def _trash_index_add(user_id: str, filename: str, deleted_at: str) -> None:
    if trash_index_table_client is None:
        return
    try:
        trash_index_table_client.upsert_entity({'PartitionKey': user_id, 'RowKey': filename, 'deletedAt': deleted_at})
    except Exception:
        app.logger.warning('Trash index add failed for %s', filename, exc_info=True)
        # The caller must retain its request/job for replay; the metadata row
        # is already deleted and carries its original timestamp/statuses.
        raise


def _trash_index_remove(user_id: str, filenames: List[str]) -> None:
    # Absent (never indexed) or already-gone rows are not real failures here,
    # so the batch helper's "failed" return (real storage errors) is ignored
    # too -- same tolerant contract the old per-row try/except had.
    _batch_delete_table_entities(trash_index_table_client, user_id, list(filenames))


def _trash_index_entries(user_id: str) -> List[Dict]:
    """[{RowKey, deletedAt}] for every photo in trash, newest first.

    Read from the small trash index. The first call for a library (no init marker) builds the index
    with ONE scan of the metadata table (the slow filter the index exists to avoid), so every later
    call is a query over just the trashed rows. Entries can briefly outlive a purge; the listing
    prunes them when it reads the page. Without a trash index table, the scan is used directly."""
    def _scan() -> List[Dict]:
        return [
            {'RowKey': str(row.get('RowKey') or ''), 'deletedAt': str(row.get('deletedAt') or '')}
            for row in _iter_metadata_rows_for_user(
                user_id, select=['RowKey', 'deletedAt', 'processing_state'], include_deleted=True,
                extra_filter="processing_state eq 'deleted'", purpose='trash.index_backfill',
            ) if row.get('RowKey')
        ]

    entries: List[Dict]
    if trash_index_table_client is None:
        entries = _scan()
    else:
        try:
            trash_index_table_client.get_entity(partition_key=user_id, row_key=_TRASH_INDEX_INIT_KEY)
            initialised = True
        except Exception:
            initialised = False
        if not initialised:
            entries = _scan()
            try:
                for entry in entries:
                    trash_index_table_client.upsert_entity(
                        {'PartitionKey': user_id, 'RowKey': entry['RowKey'], 'deletedAt': entry['deletedAt']})
                trash_index_table_client.upsert_entity({
                    'PartitionKey': user_id, 'RowKey': _TRASH_INDEX_INIT_KEY,
                    'deletedAt': datetime.now(timezone.utc).isoformat(),
                })
            except Exception:
                app.logger.warning('Trash index backfill failed for %s', user_id, exc_info=True)
        else:
            entries = [
                {'RowKey': str(row.get('RowKey') or ''), 'deletedAt': str(row.get('deletedAt') or '')}
                for row in trash_index_table_client.query_entities(f"PartitionKey eq '{_escape_odata(user_id)}'")
                if row.get('RowKey') and row.get('RowKey') != _TRASH_INDEX_INIT_KEY
            ]
    entries.sort(key=lambda e: e['deletedAt'], reverse=True)
    return entries



def _apply_soft_delete_fields(entity: Dict[str, Any]) -> str:
    """Flip a metadata row into the trashed state in memory; returns the deletion time."""
    now_iso = datetime.now(timezone.utc).isoformat()
    pre_delete_statuses = {field: entity.get(field, 'pending') for field, _ in BROWSER_PROCESSING_STATUS_FIELDS}
    entity['preDeleteStatuses'] = json.dumps(pre_delete_statuses, separators=(',', ':'))
    entity['processing_state'] = 'deleted'
    entity['deletedAt'] = now_iso
    for status_field, _ in BROWSER_PROCESSING_STATUS_FIELDS:
        entity[status_field] = 'deleted'
    entity['processing_lease_owner'] = ''
    entity['processing_lease'] = ''
    entity['processing_lease_expires_at'] = ''
    entity['last_processing_update'] = now_iso
    return now_iso


def _mark_processing_deleted_for_file(user_id: str, filename: str) -> Optional[Dict[str, Any]]:
    """Soft-delete a photo row in place: flips it to the trash state every
    read path already guards against (processing_state == 'deleted'), stamps
    deletedAt for the retention sweep, and leaves the blob, faces, album
    membership, and job rows untouched so restore has nothing to reconstruct.

    Pure entity mutation -- callers doing this in bulk are expected to batch
    touch_user_search_indexes_state/_invalidate_metadata_scan_cache once for
    the whole request themselves, the same way the hard-delete route already
    does, instead of paying for it per file.
    """
    for _ in range(5):
        try:
            entity = metadata_table_client.get_entity(partition_key=user_id, row_key=filename)
        except ResourceNotFoundError:
            return None
        # Replays repair a secondary write that failed after the source commit.
        # Never overwrite the original deletion time or pre-delete statuses.
        if str(entity.get('processing_state') or '').strip().lower() == 'deleted':
            _trash_index_add(user_id, filename, str(entity.get('deletedAt') or ''))
            return entity
        version = getattr(entity, 'metadata', {}).get('etag')
        if not version or version == '*':
            raise RuntimeError('Photo deletion requires a metadata ETag')
        now_iso = _apply_soft_delete_fields(entity)
        try:
            metadata_table_client.update_entity(entity, mode=UpdateMode.MERGE,
                etag=version, match_condition=MatchConditions.IfNotModified)
        except ResourceModifiedError:
            continue
        except ResourceNotFoundError:
            return None
        _trash_index_add(user_id, filename, now_iso)
        return entity
    raise RuntimeError('Concurrent photo deletion requires retry')


def _soft_delete_one_isolated(user_id: str, filename: str) -> str:
    """Per-row soft delete that reports its own failure instead of failing the whole batch."""
    try:
        return 'deleted' if _mark_processing_deleted_for_file(user_id, filename) is not None else 'not_found'
    except Exception:
        app.logger.warning('Soft delete failed for %s/%s', user_id, filename, exc_info=True)
        return 'error'


def _soft_delete_rows(user_id: str, names: List[str]) -> Dict[str, str]:
    """Soft-delete rows, returning name -> 'deleted' | 'not_found' | 'error' | 'trash_index_failed'.

    Rows are updated in one Table transaction per SOFT_DELETE_TRANSACTION_SIZE, so the index-coverage tracking
    sees one source write (one reservation) for the group instead of one per photo. A conflicting row fails its
    transaction atomically; that group then falls back to row-by-row writes at limited concurrency, and a row
    that still fails is reported as 'error' without affecting the others.
    """
    outcomes: Dict[str, str] = {}

    def _load(name: str):
        try:
            return name, metadata_table_client.get_entity(partition_key=user_id, row_key=name), None
        except ResourceNotFoundError:
            return name, None, None
        except Exception as exc:
            return name, None, exc

    def _fallback(group: List[str]) -> None:
        with ThreadPoolExecutor(max_workers=min(DELETE_SOURCE_WRITE_CONCURRENCY, len(group))) as executor:
            outcomes.update(zip(group, executor.map(lambda name: _soft_delete_one_isolated(user_id, name), group)))

    def _index_trash(items) -> None:
        def _add(item) -> str:
            name, deleted_at = item
            try:
                _trash_index_add(user_id, name, deleted_at)
                return 'deleted'
            except Exception:
                # The row is already trashed; a replay of the delete repairs the index entry.
                return 'trash_index_failed'
        with ThreadPoolExecutor(max_workers=min(DELETE_IO_CONCURRENCY, len(items))) as executor:
            outcomes.update(zip((name for name, _ in items), executor.map(_add, items)))

    for start in range(0, len(names), SOFT_DELETE_TRANSACTION_SIZE):
        remaining = names[start:start + SOFT_DELETE_TRANSACTION_SIZE]
        retry: List[str] = []
        for attempt in range(SOFT_DELETE_TRANSACTION_ATTEMPTS):
            with ThreadPoolExecutor(max_workers=min(DELETE_IO_CONCURRENCY, len(remaining))) as executor:
                loaded = list(executor.map(_load, remaining))
            operations, pending, already = [], [], []
            for name, entity, failure in loaded:
                if failure is not None:
                    app.logger.warning('Could not read %s/%s for soft delete', user_id, name, exc_info=failure)
                    outcomes[name] = 'error'
                elif entity is None:
                    outcomes[name] = 'not_found'
                elif str(entity.get('processing_state') or '').strip().lower() == 'deleted':
                    already.append((name, str(entity.get('deletedAt') or '')))
                else:
                    version = getattr(entity, 'metadata', {}).get('etag')
                    if not version or version == '*':
                        retry.append(name)  # the per-row path reports a missing ETag as that row's error
                        continue
                    deleted_at = _apply_soft_delete_fields(entity)
                    operations.append(('update', entity, {
                        'mode': UpdateMode.MERGE, 'etag': version, 'match_condition': MatchConditions.IfNotModified}))
                    pending.append((name, deleted_at))
            remaining = []
            if operations:
                try:
                    metadata_table_client.submit_transaction(operations)
                except Exception:
                    # Atomic: nothing was written, so the whole group can be re-read and tried again.
                    app.logger.info('Soft delete transaction for %s lost a race (attempt %s); %s rows',
                                    user_id, attempt + 1, len(pending), exc_info=True)
                    remaining = [name for name, _ in pending]
                    pending = []
            # Rows already trashed, and rows just trashed, both need their trash-index entry.
            if already or pending:
                _index_trash(already + pending)
            if not remaining:
                break
            time.sleep(random.uniform(0.05, 0.25) * (attempt + 1))
        retry.extend(remaining)
        if retry:
            _fallback(retry)
    return outcomes


def _soft_delete_photos_now(
    user_id: str,
    filenames,
    *,
    progress: Optional[Callable[[int, int], None]] = None,
) -> Dict[str, object]:
    """Soft-delete a bounded list and dirty derived indexes once at the end.

    The same implementation serves the request path and the background worker,
    preventing large jobs from developing subtly different delete semantics.
    """
    valid_names = [str(name or '').strip() for name in filenames if str(name or '').strip()]
    deleted: List[str] = []
    trashed: List[str] = []  # deleted plus trashed rows whose trash-index entry failed: all left the gallery
    errors: List[str] = []
    total = len(valid_names)

    for start in range(0, total, BULK_MUTATION_CHUNK_SIZE):
        chunk = valid_names[start:start + BULK_MUTATION_CHUNK_SIZE]
        names_set = set(chunk)
        with ThreadPoolExecutor(max_workers=DELETE_IO_CONCURRENCY) as executor:
            metadata_results = list(executor.map(
                lambda name: (name, _get_metadata_entity(user_id, name)), chunk,
            ))
        own_rows = {name for name, metadata in metadata_results if metadata is not None}
        temp_removed = _batch_delete_upload_temp_files(names_set)

        row_outcomes = _soft_delete_rows(user_id, [name for name in chunk if name in own_rows])
        outcomes = [
            (name, row_outcomes.get(name, 'error') if name in own_rows
             else ('deleted' if name in temp_removed else 'not_found'))
            for name in chunk
        ]
        deleted_chunk = [name for name, outcome in outcomes if outcome == 'deleted']
        deleted.extend(deleted_chunk)
        failure_text = {
            'not_found': 'Not found',
            'trash_index_failed': 'trash index: retry to list it in Recently Deleted',
        }
        errors.extend(
            f"{name}: {failure_text.get(outcome, 'metadata: soft-delete failed')}"
            for name, outcome in outcomes if outcome != 'deleted'
        )
        # A row trashed but not yet in the trash index still left the gallery: hide its faces and
        # refresh the derived indexes for it, even though the client is told to retry.
        deleted_chunk = deleted_chunk + [name for name, outcome in outcomes if outcome == 'trash_index_failed']
        trashed.extend(deleted_chunk)
        if deleted_chunk:
            try:
                _set_faces_source_deleted_for_filenames(user_id, deleted_chunk, True)
            except Exception:
                app.logger.warning('Could not hide deleted-photo faces for %s', user_id, exc_info=True)
        if progress is not None:
            progress(min(start + len(chunk), total), total)

    if trashed:
        _invalidate_metadata_scan_cache(user_id)
        try:
            touch_user_search_indexes_state(user_id, filenames=trashed)
        except Exception:
            pass
        try:
            touch_user_people_index_state(user_id)
        except Exception:
            pass
        try:
            _trigger_indexer_rebuild(user_id, reason='photo-delete', scope='people')
        except Exception:
            app.logger.warning('Could not trigger People index rebuild after photo delete for %s', user_id, exc_info=True)
    return {'deleted': deleted, 'errors': errors, 'success': bool(deleted)}


def _enqueue_photo_soft_delete_job(user_id: str, filenames) -> Dict[str, str]:
    """Persist a large filename list in Blob Storage and queue only its pointer."""
    job_id = f"photo-delete:{user_id}:{uuid.uuid4().hex}"
    blob_name = f'bulk-mutations/{user_id}/{job_id}.json'
    payload = json.dumps({'filenames': list(filenames)}, separators=(',', ':')).encode('utf-8')
    try:
        upload_file_to_blob(BLOB_MERGE_PAYLOADS_CONTAINER, blob_name, payload, 'application/json')
        _upsert_job_status(
            job_id, user_id, 'photo_soft_delete', 'queued',
            totalItems=len(filenames), processedItems=0, payloadBlobName=blob_name,
        )
        if library_ops_queue_client is None:
            raise RuntimeError('library operations queue is unavailable')
        library_ops_queue_client.send_message(json.dumps({
            'type': 'photo_soft_delete',
            'userId': user_id,
            'user_id': user_id,
            'jobId': job_id,
            'payloadBlobName': blob_name,
        }, separators=(',', ':')))
        return {'status': 'queued', 'jobId': job_id}
    except Exception:
        app.logger.exception('Failed to queue bulk photo delete %s', job_id)
        _upsert_job_status(job_id, user_id, 'photo_soft_delete', 'failed', error='Failed to queue photo delete')
        _delete_blob_if_present(BLOB_MERGE_PAYLOADS_CONTAINER, blob_name)
        return {'status': 'failed', 'jobId': job_id}


def _run_photo_soft_delete_job(user_id: str, job_id: str, payload_blob_name: str) -> None:
    if not payload_blob_name:
        raise ValueError('bulk photo delete payload is missing')
    raw = download_file_from_blob(BLOB_MERGE_PAYLOADS_CONTAINER, payload_blob_name)
    payload = json.loads(raw.decode('utf-8'))
    filenames = payload.get('filenames') if isinstance(payload, dict) else None
    if not isinstance(filenames, list) or not filenames:
        raise ValueError('bulk photo delete payload has no filenames')

    _upsert_job_status(
        job_id, user_id, 'photo_soft_delete', 'running',
        totalItems=len(filenames), processedItems=0, payloadBlobName=payload_blob_name,
    )

    def _progress(processed: int, total: int) -> None:
        _upsert_job_status(
            job_id, user_id, 'photo_soft_delete', 'running',
            totalItems=total, processedItems=processed, payloadBlobName=payload_blob_name,
        )

    try:
        result = _soft_delete_photos_now(user_id, filenames, progress=_progress)
        _upsert_job_status(
            job_id, user_id, 'photo_soft_delete', 'done',
            totalItems=len(filenames), processedItems=len(filenames),
            result={'deleted': len(result['deleted']), 'errors': len(result['errors'])},
        )
        _delete_blob_if_present(BLOB_MERGE_PAYLOADS_CONTAINER, payload_blob_name)
    except Exception:
        _upsert_job_status(
            job_id, user_id, 'photo_soft_delete', 'failed',
            totalItems=len(filenames), error='Bulk photo delete failed',
        )
        raise


def _enqueue_photo_hard_delete_job(user_id: str, filenames) -> Dict[str, str]:
    """Persist a large filename list in Blob Storage and queue only its pointer.

    Mirrors _enqueue_photo_soft_delete_job -- same payload-blob/queue/job-status
    contract, different job type, used for the irreversible purge path.
    """
    job_id = f"photo-purge:{user_id}:{uuid.uuid4().hex}"
    blob_name = f'bulk-mutations/{user_id}/{job_id}.json'
    payload = json.dumps({'filenames': list(filenames)}, separators=(',', ':')).encode('utf-8')
    try:
        upload_file_to_blob(BLOB_MERGE_PAYLOADS_CONTAINER, blob_name, payload, 'application/json')
        _upsert_job_status(
            job_id, user_id, 'photo_hard_delete', 'queued',
            totalItems=len(filenames), processedItems=0, payloadBlobName=blob_name,
        )
        if library_ops_queue_client is None:
            raise RuntimeError('library operations queue is unavailable')
        library_ops_queue_client.send_message(json.dumps({
            'type': 'photo_hard_delete',
            'userId': user_id,
            'user_id': user_id,
            'jobId': job_id,
            'payloadBlobName': blob_name,
        }, separators=(',', ':')))
        return {'status': 'queued', 'jobId': job_id}
    except Exception:
        app.logger.exception('Failed to queue bulk photo purge %s', job_id)
        _upsert_job_status(job_id, user_id, 'photo_hard_delete', 'failed', error='Failed to queue photo purge')
        _delete_blob_if_present(BLOB_MERGE_PAYLOADS_CONTAINER, blob_name)
        return {'status': 'failed', 'jobId': job_id}


def _run_photo_hard_delete_job(user_id: str, job_id: str, payload_blob_name: str) -> None:
    if not payload_blob_name:
        raise ValueError('bulk photo purge payload is missing')
    raw = download_file_from_blob(BLOB_MERGE_PAYLOADS_CONTAINER, payload_blob_name)
    payload = json.loads(raw.decode('utf-8'))
    filenames = payload.get('filenames') if isinstance(payload, dict) else None
    if not isinstance(filenames, list) or not filenames:
        raise ValueError('bulk photo purge payload has no filenames')

    _upsert_job_status(
        job_id, user_id, 'photo_hard_delete', 'running',
        totalItems=len(filenames), processedItems=0, payloadBlobName=payload_blob_name,
    )

    def _progress(processed: int, total: int) -> None:
        _upsert_job_status(
            job_id, user_id, 'photo_hard_delete', 'running',
            totalItems=total, processedItems=processed, payloadBlobName=payload_blob_name,
        )

    try:
        deleted, errors = _hard_delete_photos_now(user_id, filenames, progress=_progress)
        _upsert_job_status(
            job_id, user_id, 'photo_hard_delete', 'done',
            totalItems=len(filenames), processedItems=len(filenames),
            result={'deleted': len(deleted), 'errors': len(errors)},
        )
        _delete_blob_if_present(BLOB_MERGE_PAYLOADS_CONTAINER, payload_blob_name)
    except Exception:
        _upsert_job_status(
            job_id, user_id, 'photo_hard_delete', 'failed',
            totalItems=len(filenames), error='Bulk photo purge failed',
        )
        raise


def _set_faces_source_deleted_for_filenames(user_id: str, filenames, deleted: bool) -> Dict[str, int]:
    """Hide/show a soft-deleted photo's faces from derived People views without
    destroying the face/person assignment, so restore can make them visible
    again. Bounded by the selected filenames via the face-by-filename index."""
    if face_table_client is None:
        return {'facesUpdated': 0, 'membersUpdated': 0, 'personsTouched': 0}
    names = [str(name or '').strip() for name in filenames if str(name or '').strip()]
    if not names:
        return {'facesUpdated': 0, 'membersUpdated': 0, 'personsTouched': 0}
    now_iso = datetime.now(timezone.utc).isoformat()
    touched_people = set()
    faces_updated = 0
    members_updated = 0

    def _face_ids(filename: str) -> List[str]:
        try:
            ids = get_face_ids_for_filename(user_id, filename)
        except Exception:
            ids = None
        if ids is not None:
            return ids
        try:
            return [
                str(row.get('RowKey') or '') for row in face_table_client.query_entities(
                    f"PartitionKey eq '{_escape_odata(user_id)}' and filename eq '{_escape_odata(filename)}'",
                    select=['RowKey'],
                ) if row.get('RowKey')
            ]
        except Exception:
            return []

    def _update_one(item) -> Tuple[int, int, str]:
        filename, face_id = item
        try:
            face = face_table_client.get_entity(partition_key=user_id, row_key=face_id)
        except Exception:
            return 0, 0, ''
        if str(face.get('filename') or '') != filename:
            return 0, 0, ''
        if deleted:
            face['sourceDeleted'] = True
            face['sourceDeletedAt'] = now_iso
        else:
            face['sourceDeleted'] = False
            face['sourceDeletedAt'] = ''
        try:
            face_table_client.upsert_entity(face, mode=UpdateMode.MERGE)
        except Exception:
            return 0, 0, ''
        person_id = str(face.get('personId') or '')
        member_updated = 0
        if person_id and person_members_table_client is not None:
            try:
                # Update only: an upsert would re-create a member row that was
                # already removed, leaving a row with no userId that the wave
                # assignment later rejects as another library's.
                person_members_table_client.update_entity({
                    'PartitionKey': person_id,
                    'RowKey': face_id,
                    'filename': filename,
                    'sourceDeleted': '1' if deleted else '',
                }, mode=UpdateMode.MERGE)
                member_updated = 1
            except ResourceNotFoundError:
                member_updated = 0
            except Exception:
                member_updated = 0
            try:
                import person_photos
                person_photos.invalidate(user_id, person_id)
            except Exception:
                pass
        return 1, member_updated, person_id

    work = [(name, fid) for name in names for fid in _face_ids(name)]
    for face_delta, member_delta, person_id in _io_pool_map(_update_one, work, workers=12):
        faces_updated += face_delta
        members_updated += member_delta
        if person_id:
            touched_people.add(person_id)
    if person_table_client is not None:
        def _touch_person(person_id: str) -> bool:
            try:
                person = person_table_client.get_entity(partition_key=user_id, row_key=person_id)
                person['sourceVisibilityUpdatedAt'] = now_iso
                person_table_client.upsert_entity(person, mode=UpdateMode.MERGE)
                return True
            except Exception:
                return False

        _io_pool_map(_touch_person, sorted(touched_people), workers=12)
    if touched_people:
        # Record the touched IDs in the same ID-tracked dirty set the
        # rename/merge/delete paths use, not just the blanket manifest-dirty
        # flag -- otherwise refresh_user_people_index's ID-targeted incremental
        # path can never trust affected_person_ids to be complete (see its
        # comment) and every people rebuild degrades to a full scan.
        mark_people_dirty(user_id, sorted(touched_people))
        try:
            touch_user_people_index_state(user_id)
        except Exception:
            pass
    return {'facesUpdated': faces_updated, 'membersUpdated': members_updated, 'personsTouched': len(touched_people)}


def _restore_deleted_file(user_id: str, filename: str) -> Optional[Dict[str, Any]]:
    """Undo _mark_processing_deleted_for_file: clears the trash flag and puts
    each step's status back exactly as it was pre-delete (see the
    preDeleteStatuses snapshot), so restore doesn't force a wasteful re-run of
    steps whose output blobs are still sitting in storage untouched. Same
    "pure mutation, caller batches index/cache touches" contract as the mark
    function above."""
    for _ in range(5):
        try:
            entity = metadata_table_client.get_entity(partition_key=user_id, row_key=filename)
        except ResourceNotFoundError:
            return None
        if entity.get('processing_state') != 'deleted':
            _trash_index_remove(user_id, [filename])
            return entity
        version = getattr(entity, 'metadata', {}).get('etag')
        if not version or version == '*':
            raise RuntimeError('Photo restoration requires a metadata ETag')
        try:
            pre_delete_statuses = json.loads(entity.get('preDeleteStatuses') or '{}')
        except (TypeError, ValueError):
            pre_delete_statuses = {}
        entity['processing_state'] = 'active'
        entity['deletedAt'] = ''
        entity['preDeleteStatuses'] = ''
        for status_field, _ in BROWSER_PROCESSING_STATUS_FIELDS:
            entity[status_field] = pre_delete_statuses.get(status_field, 'pending')
        entity['last_processing_update'] = datetime.now(timezone.utc).isoformat()
        try:
            metadata_table_client.update_entity(entity, mode=UpdateMode.MERGE,
                etag=version, match_condition=MatchConditions.IfNotModified)
        except ResourceModifiedError:
            continue
        except ResourceNotFoundError:
            return None
        _trash_index_remove(user_id, [filename])
        return entity
    raise RuntimeError('Concurrent photo restoration requires retry')


def _strip_deleted_people_from_photos(user_id: str, person_ids: set, skip_names: set) -> None:
    """Remove ``person_ids`` from the peopleIds of every surviving photo (streamed scan)."""
    try:
        for row in _iter_metadata_rows_for_user(
            user_id, select=['PartitionKey', 'RowKey', 'peopleIds'], purpose='photos.hard_delete_person_cleanup',
        ):
            name = str(row.get('RowKey') or '')
            if name in skip_names:
                continue
            try:
                pids = json.loads(row.get('peopleIds', '[]') or '[]')
            except Exception:
                continue
            next_pids = [pid for pid in pids if pid not in person_ids]
            if len(next_pids) == len(pids):
                continue
            row['peopleIds'] = json.dumps(next_pids)
            try:
                metadata_table_client.upsert_entity(row)
            except Exception:
                pass
    except Exception:
        app.logger.warning('Deleted-people cleanup failed for %s', user_id, exc_info=True)


def _attached_live_clips(user_id: str, filenames: List[str]) -> List[str]:
    """Motion clips attached to these photos (Live Photos, see live_photos.py) that are not listed themselves:
    a clip has no tile of its own, so it goes when its photo is deleted for good."""
    import live_photos
    names = set(filenames)
    clips = []
    for name, row in _get_metadata_entities(user_id, [n for n in filenames if live_photos.extension(n) in live_photos.PHOTO_EXTENSIONS]).items():
        clip = str((row or {}).get(live_photos.PHOTO_CLIP) or '')
        if clip and clip not in names:
            names.add(clip)
            clips.append(clip)
    return clips


def _live_photo_rows(user_id: str, stem: str) -> List[Dict]:
    """Rows whose filename has this Live Photo base name (one RowKey range read, see live_photos.base_stem)."""
    import live_photos
    from catalog_metadata import CATALOG_ADMISSION_FIELDS, is_upload_reservation_only
    key, low = _escape_odata(user_id), _escape_odata(stem)
    rows = metadata_table_client.query_entities(
        f"PartitionKey eq '{key}' and RowKey ge '{low}' and RowKey lt '{low}\uffff'",
        select=sorted(set(live_photos.PAIRING_FIELDS) | set(CATALOG_ADMISSION_FIELDS)))
    return [dict(row) for row in rows
            if live_photos.base_stem(str(row.get('RowKey') or '')) == stem and not is_upload_reservation_only(row)]


def attach_live_photos(user_id: str, stem: str, *, dry_run: bool = False) -> List[Tuple[str, str]]:
    """Attach the Live Photo clips named like ``stem`` to their photos; returns the (clip, photo) pairs made."""
    import live_photos
    if metadata_table_client is None or not stem:
        return []
    pairs = live_photos.choose_pairs(_live_photo_rows(user_id, stem))
    if dry_run:
        return pairs
    made = []
    for clip, photo in pairs:
        # The photo first: if the clip's write then fails, the clip simply stays a visible video.
        row = _update_metadata_entity_fields(user_id, photo, {}, derive_updates=lambda row, clip=clip: (
            {} if row.get(live_photos.PHOTO_CLIP) else {live_photos.PHOTO_CLIP: clip}))
        if row is None or row.get(live_photos.PHOTO_CLIP) != clip:
            continue
        if _update_metadata_entity_fields(user_id, clip, {live_photos.CLIP_OF: photo}) is not None:
            made.append((clip, photo))
    return made


def attach_live_photo_after_upload(user_id: str, filename: str, row: Optional[Dict] = None) -> List[Tuple[str, str]]:
    """Finalize hook, given the row finalize already holds; also run once a still's EXIF is read
    (storage_utils.LIVE_PHOTO_EXIF_HOOK). Only a detected clip, a photo carrying Apple's content identifier (a
    Live Photo's still), or a photo whose EXIF is not read yet can be half of a pair; anything else costs no
    storage call at all."""
    import live_photos
    kind = live_photos.extension(filename)
    if kind not in live_photos.PHOTO_EXTENSIONS and kind not in live_photos.VIDEO_EXTENSIONS:
        return []
    if row is None:
        row = _get_metadata_entity(user_id, filename)
    if not row or row.get(live_photos.CLIP_OF) or row.get(live_photos.PHOTO_CLIP):
        return []
    if kind in live_photos.VIDEO_EXTENSIONS:
        if live_photos.clip_info(row) is None:
            return []
    else:
        exif = parse_exif_data(row.get('exifData', '{}'))
        if exif and not exif.get('ContentIdentifier'):
            return []      # EXIF read, no Apple identifier: not a Live Photo's still
    return attach_live_photos(user_id, live_photos.base_stem(filename))


storage_utils_module.LIVE_PHOTO_EXIF_HOOK = attach_live_photo_after_upload


def _hard_delete_photos_now(
    user_id: str,
    filenames: List[str],
    *,
    progress: Optional[Callable[[int, int], None]] = None,
) -> Tuple[List[str], List[str]]:
    """Permanently remove photos: blob + metadata row + dedup/collision index
    rows and the faces/people, job-row, and album-membership cascades.

    This is the real, irreversible delete -- what /photos/delete used to do
    directly for every request. It now only runs for photos that are already
    sitting in trash: the explicit "delete forever" purge endpoint, and the
    retention sweep. ``filenames`` should already be validated/deduped safe
    names (see _validate_media_filename). Returns (deleted, errors).

    Processed in BULK_MUTATION_CHUNK_SIZE chunks (same contract as
    _soft_delete_photos_now) so a background job can report progress and a
    huge purge doesn't hold one giant thread-pool batch open at once.
    """
    valid_names = [str(name or '').strip() for name in filenames if str(name or '').strip()]
    deleted: List[str] = []
    errors: List[str] = []
    deleted_person_ids: set = set()
    if not valid_names:
        return deleted, errors
    valid_names += _attached_live_clips(user_id, valid_names)
    total = len(valid_names)

    for start in range(0, total, BULK_MUTATION_CHUNK_SIZE):
        chunk = valid_names[start:start + BULK_MUTATION_CHUNK_SIZE]
        chunk_deleted, chunk_errors, chunk_person_ids = _hard_delete_photos_chunk(user_id, chunk)
        deleted.extend(chunk_deleted)
        errors.extend(chunk_errors)
        deleted_person_ids.update(chunk_person_ids)
        if progress is not None:
            progress(min(start + len(chunk), total), total)

    if deleted_person_ids and metadata_table_client is not None:
        # Defensive cleanup of stale peopleIds on surviving photos. It needs a whole-library read,
        # so it runs in the background (streamed, never listed) instead of holding this request.
        threading.Thread(
            target=_strip_deleted_people_from_photos, args=(user_id, set(deleted_person_ids), set(deleted)),
            name='strip-deleted-people', daemon=True,
        ).start()

    if deleted:
        _trash_index_remove(user_id, deleted)
        _invalidate_metadata_scan_cache(user_id)
        try:
            touch_user_search_indexes_state(user_id, filenames=deleted)
        except Exception:
            pass

    return deleted, errors


def _hard_delete_photos_chunk(user_id: str, filenames: List[str]) -> Tuple[List[str], List[str], set]:
    """One bounded chunk of _hard_delete_photos_now's cascade: blob + metadata
    row + dedup/collision index rows + faces/people + job-row + album
    cascades for up to BULK_MUTATION_CHUNK_SIZE filenames.

    Keep metadata/ownership until the strict face cascade succeeds, so a
    failed cleanup remains discoverable and retryable instead of reporting
    deletion success with hidden faces. Returns (deleted, errors, deleted_person_ids).
    """
    import processing_cleanup
    processing_cleanup.fence_photo_deletion(jobs_table_client,metadata_table_client,user_id,filenames)
    deleted: List[str] = []
    errors: List[str] = []
    if not filenames:
        return deleted, errors, set()
    names_set = set(filenames)

    with ThreadPoolExecutor(max_workers=DELETE_IO_CONCURRENCY) as executor:
        metadata_results = list(executor.map(lambda n: (n, _get_metadata_entity(user_id, n)), filenames))
    own_rows_by_name = {name: metadata for name, metadata in metadata_results if metadata is not None}

    shared_names = _shared_names_in_batch(names_set, user_id)

    # Batch the image+thumbnail blob deletes across the whole chunk (Blob
    # Batch API, up to 256 blobs/request) instead of one delete_blob() call
    # per file. A physical blob can be referenced by more than one safe_name
    # (anonymized photos also clear their original-filename blob).
    blob_to_names: Dict[str, set] = {}
    for safe_name, metadata in own_rows_by_name.items():
        if safe_name in shared_names:
            continue
        anonymous_id = str((metadata or {}).get('anonymousImageId') or '').strip()
        physical_name = anonymous_id or safe_name
        blob_to_names.setdefault(physical_name, set()).add(safe_name)
        if anonymous_id:
            blob_to_names.setdefault(safe_name, set()).add(safe_name)
    blob_names = list(blob_to_names.keys())
    metadata_blob_to_names = {f'metadata/{name}.bin': owners for name, owners in blob_to_names.items()}
    blob_errors_by_name: Dict[str, List[str]] = {}
    for label, container_name in (('blob image', BLOB_IMAGE_CONTAINER), ('blob thumbnail', BLOB_THUMBNAIL_CONTAINER)):
        for failed_blob in _batch_delete_blobs(container_name, blob_names):
            for safe_name in blob_to_names.get(failed_blob, ()):
                blob_errors_by_name.setdefault(safe_name, []).append(f'{label}: delete failed')
    for failed_blob in _batch_delete_blobs(BLOB_THUMBNAIL_CONTAINER, list(metadata_blob_to_names)):
        for safe_name in metadata_blob_to_names.get(failed_blob, ()):
            blob_errors_by_name.setdefault(safe_name, []).append('blob metadata: delete failed')
    # Named by physical blob, so no metadata read is needed; never-made ones 404 (counted as gone).
    grid_blob_to_names = {grid_images.blob_name(name): owners for name, owners in blob_to_names.items()}
    for failed_blob in _batch_delete_blobs(BLOB_THUMBNAIL_CONTAINER, list(grid_blob_to_names)):
        for safe_name in grid_blob_to_names.get(failed_blob, ()):
            blob_errors_by_name.setdefault(safe_name, []).append('blob grid: delete failed')

    for safe_name, metadata in own_rows_by_name.items():
        if safe_name in shared_names:
            continue
        anonymous_id = str((metadata or {}).get('anonymousImageId') or '').strip()
        if anonymous_id:
            try:
                delete_image_name_mapping(user_id, anonymous_id)
            except Exception:
                app.logger.debug('Failed to delete image-name mapping for %s', safe_name)

    # Do not remove the retry anchor or release ownership before the leased
    # face cascade. Already-removed blobs are idempotent on retry.
    for safe_name in filenames:
        if safe_name not in own_rows_by_name:
            errors.append(f'{safe_name}: Not found')
            continue
        file_errors = blob_errors_by_name.get(safe_name)
        if file_errors:
            errors.append(f"{safe_name}: {'; '.join(file_errors)}")
            continue
        deleted.append(safe_name)

    ready_names_set = set(deleted)
    deleted = []
    deleted_person_ids = set()
    try:
        deleted_person_ids = _batch_remove_faces_for_filenames(user_id, ready_names_set)
    except Exception as exc:
        app.logger.warning('Batch face removal failed for %s: %s', user_id, exc)
        errors.extend(f'{name}: face cleanup failed' for name in sorted(ready_names_set))
        ready_names_set = set()

    # Batch the metadata-row deletes via a table transaction (up to 100/request)
    # instead of one delete_entity() call per file; a failing transaction falls
    # back to per-row deletes for just that batch (see _batch_delete_table_entities).
    metadata_delete_failed = _batch_delete_table_entities(metadata_table_client, user_id, sorted(ready_names_set))
    for name in sorted(metadata_delete_failed):
        errors.append(f'{name}: metadata: delete failed')
    metadata_deleted_set = ready_names_set - metadata_delete_failed

    def _finish_hard_delete(safe_name: str) -> None:
        metadata = own_rows_by_name[safe_name]
        file_hash = str(metadata.get('fileHash') or '')
        if file_hash:
            delete_hash_index_entry(user_id, file_hash)
        delete_embeddings_entry(user_id, safe_name)
        # A complete-empty generation now exists. Retaining ownership on
        # cascade/metadata failure helps retry; it is NOT an asset fence
        # against same-content retries, trash reclaim, or late old results.
        delete_filename_owner_entry(user_id, safe_name)

    with ThreadPoolExecutor(max_workers=DELETE_IO_CONCURRENCY) as executor:
        list(executor.map(_finish_hard_delete, sorted(metadata_deleted_set)))
    deleted = sorted(metadata_deleted_set)
    deleted_names_set = set(deleted)
    try:
        _batch_remove_job_rows(user_id, deleted_names_set)
    except Exception as exc:
        app.logger.warning('Batch job cleanup failed for %s: %s', user_id, exc)
    try:
        _batch_remove_filenames_from_albums(user_id, deleted_names_set)
    except Exception as exc:
        app.logger.warning('Batch album cleanup failed for %s: %s', user_id, exc)

    processing_cleanup.opportunistic_artifact_cleanup(jobs_table_client,storage_utils_module,metadata_table_client,user_id)
    return deleted, errors, deleted_person_ids


def _delete_upload_temp_files_for_filename(filename: str, upload_id: str = '') -> Tuple[List[str], List[str]]:
    deleted: List[str] = []
    errors: List[str] = []
    temp_dir = os.path.abspath(UPLOAD_TMP_DIR)
    try:
        if not os.path.isdir(temp_dir):
            return deleted, errors
        suffix = f"__{filename}"
        for entry in os.listdir(temp_dir):
            if entry.endswith('.lock'):
                continue
            if not entry.endswith(suffix):
                continue
            if upload_id and not entry.startswith(f"{upload_id}__"):
                continue
            path = os.path.abspath(os.path.join(temp_dir, entry))
            if not path.startswith(temp_dir + os.sep):
                errors.append(f'{entry}: invalid temp path')
                continue
            try:
                os.remove(path)
                deleted.append(entry)
            except OSError as exc:
                app.logger.warning('Temp file delete failed for %s: %s', entry, exc)
                errors.append(f'{entry}: delete failed')
    except OSError as exc:
        app.logger.warning('Temp directory scan failed for %s: %s', temp_dir, exc)
        errors.append('temp directory scan failed')
    return deleted, errors


def _cleanup_failed_upload(user_id: str, filename: str, upload_id: str = '') -> Dict:
    cleanup = {
        'filename': filename,
        'tempFileDeleted': False,
        'tempFilesDeleted': [],
        'partialFilesDeleted': [],
        'metadataAction': 'none',
        'errors': [],
    }

    temp_entries, temp_errors = _delete_upload_temp_files_for_filename(filename, upload_id)
    cleanup['tempFilesDeleted'] = temp_entries
    cleanup['tempFileDeleted'] = len(temp_entries) > 0
    for temp_error in temp_errors:
        cleanup['errors'].append(f'temp: {temp_error}')

    metadata = None
    try:
        metadata = metadata_table_client.get_entity(partition_key=user_id, row_key=filename)
    except Exception:
        metadata = None

    if metadata and metadata.get('uploadCleanupBlobs'):
        # The Tools cleanup owns exact blob identities and retains them across
        # partial failures. Legacy browser cancel must not erase that retry
        # record while removing only the current pending reservation.
        cleanup['errors'].append('Upload cleanup is pending. Use Upload cleanup in Tools to finish.')
        return cleanup

    has_upload_tracking = bool(metadata) and any(field in metadata for field in UPLOAD_TRACKING_FIELDS)
    # thumbnail_status deliberately excluded: kickOffThumbnailForFile fires an
    # early, thumbnail-only processing claim concurrently with the raw upload
    # itself (before finalize), so thumbnail_status can be 'running' on a row
    # whose upload was then abandoned before finalize ever ran -- fooling this
    # into treating a genuinely incomplete upload as "completed", which left
    # the row's stale claim/lease fields (and its orphaned blob reservation)
    # behind forever instead of deleting them below. anonymousImageId,
    # fileHash, mimeType, and perceptualHash are only ever stamped together at
    # finalize (finalize_uploaded_file, storage_utils.py), so they're the
    # actual trustworthy "this upload really finished" signals.
    has_completed_metadata = bool(metadata) and bool(
        metadata.get('fileHash')
        or metadata.get('perceptualHash')
        or metadata.get('mimeType')
        or metadata.get('anonymousImageId')
        or metadata.get('verification_status')
    )

    if metadata and has_upload_tracking:
        if has_completed_metadata:
            # A completed canonical row can also carry a fresh pending blob
            # from a later upload that deduplicated back to this same photo.
            # Clearing only the tracking columns orphaned that staged blob.
            pending_blob = str(metadata.get('pendingAnonymousBlob') or '').strip()
            permanent_blob = str(metadata.get('anonymousImageId') or '').strip()
            # The pending blob may not be staged leftovers: a name clash at
            # finalize promotes it to the original of a RENAMED row and leaves
            # this pre-rename row's marker behind. A later duplicate of the same
            # file then cleaned up here and deleted that photo's original
            # (78 photos on photostore-rg, 2026-11-18). Same owner check as the
            # never-finalized branch below.
            owner = original_filename_for_anonymous_id(user_id, pending_blob) if pending_blob else None
            if pending_blob and pending_blob != permanent_blob and owner and owner != filename:
                app.logger.warning('Skipped deleting blob %s during cleanup of %s: now owned by %s.',
                                   pending_blob, filename, owner)
            elif pending_blob and pending_blob != permanent_blob:
                cleanup['errors'].extend(_delete_photo_blobs_if_present(pending_blob))
                try:
                    delete_image_name_mapping(user_id, pending_blob)
                except Exception:
                    pass
            for field in UPLOAD_TRACKING_FIELDS:
                metadata.pop(field, None)
            try:
                metadata_table_client.upsert_entity(metadata)
                cleanup['metadataAction'] = 'trackingCleared'
            except Exception as exc:
                app.logger.warning('Cleanup metadata update failed for %s: %s', filename, exc)
                cleanup['errors'].append('metadata: update failed')
        else:
            # A failed/incomplete direct upload wrote its blob under the anonymous
            # UUID reserved at /upload/init. finalize may not have run, so read the
            # UUID from the metadata row: anonymousImageId if finalize got that far,
            # else the pendingAnonymousBlob reservation. Delete the real blob (and
            # the original filename too, as a safety net).
            anonymous_id = str(
                metadata.get('anonymousImageId')
                or metadata.get('pendingAnonymousBlob')
                or ''
            ).strip()
            physical_name = anonymous_id or filename

            # A cross-tenant filename clash at finalize (_resolve_filename_for_upload)
            # renames the upload but only touches the row keyed by the NEW name --
            # this row (still keyed by the pre-rename filename) is left behind
            # looking exactly like an abandoned upload, even though its blob
            # reservation was long since promoted to a live, finalized row under
            # the renamed filename. The name-mapping table is stamped with the
            # current owner at finalize, so it's the authoritative check before
            # deleting a blob by UUID: if some OTHER filename now owns this
            # anonymous_id, the blob is live and must be preserved -- only the
            # stale husk row below should go.
            blob_owned_elsewhere = False
            if anonymous_id:
                current_owner_filename = original_filename_for_anonymous_id(user_id, anonymous_id)
                blob_owned_elsewhere = bool(current_owner_filename) and current_owner_filename != filename

            if blob_owned_elsewhere:
                app.logger.warning(
                    'Skipped deleting blob %s during cleanup of stale row %s: '
                    'now owned by %s.', anonymous_id, filename, current_owner_filename,
                )
            else:
                extra = [filename] if anonymous_id else None
                cleanup['errors'].extend(_delete_photo_blobs_if_present(physical_name, extra))
                if anonymous_id:
                    try:
                        delete_image_name_mapping(user_id, anonymous_id)
                    except Exception:
                        pass

            try:
                metadata_table_client.delete_entity(partition_key=user_id, row_key=filename)
                cleanup['metadataAction'] = 'deleted'
            except Exception as exc:
                app.logger.warning('Cleanup metadata delete failed for %s: %s', filename, exc)
                cleanup['errors'].append('metadata: delete failed')

    return cleanup


def _row_passes_search_filters(
    row: Dict,
    capture_start: Optional[datetime],
    capture_end: Optional[datetime],
    matched_person_groups: List[List[str]],
    matched_location_terms: List[str],
) -> bool:
    """Hard exclusion checks -- a row failing any of these can never appear
    in results no matter how well it scores, so these must run before (and
    independently of) any lexical/semantic scoring. Kept as its own tier
    (mirroring Apple's Core Spotlight "filtered results" concept -- exact
    metadata matching, separate from semantic ranking) so a future filter
    added here can't accidentally end up gating a scoring signal the way
    two real bugs already did in this function's history: a zero lexical
    score used to veto semantic scoring outright, and a stray location
    filler-word ("the"/"a") used to veto an otherwise-perfect match."""
    if capture_start or capture_end:
        if not _capture_in_range(row, capture_start, capture_end):
            return False
    if matched_person_groups:
        try:
            people_ids = set(str(pid) for pid in json.loads(row.get('peopleIds', '[]') or '[]'))
        except Exception:
            people_ids = set()
        # Every distinct queried person must appear (at least one id from
        # each group) -- "alice and bob" means both, not either.
        if not all(any(pid in people_ids for pid in group) for group in matched_person_groups):
            return False
    if not _metadata_matches_locations(row, matched_location_terms):
        return False
    return True


def _score_search_row(
    user_id: str,
    tokens: Dict[str, List[str]],
    filename: str,
    row: Dict,
    exif_data: Dict[str, str],
    *,
    query_embedding: List[float],
    vector_scores: Dict[str, float],
    current_embedding_version: str,
    semantic_threshold: float,
    matched_person_groups: List[List[str]],
    matched_location_terms: List[str],
) -> Tuple[float, float, str]:
    """Pure scoring tier: always computes both the lexical and semantic
    signals in full for a row that already passed _row_passes_search_filters,
    then blends them into one combined score. Deliberately has no early
    return/continue of its own -- a row's lexical score being zero (e.g. a
    query word that isn't literally one of its tags) must never prevent its
    semantic score from being computed and considered, and vice versa.
    Returns (combined_score, lexical_score, semantic_text) -- lexical_score
    and semantic_text are returned alongside the combined score because two
    downstream callers (the exact-modifier-match check and the vector-index
    fallback path) need them independently of the blended total."""
    tags, semantic_text = row_text_features(filename, row)
    lexical_score = lexical_search_score(tokens, filename, row, exif_data, tags=tags, semantic_source=semantic_text)

    semantic_score = 0.0
    if query_embedding:
        # Blend semantic similarity into every candidate's score, not just as a
        # fallback when lexical matching finds nothing -- otherwise embeddings
        # (image or text) never influence ranking for queries that also happen
        # to hit a tag/filename keyword.
        semantic_score = vector_scores.get(filename, 0.0)
        if semantic_score <= 0 and not vector_scores:
            row_embedding, semantic_text = _semantic_embedding_for_row(
                user_id,
                filename,
                row,
                current_embedding_version,
                allow_compute=SEMANTIC_SEARCH_ALLOW_QUERYTIME_ROW_EMBEDDINGS,
            )
            semantic_score = cosine_similarity(query_embedding, row_embedding)

    score = lexical_score
    if semantic_score >= semantic_threshold:
        score += semantic_score * 10.0
    if matched_person_groups:
        # Reward matching more of the named people more, so "alice and bob"
        # ranks a photo with both above one that merely passed the AND gate.
        score += 8.0 * len(matched_person_groups)
    if matched_location_terms:
        score += 5.0
    return score, lexical_score, semantic_text


def _search_row_belongs_in_fallback_bucket(
    score: float,
    lexical_score: float,
    semantic_text: str,
    tokens: Dict[str, List[str]],
    filename: str,
    row: Dict,
    *,
    has_context_intent: bool,
) -> bool:
    """Ranking/bucketing tier: decides whether an already-scored, already-
    positive-score row belongs in the primary results or the "no exact
    <modifier> <object> found" fallback bucket (only relevant for
    modifier+object queries like "red car"). Separated from scoring itself
    so a bucketing rule can never be mistaken for (or accidentally turned
    into) an exclusion rule -- every row reaching this tier has already
    unconditionally cleared both the filter and scoring tiers above."""
    if not has_context_intent:
        return False
    if tokens.get('modifiers'):
        searchable_text = ' '.join([
            filename,
            row.get('caption', ''),
            semantic_text,
            row.get('ocrText', ''),
            ' '.join(parse_json_list(row.get('objects', '[]'))),
            ' '.join(parse_json_list(row.get('peopleNames', '[]'))),
            row.get('address', ''),
            row.get('locationCity', ''),
            row.get('locationRegion', ''),
            row.get('locationCountry', ''),
        ]).lower()
        exact_modifier_match = any(
            modifier and (
                modifier in searchable_text
                or modifier in ' '.join(parse_tags(row.get('tags', '[]'))).lower()
            )
            for modifier in tokens.get('modifiers', [])
        )
        if not exact_modifier_match:
            return True
    return lexical_score < 12.0


TAG_EMBEDDING_EXPANSION_MIN_SIMILARITY = float(os.getenv('TAG_EMBEDDING_EXPANSION_MIN_SIMILARITY', '0.75'))


def _expand_tokens_with_tag_embeddings(tokens: Dict[str, List[str]], user_id: str) -> None:
    """Mutates tokens['expanded'] in place with real tags from this user's own
    library that are semantically close (via CLIP embeddings) to any query
    word that isn't already one of those tags -- e.g. "puppy" expands to
    "dog" if that's what the library's photos are actually tagged with. Reads
    two precomputed caches only (a static common-word vocabulary table and
    this user's ipworker-built tag-embedding index); never runs live model
    inference, so it's safe to call from the backend role, which never loads
    real CLIP (see docs/ipworker-architecture.md and storage_utils.py's
    "Per-user tag-embedding index" section for the full design)."""
    all_tokens = tokens.get('all') or []
    if not all_tokens:
        return
    tag_index = get_user_tag_embedding_index(user_id, allow_refresh=False)
    if not tag_index or not tag_index.get('tags'):
        return
    known_tags = set(tag_index['tags'])
    expanded = tokens.setdefault('expanded', [])
    seen = set(all_tokens) | set(expanded)
    for token in all_tokens:
        if token in known_tags:
            continue  # already an exact match, no expansion needed
        word_embedding = vision_utils.common_word_embedding(token)
        if not word_embedding:
            continue  # outside the fixed static vocabulary -- no expansion, not an error
        for tag in nearest_tags_for_word(word_embedding, tag_index, top_k=3, min_similarity=TAG_EMBEDDING_EXPANSION_MIN_SIMILARITY):
            if tag not in seen:
                expanded.append(tag)
                seen.add(tag)


def _shared_names_in_batch(names_set: set, user_id: str) -> set:
    """Which of ``names_set`` are content-addressed blobs still referenced by
    another library, so their blobs must NOT be deleted.

    Uses the filename-owners index (PartitionKey=filename) -- one small,
    partition-scoped query per name -- instead of a full list_entities() scan
    of the whole multi-tenant metadata table (every row of every user's every
    photo, unfiltered). That scan was the dominant cost of bulk deletes on a
    large table; see _query_filename_owners in storage_utils.py, which uses
    the same index on the upload path. Falls back to the old full scan only
    if the index table isn't configured."""
    shared: set = set()
    if not names_set:
        return shared
    if filename_owners_table_client is not None:
        def _check(name: str) -> Optional[str]:
            try:
                rows = list(filename_owners_table_client.query_entities(f"PartitionKey eq '{_escape_odata(name)}'"))
            except Exception:
                return None
            if any(str(row.get('RowKey') or '') != user_id for row in rows):
                return name
            return None
        # Each name is an independent point-scoped query -- pure network I/O
        # wait, so running them concurrently rather than one at a time is a
        # large, low-risk throughput win (same shape as DELETE_IO_CONCURRENCY's
        # other call sites in the delete path).
        with ThreadPoolExecutor(max_workers=DELETE_IO_CONCURRENCY) as executor:
            for name in executor.map(_check, names_set):
                if name:
                    shared.add(name)
        return shared
    if metadata_table_client is None:
        return shared
    try:
        # Project only the keys we need so a large multi-tenant table doesn't
        # pull full photo metadata into memory for a delete. list_entities() is
        # the canonical whole-table scan (the sharing check is inherently
        # cross-partition since blobs are content-addressed and dedup'd).
        rows = metadata_table_client.list_entities(select=['PartitionKey', 'RowKey'])
        for row in rows:
            row_key = str(row.get('RowKey') or '')
            if row_key in names_set and str(row.get('PartitionKey') or '') != user_id:
                shared.add(row_key)
    except Exception as exc:
        app.logger.warning('Shared-name batch check failed for %s: %s', user_id, exc)
    return shared


def _face_rows_under_mutation(user_id: str, generations: Dict[str, str], *, select=None) -> List[Dict]:
    """Exhaust the authoritative scan under leases; paging failures propagate.

    Renew periodically, not per row, to keep a large scan bounded in Table
    writes. If one page outlasts a lease, the final renewal fails before any
    source mutation or complete-index publication can happen.
    """
    renewed_at = time.monotonic()
    rows = []
    query = f"PartitionKey eq '{_escape_odata(user_id)}'"
    if len(generations) == 1:
        filename = next(iter(generations))
        query += f" and filename eq '{_escape_odata(filename)}'"
    for row in face_table_client.query_entities(query, select=select):
        if time.monotonic() - renewed_at >= 30:
            _renew_face_filename_mutations(user_id, generations)
            renewed_at = time.monotonic()
        if str(row.get('filename') or '') in generations:
            rows.append(row)
    _renew_face_filename_mutations(user_id, generations, force=True)
    return rows


def _batch_remove_faces_for_filenames(user_id: str, names_set: set) -> set:
    """Delete all face rows for ``names_set`` and reconcile affected people in a
    single pass. Returns the set of person_ids that were deleted (emptied),
    so dangling references can be stripped from surviving photos.

    Replaces the per-file ``_remove_faces_for_filename`` (which scanned the whole
    face AND person tables for every file) with one scan of each."""
    deleted_person_ids: set = set()
    if not names_set:
        return deleted_person_ids
    if face_table_client is None:
        raise RuntimeError('Face storage unavailable for cleanup')
    with _face_filename_mutations(user_id, names_set) as generations:
        face_rows = _face_rows_under_mutation(user_id, generations, select=FACE_SUMMARY_COLUMNS)
        removed_face_ids = {str(row['RowKey']) for row in face_rows if row.get('RowKey')}
        updated_people = set()
        # Reconcile shadows BEFORE deleting source rows. A failed operation
        # leaves source rows discoverable for a retry under a dirty generation.
        if removed_face_ids and person_table_client is not None:
            # Only faceIds/name are needed to reconcile (and upsert_entity merges just these columns);
            # without a projection every cluster's repEmbedding came along -- gigabytes at tens of
            # thousands of clusters.
            try:
                people = list(table_scan.scan_partition(
                    person_table_client.query_entities, f"PartitionKey eq '{_escape_odata(user_id)}'",
                    select=PERSON_LIGHT_COLUMNS))
            except TypeError:
                people = list(person_table_client.query_entities(f"PartitionKey eq '{_escape_odata(user_id)}'"))
            _renew_face_filename_mutations(user_id, generations)
            for person in people:
                person_id = str(person.get('RowKey') or '')
                if not person_id:
                    continue
                face_ids = json.loads(person.get('faceIds', '[]') or '[]')
                next_face_ids = [fid for fid in face_ids if str(fid) not in removed_face_ids]
                if next_face_ids == face_ids:
                    continue
                _renew_face_filename_mutations(user_id, generations)
                for removed_fid in set(face_ids) & removed_face_ids:
                    _remove_face_person_member(person_id, str(removed_fid))
                _renew_face_filename_mutations(user_id, generations)
                if next_face_ids:
                    person['faceIds'] = json.dumps(next_face_ids)
                    person_table_client.upsert_entity(person)
                    updated_people.add(person_id)
                else:
                    try:
                        person_table_client.delete_entity(partition_key=user_id, row_key=person_id)
                    except ResourceNotFoundError:
                        pass
                    deleted_person_ids.add(person_id)

        rows_by_filename = {name: [] for name in generations}
        for row in face_rows:
            rows_by_filename[str(row.get('filename') or '')].append(row)

        def _delete_filename_faces(filename: str) -> None:
            generation = generations[filename]
            # Parallelize filenames, never CAS-renew the SAME generation from
            # competing threads. A partial delete failure propagates to scope.
            for row in rows_by_filename[filename]:
                face_id = str(row.get('RowKey') or '')
                if not face_id:
                    raise ValueError('Face row has no ID')
                _renew_face_filename_write(user_id, filename, generation)
                _remove_face_person_member(str(row.get('personId') or ''), face_id)
                _renew_face_filename_write(user_id, filename, generation)
                delete_face_embeddings_entry(user_id, face_id, strict=True)
                _renew_face_filename_write(user_id, filename, generation)
                try:
                    face_table_client.delete_entity(partition_key=user_id, row_key=face_id)
                except ResourceNotFoundError:
                    pass

        with ThreadPoolExecutor(max_workers=DELETE_IO_CONCURRENCY) as executor:
            list(executor.map(_delete_filename_faces, generations))
        for person_id in updated_people:
            _renew_face_filename_mutations(user_id, generations)
            _update_person_rep_embedding(user_id, person_id)
        for filename, generation in generations.items():
            _renew_face_filename_write(user_id, filename, generation)
            _finish_face_filename_write(user_id, filename, generation, [])
    return deleted_person_ids


def _extract_job_filename(base: str, user_id: str) -> str:
    """Pull the filename segment out of a structured processing job key such as
    ``processing:{user}:{filename}:...`` or ``{user}:{filename}:...``."""
    if not base:
        return ''
    for prefix in (f'processing:{user_id}:', f'{user_id}:'):
        if base.startswith(prefix):
            return base[len(prefix):].split(':', 1)[0]
    return ''


def _batch_remove_job_rows(user_id: str, names_set: set) -> int:
    """Delete stale job-status rows for any filename in ``names_set`` in a
    single scan of the user's own jobs partition (vs. one scan per file).

    Per-file jobs are userId-partitioned (see _job_partition_key), so this is
    a scoped partition query instead of the fleet-wide 200k+-row scan this
    used to share with _has_active_clustering_job / library-scoped job types
    never correlate to an individual filename anyway."""
    if jobs_table_client is None or not names_set:
        return 0
    try:
        rows = list(jobs_table_client.query_entities(f"PartitionKey eq '{_escape_odata(user_id)}'"))
    except Exception:
        return 0
    matched_row_keys = []
    for row in rows:
        row_key = str(row.get('RowKey') or '')
        job_id = str(row.get('jobId') or '')
        correlation_id = str(row.get('correlationId') or '')
        matches = (
            str(row.get('filename') or '') in names_set
            or correlation_id in names_set
            or row_key in names_set
            or any(
                _extract_job_filename(base, user_id) in names_set
                for base in (job_id, row_key, correlation_id)
            )
        )
        if matches:
            matched_row_keys.append(row_key)
    failed = _batch_delete_table_entities(jobs_table_client, user_id, matched_row_keys)
    return len(matched_row_keys) - len(failed)


def _batch_remove_filenames_from_albums(user_id: str, names_set: set) -> None:
    """Strip every filename in ``names_set`` from the user's albums, upserting
    each changed album once (vs. re-scanning all albums per file)."""
    if albums_table_client is None or not names_set:
        return
    try:
        rows = list(albums_table_client.query_entities(f"PartitionKey eq '{_escape_odata(user_id)}'"))
    except Exception:
        return
    for row in rows:
        if not album_store.remove(row, list(names_set)):
            continue
        try:
            albums_table_client.upsert_entity(row)
        except Exception:
            pass


def _batch_delete_upload_temp_files(names_set: set) -> set:
    """Remove any staged upload temp files for the batch in a single directory
    listing (vs. one listdir per file). Returns the set of names whose temp
    files were removed."""
    removed_names: set = set()
    if not names_set:
        return removed_names
    temp_dir = os.path.abspath(UPLOAD_TMP_DIR)
    try:
        if not os.path.isdir(temp_dir):
            return removed_names
        entries = os.listdir(temp_dir)
    except OSError:
        return removed_names
    for entry in entries:
        if entry.endswith('.lock'):
            continue
        # Staged files are named "{uploadId}__{filename}".
        suffix_start = entry.find('__')
        name = entry[suffix_start + 2:] if suffix_start != -1 else entry
        if name not in names_set:
            continue
        path = os.path.abspath(os.path.join(temp_dir, entry))
        if not path.startswith(temp_dir + os.sep):
            continue
        try:
            os.remove(path)
            removed_names.add(name)
        except OSError:
            pass
    return removed_names


def _purge_orphaned_photo_data(user_id: str, *, dry_run: bool = True) -> Dict:
    """Cross-reference photometadata and photofaces against actual blobs in the
    images container. Any metadata or face row whose physical blob no longer
    exists is considered orphaned and will be deleted (or reported in dry-run).

    Uses blob storage as the source of truth: if the original image blob is gone,
    all associated metadata, face rows, and person records are stale and removed."""
    result: Dict = {
        'dryRun': dry_run,
        'blobsFound': 0,
        'metadataRowsChecked': 0,
        'orphanedFilenames': [],
        'orphanedMetadataDeleted': 0,
        'orphanedFaceRows': 0,
        'orphanedFacesDeleted': 0,
        'personRecordsDeleted': 0,
        'errors': [],
    }

    if blob_service_client is None or metadata_table_client is None:
        result['errors'].append('Storage not configured')
        return result

    # Step 1: build the set of real blobs (source of truth)
    try:
        container = blob_service_client.get_container_client(BLOB_IMAGE_CONTAINER)
        real_blobs: set = {b.name for b in container.list_blobs()}
        result['blobsFound'] = len(real_blobs)
    except Exception as exc:
        app.logger.exception('Purge: failed to list blobs')
        result['errors'].append('Failed to list blobs')
        return result

    # Step 2: find metadata rows with no backing blob
    try:
        user_meta_rows = list(metadata_table_client.query_entities(
            f"PartitionKey eq '{_escape_odata(user_id)}'",
            select=['PartitionKey', 'RowKey', 'anonymousImageId', 'processing_state'],
        ))
    except Exception as exc:
        app.logger.exception('Purge: failed to query metadata')
        result['errors'].append('Failed to query metadata')
        return result

    orphaned_filenames: set = set()
    purged_filenames: set = set()
    for row in user_meta_rows:
        result['metadataRowsChecked'] += 1
        if row.get('processing_state') == 'deleted':
            # Already in trash -- its blob is untouched and expected to still
            # be present, so it's not orphaned, just not purge-eligible yet
            # (the retention sweep owns that, once TRASH_RETENTION_DAYS is up).
            continue
        filename = str(row.get('RowKey') or '')
        if not filename:
            continue
        blob_name = _blob_name_from_metadata(row, filename)
        if blob_name not in real_blobs:
            orphaned_filenames.add(filename)
            result['orphanedFilenames'].append(filename)
            if not dry_run:
                try:
                    metadata_table_client.delete_entity(partition_key=user_id, row_key=filename)
                    result['orphanedMetadataDeleted'] += 1
                except Exception as exc:
                    app.logger.warning('Purge: metadata delete failed for %s: %s', filename, exc)
                    result['errors'].append(f'metadata delete failed for {filename}')
                else:
                    purged_filenames.add(filename)

    if purged_filenames:
        # The rows are gone, so albums must forget them and the indexes must
        # rebuild; otherwise album counts and cached listings keep the photo.
        _batch_remove_filenames_from_albums(user_id, purged_filenames)
        _invalidate_metadata_scan_cache(user_id)
        try:
            touch_user_search_indexes_state(user_id, filenames=purged_filenames)
        except Exception:
            app.logger.warning('Purge: could not mark indexes dirty for %s', user_id, exc_info=True)

    if not orphaned_filenames:
        return result

    # Step 3: count (dry-run) or delete face rows for orphaned photos
    if face_table_client is None:
        if not dry_run and result['orphanedMetadataDeleted'] > 0:
            result['errors'].append(
                'face_table not configured: metadata rows were deleted but face rows and '
                'person records were not cleaned up'
            )
        return result

    if dry_run:
        try:
            face_rows = list(face_table_client.query_entities(
                f"PartitionKey eq '{_escape_odata(user_id)}'",
                select=['RowKey', 'filename'],
            ))
            result['orphanedFaceRows'] = sum(
                1 for f in face_rows if str(f.get('filename') or '') in orphaned_filenames
            )
        except Exception as exc:
            app.logger.exception('Purge: failed to count orphaned face rows')
            result['errors'].append('Failed to count orphaned face rows')
    else:
        try:
            face_rows_before = list(face_table_client.query_entities(
                f"PartitionKey eq '{_escape_odata(user_id)}'",
                select=['RowKey', 'filename'],
            ))
            orphaned_face_count = sum(
                1 for f in face_rows_before if str(f.get('filename') or '') in orphaned_filenames
            )
            deleted_person_ids = _batch_remove_faces_for_filenames(user_id, orphaned_filenames)
            face_rows_after = list(face_table_client.query_entities(
                f"PartitionKey eq '{_escape_odata(user_id)}'",
                select=['RowKey', 'filename'],
            ))
            remaining_orphaned = sum(
                1 for f in face_rows_after if str(f.get('filename') or '') in orphaned_filenames
            )
            # If any remain, they failed to delete — report them
            if remaining_orphaned:
                result['errors'].append(f'{remaining_orphaned} face row(s) could not be deleted')
            result['orphanedFacesDeleted'] = orphaned_face_count - remaining_orphaned
            result['personRecordsDeleted'] = len(deleted_person_ids)
        except Exception as exc:
            app.logger.exception('Purge: face/person cleanup failed')
            result['errors'].append('Face/person cleanup failed')

    return result


def _maybe_enqueue_coalesced_rerun(job_id: Optional[str], user_id: str) -> None:
    """After a clustering job reaches a terminal state, check whether it was
    flagged (via _mark_clustering_job_rerun_requested) while it ran and, if
    so, fire exactly one follow-up job to pick up whatever queued up meanwhile.
    """
    if not job_id:
        return
    row = _get_job_row(user_id, job_id)
    if row is None:
        return
    if not row.get('rerunRequested'):
        return
    if not _clustering_maintenance_due(user_id):
        return
    _enqueue_clustering_job(user_id, job_type='people_cluster', payload={'trigger': 'coalesced_rerun'})


def _handle_clustering_queue_payload(payload: Dict, job_id: str, user_id: str, job_type: str,
                                     *, incremental_assign=None, prepared=None) -> None:
    if payload.get('type') == 'upload_session_expiry':
        # Acknowledge legacy messages accidentally delivered to this queue.
        # No expiry consumer remains; Core recovers sessions on user traffic.
        return
    if payload.get('type') == 'upload_wave_stage':
        from wave_runtime import consume
        return consume(payload)
    if payload.get('type') == 'processing_artifact_cleanup':
        from processing_cleanup import run_artifact_cleanup
        return run_artifact_cleanup(payload)
    if payload.get('type') == SHARE_SNAPSHOT_JOB_TYPE:
        return _run_share_snapshot_job(payload)
    if payload.get('type') == grid_images.JOB_TYPE:
        return _run_grid_image_job(payload)
    from wave_policy import legacy_message_suppressed
    if legacy_message_suppressed(jobs_table_client,user_id,payload):
        return
    if not user_id:
        return
    if job_type == PREVIEW_JOB_TYPE:
        filename = _validate_media_filename(str(payload.get('filename') or ''))
        if filename and is_video_file(filename):
            if job_id:
                _upsert_job_status(job_id, user_id, PREVIEW_JOB_TYPE, 'done', filename=filename)
            return
        if not filename:
            if job_id:
                _upsert_job_status(job_id, user_id, PREVIEW_JOB_TYPE, 'failed', error='invalid filename')
            return
        metadata = _get_metadata_entity(user_id, filename)
        if metadata is None:
            if job_id:
                _upsert_job_status(job_id, user_id, PREVIEW_JOB_TYPE, 'failed', error='metadata not found', filename=filename)
            return
        if job_id:
            _upsert_job_status(job_id, user_id, PREVIEW_JOB_TYPE, 'running', filename=filename)
        try:
            # Anonymized photos are stored under the anonymous UUID; read from and
            # cache the derived preview under the same physical blob name so the
            # preview cache also stays free of the original filename.
            physical_name = _blob_name_from_metadata(metadata, filename)
            image_bytes = download_media_bytes('image', physical_name)
            preview_bytes = convert_image_to_jpeg(image_bytes, filename)
            if not preview_bytes or not _looks_like_jpeg(preview_bytes):
                raise RuntimeError('preview conversion produced invalid jpeg')
            preview_blob = _preview_cache_blob_name(physical_name)
            upload_media_file('thumbnail', preview_blob, preview_bytes, 'image/jpeg')
            _update_metadata_entity_fields(user_id, filename, {'preview_status': 'done'})
            if job_id:
                _upsert_job_status(
                    job_id,
                    user_id,
                    PREVIEW_JOB_TYPE,
                    'done',
                    filename=filename,
                    result={'previewBlob': preview_blob, 'bytes': len(preview_bytes)},
                )
        except Exception as exc:
            worker_logger.exception('Async preview generation failed for %s', filename)
            _update_metadata_entity_fields(user_id, filename, {'preview_status': 'failed'})
            if job_id:
                _upsert_job_status(job_id, user_id, PREVIEW_JOB_TYPE, 'failed', error='Preview generation failed', filename=filename)
        return

    if job_type == 'library_clean':
        target_library_id = str(payload.get('libraryId') or user_id)
        if job_id:
            _upsert_job_status(job_id, user_id, 'library_clean', 'running', libraryId=target_library_id)

        # Refresh updatedAt periodically while _execute_library_clean is still
        # walking the library's partition -- without this, a large-enough
        # library (many rows x several sequential blob/table deletes each)
        # can legitimately run past CLUSTERING_ACTIVE_JOB_STALE_MINUTES, and
        # /api/jobs/status's staleness sweep force-flips a perfectly healthy,
        # still-running clean to 'failed' ("worker restarted or timed out").
        # Mirrors the same fix already applied to the clustering job branches
        # and _execute_library_download's _live_progress_heartbeat -- see
        # CLUSTERING_JOB_HEARTBEAT_SECONDS's comment.
        stop_heartbeat = threading.Event()

        def _send_heartbeat() -> None:
            while not stop_heartbeat.wait(CLUSTERING_JOB_HEARTBEAT_SECONDS):
                if job_id:
                    try:
                        _upsert_job_status(job_id, user_id, 'library_clean', 'running', libraryId=target_library_id)
                    except Exception:
                        worker_logger.exception('Failed to send library clean job heartbeat')

        heartbeat_thread = threading.Thread(target=_send_heartbeat, daemon=True)
        heartbeat_thread.start()
        try:
            summary = _run_library_clean(target_library_id, job_id)
            if library_store is not None:
                library_store.set_cleanup_completed(
                    target_library_id,
                    int(summary.get('photosDeleted') or 0),
                    int(summary.get('blobsDeleted') or 0),
                )
            _notify_cleanup_completed(target_library_id, summary)
            if job_id:
                _upsert_job_status(job_id, user_id, 'library_clean', 'done', result=summary, libraryId=target_library_id)
        except Exception as exc:
            worker_logger.exception('Library clean failed for %s', target_library_id)
            reason = _library_clean_failure_reason(exc)
            if library_store is not None:
                library_store.set_cleanup_failed(target_library_id, reason)
            if job_id:
                _upsert_job_status(job_id, user_id, 'library_clean', 'failed', error=reason, libraryId=target_library_id,
                                   errorDetail=f'{type(exc).__name__}: {exc}'[:500])
        finally:
            stop_heartbeat.set()
            heartbeat_thread.join(timeout=5)
        return

    if job_type == 'library_download':
        target_library_id = str(payload.get('libraryId') or user_id)
        library_name = str(payload.get('libraryName') or '')
        if job_id:
            _upsert_job_status(job_id, user_id, 'library_download', 'running', libraryId=target_library_id)
        try:
            summary = _execute_library_download(target_library_id, library_name, job_id=job_id, user_id=user_id)
            if job_id:
                _upsert_job_status(job_id, user_id, 'library_download', 'done', result=summary, libraryId=target_library_id)
        except Exception as exc:
            worker_logger.exception('Library download failed for %s', target_library_id)
            if job_id:
                _upsert_job_status(job_id, user_id, 'library_download', 'failed', error='Library download failed', libraryId=target_library_id)
        return

    if (PEOPLE_ASSIGNMENT_ENGINE == 'faiss' and job_type == 'people_cluster'
            and payload.get('trigger') == 'upload_face_ready'):
        # Drain old upload-maintenance messages without restarting DBSCAN.
        if job_id:
            _upsert_job_status(job_id, user_id, job_type, 'done',
                               result={'skipped': 'live_faiss_assignment'})
        return

    if job_type == 'people_incremental_assign':
        # Handled here (before the _clustering_job_types() gate below, and
        # its shared per-job-type 'running' status upsert + coalesced-rerun
        # finally block) since these jobs carry no job_id -- see
        # _enqueue_incremental_assign_job for why. Re-fetches metadata and
        # face_ids fresh from storage rather than trusting anything from the
        # enqueue-time request, since this may run long after that request
        # returned.
        if prepared is None:
            prepared = _prepare_incremental_assignment(payload, user_id)
        # prepared is a list -- a message may carry many filenames (see
        # _buffer_incremental_assign_filename). An exception on any one
        # filename re-raises immediately, same as before this could ever
        # batch: the whole message (now possibly many filenames) survives
        # for redelivery rather than being falsely acked. Already-assigned
        # filenames from this same attempt are idempotent on retry --
        # _prepare_incremental_assignment re-derives face_ids fresh and
        # finds nothing left to do for them.
        for filename, face_ids in prepared:
            try:
                if face_ids:
                    if incremental_assign is None:
                        _assign_faces_to_people_incrementally(user_id, filename, face_ids)
                    else:
                        incremental_assign(filename, face_ids)
                elif PEOPLE_ASSIGNMENT_ENGINE == 'faiss':
                    # A prior attempt may have stamped all faces then failed its
                    # projection. Redelivery must finish that remaining work.
                    _live_faiss_metadata_update(user_id, filename)
            except Exception:
                worker_logger.exception('Incremental face-to-person assignment failed for %s/%s', user_id, filename)
                raise
        return

    if job_type == 'ipwork_release':
        _run_ipwork_release_job(user_id, str(payload.get('reason') or ''), force=payload.get('force') is True)
        return

    if job_type == 'ipwork_release_check':
        _run_ipwork_release_check_job(user_id, job_id or _ipwork_release_check_job_id(user_id))
        return

    if job_type in ('index_build', 'vector_index_rebuild'):
        scope = 'vector' if job_type == 'vector_index_rebuild' else str(payload.get('scope') or 'full')
        if (job_type == 'vector_index_rebuild'
                or os.getenv('APP_ROLE', 'core').strip().lower() != 'index-worker'
                or not payload.get('maintenanceKey')):
            # Forward legacy messages only after durable intent acceptance.
            # Failure raises so the original queue receipt is not acknowledged.
            if enqueue_index_build(user_id, reason='legacy-index-handoff', scope=scope) == 'unavailable':
                raise RuntimeError('Index handoff unavailable')
            target = _index_build_job_id(user_id) + (f'-{scope}' if scope != 'full' else '')
            if job_id and job_id != target:
                _upsert_job_status(job_id, user_id, INDEX_BUILD_JOB_TYPE, 'done',
                                   indexScope=scope, forwardedTo=target)
        else:
            return _run_index_maintenance_payload(payload)
        return

    if job_type == 'photo_soft_delete':
        try:
            _run_photo_soft_delete_job(
                user_id,
                job_id,
                str(payload.get('payloadBlobName') or ''),
            )
        except Exception:
            worker_logger.exception('Bulk photo delete failed for %s', user_id)
            raise
        return

    if job_type == 'photo_hard_delete':
        try:
            _run_photo_hard_delete_job(
                user_id,
                job_id,
                str(payload.get('payloadBlobName') or ''),
            )
        except Exception:
            worker_logger.exception('Bulk photo purge failed for %s', user_id)
            raise
        return

    if job_type == 'library_delete_purge':
        library_id = str(payload.get('libraryId') or user_id)
        try:
            # Same sign-off as Clean library: without it the purge's quiesced
            # cleanup refuses every deleted library's data.
            import automatic_index_updates as automatic
            with automatic.self_quiesced(library_id, operation='library_delete_purge', reason=job_id or 'library_delete_purge'):
                _purge_library_data(library_id)
            invalidate_user_vector_index_cache(library_id)
            invalidate_user_lexical_index_cache(library_id)
        except Exception:
            worker_logger.exception('Library purge failed for %s', library_id)
        return

    if job_type == 'people_admin_repair':
        # Backs the Tools/Workbench dry-run+apply repair actions (dedupe,
        # suppress-suspicious, unblock-low-confidence, rebuild-people-index,
        # repair-stale-memberships, purge-orphaned). These used to run
        # synchronously on a backend request thread -- full-account face/
        # photo scans that could take long enough to force backend's own
        # container sizing up to cover a worst-case single request, even
        # though ordinary gallery browsing never hits this code path. Moved
        # here so backend can be sized for browsing traffic instead.
        action = str(payload.get('action') or '')
        dry_run = _coerce_bool(payload.get('dryRun', True))
        handlers = {
            'dedupe_faces': _dedupe_duplicate_faces,
            'suppress_suspicious': _suppress_suspicious_faces,
            'unblock_low_confidence': _unblock_low_confidence_faces,
            'rebuild_people_index': _rebuild_photo_people_index,
            'repair_stale_memberships': _repair_face_memberships,
            'purge_orphaned': _purge_orphaned_photo_data,
        }
        handler = handlers.get(action)
        if job_id:
            _upsert_job_status(job_id, user_id, 'people_admin_repair', 'running', action=action)
        if handler is None:
            if job_id:
                _upsert_job_status(job_id, user_id, 'people_admin_repair', 'failed', error='unknown repair action', action=action)
            return
        try:
            result = handler(user_id, dry_run=dry_run)
            if job_id:
                _upsert_job_status(job_id, user_id, 'people_admin_repair', 'done', result=result, action=action)
        except Exception:
            worker_logger.exception('Admin repair action %s failed for %s', action, user_id)
            if job_id:
                _upsert_job_status(job_id, user_id, 'people_admin_repair', 'failed', error='Repair action failed', action=action)
        return

    if not (job_type in _clustering_job_types() and _people_features_available()):
        return
    if job_id:
        _upsert_job_status(job_id, user_id, 'clustering', 'running')

    # Refresh updatedAt periodically while the branches below are still
    # computing -- see CLUSTERING_JOB_HEARTBEAT_SECONDS's comment. Started
    # unconditionally (even without a job_id, where the writes below are
    # cheap no-ops) so every branch is covered uniformly, same as the
    # message-lease-renewal thread this mirrors.
    stop_heartbeat = threading.Event()

    def _send_heartbeat() -> None:
        while not stop_heartbeat.wait(CLUSTERING_JOB_HEARTBEAT_SECONDS):
            if job_id:
                try:
                    _upsert_job_status(job_id, user_id, 'clustering', 'running')
                except Exception:
                    worker_logger.exception('Failed to send clustering job heartbeat')

    heartbeat_thread = threading.Thread(target=_send_heartbeat, daemon=True)
    heartbeat_thread.start()
    try:
        if job_type == 'people_cluster':
            eps, min_samples = _resolve_people_cluster_job_params(payload.get('eps', PEOPLE_CLUSTER_EPS), payload.get('minSamples', 2))
            result = cluster_user_faces(user_id, eps=eps, min_samples=min_samples)
            if job_id:
                if result.get('error'):
                    _upsert_job_status(job_id, user_id, 'clustering', 'failed', error=str(result.get('error')), result=result)
                else:
                    clusters = result.get('clusters') or {}
                    stale_cleanup = _cleanup_stale_people_state(user_id)
                    summary = {
                        'createdPeople': len(result.get('created', [])),
                        'clusterCount': len(clusters) if isinstance(clusters, dict) else 0,
                        'faceCount': sum(len(value) for value in clusters.values()) if isinstance(clusters, dict) else 0,
                        'stalePeopleRemoved': int(stale_cleanup.get('deletedEmptyPeople') or 0),
                        'staleReferencesRemoved': int(stale_cleanup.get('removedStaleReferences') or 0),
                        'orphanedOwnersCleared': int(stale_cleanup.get('orphanedFaceOwnersCleared') or 0),
                    }
                    if payload.get('trigger') == 'coalesced_rerun':
                        summary['isIntermediate'] = True
                    _upsert_job_status(job_id, user_id, 'clustering', 'done', result=summary)
        elif job_type == 'people_recluster':
            plan = _build_people_recluster_plan(user_id, allow_reassign_confirmed=bool(payload.get('allowReassignConfirmed', False)))
            if plan.get('error'):
                if job_id:
                    _upsert_job_status(job_id, user_id, 'clustering', 'failed', error=str(plan.get('error')), result=plan)
            else:
                apply_result = {'processed': 0, 'failed': 0}
                if plan.get('assignments') and plan.get('people'):
                    snapshot_id = _create_people_repair_snapshot(
                        user_id,
                        snapshot_prefix='recluster-snapshot',
                        kind='recluster_snapshot',
                    )
                    apply_result = _apply_people_recluster_plan(user_id, plan)
                    apply_result['snapshotId'] = snapshot_id
                stale_cleanup = _cleanup_stale_people_state(user_id)
                if job_id:
                    result_summary = {
                        'processed': int(apply_result.get('processed') or 0),
                        'failed': int(apply_result.get('failed') or 0),
                        'peopleAlbums': len(plan.get('created', [])),
                        'detectedFaces': len(plan.get('assignments', {})),
                        'candidateFaces': int(plan.get('candidateFaces') or 0),
                        'skippedConfirmedFaces': int(plan.get('skippedConfirmedFaces') or 0),
                        'stalePeopleRemoved': int(stale_cleanup.get('deletedEmptyPeople') or 0),
                        'staleReferencesRemoved': int(stale_cleanup.get('removedStaleReferences') or 0),
                        'orphanedOwnersCleared': int(stale_cleanup.get('orphanedFaceOwnersCleared') or 0),
                        'snapshotId': str(apply_result.get('snapshotId') or ''),
                    }
                    if int(apply_result.get('failed') or 0) > 0:
                        _upsert_job_status(
                            job_id,
                            user_id,
                            'clustering',
                            'failed',
                            error='Failed to apply recluster plan',
                            result=result_summary,
                        )
                    else:
                        _upsert_job_status(
                            job_id,
                            user_id,
                            'clustering',
                            'done',
                            result=result_summary,
                        )
        elif job_type == 'people_propagate':
            person_id = str(payload.get('personId') or '')
            if not person_id:
                if job_id:
                    _upsert_job_status(job_id, user_id, 'clustering', 'failed', error='missing personId')
                return
            try:
                propagation = _propagate_person_identity(user_id, person_id, apply=True, collect_suggestions=False)
            except Exception as exc:
                worker_logger.exception('Async identity propagation failed for %s', person_id)
                if job_id:
                    _upsert_job_status(job_id, user_id, 'clustering', 'failed', error='Identity propagation failed')
                return
            worker_logger.info('Identity propagation for %s: %s', person_id, _propagation_summary(propagation))
            if job_id:
                if propagation.get('error'):
                    _upsert_job_status(job_id, user_id, 'clustering', 'failed', error=str(propagation['error']))
                else:
                    _upsert_job_status(job_id, user_id, 'clustering', 'done', result=_propagation_summary(propagation))
        elif job_type == 'people_propagate_batch':
            person_ids = payload.get('personIds')
            if not isinstance(person_ids, list) or not person_ids:
                if job_id:
                    _upsert_job_status(job_id, user_id, 'clustering', 'failed', error='missing personIds')
                return
            total_assigned = 0
            total_repaired = 0
            failed_ids: List[str] = []
            for raw_pid in person_ids:
                pid = str(raw_pid)
                try:
                    propagation = _propagate_person_identity(user_id, pid, apply=True, collect_suggestions=False)
                except Exception:
                    worker_logger.exception('Async batch identity propagation failed for %s', pid)
                    failed_ids.append(pid)
                    continue
                worker_logger.info('Identity propagation for %s: %s', pid, _propagation_summary(propagation))
                if propagation.get('error'):
                    failed_ids.append(pid)
                    continue
                total_assigned += int(propagation.get('autoAssignedCount') or 0)
                total_repaired += int(propagation.get('repairedCount') or 0)
            if job_id:
                if failed_ids and len(failed_ids) == len(person_ids):
                    _upsert_job_status(job_id, user_id, 'clustering', 'failed', error=f'propagation failed for all {len(failed_ids)} people')
                else:
                    _upsert_job_status(
                        job_id,
                        user_id,
                        'clustering',
                        'done',
                        result={
                            'autoAssignedFaces': total_assigned,
                            'repairedFaces': total_repaired,
                            'peopleCount': len(person_ids),
                            'failedCount': len(failed_ids),
                        },
                    )
    finally:
        stop_heartbeat.set()
        heartbeat_thread.join(timeout=5)
        _maybe_enqueue_coalesced_rerun(job_id, user_id)
        # A clustering run changes people/albums; this (not an upload) is what
        # makes the heavy indexes worth rebuilding.
        try:
            _trigger_indexer_rebuild(user_id, reason='clustering-run', scope='people')
        except Exception:
            worker_logger.exception('Post-clustering index rebuild trigger failed for %s', user_id)


def _clustering_log_filename_summary(payload) -> str:
    """Single display value for log lines that historically assumed one
    filename per message -- a people_incremental_assign message may now
    carry many (see _buffer_incremental_assign_filename)."""
    if not isinstance(payload, dict):
        return ''
    if payload.get('type') == 'people_incremental_assign':
        filenames = _incremental_assign_message_filenames(payload)
        if not filenames:
            return ''
        if len(filenames) == 1:
            return filenames[0]
        return f'{filenames[0]} (+{len(filenames) - 1} more)'
    return str(payload.get('filename') or '')


def _incremental_assign_message_filenames(payload) -> List[str]:
    """Back-compat message parsing: the producer now buffers many filenames
    per message (see _buffer_incremental_assign_filename) and sends
    'filenames' (a list), but an ipworker replica still on an older deploy
    during a rolling rollout may send the legacy single 'filename'."""
    raw = payload.get('filenames')
    if isinstance(raw, list) and raw:
        return [str(f) for f in raw if f]
    legacy = str(payload.get('filename') or '').strip()
    return [legacy] if legacy else []


def _prepare_incremental_assignment(payload, user_id) -> List[Tuple[str, List[str]]]:
    """Fresh per-photo preparation for every filename this message carries
    (one, or many -- see _incremental_assign_message_filenames); independent
    reads may overlap in a batch. Non-clusterable files report bounded skip
    reasons; preparation exceptions still propagate for queue retry."""
    if not _people_features_available():
        for name in _incremental_assign_message_filenames(payload):
            processing_diagnostics.file_event('cluster_skipped', user_id, name,
                role='cluster', reason='features_disabled')
        return []
    prepared: List[Tuple[str, List[str]]] = []
    for raw_filename in _incremental_assign_message_filenames(payload):
        filename = _validate_media_filename(raw_filename)
        if not filename:
            processing_diagnostics.file_event('cluster_skipped', user_id, raw_filename,
                role='cluster', reason='invalid_filename')
            continue
        metadata = _get_metadata_entity(user_id, filename)
        reason = _incremental_assignment_skip_reason(metadata)
        if reason:
            processing_diagnostics.file_event('cluster_skipped', user_id, filename, role='cluster', reason=reason)
            continue
        prepared.append((filename, _face_ids_awaiting_person_assignment(user_id, filename)))
    return prepared


def _poll_clustering_queue_once(
    queue_client, queue_name: str, max_retries: int, deadletter_queue_client=None, *, dispatch=None,
) -> bool:
    """Receive and fully process at most one message from ``queue_client``.

    Factored out of run_clustering_worker so the same dequeue-count ceiling +
    lease-renewal + dispatch + delete logic can run against either the
    priority library-ops queue or the general clustering queue. Returns
    whether a message was found at all (whether it completed, errored, or was
    retained or dead-lettered for exceeding max_retries) -- callers use this to distinguish
    "this queue is empty, fall through to the next one" from "this queue had
    work", so the priority queue gets drained before the general one is ever
    touched in a given poll cycle.

    deadletter_queue_client: where an exhausted-retry message's body gets
    published before being deleted from ``queue_client`` -- each source queue
    gets its own dead-letter queue (passed explicitly by the caller, not
    derived from queue_name) so a human replaying one later knows which
    consumer it came from. Missing clients and publication failures retain
    the source message for retry instead of discarding the only copy.
    """
    try:
        messages = list(queue_client.receive_messages(
            messages_per_page=1,
            max_messages=1,
            visibility_timeout=CLUSTERING_WORKER_VISIBILITY_TIMEOUT_SECONDS,
        ))
    except ResourceNotFoundError:
        # The worker's startup creation can lose the race with a fresh deployment's storage permissions
        # (it swallows the error); create the queue now so polling recovers on its own.
        queue_client.create_queue()
        return False
    if not messages:
        processing_diagnostics.count(_queue_worker_role(), 'empty_receives')
        return False
    processing_diagnostics.count(_queue_worker_role(), 'received_messages', len(messages))
    return _process_clustering_queue_message(
        messages[0], queue_client, queue_name, max_retries, deadletter_queue_client, dispatch=dispatch)


def _queue_worker_role():
    return 'indexer' if os.getenv('APP_ROLE', '').strip().lower() == 'index-worker' else 'cluster'


@processing_diagnostics.measured(_queue_worker_role, 'message', state='processing')
def _process_clustering_queue_message(message, queue_client, queue_name, max_retries,
                                      deadletter_queue_client=None, *, dispatch=None):
    """Instrumented entry: one `scope_summary` line per queue message (wall time,
    storage round trips, duplicates, peak RSS) tagged with the job type."""
    role = _queue_worker_role()
    processing_diagnostics.message_event('cluster_started', message, role=role)
    job_type, user_id = '?', ''
    try:
        body = json.loads(getattr(message, 'content', '') or '{}')
        if isinstance(body, dict):
            job_type = str(body.get('type') or '?')
            user_id = str(body.get('user_id') or body.get('userId') or '')
    except Exception:
        pass
    if job_type == INDEX_BUILD_JOB_TYPE:
        max_retries = min(max_retries, INDEX_BUILD_MAX_RETRIES)
    processing_diagnostics.emit('cluster_job_started', role=role, job_type=job_type)
    with perf_instrumentation.scope(f'queue.{queue_name}.{job_type}', user=user_id,
                                    dequeue=getattr(message, 'dequeue_count', None)):
        return _process_clustering_queue_message_impl(
            message, queue_client, queue_name, max_retries, deadletter_queue_client, dispatch=dispatch)


def _process_clustering_queue_message_impl(message, queue_client, queue_name, max_retries,
                                           deadletter_queue_client=None, *, dispatch=None):
    """Existing per-message retry, renewal and success-only ack contract."""
    payload: Dict = {}
    job_id = ''
    user_id = ''
    job_type = ''

    dequeue_count = int(getattr(message, 'dequeue_count', 0) or 0)
    # Durable maintenance charges actual ledger claims, not duplicate queue
    # deliveries. Otherwise a healthy barrier wait can poison its intent here
    # before the worker gets a chance to consult notBefore/attempts.
    durable_index = False
    durable_wave = False
    try:
        candidate = json.loads(message.content or '{}')
        if isinstance(candidate, dict) and candidate.get('type') == 'upload_wave_stage':
            from wave_runtime import durable_stage_wake
            durable_wave = durable_stage_wake(candidate, jobs_table_client,
                os.getenv('APP_ROLE', 'core').strip().lower())
        if (isinstance(candidate, dict) and candidate.get('type') == INDEX_BUILD_JOB_TYPE
                and jobs_table_client is not None
                and os.getenv('APP_ROLE', 'core').strip().lower() == 'index-worker'
                and isinstance(candidate.get('userId'), str) and candidate['userId']
                and isinstance(candidate.get('scope'), str)):
            import index_work
            durable_index = candidate.get('maintenanceKey') == index_work.WorkStore.key(
                candidate['userId'], candidate['scope'])
    except (ValueError, TypeError):
        pass
    if (durable_wave or durable_index) and queue_name in (CLUSTERING_DEFERRED_QUEUE_NAME, INDEX_MAINTENANCE_DEFERRED_QUEUE_NAME):
        # A deferred queue is visible-only so future work does not keep a
        # replica alive. Once due, transfer the delivery to its main queue
        # BEFORE ACKing. The main scaler counts invisible in-flight messages;
        # processing here would otherwise hide active work and scale it to zero.
        target = (clustering_queue_client if candidate.get('stage') == 'cluster'
                  else index_maintenance_queue_client)
        try:
            if target is None:
                raise RuntimeError('Main stage queue unavailable')
            target.send_message(message.content)
        except Exception:
            worker_logger.exception('Stage queue transfer retained for retry: %s', queue_name)
            if dequeue_count >= max_retries and deadletter_queue_client is not None:
                # A permanently unavailable target must not create an endless
                # sequence of cold starts. Preserve the release and a replayable
                # dead letter; never invalidate a different live stage owner.
                deadletter_queue_client.send_message(json.dumps(dict(sourceQueue=queue_name,
                    reason='Main queue transfer attempts exhausted', originalPayload=candidate,
                    dequeueCount=dequeue_count)))
                queue_client.delete_message(message)
            return True
        try:
            queue_client.delete_message(message)
        except Exception:
            worker_logger.exception('Transferred stage delivery could not be acknowledged: %s',queue_name)
        return True
    if dequeue_count > max_retries and not (durable_index or durable_wave):
        try:
            payload = json.loads(message.content or '{}')
            if isinstance(payload, dict):
                job_id = str(payload.get('jobId') or payload.get('correlationId') or '').strip()
                user_id = str(payload.get('user_id') or payload.get('userId') or '').strip()
                job_type = str(payload.get('type') or '').strip()
        except Exception:
            pass
        if not isinstance(payload, dict):
            payload = {}
        reason = (
            f'Exceeded max retries ({max_retries}); '
            f'redelivered {dequeue_count} times without completing. '
            'Retry manually if this job is still wanted.'
        )
        raw_library_id = str(payload.get('libraryId') or '') if isinstance(payload, dict) else ''
        report_failure = True
        if payload.get('maintenanceKey') and jobs_table_client is not None:
            import index_work
            current = index_work.WorkStore(jobs_table_client)._get(payload['maintenanceKey'])
            report_failure = bool(current and current['revision'] == payload.get('intentRevision'))
        if job_id and user_id and report_failure:
            try:
                # libraryId must be passed through for library_clean/
                # library_download so this lands on the authoritative
                # libraryId-partitioned row (see _job_partition_key), not just
                # this user's mirror -- otherwise any other shared-library
                # member's _active_library_cleanup_job check would keep
                # seeing this job as still queued/running forever.
                _upsert_job_status(
                    job_id, user_id, job_type or 'clustering', 'failed', error=reason,
                    libraryId=raw_library_id or None,
                )
            except Exception:
                pass
        if job_type == 'library_clean' and library_store is not None:
            # _upsert_job_status above only writes the jobs-table row; the
            # normal library_clean failure path (_handle_clustering_queue_payload)
            # also stamps the photolibraries row via set_cleanup_failed so
            # uploads unblock immediately instead of waiting on
            # _reconcile_in_progress_from_job_row to notice on the next
            # upload attempt.
            library_id = raw_library_id or user_id
            if library_id:
                try:
                    library_store.set_cleanup_failed(library_id, reason)
                except Exception:
                    pass
        worker_logger.warning(
            'Dead-lettering %s queue message after %s dequeues (max %s), job_id=%s',
            queue_name, dequeue_count, max_retries, job_id,
        )
        if deadletter_queue_client is None:
            worker_logger.error('Preserving exhausted %s message: dead-letter client unavailable', queue_name)
            return True
        if deadletter_queue_client is not None:
            try:
                deadletter_queue_client.send_message(json.dumps({
                    'sourceQueue': queue_name,
                    'dequeueCount': dequeue_count,
                    'maxRetries': max_retries,
                    'reason': reason,
                    'deadLetteredAt': datetime.now(timezone.utc).isoformat(),
                    'jobId': job_id,
                    'userId': user_id,
                    'jobType': job_type,
                    'originalPayload': payload,
                    'originalBody': message.content,
                }, separators=(',', ':')))
                if payload.get('maintenanceKey') and jobs_table_client is not None:
                    import index_work
                    index_work.WorkStore(jobs_table_client).fail_revision(
                        payload['maintenanceKey'], payload.get('intentRevision'))
            except Exception:
                worker_logger.exception('Failed to dead-letter %s queue message', queue_name)
                return True  # Preserve source until durable publication succeeds.
        try:
            queue_client.delete_message(message)
        except Exception:
            worker_logger.exception('Failed to delete %s queue message exceeding max retries', queue_name)
        return True

    # Keep this message's lease alive for as long as we're actively working
    # it, no matter how long that takes -- see
    # CLUSTERING_WORKER_VISIBILITY_TIMEOUT_SECONDS's comment above.
    # update_message() returns a new message object with a fresh pop receipt
    # each time, which the eventual delete_message must use -- hence the
    # lock-guarded holder rather than reusing the original `message` variable
    # directly.
    message_holder = [message]
    message_lock = threading.Lock()
    stop_renewal = threading.Event()

    def _renew_lease() -> None:
        while not stop_renewal.wait(CLUSTERING_WORKER_LEASE_RENEWAL_SECONDS):
            try:
                with message_lock:
                    current = message_holder[0]
                renewed = queue_client.update_message(
                    current, visibility_timeout=CLUSTERING_WORKER_VISIBILITY_TIMEOUT_SECONDS,
                )
                with message_lock:
                    message_holder[0] = renewed
            except Exception:
                # Transient renewal failures shouldn't abort the job -- if the
                # message is genuinely gone the next attempt just fails
                # harmlessly again until stop_renewal is set below.
                worker_logger.exception('Failed to renew %s queue message lease', queue_name)

    renewal_thread = threading.Thread(target=_renew_lease, daemon=True)
    renewal_thread.start()
    start_time = time.monotonic()
    succeeded = False
    try:
        payload = json.loads(message.content or '{}')
        if isinstance(payload, dict):
            job_id = str(payload.get('jobId') or payload.get('correlationId') or '').strip()
            user_id = str(payload.get('user_id') or payload.get('userId') or '').strip()
            job_type = str(payload.get('type') or '').strip()
            # Logged BEFORE dispatch, not just after -- this is the one line
            # that survives a genuine hang: if processing never returns, this
            # is still on record showing exactly which job_type/filename/user
            # was in flight, instead of needing an external forensic
            # investigation (queue peeks, CPU/transaction metrics, replica
            # state) to even guess what was running. Confirmed live
            # 2026-10-01 on microsvcpoc-dev: this worker had zero per-message
            # visibility at all, unlike ipworker's equivalent timing logs.
            insertion_time = getattr(message, 'inserted_on', None) or getattr(message, 'insertion_time', None)
            backlog_age_s = (
                (datetime.now(timezone.utc) - insertion_time).total_seconds()
                if insertion_time is not None else -1
            )
            worker_logger.info(
                'clustering message started job_type=%s filename=%s user=%s dequeue_count=%s backlog_age_s=%.1f',
                job_type or 'people_incremental_assign', _clustering_log_filename_summary(payload), user_id, dequeue_count,
                backlog_age_s,
            )
            outcome = (dispatch or _handle_clustering_queue_payload)(payload, job_id, user_id, job_type)
            if _queue_worker_role() == 'indexer':
                processing_diagnostics.emit('index_message_outcome', role='indexer', job_type=job_type,
                    outcome=outcome or 'handled', operation_id=processing_diagnostics.operation_id(payload.get('operationId')),
                    intent_revision=payload.get('intentRevision'), scope=payload.get('scope'),
                    wave_id=payload.get('waveId'))
            worker_logger.info(
                'clustering message done job_type=%s filename=%s user=%s elapsed_ms=%d',
                job_type or 'people_incremental_assign', _clustering_log_filename_summary(payload), user_id,
                int((time.monotonic() - start_time) * 1000),
            )
        succeeded = (outcome not in ('retry', 'wave_retry', 'index_retry', 'tag_index_retry'))
        if not succeeded:
            try:
                queue_client.update_message(message_holder[0], visibility_timeout=10)
            except Exception:
                worker_logger.exception('Queue retry visibility update failed')
    except Exception as exc:
        worker_logger.info(
            'clustering message failed job_type=%s filename=%s user=%s elapsed_ms=%d',
            job_type or 'people_incremental_assign', _clustering_log_filename_summary(payload), user_id,
            int((time.monotonic() - start_time) * 1000),
        )
        if job_id and user_id:
            try:
                failed_type = INDEX_BUILD_JOB_TYPE if job_type == INDEX_BUILD_JOB_TYPE else 'clustering'
                error = 'Index build failed' if job_type == INDEX_BUILD_JOB_TYPE else 'Clustering failed'
                _upsert_job_status(job_id, user_id, failed_type, 'failed', error=error)
            except Exception:
                pass
        worker_logger.exception('Failed to process %s queue message', queue_name)
    finally:
        stop_renewal.set()
        renewal_thread.join(timeout=5)
        # Only ack (delete) on success. An uncaught exception here used to
        # delete the message anyway -- for most job types (people_cluster,
        # people_recluster, people_propagate*) that share one try block with
        # no per-branch exception handling, that meant ANY uncaught bug
        # permanently dropped the job on its first attempt, marked 'failed',
        # with zero retries -- making the dequeue_count/max_retries ceiling
        # at the top of this function dead code in practice (a message can
        # only accumulate dequeue_count by actually being redelivered, which
        # never happened). Leaving a failed message in place lets Azure
        # Queue Storage's own visibility-timeout expiry redeliver it
        # naturally, up to max_retries, before that ceiling check finally
        # drops it for real. people_incremental_assign is unaffected --
        # it already catches its own exceptions internally and always
        # reaches here via the success path.
        if succeeded:
            with message_lock:
                final_message = message_holder[0]
            delete_started = time.monotonic()
            try:
                queue_client.delete_message(final_message)
                role = _queue_worker_role()
                processing_diagnostics.message_event('cluster_acknowledged', message, role=role)
                processing_diagnostics.count(role, 'acknowledged_messages')
                processing_diagnostics.emit('cluster_job_acknowledged', role=role, job_type=job_type)
                worker_logger.info('clustering message delete queue=%s delete_ms=%d',
                                   queue_name, int((time.monotonic() - delete_started) * 1000))
            except Exception:
                worker_logger.exception('Failed to delete %s queue message', queue_name)
        else:
            role = _queue_worker_role()
            processing_diagnostics.message_event('cluster_retry', message, role=role)
            processing_diagnostics.count(role, 'errors')
            worker_logger.info(
                'Leaving %s queue message visible for retry (dequeue_count=%s, max_retries=%s)',
                queue_name, dequeue_count, max_retries,
            )
    return True


def _clustering_message_work_units(message) -> int:
    """How much 'work' one queue message represents for the accumulation
    target -- a people_incremental_assign message may carry many filenames
    (see _buffer_incremental_assign_filename), so count those explicitly;
    every other job type is a single unit of work, same as a raw message
    count would give."""
    try:
        payload = json.loads(message.content or '{}')
    except Exception:
        return 1
    if not isinstance(payload, dict) or payload.get('type') != 'people_incremental_assign':
        return 1
    return max(1, len(_incremental_assign_message_filenames(payload)))


def _accumulate_clustering_batch(queue_client, queue_name, *, page_size, target_size,
                                  idle_timeout_seconds, visibility_timeout, poll_seconds,
                                  shutdown_requested=None, max_wait_seconds=5.0):
    """Pool messages across possibly many receive_messages calls (Azure Queue
    Storage caps a single call at 32 -- page_size stays within that), so a
    caller can accumulate far more than one page before grouping/processing.

    Stops once the pool reaches target_size -- measured in work units, not
    raw message count, since one people_incremental_assign message can now
    carry many filenames (see _buffer_incremental_assign_filename); every
    other job type counts as one unit, same as a raw message count would
    give -- or once idle_timeout_seconds have passed since the last message
    arrived. A separate max_wait_seconds bounds total held-work latency;
    an empty initial poll returns immediately so priority work can be polled
    again. idle_timeout_seconds<=0
    disables waiting entirely: exactly one receive_messages call is made and
    whatever it returns (including nothing) is the result -- this matches
    the previous single-page poll's behavior.

    Starts the lease-renewal thread as soon as the first message arrives
    (rather than after one fixed-size page) so nothing already held lapses
    its visibility timeout while later pages are still being fetched.

    Returns (messages, holders, lock, stop_event, renew_thread, stopped_reason,
    receive_ms). holders are [message, pending] pairs; a caller mutates
    holder[1] to False via take(i) once a message is handed to its final
    handler/ack path -- the renewer skips any holder already marked done.
    """
    holders: List[List] = []
    lock = threading.Lock()
    stop = threading.Event()

    def renew_pending():
        while not stop.wait(CLUSTERING_WORKER_LEASE_RENEWAL_SECONDS):
            with lock:
                snapshot = list(holders)
            for holder in snapshot:
                with lock:
                    if not holder[1]:
                        continue
                try:
                    renewed = queue_client.update_message(
                        holder[0], visibility_timeout=visibility_timeout)
                except Exception:
                    worker_logger.exception('Failed to renew pending %s batch message', queue_name)
                    continue
                with lock:
                    if holder[1]:
                        holder[0] = renewed

    def received(page):
        processing_diagnostics.count('cluster', 'received_messages', len(page))
        if not page:
            processing_diagnostics.count('cluster', 'empty_receives')
        for message in page:
            processing_diagnostics.message_event('cluster_received', message, role='cluster')

    thread = threading.Thread(target=renew_pending, daemon=True)
    thread.start()

    started = time.monotonic()
    first_received = None
    accumulation = ExitStack()
    messages: List = []
    last_received = started
    stopped_reason = 'empty'
    work_units = 0
    try:
        while True:
            if shutdown_requested is not None and shutdown_requested.is_set():
                stopped_reason = 'shutdown'
                break
            if messages:
                now = time.monotonic()
                if now - first_received >= max_wait_seconds:
                    stopped_reason = 'max_wait'
                    break
                if now - last_received >= idle_timeout_seconds:
                    stopped_reason = 'idle_timeout'
                    break
            page = list(queue_client.receive_messages(
                messages_per_page=page_size, max_messages=page_size,
                visibility_timeout=visibility_timeout))
            received(page)
            now = time.monotonic()
            if page:
                with lock:
                    for message in page:
                        messages.append(message)
                        holders.append([message, True])
                if first_received is None:
                    first_received = now
                    accumulation.enter_context(processing_diagnostics.phase(
                        'cluster', 'queue_accumulation', state='accumulating'))
                last_received = now
                work_units += sum(_clustering_message_work_units(m) for m in page)
            if idle_timeout_seconds <= 0:
                stopped_reason = 'single_page'
                break
            if not messages:
                stopped_reason = 'empty'
                break
            if work_units >= target_size:
                stopped_reason = 'target_reached'
                break
            remaining = min(idle_timeout_seconds - (now - last_received),
                            max_wait_seconds - (now - first_received))
            if remaining <= 0:
                stopped_reason = 'max_wait' if now - first_received >= max_wait_seconds else 'idle_timeout'
                break
            if not page:
                delay = min(poll_seconds, remaining)
                if shutdown_requested is not None:
                    shutdown_requested.wait(delay)
                else:
                    time.sleep(delay)
    except BaseException:
        # No caller receives holders on a failed receive. Stop its renewer
        # so any already-held messages become visible for retry normally.
        stop.set()
        thread.join(timeout=5)
        raise
    finally:
        accumulation.close()
    receive_ms = int((time.monotonic() - started) * 1000)
    if messages:
        processing_diagnostics.emit('cluster_accumulation', role='cluster', reason=stopped_reason,
            initial_receive_ms=int((first_received - started) * 1000),
            held_work_ms=int((time.monotonic() - first_received) * 1000))
    return messages, holders, lock, stop, thread, stopped_reason, receive_ms


@processing_diagnostics.measured('cluster', 'user_group', state='processing')
def _process_clustering_user_group(user, indices, messages, take, queue_client, queue_name,
                                   max_retries, deadletter_queue_client):
    """Prepare every message's pending filenames, flatten them into
    individual (message_index, filename, face_ids) work items -- one fat
    message can carry many filenames, see _buffer_incremental_assign_filename
    -- then run FAISS batches chunked to <=256 unique faces each (the cap
    assigner.batch() itself already enforces for a single call). A single
    message's filenames can span multiple chunks, so remaining[i] tracks how
    many of message i's work items are still outstanding across chunks; the
    message is only acked once every chunk touching it has succeeded.
    """
    if _library_cut_over_to_waves(user):
        for i in indices:
            _process_clustering_queue_message(take(i),queue_client,queue_name,max_retries,deadletter_queue_client,
                dispatch=lambda *args,**kwargs: None)
        return

    def prepare(i):
        try:
            return _prepare_incremental_assignment(json.loads(messages[i].content), user)
        except Exception as error:
            return error

    concurrency = _get_live_faiss_assigner().config.io_concurrency
    prepare_started = time.monotonic()
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        preparations = dict(zip(indices, pool.map(prepare, indices)))
    prepare_ms = int((time.monotonic() - prepare_started) * 1000)
    processing_diagnostics.emit('cluster_prepare', role='cluster', messages=len(indices), milliseconds=prepare_ms)
    for i in indices:
        processing_diagnostics.message_event('cluster_started', messages[i], role='cluster')
    total_filenames = sum(len(p) for p in preparations.values() if not isinstance(p, Exception))
    worker_logger.info('clustering batch prepare user=%s messages=%d filenames=%d prepare_ms=%d concurrency=%d',
                       user, len(indices), total_filenames, prepare_ms, concurrency)

    assigner = _get_live_faiss_assigner()
    staged_ok = getattr(assigner.config, 'coalesce_writes', False)

    def message_ids(i) -> List[str]:
        prepared = preparations[i]
        if isinstance(prepared, Exception):
            return []
        return [fid for _filename, face_ids in prepared for fid in face_ids]

    # Each message (however many filenames it carries -- see
    # _buffer_incremental_assign_filename) stays one atomic chunking/acking
    # unit, same as before this could ever batch filenames: its weight for
    # the 256-face cap is the union of face ids across ALL its filenames,
    # not just one. A single message whose own filenames already exceed the
    # cap simply never qualifies as staged -- it falls back to the
    # non-staged path below for whichever chunk it lands in.
    chunks: List[List[int]] = []
    current: List[int] = []
    current_ids: set = set()
    for i in indices:
        ids = message_ids(i)
        projected = current_ids | set(ids)
        if current and len(projected) > 256:
            chunks.append(current)
            current, current_ids = [], set(ids)
        else:
            current_ids = projected
        current.append(i)
    if current:
        chunks.append(current)

    for chunk in chunks:
        all_ids = [fid for i in chunk for fid in message_ids(i)]
        staged = staged_ok and len(set(all_ids)) <= 256
        chunk_filenames = sum(len(preparations[i]) for i in chunk if not isinstance(preparations[i], Exception))
        try:
            if staged:
                completed = []
                batch_started = time.monotonic()
                worker_logger.info('clustering staged batch started user=%s messages=%d filenames=%d input_faces=%d',
                                   user, len(chunk), chunk_filenames, len(set(all_ids)))
                # Keep ALL receipts with the pending renewer until flush,
                # projections and lease checks finish. No early acknowledgement.
                with assigner.batch(user, all_ids, staged=True) as assign:
                    for i in chunk:
                        prepared = preparations[i]
                        if isinstance(prepared, Exception):
                            worker_logger.warning('FAISS batch preparation failed user=%s error=%s',
                                                  user, type(prepared).__name__)
                            continue
                        for filename, face_ids in prepared:
                            if face_ids:
                                assign(filename, face_ids)
                            # Owned-face retries still need projection;
                            # duplicate filenames project only once.
                            assign.project(filename)
                        completed.append(i)
                acknowledged = 0
                for i in completed:
                    processing_diagnostics.cluster_applied(user, preparations[i], messages[i])
                    filenames = [filename for filename, _ids in preparations[i]]
                    if any(filename in assign.metadata_errors for filename in filenames):
                        continue
                    try:
                        queue_client.delete_message(take(i))
                        acknowledged += 1
                        processing_diagnostics.message_event('cluster_acknowledged', messages[i], role='cluster')
                        processing_diagnostics.count('cluster', 'acknowledged_messages')
                    except Exception:
                        worker_logger.exception('Failed to delete completed %s batch message', queue_name)
                worker_logger.info('clustering staged batch done user=%s messages=%d filenames=%d acknowledged=%d '
                                   'metadata_failures=%d elapsed_ms=%d', user, len(chunk), chunk_filenames, acknowledged,
                                   len(assign.metadata_errors), int((time.monotonic() - batch_started) * 1000))
                continue
            with assigner.batch(user, all_ids) as assign:
                for i in chunk:
                    prepared = preparations[i]
                    def dispatch(payload, job_id, user_id, job_type, prepared=prepared, message=messages[i]):
                        if isinstance(prepared, Exception):
                            raise prepared
                        _handle_clustering_queue_payload(payload, job_id, user_id, job_type,
                                                         incremental_assign=assign, prepared=prepared)
                        processing_diagnostics.cluster_applied(user_id, prepared, message)
                    _process_clustering_queue_message(take(i), queue_client, queue_name,
                                                      max_retries, deadletter_queue_client,
                                                      dispatch=dispatch)
        except Exception:
            processing_diagnostics.count('cluster', 'errors')
            for i in chunk:
                processing_diagnostics.message_event('cluster_retry', messages[i], role='cluster')
            # Setup/lease/prefetch failures acknowledge nothing not already
            # completed. Visibility expiry redelivers the remaining jobs.
            worker_logger.exception('FAISS microbatch failed user=%s messages=%d filenames=%d',
                                    user, len(chunk), chunk_filenames)


def _poll_clustering_queue_batch_once(queue_client, queue_name, max_retries,
                                      deadletter_queue_client=None, *, batch_size=8,
                                      target_size=None, idle_timeout_seconds=0.0,
                                      poll_seconds=2.0, shutdown_requested=None, max_wait_seconds=5.0):
    """Accumulate messages (possibly across many receive_messages calls --
    see _accumulate_clustering_batch) then group by user ACROSS THE WHOLE
    accumulated pool, not just adjacent positions, so same-user jobs
    separated by other users' messages still share one staged Blob lease
    and batched table write instead of falling back to the slow per-face
    serial path.

    Maintenance, malformed and exhausted jobs retain the original dispatcher.
    """
    if not 1 <= batch_size <= 32:
        raise ValueError('batch_size must be between 1 and 32')
    target_size = target_size if target_size is not None else batch_size
    messages, holders, lock, stop, thread, stopped_reason, receive_ms = _accumulate_clustering_batch(
        queue_client, queue_name, page_size=batch_size, target_size=target_size,
        idle_timeout_seconds=idle_timeout_seconds,
        visibility_timeout=CLUSTERING_WORKER_VISIBILITY_TIMEOUT_SECONDS,
        poll_seconds=poll_seconds, shutdown_requested=shutdown_requested,
        max_wait_seconds=max_wait_seconds)
    if not messages:
        stop.set()
        thread.join(timeout=5)
        return False
    whole_batch_started = time.monotonic()
    worker_logger.info(
        'clustering batch accumulated queue=%s messages=%d receive_ms=%d stopped_reason=%s',
        queue_name, len(messages), receive_ms, stopped_reason)
    processing_diagnostics.emit('cluster_batch', role='cluster', messages=len(messages),
        work_units=sum(_clustering_message_work_units(m) for m in messages),
        accumulation_ms=receive_ms, reason=stopped_reason)

    def take(index):
        with lock:
            holders[index][1] = False
            return holders[index][0]

    def identity(message):
        try:
            payload = json.loads(message.content or '{}')
            if (not isinstance(payload, dict) or payload.get('type') != 'people_incremental_assign'
                    or int(getattr(message, 'dequeue_count', 0) or 0) > max_retries):
                return None
            return str(payload.get('user_id') or payload.get('userId') or '').strip() or None
        except (ValueError, TypeError):
            return None

    try:
        groups: Dict[object, List[int]] = {}
        order: List[object] = []
        for i in range(len(messages)):
            user = identity(messages[i]) if PEOPLE_ASSIGNMENT_ENGINE == 'faiss' else None
            key = user if user else ('__singleton__', i)
            if key not in groups:
                groups[key] = []
                order.append(key)
            groups[key].append(i)

        for key in order:
            indices = groups[key]
            user = key if isinstance(key, str) else None
            if not user:
                for i in indices:
                    _process_clustering_queue_message(take(i), queue_client, queue_name,
                                                      max_retries, deadletter_queue_client)
                continue
            # Always route through the batching-capable path, even for a
            # single message -- it may itself carry hundreds of filenames
            # (see _buffer_incremental_assign_filename), and the plain
            # per-message dispatcher processes those serially with one full
            # lease acquisition per filename instead of one shared lease for
            # the whole message (confirmed live: a single 570-filename
            # message took 130s through the old len(indices)==1 shortcut,
            # vs ~13-30s/message through the staged path). A genuinely
            # trivial single-filename message still ends up just as fast
            # here -- one small chunk, one lease, same as before.
            _process_clustering_user_group(user, indices, messages, take, queue_client,
                                           queue_name, max_retries, deadletter_queue_client)
    finally:
        stop.set()
        thread.join(timeout=5)
        worker_logger.info('clustering batch total queue=%s messages=%d receive_ms=%d total_ms=%d',
                           queue_name, len(messages), receive_ms,
                           int((time.monotonic() - whole_batch_started) * 1000))
    return True


@processing_diagnostics.worker('indexer')
def run_index_worker() -> None:
    """Dedicated indexer sidecar; never consumes face or library-clean jobs."""
    from index_ownership import require_catalog_owner
    require_catalog_owner()
    if not INDEX_MAINTENANCE_QUEUE_NAME:
        raise RuntimeError('INDEX_MAINTENANCE_QUEUE_NAME must be configured')
    if queue_service_client is None:
        _init_storage_clients()
    queue = index_maintenance_queue_client
    if queue is None:
        raise RuntimeError('Index maintenance queue unavailable')
    deferred_queue = index_maintenance_deferred_queue_client
    if deferred_queue is None:
        raise RuntimeError('Index maintenance deferred queue unavailable')
    deadletter = queue_service_client.get_queue_client(INDEX_MAINTENANCE_DEADLETTER_QUEUE_NAME)
    from azure.core.exceptions import ResourceExistsError
    for client in (queue, deferred_queue, deadletter):
        try:
            client.create_queue()
        except ResourceExistsError:
            pass
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *args: stop.set())
    signal.signal(signal.SIGINT, lambda *args: stop.set())
    last_recovery = -60.0
    last_cleanup = None
    idle_poll = 2.0
    max_idle_poll = max(2, float(os.getenv('INDEX_WORKER_IDLE_POLL_MAX_SECONDS', '8')))
    cleanup_interval = max(60, float(os.getenv('INDEX_ARTIFACT_CLEANUP_INTERVAL_SECONDS', '900')))
    processing_diagnostics.ready('indexer', queue=INDEX_MAINTENANCE_QUEUE_NAME)
    def dispatch(payload, job_id, user_id, job_type):
        if job_type not in (INDEX_BUILD_JOB_TYPE, 'upload_wave_stage'):
            raise ValueError('Index queue cannot dispatch other job types')
        return _handle_clustering_queue_payload(payload, job_id, user_id, job_type)
    while not stop.is_set():
        try:
            now = time.monotonic()
            if now - last_recovery >= 60:
                with processing_diagnostics.phase('indexer', 'recovery', state='processing'):
                    cleanup_due = last_cleanup is None or now - last_cleanup >= cleanup_interval
                    recover_pending_index_work(cleanup=cleanup_due)
                    if cleanup_due:
                        last_cleanup = now
                last_recovery = now
            processed = _poll_clustering_queue_once(
                queue, INDEX_MAINTENANCE_QUEUE_NAME, INDEX_BUILD_MAX_RETRIES, deadletter, dispatch=dispatch)
            if not processed:
                processed = _poll_clustering_queue_once(
                    deferred_queue, INDEX_MAINTENANCE_DEFERRED_QUEUE_NAME, INDEX_BUILD_MAX_RETRIES,
                    deadletter, dispatch=dispatch)
            if not processed:
                stop.wait(idle_poll)
                idle_poll = min(max_idle_poll, idle_poll * 2)
            else:
                idle_poll = 2.0
        except Exception:
            worker_logger.exception('Index maintenance polling failed')
            stop.wait(2)


@processing_diagnostics.worker('cluster')
def run_clustering_worker() -> None:
    """Poll clustering queue jobs in a standalone container."""
    processing_diagnostics.emit('worker_import_complete', role='cluster', seconds=max(0, time.monotonic() - _APP_IMPORT_STARTED_AT))
    logging.basicConfig(
        level=os.getenv('LOG_LEVEL', 'INFO').upper(),
        format='%(asctime)s %(levelname)s %(name)s %(message)s',
    )
    poll_seconds = float(os.getenv('CLUSTERING_WORKER_POLL_SECONDS', '2'))
    batch_size = int(os.getenv('CLUSTERING_WORKER_BATCH_SIZE', '1'))
    if not 1 <= batch_size <= 32:
        raise ValueError('CLUSTERING_WORKER_BATCH_SIZE must be between 1 and 32')
    # Outer accumulation goal/cutoff -- batch_size above is just the inner
    # per-receive_messages-call page size (capped at Azure's real 32-per-call
    # ceiling). target_batch_size is how many messages to pool across
    # possibly many such calls before grouping/processing; idle_timeout_seconds
    # is how long to keep waiting for more once the pool stops growing.
    target_batch_size = int(os.getenv('CLUSTERING_WORKER_TARGET_BATCH_SIZE', '500'))
    if not 1 <= target_batch_size <= 5000:
        raise ValueError('CLUSTERING_WORKER_TARGET_BATCH_SIZE must be between 1 and 5000')
    idle_timeout_seconds = float(os.getenv('CLUSTERING_WORKER_IDLE_TIMEOUT_SECONDS', '300'))
    if not 0 <= idle_timeout_seconds <= 3600:
        raise ValueError('CLUSTERING_WORKER_IDLE_TIMEOUT_SECONDS must be between 0 and 3600')
    max_accumulation_seconds = float(os.getenv('CLUSTERING_WORKER_MAX_ACCUMULATION_SECONDS', '5'))
    if not 0 <= max_accumulation_seconds <= 60:
        raise ValueError('CLUSTERING_WORKER_MAX_ACCUMULATION_SECONDS must be between 0 and 60')
    queue_service_client_local = queue_service_client
    if queue_service_client_local is None:
        _init_storage_clients()
        queue_service_client_local = queue_service_client
    if queue_service_client_local is None:
        raise RuntimeError('Queue service client unavailable')
    queue_client = queue_service_client_local.get_queue_client(CLUSTERING_QUEUE_NAME)
    # library_ops_client is checked first every poll cycle (see the main loop
    # below) so a user-initiated library_clean/library_download never sits
    # FIFO behind an auto-triggered clustering backlog -- see
    # LIBRARY_OPS_QUEUE_NAME's comment. One extra empty-queue receive_messages
    # call per idle poll cycle is a negligible transaction cost next to that.
    library_ops_client = queue_service_client_local.get_queue_client(LIBRARY_OPS_QUEUE_NAME)
    # Deferred wave-continuation retries (see send_stage in wave_runtime.py) --
    # polled like library_ops_client above, not folded into queue_client,
    # because it's a separate Azure queue with its own KEDA rule.
    clustering_deferred_client = queue_service_client_local.get_queue_client(CLUSTERING_DEFERRED_QUEUE_NAME)
    clustering_deadletter_client = queue_service_client_local.get_queue_client(CLUSTERING_DEADLETTER_QUEUE_NAME)
    library_ops_deadletter_client = queue_service_client_local.get_queue_client(LIBRARY_OPS_DEADLETTER_QUEUE_NAME)
    for ensure_client in (queue_client, library_ops_client, clustering_deferred_client,
                          clustering_deadletter_client, library_ops_deadletter_client):
        try:
            ensure_client.create_queue()
        except Exception:
            pass
    worker_logger.info(
        'Worker polling queue %s (priority) then %s then %s every %ss',
        LIBRARY_OPS_QUEUE_NAME,
        CLUSTERING_QUEUE_NAME,
        CLUSTERING_DEFERRED_QUEUE_NAME,
        poll_seconds,
    )
    processing_diagnostics.ready('cluster', page_size=batch_size, target_size=target_batch_size,
        accumulation_idle_seconds=idle_timeout_seconds, poll_seconds=poll_seconds,
        accumulation_max_seconds=max_accumulation_seconds,
        coalesced_writes=os.getenv('PEOPLE_FAISS_COALESCE_WRITES', 'false').lower() in ('true', '1', 'yes'),
        assignment_engine=PEOPLE_ASSIGNMENT_ENGINE)

    # Unlike run_ipworker, this loop had no SIGTERM handler at all -- Python's
    # default disposition for an unhandled SIGTERM is to terminate the process
    # immediately, mid-cluster_user_faces() if one happens to be running. KEDA
    # sends SIGTERM on every scale-down (queueLength=1 recomputes target
    # replica count continuously, not just on deploys), so a live fleet of
    # short-lived replicas will routinely kill a job that was seconds from
    # finishing. The queue message survives (still invisible for the rest of
    # CLUSTERING_WORKER_VISIBILITY_TIMEOUT_SECONDS) so the job isn't lost
    # forever, but the jobs-table row is left stranded at 'running' until
    # either redelivery picks it back up or /jobs/status's stale-cutoff flags
    # it 'failed' -- which is what a user sees as a spurious failure even
    # though the work itself eventually completes. Installing a handler (even
    # one that just sets a flag) stops the instant-kill: Container Apps then
    # waits out its terminationGracePeriodSeconds (default 30s) before
    # SIGKILLing, giving an in-flight message a real chance to finish and
    # delete cleanly instead of being cut off mid-write.
    shutdown_requested = threading.Event()

    def _handle_shutdown_signal(signum, _frame) -> None:
        worker_logger.info('clustering worker received signal %s, finishing in-flight message before exit', signum)
        shutdown_requested.set()

    signal.signal(signal.SIGTERM, _handle_shutdown_signal)
    signal.signal(signal.SIGINT, _handle_shutdown_signal)

    try:
        while not shutdown_requested.is_set():
            try:
                # Priority queue first: only fall through to the general
                # clustering queue once library-ops has nothing waiting, so a
                # library_clean/library_download never queues behind backfill
                # traffic. A sustained library-ops backlog can starve clustering
                # entirely under maxReplicas=1 -- accepted deliberately, since
                # these are rare, user-initiated, "someone is staring at a
                # spinner" actions and the whole point is that they win.
                processed_any = _poll_clustering_queue_once(
                    library_ops_client, LIBRARY_OPS_QUEUE_NAME, LIBRARY_CLEAN_MAX_RETRIES,
                    library_ops_deadletter_client,
                )
                if not processed_any and not shutdown_requested.is_set():
                    if batch_size == 1 and target_batch_size <= 1:
                        processed_any = _poll_clustering_queue_once(
                            queue_client, CLUSTERING_QUEUE_NAME, CLUSTERING_WORKER_MAX_RETRIES,
                            clustering_deadletter_client)
                    else:
                        processed_any = _poll_clustering_queue_batch_once(
                            queue_client, CLUSTERING_QUEUE_NAME, CLUSTERING_WORKER_MAX_RETRIES,
                            clustering_deadletter_client, batch_size=batch_size,
                            target_size=target_batch_size, idle_timeout_seconds=idle_timeout_seconds,
                            poll_seconds=poll_seconds, shutdown_requested=shutdown_requested,
                            max_wait_seconds=max_accumulation_seconds)
                if not processed_any and not shutdown_requested.is_set():
                    # Deferred retries land here once their delay elapses (see
                    # send_stage) -- same payload shape as the main queue, so
                    # the same dispatch function handles it unchanged.
                    processed_any = _poll_clustering_queue_once(
                        clustering_deferred_client, CLUSTERING_DEFERRED_QUEUE_NAME,
                        CLUSTERING_WORKER_MAX_RETRIES, clustering_deadletter_client)
                if not processed_any and not shutdown_requested.is_set():
                    time.sleep(poll_seconds)
            except Exception:
                worker_logger.exception('Queue polling iteration failed')
                if not shutdown_requested.is_set():
                    time.sleep(poll_seconds)

    finally:
        shutdown_requested.set()

    # Synchronous polling finishes the bounded in-flight group before reaching
    # here. Do not initialize an adapter or rebuild an absent/unsafe runtime.
    if _live_faiss_assigner is not None:
        try:
            _live_faiss_assigner.final_checkpoint()
        except Exception:
            worker_logger.exception('Final clustering checkpoint failed; restart may rebuild')


# Populated by ipworker model-implementation modules (face detect/embed, OCR,
# vision tagging, geo) as they land -- see the ipworker plan. Each entry maps an
# IPWORK_STEPS name to a callable of (user_id, filename, image_bytes)
# returning a dict shaped like the matching key of the browser's
# `clientProcessing` payload (e.g. {'hasData': True, 'text': ...} for 'ocr'), or
# None/a falsy dict to report no data. A step with no registered processor is
# marked 'failed' with a clear reason instead of crashing the whole job, since
# ipworker's model coverage ships incrementally rather than all at once.
IPWORK_STEP_PROCESSORS: Dict[str, Callable[[str, str, bytes], Optional[Dict]]] = {}

# Experimental until representative replay establishes quality and latency.
IPWORK_SHARED_DECODE = os.getenv('IPWORK_SHARED_DECODE', 'true').lower() == 'true'
IPWORK_REUSE_PREVIEW = os.getenv('IPWORK_REUSE_PREVIEW', 'true').lower() == 'true'
IPWORK_REUSE_EXIF = os.getenv('IPWORK_REUSE_EXIF', 'true').lower() == 'true'
IPWORK_REUSE_METADATA_PACKET = os.getenv('IPWORK_REUSE_METADATA_PACKET', 'true').lower() == 'true'

# Scoped to the task's thread: browser/API calls do not enter worker metrics.
_ipwork_metrics_context = threading.local()


def _ipwork_metric(key, *, duration_ms=None, count=1, observation=False):
    collector = getattr(_ipwork_metrics_context, 'collector', None)
    if collector is not None:
        if observation:
            collector.observe(key, duration_ms)
        else:
            collector.record(key, duration_ms, count)


def _ipwork_timed_call(name, function, *args, **kwargs):
    started = time.monotonic()
    try:
        return function(*args, **kwargs)
    finally:
        _ipwork_metric(name, duration_ms=(time.monotonic() - started) * 1000, observation=True)


def _register_ipwork_processors() -> None:
    """Import and register ipworker's model-implementation modules.

    Deliberately lazy -- called only from run_ipworker(), never at module
    import time -- because these modules pull in heavy ML deps (onnxruntime,
    opencv, mediapipe, torch, open_clip, tesserocr) that live only in the
    ipworker image's requirements-ipworker.txt. Importing them unconditionally
    at the top of app.py would break the plain backend/worker roles, which
    don't have them installed and don't need them.

    Each import is independently guarded so one missing/broken model doesn't
    take down the others -- ipworker's model coverage ships incrementally,
    not all four at once.
    """
    try:
        import ipwork_preview
        IPWORK_STEP_PROCESSORS['preview'] = ipwork_preview.process_preview
    except Exception:
        worker_logger.exception('ipwork_preview unavailable; preview step will report not_implemented')
    try:
        import ipwork_thumbnail
        IPWORK_STEP_PROCESSORS['thumbnail'] = ipwork_thumbnail.process_thumbnail
    except Exception:
        worker_logger.exception('ipwork_thumbnail unavailable; thumbnail step will report not_implemented')
    try:
        import ipwork_geo
        IPWORK_STEP_PROCESSORS['exif'] = ipwork_geo.process_exif
        IPWORK_STEP_PROCESSORS['map_detection'] = ipwork_geo.process_geo
    except Exception:
        worker_logger.exception('ipwork_geo unavailable; exif/map_detection steps will report not_implemented')
    try:
        import ipwork_ocr
        IPWORK_STEP_PROCESSORS['ocr'] = ipwork_ocr.process_ocr
    except Exception:
        worker_logger.exception('ipwork_ocr unavailable; ocr step will report not_implemented')
    try:
        import ipwork_face
        IPWORK_STEP_PROCESSORS['face'] = ipwork_face.process_face
    except Exception:
        worker_logger.exception('ipwork_face unavailable; face step will report not_implemented')
    try:
        import ipwork_vision
        IPWORK_STEP_PROCESSORS['ai_vision'] = ipwork_vision.process_vision
    except Exception:
        worker_logger.exception('ipwork_vision unavailable; ai_vision step will report not_implemented')


_VISUAL_IPWORK_STEPS = frozenset({'thumbnail', 'ocr', 'face', 'ai_vision'})


class _VisualSourceUndecodable(Exception):
    """The one shared visual source for this photo could not be decoded by the
    most-capable path (convert_image_to_jpeg), so every visual step
    (thumbnail/ocr/face/ai_vision) fails identically with 'source_undecodable'
    instead of each independently re-decoding the raw original and reporting
    its own unrelated error -- the exotic-RAW (e.g. CRW) cascade. Raised once
    per photo; the verdict is cached so later visual steps short-circuit."""


def _run_ipwork_steps(user_id: str, filename: str, steps: List[str], *, use_original: bool = False,
                     metadata_snapshot: Optional[Dict] = None) -> Dict[str, Dict]:
    from ipwork_image import image_job
    with image_job(IPWORK_SHARED_DECODE):
        return _run_ipwork_steps_with_images(user_id, filename, steps, use_original=use_original,
                                             metadata_snapshot=metadata_snapshot)


def _run_ipwork_steps_with_images(user_id: str, filename: str, steps: List[str], *, use_original: bool = False,
                                 metadata_snapshot: Optional[Dict] = None) -> Dict[str, Dict]:
    """Run each requested step's registered processor for one photo.

    Returns a dict shaped like the browser's `clientProcessing` payload so it
    can be handed straight to apply_client_processing_results_for_file.
    """
    if is_video_file(filename):
        return {step: {'hasData': False, 'error': 'video_browser_only'} for step in steps}
    client_processing: Dict[str, Dict] = {}
    original_bytes_cache: List[bytes] = []
    visual_bytes_cache: List[bytes] = []
    # Non-empty once the single shared visual source has been determined
    # undecodable (see _VisualSourceUndecodable), so later visual steps emit the
    # same coherent failure instead of re-attempting the same doomed decode.
    visual_undecodable: List[str] = []
    source_metadata: List[Dict] = []
    snapshot_matches = (isinstance(metadata_snapshot, dict)
        and metadata_snapshot.get('PartitionKey') == user_id
        and metadata_snapshot.get('RowKey') == filename
        and str(metadata_snapshot.get('processing_state') or '').strip().lower() != 'deleted'
        and metadata_snapshot.get('processingIsolated') is not True)
    preview_attempted = False
    download_ms = 0
    _ipwork_metrics_context.source_bytes = 0

    def get_source_metadata() -> Dict:
        if not source_metadata:
            # Read-only input decisions can reuse the successful lease claim.
            # Persistence still fetches current rows and keeps its ETag guards.
            source_metadata.append(dict(metadata_snapshot) if snapshot_matches else
                                   _get_metadata_entity(user_id, filename) or {})
            processing_diagnostics.file_event('vision_metadata_read', user_id, filename, role='vision',
                source='lease_snapshot' if snapshot_matches else 'table', reads=0 if snapshot_matches else 1)
        return source_metadata[0]

    def get_image_bytes(step: str) -> bytes:
        nonlocal download_ms, preview_attempted
        visual = step in _VISUAL_IPWORK_STEPS
        if visual and visual_bytes_cache:
            return visual_bytes_cache[0]
        if not original_bytes_cache or (visual and IPWORK_REUSE_PREVIEW and not use_original and not preview_attempted):
            started = time.monotonic()
            try:
                entity = get_source_metadata()
                source_blob = str(entity.get('anonymousImageId') or '').strip() or filename
                if (visual and IPWORK_REUSE_PREVIEW and not use_original and not preview_attempted and 'preview' not in steps
                        and str(entity.get('preview_status') or '').lower() == 'done'
                        and not is_video_file(filename)):
                    preview_attempted = True
                    try:
                        # Account for the original's volume without downloading it
                        # (and without crediting preview bytes as original bytes).
                        # The size is persisted on the row at finalize/backfill --
                        # the same source the EXIF/packet path trusts below -- so
                        # read it from the entity and only HEAD the original blob
                        # as a fallback when it's somehow absent, instead of
                        # paying a Get-Blob-Properties round-trip per photo on the
                        # happy path.
                        try:
                            source_size = int(entity.get('size') or 0)
                        except Exception:
                            source_size = 0
                        if source_size <= 0:
                            source_size = int(get_media_properties('image', source_blob)['size'])
                        if source_size <= 0:
                            raise ValueError('Invalid source size')
                        from vision_prefetch import prefetched_preview
                        preview = prefetched_preview(user_id, filename, entity)
                        if preview is None:
                            preview = download_media_bytes('thumbnail', _preview_cache_blob_name(source_blob))
                        processing_diagnostics.file_event('vision_download', user_id, filename, role='vision',
                            source='preview', bytes=len(preview))
                        _ipwork_metric('preview_download_bytes', count=len(preview))
                        if not _looks_like_jpeg(preview):
                            raise ValueError('Invalid cached preview')
                        from ipwork_image import rgb_image
                        with rgb_image(preview, filename) as pixels:
                            pixels.load()  # fully validate; seed the shared decode when enabled
                            from ipwork_image import remember_crop_preview
                            remember_crop_preview(user_id, filename, entity, preview, pixels.width, pixels.height)
                        visual_bytes_cache.append(preview)
                        _ipwork_metrics_context.source_bytes = source_size
                        _ipwork_metric('preview_reused')
                        return preview
                    except Exception:
                        _ipwork_metric('preview_reuse_failed')
                        worker_logger.info('ipworker cached preview unavailable; falling back to original')
                if not original_bytes_cache:
                    purpose = 'exif_fallback' if step in {'exif', 'map_detection'} else 'inference'
                    with processing_diagnostics.media_download_scope(purpose):
                        original_bytes_cache.append(download_media_bytes('image', source_blob))
                    from ipwork_image import remember_original_input
                    remember_original_input(user_id, filename, entity, original_bytes_cache[0])
                    processing_diagnostics.file_event('vision_download', user_id, filename, role='vision',
                        source='original', bytes=len(original_bytes_cache[0]))
                    _ipwork_metrics_context.source_bytes = len(original_bytes_cache[0])
                    _ipwork_metric('source_download_bytes', count=_ipwork_metrics_context.source_bytes)
            finally:
                elapsed_ms = (time.monotonic() - started) * 1000
                download_ms += round(elapsed_ms)
                _ipwork_metric('download', duration_ms=elapsed_ms, observation=True)
        if visual and not use_original and not visual_bytes_cache:
            # No preview was available (the preview step produced none this
            # pass, or there was no cached preview to reuse). Resolve ONE
            # canonical visual source for every visual step via the most-capable
            # decoder -- the same convert_image_to_jpeg the preview step uses --
            # instead of handing each step the raw original to decode
            # independently. For an undecodable RAW (e.g. CRW) that decode is
            # exactly what already failed, so rather than four steps each
            # re-failing with four different reasons, record one verdict and
            # raise so all of them report a single coherent 'source_undecodable'.
            # use_original repair passes are intentionally exempt: they keep the
            # full raw original for higher-detail re-processing.
            preview_result = client_processing.get('preview')
            canonical = None
            # Skip re-running the decode when the preview step already tried the
            # very same convert_image_to_jpeg this pass and produced nothing.
            if not (isinstance(preview_result, dict) and preview_result.get('hasData') is False):
                from image_utils import convert_image_to_jpeg
                try:
                    produced = convert_image_to_jpeg(original_bytes_cache[0], filename)
                except Exception:
                    produced = None
                if produced and _looks_like_jpeg(produced):
                    try:
                        from ipwork_image import rgb_image, remember_crop_preview
                        with rgb_image(produced, filename) as pixels:
                            pixels.load()  # fully validate; seed the shared decode when enabled
                            remember_crop_preview(user_id, filename, get_source_metadata(),
                                                  produced, pixels.width, pixels.height)
                        canonical = produced
                    except Exception:
                        canonical = None
            if canonical is not None:
                visual_bytes_cache.append(canonical)
                return canonical
            visual_undecodable.append('source_undecodable')
            raise _VisualSourceUndecodable(f'source_undecodable: {filename}')
        return original_bytes_cache[0]

    def _failure_shape(step: str, error: str) -> Dict:
        # storage_utils's face block only resolves face_status to a terminal
        # state when isinstance(faces, list) is true (even empty) -- without
        # 'faces': [] here, a missing/crashing face processor would leave
        # face_status stuck at 'running' forever instead of a retryable
        # 'failed' (see ipwork_face.process_face's own except blocks for the
        # same fix applied at the per-step level).
        shape: Dict = {'hasData': False, 'error': error}
        if step == 'face':
            shape.update({'faces': [], 'rawFaceCount': 0, 'faceFailureStage': 'unsupported_runtime', 'faceFailureDetail': error})
        return shape

    # Timed separately from each step below (instead of folding it into
    # whichever step happens to trigger the lazy download) so a slow step
    # can't be blamed for I/O that's really the metadata read + blob fetch.
    step_ms: Dict[str, int] = {}
    def packet_downloaded(size):
        _ipwork_metric('metadata_packet_download_bytes', count=size)
        processing_diagnostics.file_event('vision_download', user_id, filename, role='vision',
            source='metadata_packet', bytes=size)
    for step in steps:
        if step not in IPWORK_STEPS:
            continue
        processor = IPWORK_STEP_PROCESSORS.get(step)
        if processor is None:
            client_processing[step] = _failure_shape(step, 'not_implemented')
            processing_diagnostics.file_event('vision_step', user_id, filename, role='vision',
                step=step, error=True, reason='not_implemented')
            continue
        if step in _VISUAL_IPWORK_STEPS and visual_undecodable:
            # The single shared visual source was already determined undecodable
            # by an earlier visual step this pass -- report the SAME coherent
            # reason for every visual step instead of re-decoding the raw
            # original (the exotic-RAW cascade: N steps, N unrelated failures).
            client_processing[step] = _failure_shape(step, 'source_undecodable')
            processing_diagnostics.file_event('vision_step', user_id, filename, role='vision',
                step=step, error=True, reason='source_undecodable')
            continue
        geo_exif = None
        packet_exif = None
        packet_outcome = None
        try:
            if step == 'exif' and IPWORK_REUSE_METADATA_PACKET and not use_original:
                import ipwork_geo
                if processor is ipwork_geo.process_exif and get_source_metadata().get('uploadMetadataPacket'):
                    import storage_utils
                    from upload_metadata import extract_candidate
                    def packet_finished(reason):
                        nonlocal packet_outcome
                        packet_outcome = reason
                        worker_logger.info('ipwork metadata outcome user=%s file=%s reason=%s', user_id, filename, reason)
                    packet_started = time.monotonic()
                    packet_exif = extract_candidate(storage_utils, filename, get_source_metadata(),
                        on_download=packet_downloaded,
                        on_outcome=packet_finished,
                        on_diagnostic=lambda info: worker_logger.info('ipwork metadata diagnostic user=%s file=%s version=%s category=%s',
                            user_id, filename, info['version'], info['category']))
                    if packet_exif is not None:
                        _ipwork_metrics_context.source_bytes = int(get_source_metadata().get('size') or 0)
                    _ipwork_metric('metadata_packet', duration_ms=(time.monotonic() - packet_started) * 1000, observation=True)
                    _ipwork_metric('metadata_packet_reused' if packet_exif is not None else 'metadata_packet_fallback')
                elif processor is ipwork_geo.process_exif:
                    worker_logger.info('ipwork metadata outcome user=%s file=%s reason=not_submitted', user_id, filename)
            if step == 'map_detection' and IPWORK_REUSE_EXIF and not use_original:
                import ipwork_geo
                if processor is ipwork_geo.process_geo:
                    exif_result = client_processing.get('exif')
                    if isinstance(exif_result, dict) and (exif_result.get('error') or exif_result.get('errorCode')):
                        # A failed extraction is not verified GPS absence, and
                        # parsing the same bytes again cannot qualify it.
                        client_processing[step] = _failure_shape(step, 'exif_dependency_failed')
                        step_ms[step] = 0
                        _ipwork_metric('step_' + step, duration_ms=0, observation=True)
                        processing_diagnostics.file_event('vision_step', user_id, filename, role='vision',
                            step=step, error=True, reason='exif_dependency_failed')
                        continue
                    if (isinstance(exif_result, dict) and exif_result.get('hasData') is True
                            and not exif_result.get('error') and isinstance(exif_result.get('data'), dict)):
                        geo_exif = exif_result['data']
                    elif (isinstance(exif_result, dict) and exif_result.get('hasData') is False
                          and exif_result.get('verifiedNoExif') is True
                          and exif_result.get('source') == 'server_metadata'):
                        geo_exif = {}
                    else:
                        geo_exif = ipwork_geo.geo_exif_from_metadata(get_source_metadata())
                    if geo_exif is not None:
                        _ipwork_metric('geo_metadata_reused')
            image_bytes = get_image_bytes(step) if geo_exif is None and packet_exif is None else None
            input_kind = ('metadata_packet' if packet_exif is not None else 'stored_exif' if geo_exif is not None
                          else 'preview' if visual_bytes_cache and image_bytes is visual_bytes_cache[0] else 'original')
            worker_logger.info('ipwork input user=%s file=%s step=%s source=%s bytes=%d',
                               user_id, filename, step, input_kind, len(image_bytes) if image_bytes is not None else 0)
            processing_diagnostics.file_event('vision_input', user_id, filename, role='vision',
                step=step, source=input_kind, bytes=len(image_bytes) if image_bytes is not None else 0)
        except _VisualSourceUndecodable:
            # First visual step to discover the shared source won't decode: emit
            # the coherent reason here; the loop-top guard above handles the
            # rest of this pass's visual steps without re-attempting the decode.
            client_processing[step] = _failure_shape(step, 'source_undecodable')
            processing_diagnostics.file_event('vision_step', user_id, filename, role='vision',
                step=step, error=True, reason='source_undecodable')
            continue
        except Exception as exc:
            worker_logger.exception('ipworker image download failed for %s/%s', user_id, filename)
            client_processing[step] = _failure_shape(step, 'download_failed')
            processing_diagnostics.file_event('vision_step', user_id, filename, role='vision',
                step=step, error=True, reason='download_failed')
            continue
        step_started = time.monotonic()
        try:
            if packet_exif is not None:
                result = {'hasData': True, 'data': packet_exif, 'source': 'browser_metadata_packet'}
                if packet_outcome == 'reused_no_exif':
                    result['verifiedNoExif'] = True
            else:
                result = ipwork_geo.process_geo_from_exif(geo_exif) if geo_exif is not None else processor(user_id, filename, image_bytes)
            client_processing[step] = result if isinstance(result, dict) else _failure_shape(step, 'invalid_result_shape')
        except Exception as exc:
            worker_logger.exception('ipworker step %r failed for %s/%s', step, user_id, filename)
            client_processing[step] = _failure_shape(step, 'processing_failed')
        finally:
            elapsed_ms = (time.monotonic() - step_started) * 1000
            step_ms[step] = round(elapsed_ms)
            _ipwork_metric('step_' + step, duration_ms=elapsed_ms, observation=True)
            diagnostic = {}
            if step == 'exif' and client_processing.get(step, {}).get('error'):
                from exif_utils import ExifExtractionError
                code = client_processing[step].get('errorCode')
                allowed = {'exif_' + category for category in ExifExtractionError.CATEGORIES}
                diagnostic['reason'] = code if isinstance(code, str) and code in allowed else 'exif_processing_failed'
            processing_diagnostics.file_event('vision_step', user_id, filename, role='vision',
                step=step, milliseconds=elapsed_ms, error=bool(client_processing.get(step, {}).get('error')), **diagnostic)
        # 'preview' is meant to run first (see IPWORK_STEPS/callers): once it
        # succeeds, put the ~2048px shrunk bytes into the visual cache so
        # every later visual step (thumbnail/face/ocr/ai_vision) decodes
        # that instead of re-downloading/re-decoding the full original --
        # Metadata steps still receive the original with its EXIF/GPS intact.
        if step == 'preview' and client_processing[step].get('hasData') and not use_original:
            try:
                visual_bytes_cache[:] = [base64.b64decode(str(client_processing[step].get('data') or ''))]
                from ipwork_image import rgb_image, remember_crop_preview
                with rgb_image(visual_bytes_cache[0], 'preview.jpg') as pixels:
                    remember_crop_preview(user_id, filename, get_source_metadata(), visual_bytes_cache[0], pixels.width, pixels.height)
            except Exception:
                worker_logger.exception('ipworker failed to swap in shrunk preview bytes for %s/%s', user_id, filename)
    worker_logger.info(
        'ipwork step timings user=%s file=%s download_ms=%s step_ms=%s source_bytes=%s',
        user_id, filename, download_ms, step_ms, _ipwork_metrics_context.source_bytes,
    )
    return client_processing


def _ipwork_result_face_count(client_processing) -> int:
    """Count only array-shaped faces; diagnostics must not reject malformed results."""
    if not isinstance(client_processing, dict):
        return 0
    face = client_processing.get('face')
    if not isinstance(face, dict):
        return 0
    faces = face.get('faces')
    return len(faces) if isinstance(faces, (list, tuple)) else 0


def _handle_ipwork_queue_payload(payload: Dict, job_id: str, user_id: str) -> str:
    from ipwork_image import crop_input_job, original_input_job
    filename = str(payload.get('filename') or '').strip()
    with original_input_job(user_id, filename), crop_input_job(user_id, filename), processing_diagnostics.media_download_scope(
            'inference', user=user_id, filename=filename):
        return _handle_ipwork_queue_payload_impl(payload, job_id, user_id)


def _handle_ipwork_queue_payload_impl(payload: Dict, job_id: str, user_id: str) -> str:
    """Process one ipwork queue message. Returns 'done', 'noop', 'lease_busy',
    or 'not_found'.

    In 'both' mode the browser and ipworker are both trying to process the
    same upload, so before doing any work ipworker first competes for the
    same per-photo processing lease the browser's own tabs already use to
    avoid double-processing each other (claim_processing_lease in
    storage_utils.py -- see /upload/processing/claim). Whichever side claims
    the lease does the work; the other observes it's already held and backs
    off without wasting any inference. This also protects against two
    ipworker replicas (KEDA can scale it beyond 1) picking up the same photo.

    Results are written through the same path the browser uses, tagged with
    origin='ipworker' so provenance and the write-time _step_locked_done
    guard (storage_utils.py) both see who computed this -- a second line of
    defense in case a lease expired mid-flight and got reclaimed.

    A 'lease_busy' return tells run_ipworker's caller to leave the queue
    message undeleted so it gets redelivered and retried later (see
    IPWORK_LEASE_RETRY_LIMIT) -- this is what lets ipworker finish a photo
    whose browser tab claimed the lease and then closed mid-processing,
    instead of that photo only ever getting picked up again if some browser
    tab reopens and polls /upload/processing/pending.

    A 'not_found' return means the photo is gone for good (deleted while
    this message sat in the queue, e.g. uploaded during an ipworker outage
    and deleted before it came back) -- there is no future state in which
    retrying would succeed, so unlike 'lease_busy' this tells the caller to
    delete the message immediately instead of burning IPWORK_LEASE_RETRY_LIMIT
    redeliveries (each costing one IPWORKER_VISIBILITY_TIMEOUT_SECONDS wait)
    on a photo that will never come back.
    """
    filename = str(payload.get('filename') or '').strip()
    steps = [str(s).strip() for s in (payload.get('steps') or []) if str(s).strip() in IPWORK_STEPS]
    if not filename or not user_id or not steps:
        return 'noop'
    if is_video_file(filename):
        if job_id:
            _upsert_job_status(job_id, user_id, 'ipwork', 'done')
        return 'noop'
    message_started = time.monotonic()
    _ipwork_metrics_context.source_bytes = 0
    lease_owner = f'ipworker-{job_id}'
    try:
        lease_started = time.monotonic()
        lease = _ipwork_timed_call('lease', claim_processing_lease, user_id, filename, lease_owner,
                      lease_seconds=IPWORKER_LEASE_SECONDS, steps=steps)
        lease_claim_ms = round((time.monotonic() - lease_started) * 1000)
    except PhotoNotFoundError as exc:
        # Row was deleted (or soft-deleted) out from under this queued
        # message -- nothing to retry, so don't treat it like lease
        # contention (which would redeliver it up to IPWORK_LEASE_RETRY_LIMIT
        # times for no reason).
        _upsert_job_status(job_id, user_id, 'ipwork', 'skipped', reason=str(exc))
        return 'not_found'
    except Exception as exc:
        # Another worker (a browser tab, or another ipworker replica) already
        # holds an active lease on this photo -- they're doing the work.
        _upsert_job_status(job_id, user_id, 'ipwork', 'skipped', reason=str(exc))
        return 'lease_busy'
    # Drop any step someone else already finished while this message was
    # sitting in the queue (e.g. a redelivered retry, or two ipwork messages
    # for the same photo) -- claim_processing_lease just computed fresh
    # statuses, so this is free and avoids redoing completed inference.
    #
    # 'thumbnail' is excluded from that general rule: unlike ocr/face/
    # map_detection (where 'no_data'/'skipped' is a trustworthy "we checked,
    # there's genuinely nothing there"), a browser-reported 'skipped'/
    # 'no_data'/'unsupported' thumbnail only means the browser's lightweight
    # embedded-preview scan gave up -- it says nothing about whether a real
    # thumbnail exists. ipworker's own extraction (exiftool across several
    # embedded-preview tags) is strictly more capable, so it must still get a
    # chance to run; only a genuinely-produced 'done' thumbnail should block
    # it. Without this, kickOffThumbnailForFile's early browser-only report
    # (written before this queue message is even picked up) permanently
    # locked every such RAW photo out of ipworker's better fallback.
    lease_statuses = lease.get('statuses') or {}
    runnable_steps = [
        step for step in steps
        if str(lease_statuses.get(f'{step}Status') or '').strip().lower() not in (
            {'done', 'unrecoverable'} if step == 'thumbnail' else {'done', 'no_data', 'skipped', 'unsupported', 'unrecoverable'}
        )
    ]
    # claim_processing_lease reads the raw face_status field, which doesn't
    # know about embedding-version staleness -- a 'done' status there just
    # means SOME embedding was stored, not that it's the current model. The
    # sweep (_ipwork_sweep_eligible_steps) already re-offers these photos
    # for exactly this reason; without this check here too, every one of
    # them would round-trip through claim_processing_lease, see 'done', and
    # get marked 'skipped' -- silently discarding the whole point of
    # queueing them (this is exactly what happened the first time the sweep
    # ran against a real stale-embedding-version backlog).
    reprocessing = False
    if 'face' in steps and 'face' not in runnable_steps:
        # Reuse the row claim_processing_lease already fetched (and just
        # wrote) above instead of a second get_entity for the same
        # PartitionKey/RowKey -- see claim_processing_lease's 'entity' field.
        entity = lease.get('entity') or {}
        if _browser_processing_face_version_stale(entity):
            runnable_steps.append('face')
            reprocessing = True
    if not runnable_steps:
        from processing_completion import completion_capture_enabled
        if completion_capture_enabled():
            from storage_utils import qualify_completed_processing
            try:
                recovered_metadata = qualify_completed_processing(user_id, filename, lease)
            finally:
                release_processing_lease(user_id, filename, lease_owner,
                    expected_processing_fence=lease['entity'].get('processingFence'))
            if 'face' in steps:
                _queue_people_clustering_after_face_processing(user_id, filename, recovered_metadata)
            _upsert_job_status(job_id, user_id, 'ipwork', 'done', reason='artifact_receipt_recovered')
            return 'done'
        release_processing_lease(user_id, filename, lease_owner,
                **({'expected_processing_fence': lease['entity']['processingFence']}
                   if (lease.get('entity') or {}).get('processingFence') else {}))
        _upsert_job_status(job_id, user_id, 'ipwork', 'skipped', reason='already_done')
        _ipwork_metric('already_processed')
        return 'noop'
    # Only stale-terminal-face reruns have positive reprocessing evidence here.
    # Nonterminal lease status is NOT proof of a genuinely new upload.
    _ipwork_metric('eligibility_reprocessing' if reprocessing else 'eligibility_unknown')
    _upsert_job_status(job_id, user_id, 'ipwork', 'running')
    lease_cleared_by_apply = False
    try:
        steps_started = time.monotonic()
        step_options = {}
        if isinstance(lease.get('entity'), dict):
            step_options['metadata_snapshot'] = dict(lease['entity'])
        if payload.get('imageSource') == 'original':
            step_options['use_original'] = True
        client_processing = _ipwork_timed_call('steps', _run_ipwork_steps,
            user_id, filename, runnable_steps, **step_options)
        steps_ms = round((time.monotonic() - steps_started) * 1000)
        apply_started = time.monotonic()
        metadata = _ipwork_timed_call('apply', apply_client_processing_results_for_file,
            user_id,
            filename,
            client_processing=client_processing,
            client_processing_report=None,
            client_asset_id=f'ipworker:{job_id}',
            origin='ipworker',
            claimed_steps=runnable_steps,
            lease_owner=lease_owner,
            expected_processing_revision=(lease.get('entity') or {}).get('processingRevision'),
            expected_processing_fence=(lease.get('entity') or {}).get('processingFence'),
        )
        apply_ms = round((time.monotonic() - apply_started) * 1000)
        # apply_client_processing_results_for_file already clears the lease
        # fields in the fenced result commit once it returns -- mark that here so the
        # finally block below doesn't pay a redundant read+write re-releasing
        # a lease that's already cleared (same waste class just fixed on the
        # browser side, see browser AI heartbeat/release redundancy).
        lease_cleared_by_apply = True
        # The browser reaches this same trigger via /upload and
        # /upload/client-processing right after it POSTs its own results
        # (see those routes). ipworker writes results directly through
        # apply_client_processing_results_for_file instead of an HTTP call,
        # so without this it would detect faces that never get clustered
        # into people -- they'd just sit unassigned until someone manually
        # ran the admin recluster-repair flow.
        cluster_started = time.monotonic()
        # Historical face_status='done' is not evidence this job changed faces.
        # Gate on executed steps, not requested steps (face may have been skipped).
        if 'face' in runnable_steps:
            try:
                _queue_people_clustering_after_face_processing(user_id, filename, metadata)
            except Exception:
                worker_logger.exception('Failed to auto-queue clustering for %s after ipwork', filename)
        cluster_ms = round((time.monotonic() - cluster_started) * 1000)
        _ipwork_metric('cluster', duration_ms=(time.monotonic() - cluster_started) * 1000, observation=True)
        _upsert_job_status(job_id, user_id, 'ipwork', 'done')
        # Queue 'done' intentionally retains its historical apply-returned
        # semantics. Productive is stricter and never infers success from a
        # historical face status while the executed processor reported error.
        results_ok = isinstance(client_processing, dict) and all(
            isinstance(client_processing.get(step), dict)
            and isinstance(client_processing[step].get('hasData'), bool)
            and not client_processing[step].get('error')
            and not client_processing[step].get('faceFailureStage')
            and str(metadata.get(step + '_status') or '').lower() not in {'failed', 'pending', 'running'}
            for step in runnable_steps)
        # Apply updates this mutable snapshot with status_updates before its
        # successful write. A failed/pending status vetoes the proxy; a prior
        # successful status alone still cannot prove a new durable completion.
        explicit_error = isinstance(client_processing, dict) and any(
            isinstance(client_processing.get(step), dict)
              and (client_processing[step].get('error') or client_processing[step].get('faceFailureStage')
                  or str(metadata.get(step + '_status') or '').lower() == 'failed')
            for step in runnable_steps)
        _ipwork_metric('productive_completed' if results_ok else
                       'completed_with_step_error' if explicit_error else 'completed_result_unknown')
        processing_diagnostics.file_event('vision_result', user_id, filename, role='vision',
            batch_id=processing_diagnostics.batch_id(payload.get('uploadBatchId')), productive=results_ok,
            step_error=explicit_error, total_ms=(time.monotonic() - message_started) * 1000,
            lease_ms=lease_claim_ms, apply_ms=apply_ms, steps_ms=steps_ms, cluster_ms=cluster_ms,
            face_count=_ipwork_result_face_count(client_processing) if 'face' in runnable_steps else 0)
        source_bytes = _ipwork_metrics_context.source_bytes
        if results_ok:
            _ipwork_metric('productive_source_bytes', count=source_bytes)
        if 'face' in runnable_steps and isinstance(client_processing, dict) and isinstance(client_processing.get('face'), dict):
            face_result = client_processing['face']
            diagnostic = face_result.get('faceDiagnostics')
            if isinstance(diagnostic, dict):
                timings = diagnostic.get('stageTimingsMs')
                if isinstance(timings, dict):
                    for phase in ('decode', 'detect', 'landmarkWait', 'landmark', 'align', 'embed'):
                        value = timings.get(phase)
                        if isinstance(value, (int, float)) and not isinstance(value, bool):
                            _ipwork_metric('face_' + phase, duration_ms=value, observation=True)
            # Source result alone cannot see backend quality rejection.
            try:
                applied_face = json.loads(metadata.get('processing_metadata') or '{}').get('client_face') or {}
            except (ValueError, TypeError, AttributeError):
                applied_face = {}
            failure_stage = str(applied_face.get('faceFailureStage') or face_result.get('faceFailureStage') or '')
            if failure_stage:
                _ipwork_metric('face_quality_rejected' if failure_stage == 'quality_filter_rejected'
                               else 'face_postprocessing_failed')
            elif face_result.get('hasData'):
                _ipwork_metric('face_embedded')
            elif face_result.get('rawFaceCount') == 0 and face_result.get('faceModelReady') is True:
                _ipwork_metric('face_no_detection')
        # Total-vs-sum-of-parts breakdown for the whole message, not just the
        # per-step split inside _run_ipwork_steps -- lease_claim_ms/apply_ms/
        # cluster_ms cover everything outside that per-step breakdown.
        worker_logger.info(
            'ipwork message timings user=%s file=%s lease_claim_ms=%s steps_ms=%s apply_ms=%s cluster_ms=%s total_ms=%s requested_steps=%s runnable_steps=%s face_count=%s source_bytes=%s productive=%s',
            user_id, filename, lease_claim_ms, steps_ms, apply_ms, cluster_ms,
            round((time.monotonic() - message_started) * 1000),
            ','.join(steps), ','.join(runnable_steps),
            _ipwork_result_face_count(client_processing) if 'face' in runnable_steps else 0,
            source_bytes, results_ok,
        )
    finally:
        # Only needed when apply_client_processing_results_for_file never
        # got far enough to clear the lease itself (e.g. an exception from
        # _run_ipwork_steps or the apply call), so a failed attempt doesn't
        # leave the lease held until it naturally expires after
        # IPWORKER_LEASE_SECONDS.
        if not lease_cleared_by_apply:
            release_processing_lease(user_id, filename, lease_owner,
                **({'expected_processing_fence': lease['entity']['processingFence']}
                   if (lease.get('entity') or {}).get('processingFence') else {}))
    return 'done'


@processing_diagnostics.measured('vision', 'model_prewarm')
def _prewarm_ipwork_models() -> None:
    """Synchronously triggers every lazily-created ipwork singleton once,
    before the worker pool starts, so the unlocked check-then-set race in
    each module's lazy getter is never hit concurrently once
    IPWORKER_CONCURRENCY > 1 threads start running steps. Also removes
    first-message cold-start latency. Best-effort and per-module isolated,
    matching _register_ipwork_processors' pattern -- one model failing to
    load here shouldn't block the others; the existing per-step
    'not_implemented'/error-shape fallback already handles a model being
    unavailable at request time."""
    try:
        import ipwork_face
        processing_diagnostics.call('vision', 'warm_face_detector', ipwork_face._get_yolo_session)
        processing_diagnostics.call('vision', 'warm_face_embedding', ipwork_face._get_adaface_session)
        processing_diagnostics.call('vision', 'warm_face_landmarker', ipwork_face._get_face_landmarker)
    except Exception:
        worker_logger.exception('ipwork_face model pre-warm failed')
    try:
        import vision_utils
        processing_diagnostics.call('vision', 'warm_clip', vision_utils._load_model)
        # Opt-in one-thread ONNX CLIP (IPWORK_CLIP_ONNX): export the towers here
        # so the one-time cost is paid at warmup, not on the first photo. A
        # no-op when the flag is off; falls back to PyTorch if export fails.
        if vision_utils._clip_onnx_enabled():
            processing_diagnostics.call('vision', 'warm_clip_onnx', vision_utils._load_onnx_towers)
    except Exception:
        worker_logger.exception('vision_utils CLIP model pre-warm failed')
    try:
        import ipwork_vision
        processing_diagnostics.call('vision', 'warm_vocabulary', ipwork_vision._load_vocabulary)
    except Exception:
        worker_logger.exception('ipwork_vision vocabulary pre-warm failed')
    try:
        import maps_utils
        processing_diagnostics.call('vision', 'warm_geo_index', maps_utils.prewarm_offline_geocoder)
    except Exception:
        worker_logger.exception('maps_utils geocoder pre-warm failed')


@processing_diagnostics.measured('vision', 'message', state='processing')
def _process_ipwork_message(message) -> str:
    processing_diagnostics.message_event('vision_started', message, role='vision')
    try:
        with processing_diagnostics.trace(message), perf_instrumentation.scope('ipwork.message', dequeue=getattr(message, 'dequeue_count', None)):
            outcome = _process_ipwork_message_impl(message)
            processing_diagnostics.message_event('vision_attempt', message, role='vision', outcome=outcome)
            return outcome
    finally:
        flush_all_dirty_filename_buffers()      # the worker that builds the indexes is another process: publish the marks now


def _process_ipwork_message_impl(message) -> str:
    """Runs on a worker thread. Parses one queue message and dispatches it
    through _handle_ipwork_queue_payload, returning the outcome string
    ('done'/'noop'/'lease_busy'/'not_found'/'error'/'retry_exhausted'). Never raises -- any exception here is
    caught and reported via _upsert_job_status, the same as the old
    single-message loop body did inline, so a bug in one worker thread
    can't escape into the main thread's future.result() call."""
    payload = {}
    job_id = ''
    user_id = ''
    outcome = 'noop'
    dequeue_count = int(getattr(message, 'dequeue_count', 0) or 0)
    try:
        payload = json.loads(message.content or '{}')
        if isinstance(payload, dict):
            job_id = str(payload.get('jobId') or payload.get('correlationId') or '').strip()
            user_id = str(payload.get('user_id') or payload.get('userId') or '').strip()
            if payload.get('type') == TAG_INDEX_MAINTENANCE_TYPE:
                import index_progress
                with index_progress.reporting_to(getattr(_ipwork_metrics_context, 'wave_progress', None)):
                    return _run_tag_index_maintenance_payload(payload)
            if payload.get('type') == 'upload_wave_stage':
                from wave_runtime import consume
                # Same budget the ipwork watchdog below uses to decide when to
                # kill a stuck task -- minus a safety margin, so a large wave
                # voluntarily checkpoints and returns before the watchdog can
                # kill this whole message mid-pass (which would otherwise burn
                # one of the stage's 5 delivery attempts on a wave that was
                # simply too large, not actually stuck).
                task_limit = min(IPWORKER_TASK_TIMEOUT_SECONDS, max(1, IPWORKER_VISIBILITY_TIMEOUT_SECONDS - 30))
                return consume(payload, deadline=time.monotonic() + max(0.1, task_limit - 20),
                    progress=getattr(_ipwork_metrics_context, 'wave_progress', None))
            if _library_cut_over_to_waves(user_id):
                return 'noop'
            if dequeue_count > IPWORKER_MAX_RETRIES:
                if job_id and user_id:
                    try:
                        _upsert_job_status(
                            job_id, user_id, 'ipwork', 'failed',
                            error=(
                                f'Exceeded max retries ({IPWORKER_MAX_RETRIES}); '
                                f'redelivered {dequeue_count} times without completing. '
                                'Retry manually if this job is still wanted.'
                            ),
                        )
                    except Exception:
                        pass
                worker_logger.warning(
                    'Dropping ipwork queue message after %s dequeues (max %s), job_id=%s',
                    dequeue_count, IPWORKER_MAX_RETRIES, job_id,
                )
                return 'retry_exhausted'  # terminal ACK, not a productive completion/milestone
            outcome = _handle_ipwork_queue_payload(payload, job_id, user_id)
    except Exception as exc:
        if isinstance(payload, dict) and payload.get('type') == TAG_INDEX_MAINTENANCE_TYPE:
            worker_logger.exception('Tag maintenance dispatch failed; retaining queue receipt')
            return 'tag_index_retry'
        if job_id and user_id:
            try:
                _upsert_job_status(job_id, user_id, 'ipwork', 'failed', error='Photo processing failed')
            except Exception:
                pass
        worker_logger.exception('Failed to process ipwork queue message')
        # Previously forced outcome='done' here, which made run_ipworker delete
        # the message on the very first failed attempt -- a genuine processing
        # error (DB write hiccup, transient dependency failure, whatever)
        # silently dropped the photo forever with zero retries, since the
        # dequeue_count>IPWORKER_MAX_RETRIES ceiling above only ever gets a
        # chance to fire on a *redelivered* message. 'error' instead leaves the
        # message in the queue (see the outcome check in run_ipworker) so it's
        # redelivered and retried, bounded by that same ceiling.
        outcome = 'error'
    return outcome


def _log_ipwork_memory_sample(in_flight_after: int) -> None:
    """Logs (peak RSS so far, current in-flight count) with the 60-second
    throughput window and final shutdown sample, so benchmark runs can correlate
    memory against how many photos were genuinely concurrent -- Azure
    Monitor's WorkingSetBytes is container-aggregate only and can't show
    whether N concurrent photos need ~N x one photo's memory or worse.
    True per-thread RSS isn't a meaningful OS concept (threads share one
    process address space), so this is a process-wide sample, not a
    per-worker one -- correlate the *sequence* of samples against
    IPWORKER_CONCURRENCY across benchmark runs instead."""
    peak_bytes = resource_sample()['peak_rss_bytes']
    if peak_bytes is None:
        return
    peak_rss_mb = peak_bytes / (1024 * 1024)
    worker_logger.info('ipwork memory sample: peak_rss_mb=%.1f in_flight=%s', peak_rss_mb, in_flight_after)


# How many processed files (per user) between ipworker-driven index rebuilds.
# The worker also always fires one final rebuild when it fully drains the
# queue, so on a batch smaller than this the user still gets exactly one
# rebuild at the end; on a batch larger than this they get one every
# IPWORKER_INDEX_REBUILD_MILESTONE files plus a final one at drain, so a very
# large import keeps the derived indexes reasonably fresh mid-flight instead
# of only at the very end.
IPWORKER_INDEX_REBUILD_MILESTONE = int(os.getenv('IPWORKER_INDEX_REBUILD_MILESTONE', '10000'))


class _IpworkThroughputWindow:
    """Thread-safe bounded metrics; queue outcomes remain distinct from ACKs."""
    def __init__(self):
        self.started = self.last_logged = time.monotonic()
        self.collector = IpworkerMetrics(IPWORKER_CONCURRENCY, clock=lambda: time.monotonic())
        self.cumulative = self.collector.cumulative
        self.window = self.collector.window
        self.identity = replica_identity()
        self.config = {'concurrency': IPWORKER_CONCURRENCY,
                       'shared_decode': IPWORK_SHARED_DECODE,
                       'reuse_preview': IPWORK_REUSE_PREVIEW,
                       'reuse_exif': IPWORK_REUSE_EXIF,
                       'reuse_metadata_packet': IPWORK_REUSE_METADATA_PACKET,
                       'face_reconcile_batch_size': IPWORKER_FACE_RECONCILE_BATCH_SIZE,
                       'visibility_timeout_seconds': IPWORKER_VISIBILITY_TIMEOUT_SECONDS,
                       'task_timeout_seconds': IPWORKER_TASK_TIMEOUT_SECONDS,
                       'lease_seconds': IPWORKER_LEASE_SECONDS,
                       'max_retries': IPWORKER_MAX_RETRIES,
                       'lease_retry_limit': IPWORK_LEASE_RETRY_LIMIT,
                       'shutdown_grace_seconds': IPWORKER_SHUTDOWN_GRACE_SECONDS,
                       'poll_seconds': float(os.getenv('IPWORKER_POLL_SECONDS', '2')),
                       'registered_steps': [step for step in IPWORK_STEPS if step in IPWORK_STEP_PROCESSORS],
                       'face_embedding_version': str(IPWORKER_FACE_CLUSTER_EMBEDDING_VERSION)[:128]}

    def record(self, key, duration_ms=None, count=1):
        self.collector.record(key, duration_ms, count)

    def log(self, in_flight, *, force=False, oldest_task_seconds=0, preparation_seconds=0):
        now = time.monotonic()
        elapsed = now - self.last_logged
        if not force and elapsed < 60:
            return
        metrics = self.collector.snapshot(elapsed, now - self.started)
        metrics.update({'window_seconds': round(elapsed, 3),
                'elapsed_seconds': round(now - self.started, 3), 'in_flight': in_flight,
                'identity': self.identity, 'config': self.config})
        metrics['loop']['oldest_task_seconds'] = round(oldest_task_seconds, 3)
        metrics['loop']['preparation_seconds'] = round(preparation_seconds, 3)
        metrics['done_per_hour'] = round(metrics['window']['done'] * 3600 / elapsed, 3) if elapsed > 0 else 0
        metrics['productive_per_hour'] = round(metrics['window']['productive_completed'] * 3600 / elapsed, 3) if elapsed > 0 else 0
        metrics['throughput_units'] = 'MB/hour/replica; 1 MB = 1000000 bytes'
        for rate, counter in (('downloaded_mb_per_hour', 'source_download_bytes'),
                              ('preview_downloaded_mb_per_hour', 'preview_download_bytes'),
                              ('metadata_downloaded_mb_per_hour', 'metadata_packet_download_bytes'),
                              ('productive_mb_per_hour', 'productive_source_bytes')):
            metrics[rate] = round(metrics['window'][counter] * 3600 / (elapsed * 1000000), 3) if elapsed > 0 else 0
        transferred = (metrics['window']['source_download_bytes'] + metrics['window']['preview_download_bytes']
                       + metrics['window']['metadata_packet_download_bytes'])
        metrics['total_downloaded_mb_per_hour'] = round(transferred * 3600 / (elapsed * 1000000), 3) if elapsed > 0 else 0
        # Keep each console record small; a fully populated pair of histograms
        # can exceed log transport line limits. Main record retains quantiles,
        # counts and sums; full bucket arrays get fixed-label phase records.
        for timing in sorted(set(metrics['histograms']['window']) | set(metrics['histograms']['cumulative'])):
            if timing == 'retry_depth':
                continue
            detail = {'identity': self.identity, 'timing': timing,
                      'window_seconds': metrics['window_seconds'],
                      'elapsed_seconds': metrics['elapsed_seconds']}
            for period in ('window', 'cumulative'):
                histogram = metrics['histograms'][period].get(timing)
                if histogram is not None:
                    detail[period] = dict(histogram)
                    histogram.pop('bucket_counts', None)
                    histogram.pop('bucket_upper_bounds', None)
            worker_logger.info('ipwork latency histogram metrics=%s', json.dumps(detail, sort_keys=True, separators=(',', ':')))
        worker_logger.info('ipwork throughput metrics=%s', json.dumps(metrics, sort_keys=True, separators=(',', ':')))
        _log_ipwork_memory_sample(in_flight)
        self.last_logged = now


def _ipwork_message_user_id(message) -> str:
    """Best-effort re-parse of the user/library id from a completed ipwork
    queue message, for per-user rebuild accounting in run_ipworker. The
    processing path itself already parsed this; re-reading here keeps the
    _process_ipwork_message outcome contract (a plain string) unchanged."""
    try:
        payload = json.loads(getattr(message, 'content', '') or '{}')
        if isinstance(payload, dict):
            return str(payload.get('user_id') or payload.get('userId') or '').strip()
    except Exception:
        pass
    return ''


_INDEXER_REBUILD_TRIGGER_COOLDOWN_SECONDS = float(os.getenv('INDEXER_REBUILD_TRIGGER_COOLDOWN_SECONDS', '30'))
_INDEXER_REBUILD_TRIGGER_LAST: Dict[str, float] = {}
_INDEXER_REBUILD_TRIGGER_LOCK = threading.Lock()


def _trigger_indexer_rebuild(user_id: str, reason: str = 'trigger', scope: str = 'full') -> None:
    """Request scoped work on the dedicated index queue, with a short cooldown.

    The optional HTTP fallback asks indexer's API to persist the same intent;
    neither the caller nor the HTTP handler builds catalog artifacts inline.
    """
    if str(reason).startswith(('upload','ipwork','post-finalize')) and _library_cut_over_to_waves(user_id):
        return
    indexer_url = os.getenv('INDEXER_INTERNAL_URL', '').strip()
    key = str(user_id or '').strip()
    if not key or (not indexer_url and index_maintenance_queue_client is None):
        return
    now = time.monotonic()
    cooldown_key = f'{key}|{scope}'   # a light trigger must not swallow a people/full one
    with _INDEXER_REBUILD_TRIGGER_LOCK:
        last = _INDEXER_REBUILD_TRIGGER_LAST.get(cooldown_key)
        if last is not None and (now - last) < _INDEXER_REBUILD_TRIGGER_COOLDOWN_SECONDS:
            return
        _INDEXER_REBUILD_TRIGGER_LAST[cooldown_key] = now
    # Preferred: queue the build on the worker (see enqueue_index_build), and
    # also try an inline merge in `core` for the bounded scopes (see
    # dispatch_scoped_rebuild). The indexer HTTP path below is only the
    # fallback when no queue is configured.
    if index_maintenance_queue_client is not None:
        try:
            if dispatch_scoped_rebuild(key, reason, scope) != 'unavailable':
                return
        except Exception:
            worker_logger.exception('Failed to enqueue index build for %s', key)
    if not indexer_url:
        return

    # HTTP fallback (used when queue is unavailable). Make a best-effort POST with a
    # short timeout to avoid blocking the caller. The indexer POST itself is
    # fire-and-forget from our perspective: we return immediately after the
    # HTTP request initiates (possibly before the indexer completes the build).
    # This avoids orphaned daemon threads that die mid-build on container restart.
    try:
        import requests
        token = _issue_session_for(key)
        requests.post(
            f"{indexer_url.rstrip('/')}/api/tools/indexes/build",
            json={'scope': scope, 'reason': reason},
            headers={'Authorization': f'Bearer {token}',
                     **origin_auth_headers(os.getenv('ORIGIN_AUTH_SECRET', ''))},
            timeout=5.0,  # Short timeout: connection + initial response only
        )
    except Exception:
        worker_logger.exception('Failed to trigger indexer index rebuild for %s', key)


def _prepare_ipwork_face_indexes(messages, cancelled) -> None:
    """Queue-free, model-free preparation for one bounded receive batch.

    Skip invalid/poison/non-face/deleted/already-current messages. Metadata is
    only an eligibility hint, not proof of an empty namespace. The normal
    processor still claims its lease and recomputes runnable steps afterward.
    """
    started = time.monotonic()
    by_user = {}
    for message in messages:
        if cancelled():
            return
        if int(getattr(message, 'dequeue_count', 0) or 0) > IPWORKER_MAX_RETRIES:
            continue
        try:
            payload = json.loads(message.content or '{}')
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict) and payload.get('type') == TAG_INDEX_MAINTENANCE_TYPE:
            continue  # Model maintenance is never photo/face preparation.
        if not isinstance(payload, dict) or not isinstance(payload.get('steps'), list) or 'face' not in payload['steps']:
            continue
        user_id = str(payload.get('user_id') or payload.get('userId') or '').strip()
        filename = str(payload.get('filename') or '').strip()
        if not user_id or not filename:
            continue
        if _library_cut_over_to_waves(user_id):
            continue
        try:
            metadata = metadata_table_client.get_entity(partition_key=user_id, row_key=filename)
        except ResourceNotFoundError:
            continue
        if str(metadata.get('processing_state') or '').strip().lower() == 'deleted':
            continue
        if (str(metadata.get('face_status') or '').strip().lower() in {'done', 'no_data', 'skipped', 'unsupported', 'unrecoverable'}
                and not _browser_processing_face_version_stale(metadata)):
            continue
        by_user.setdefault(user_id, set()).add(filename)
    for user_id, filenames in by_user.items():
        if cancelled():
            return
        reconcile_face_filename_indexes_batch(user_id, filenames, cancelled=cancelled)
    worker_logger.info('ipwork face batch prepared messages=%d libraries=%d filenames=%d duration_ms=%.3f',
                       len(messages), len(by_user), sum(len(names) for names in by_user.values()),
                       (time.monotonic() - started) * 1000)


@processing_diagnostics.worker('vision')
def run_ipworker() -> None:
    """Poll the ipwork queue for jobs in a standalone container."""
    processing_diagnostics.emit('worker_import_complete', role='vision', seconds=max(0, time.monotonic() - _APP_IMPORT_STARTED_AT))
    logging.basicConfig(
        level=os.getenv('LOG_LEVEL', 'INFO').upper(),
        format='%(asctime)s %(levelname)s %(name)s %(message)s',
    )
    _register_ipwork_processors()
    _prewarm_ipwork_models()
    poll_seconds = float(os.getenv('IPWORKER_POLL_SECONDS', '2'))
    queue_service_client_local = queue_service_client
    if queue_service_client_local is None:
        _init_storage_clients()
        queue_service_client_local = queue_service_client
    if queue_service_client_local is None:
        raise RuntimeError('Queue service client unavailable')
    queue_client = queue_service_client_local.get_queue_client(IPWORKER_QUEUE_NAME)
    try:
        queue_client.create_queue()
    except Exception:
        pass
    worker_logger.info(
        'ipworker polling queue %s every %ss at concurrency=%s',
        IPWORKER_QUEUE_NAME,
        poll_seconds,
        IPWORKER_CONCURRENCY,
    )
    threading.Thread(target=_ipwork_sweep_loop, name='ipwork-sweep', daemon=True).start()

    # Container Apps sends SIGTERM (not just on deploys -- KEDA scaling this
    # replica down mid-backlog-drain does too, since it recomputes target
    # replica count off the shrinking visible-message count constantly) with
    # no grace handling by default, Python's default SIGTERM disposition
    # kills the process immediately. That can strike between a message
    # finishing its work (results already written) and the delete_message
    # call below that removes it from the queue -- orphaning a message that
    # will never be re-processed differently, just endlessly redelivered.
    # This handler stops pulling new work and gives in-flight messages up to
    # IPWORKER_SHUTDOWN_GRACE_SECONDS to finish and be deleted properly.
    shutdown_requested = threading.Event()

    def _handle_shutdown_signal(signum, _frame) -> None:
        worker_logger.info('ipworker received signal %s, draining in-flight work before exit', signum)
        shutdown_requested.set()

    signal.signal(signal.SIGTERM, _handle_shutdown_signal)
    signal.signal(signal.SIGINT, _handle_shutdown_signal)

    from upload_wave_execution import execution_enabled
    # Wave coordinators already use the process-wide source pool at
    # IPWORKER_CONCURRENCY. Reserve only one queue delivery here so sibling
    # replicas can claim other libraries instead of one replica leasing them
    # all. Legacy per-photo work retains its configured concurrency.
    queue_concurrency = 1 if execution_enabled() else IPWORKER_CONCURRENCY
    executor = ThreadPoolExecutor(max_workers=queue_concurrency, thread_name_prefix='ipwork')
    # Time-based flush for _buffer_incremental_assign_filename's per-user
    # buffers -- a slow trickle of photos for one user would otherwise sit
    # buffered (and un-clustered) until the count cap is reached, which may
    # never happen outside a burst. Stops via the same shutdown_requested
    # Event; _flush_all_incremental_assign_buffers below catches whatever
    # this loop's own cadence didn't get to before exit.
    try:
        # Recover eagerly at startup (rather than waiting for the loop's
        # first poll tick) so filenames checkpointed by a replica that got
        # SIGKILLed before this one started don't sit stranded through a
        # whole cold-start-to-first-poll gap.
        _recover_stranded_cluster_buffer_checkpoints()
    except Exception:
        worker_logger.exception('Startup cluster-buffer checkpoint recovery failed')
    try:
        # The static website's front-door page and album bundle are otherwise only written when an
        # album is first shared, so links opened before that find an empty site.
        _prepare_share_snapshot_site()
    except Exception:
        worker_logger.warning('Startup share snapshot site preparation failed', exc_info=True)
    incremental_assign_flush_thread = threading.Thread(
        target=_run_incremental_assign_flush_loop, args=(shutdown_requested,),
        name='ipwork-cluster-batch-flush', daemon=True)
    incremental_assign_flush_thread.start()
    batch_size = 1 if execution_enabled() else IPWORKER_FACE_RECONCILE_BATCH_SIZE
    # One bounded wave at a time: at most batch_size queue messages held,
    # regardless of inference concurrency. No images/embeddings are prefetched.
    # Preparation runs off the queue thread so ACKs/signals stay responsive.
    preparation_executor = (ThreadPoolExecutor(max_workers=1, thread_name_prefix='ipwork-index')
                            if batch_size > 1 else None)
    preparing = None
    prepare_deadline = None
    preparation_messages = []
    ready = deque()
    batch_received_at = None
    in_flight = {}  # future -> message
    task_started = {}
    task_progress = {}  # Progress at source/page boundaries, never lease heartbeats.
    wave_receipts = {}  # future -> last queue visibility renewal
    task_receipts = {}  # bounded by executor slots, monotonic timestamps only
    throughput = _IpworkThroughputWindow()
    processing_diagnostics.ready('vision', concurrency=IPWORKER_CONCURRENCY,
        preparation_batch_size=batch_size, queue_concurrency=queue_concurrency)
    collector = throughput.collector
    wave_started = None
    wave_receipt_at = None

    def process_measured(message, received_at):
        started = time.monotonic()
        collector.observe('receipt_to_start', max(0, started - received_at) * 1000)
        collector.state(active_delta=1)
        previous = getattr(_ipwork_metrics_context, 'collector', None)
        _ipwork_metrics_context.collector = collector
        previous_progress = getattr(_ipwork_metrics_context, 'wave_progress', None)
        _ipwork_metrics_context.wave_progress = lambda: task_progress.__setitem__(message.id, time.monotonic())
        try:
            return _process_ipwork_message(message)
        finally:
            collector.observe('task', (time.monotonic() - started) * 1000)
            collector.state(active_delta=-1)
            _ipwork_metrics_context.collector = previous
            _ipwork_metrics_context.wave_progress = previous_progress

    def prepare_measured(messages, cancelled):
        started = time.monotonic()
        try:
            return _prepare_ipwork_face_indexes(messages, cancelled)
        finally:
            collector.observe('preparation', (time.monotonic() - started) * 1000)

    def oldest_task_seconds():
        return max(0, time.monotonic() - min(task_started.values())) if task_started else 0

    def close_wave_if_drained():
        # With preparation now overlapping the previous batch's in_flight tail
        # (see the free_slots gate below), back-to-back batches rarely let
        # in_flight/ready/preparing all go empty at once -- 'wave' now mostly
        # measures one continuous busy run across many batches, closing only
        # when the queue genuinely empties, not one batch's receive-to-drain.
        nonlocal wave_started
        if wave_started is not None and not (in_flight or ready or preparing is not None):
            collector.observe('wave', (time.monotonic() - wave_started) * 1000)
            wave_started = None

    # Files successfully processed per user since that user's last index
    # rebuild trigger. Drives the "every IPWORKER_INDEX_REBUILD_MILESTONE
    # files, plus once at full drain" rebuild cadence (see _trigger_tools_
    # index_rebuild). Per-user because the queue is multi-tenant.
    processed_by_user: Dict[str, int] = {}
    shutdown_deadline: Optional[float] = None
    grace_exhausted = False
    exit_code = 0
    try:
        while True:
            try:
                close_wave_if_drained()
                throughput.log(len(in_flight), oldest_task_seconds=oldest_task_seconds(),
                               preparation_seconds=max(0, time.monotonic() - batch_received_at) if preparing is not None else 0)
                if shutdown_requested.is_set() and shutdown_deadline is None:
                    shutdown_deadline = time.monotonic() + IPWORKER_SHUTDOWN_GRACE_SECONDS
                    worker_logger.info(
                        'ipworker shutting down: draining %d in-flight message(s), grace=%ss',
                        len(in_flight), IPWORKER_SHUTDOWN_GRACE_SECONDS,
                    )
                    # Unstarted messages are never ACKed. They redeliver;
                    # only already-running photo work is drained normally.
                    if ready:
                        worker_logger.info('ipwork face batch deferred messages=%d reason=shutdown', len(ready))
                        throughput.record('defer_shutdown', count=len(ready))
                    ready.clear()
                    collector.state(ready=0)

                if preparing is not None and preparing.done():
                    preparation_succeeded = True
                    try:
                        preparing.result()
                    except Exception:
                        # A cancelled/failed scan is NOT a reason to fan out
                        # more expensive scans into every inference slot.
                        # Leave the entire wave unacknowledged for queue retry.
                        preparation_succeeded = False
                        worker_logger.exception('ipwork face index batch preparation failed; deferring batch without per-photo scans')
                    if preparation_succeeded and not shutdown_requested.is_set():
                        ready.extend(preparation_messages)
                    elif preparation_messages:
                        worker_logger.info('ipwork face batch deferred messages=%d reason=%s', len(preparation_messages),
                                           'shutdown' if shutdown_requested.is_set() else 'preparation_failed')
                        throughput.record('defer_shutdown' if shutdown_requested.is_set() else 'defer_preparation_failed',
                                          count=len(preparation_messages))
                    preparation_messages = []
                    preparing = None
                    collector.state(preparing=0, ready=len(ready))

                # Threads cannot be safely killed or replaced while they may
                # still mutate storage. Recycle the PROCESS on a hard overrun,
                # never detach a writer and ACK its message. Incomplete filename
                # generations/processing leases expire; receipts redeliver.
                now = time.monotonic()
                # A healthy wave can finish its last source after its soft
                # yield budget. Renew its queue receipt on the polling thread;
                # acknowledgement must use the newest pop receipt.
                for future, renewed_at in list(wave_receipts.items()):
                    if not future.done() and now-renewed_at >= min(30, IPWORKER_VISIBILITY_TIMEOUT_SECONDS/3):
                        current=in_flight[future]
                        try:
                            renewed=queue_client.update_message(current,visibility_timeout=IPWORKER_VISIBILITY_TIMEOUT_SECONDS)
                            renewed.content=current.content
                            in_flight[future]=renewed
                            wave_receipts[future]=now
                        except Exception:
                            worker_logger.exception('Failed to renew wave Vision queue receipt')
                stuck_preparation = preparing is not None and now >= prepare_deadline + 20
                task_limit = min(IPWORKER_TASK_TIMEOUT_SECONDS, max(1, IPWORKER_VISIBILITY_TIMEOUT_SECONDS - 30))
                stuck_tasks = sum(not future.done() and now - max(started, task_progress.get(in_flight[future].id, started)) >= task_limit
                                  for future, started in task_started.items())
                if stuck_preparation or stuck_tasks:
                    throughput.record('watchdog_preparation', count=int(stuck_preparation))
                    throughput.record('watchdog_tasks', count=stuck_tasks)
                    worker_logger.critical('ipwork watchdog timeout preparation=%s stuck_tasks=%d in_flight=%d ready=%d; exiting for safe redelivery',
                                           stuck_preparation, stuck_tasks, len(in_flight), len(ready))
                    try:
                        import faulthandler
                        faulthandler.dump_traceback(all_threads=True)
                    except Exception:
                        worker_logger.warning('ipwork watchdog could not dump thread stacks', exc_info=True)
                    grace_exhausted = True
                    exit_code = 1
                    break

                if preparation_executor is not None and not shutdown_requested.is_set():
                    while ready and len(in_flight) < queue_concurrency:
                        message = ready.popleft()
                        collector.state(ready=len(ready))
                        # Do not START work with an old visibility receipt.
                        # Leave at least half the timeout for normal processing.
                        if time.monotonic() - batch_received_at >= IPWORKER_VISIBILITY_TIMEOUT_SECONDS / 2:
                            worker_logger.info('ipwork face batch deferred messages=1 reason=visibility_budget')
                            throughput.record('defer_visibility_budget')
                            continue
                        submitted_at = time.monotonic()
                        future = executor.submit(process_measured, message, wave_receipt_at)
                        in_flight[future] = message
                        task_started[future] = submitted_at
                        try:
                            if json.loads(message.content).get('type') in ('upload_wave_stage', TAG_INDEX_MAINTENANCE_TYPE):
                                wave_receipts[future]=submitted_at
                        except (ValueError,TypeError,AttributeError):pass
                        task_receipts[future] = wave_receipt_at

                # Only fetch as many new messages as there are free worker
                # slots -- keeps the pool saturated by refilling one slot at
                # a time as futures complete, instead of batch-waiting for a
                # full round of IPWORKER_CONCURRENCY messages to finish
                # before fetching more. Azure Queue's GET Messages caps a
                # single call at 32 regardless of IPWORKER_CONCURRENCY.
                # Once shutdown has been requested, stop claiming new work --
                # each claimed message costs a full visibility timeout if it
                # can't finish before the process exits.
                free_slots = 0 if shutdown_requested.is_set() else min(queue_concurrency - len(in_flight), 32)
                if preparation_executor is not None:
                    # Only wait on `ready` and `preparing`, not `in_flight`: once
                    # every message from the current batch has been handed to the
                    # executor (ready drained), the next batch's partition scan
                    # (preparation, ~5s measured) can run on the single prep
                    # thread while this batch's last 1-2 futures are still being
                    # processed by the (much smaller, concurrency-bound) in_flight
                    # set. Previously this also required in_flight to be empty,
                    # fully serializing "scan next 8" after "finish processing
                    # these 8" instead of overlapping them -- measured as ~50% of
                    # wall time spent with zero in-flight inference.
                    free_slots = batch_size if not ready and preparing is None and not shutdown_requested.is_set() else 0
                if free_slots > 0:
                    close_wave_if_drained()
                    receive_started = time.monotonic()
                    try:
                        messages = list(queue_client.receive_messages(
                            messages_per_page=free_slots,
                            max_messages=free_slots,
                            visibility_timeout=IPWORKER_VISIBILITY_TIMEOUT_SECONDS,
                        ))
                        if not messages and _promote_deferred_ipwork(queue_client):
                            messages = list(queue_client.receive_messages(
                                messages_per_page=free_slots, max_messages=free_slots,
                                visibility_timeout=IPWORKER_VISIBILITY_TIMEOUT_SECONDS))
                    except Exception:
                        throughput.record('receive_failed', (time.monotonic() - receive_started) * 1000)
                        raise
                    throughput.record('receive', (time.monotonic() - receive_started) * 1000)
                    throughput.record('received', count=len(messages))
                    received_at = time.monotonic()
                    for message in messages:
                        processing_diagnostics.message_event('vision_received', message, role='vision')
                        try:
                            collector.observe('retry_depth', int(getattr(message, 'dequeue_count', 0) or 0))
                        except (TypeError, ValueError, OverflowError):
                            pass  # diagnostics never reject a malformed attempt count
                    if messages and wave_started is None:
                        wave_started = receive_started
                    if preparation_executor is not None and messages:
                        batch_received_at = receive_started
                        wave_receipt_at = received_at
                        preparation_messages = messages
                        collector.state(preparing=len(messages))
                        # A batch scan may consume at most one quarter of the
                        # visibility window (also capped at 120s). Cancellation
                        # is checked while paging/acquiring/publishing. A blocked
                        # SDK call is handled by the hard runtime watchdog (or
                        # the shutdown grace clock during SIGTERM).
                        prepare_deadline = batch_received_at + min(120, IPWORKER_VISIBILITY_TIMEOUT_SECONDS / 4)
                        preparing = preparation_executor.submit(
                            prepare_measured, messages,
                            lambda: shutdown_requested.is_set() or time.monotonic() >= prepare_deadline,
                        )
                    else:
                        for message in messages:
                            submitted_at = time.monotonic()
                            future = executor.submit(process_measured, message, received_at)
                            in_flight[future] = message
                            task_started[future] = submitted_at
                            try:
                                if json.loads(message.content).get('type') in ('upload_wave_stage', TAG_INDEX_MAINTENANCE_TYPE):
                                    wave_receipts[future]=submitted_at
                            except (ValueError,TypeError,AttributeError):pass
                            task_receipts[future] = received_at

                if not in_flight and preparing is None and not ready:
                    # Queue fully drained (no in-flight work AND the receive
                    # above returned nothing): fire a final rebuild for every
                    # user who had files processed since their last trigger --
                    # this is the "at end of processing all files from queue"
                    # case, and the only trigger a batch smaller than the
                    # milestone ever hits.
                    if processed_by_user:
                        for uid, count in list(processed_by_user.items()):
                            if count > 0:
                                _trigger_indexer_rebuild(uid, reason="ipworker", scope="light")
                        processed_by_user.clear()
                    if shutdown_requested.is_set():
                        break
                    time.sleep(poll_seconds)
                    continue

                if shutdown_deadline is not None and time.monotonic() >= shutdown_deadline:
                    worker_logger.warning(
                        'ipworker shutdown grace period elapsed with %d message(s) still in flight -- '
                        'exiting now, they will be redelivered after the visibility timeout',
                        len(in_flight) + len(preparation_messages),
                    )
                    throughput.record('shutdown_grace_exhausted')
                    grace_exhausted = True
                    break

                # Block for up to poll_seconds (or whatever's left of the
                # shutdown grace period, if shorter) waiting for at least one
                # in-flight future to finish (returns early as soon as one
                # does); on timeout, loop back around to check for more
                # free-slot capacity / new messages / the shutdown deadline.
                wait_timeout = poll_seconds
                if shutdown_deadline is not None:
                    wait_timeout = max(0.1, min(poll_seconds, shutdown_deadline - time.monotonic()))
                waiting = list(in_flight.keys()) + ([preparing] if preparing is not None else [])
                done, _pending = wait(waiting, timeout=wait_timeout, return_when=FIRST_COMPLETED)
                for future in done:
                    if future is preparing:
                        # Consume preparation on the next iteration; it has
                        # no processing outcome and must NEVER ACK its batch.
                        continue
                    message = in_flight.pop(future)
                    task_started.pop(future, None)
                    task_progress.pop(message.id, None)
                    wave_receipts.pop(future, None)
                    received_at = task_receipts.pop(future)
                    try:
                        outcome = future.result()
                    except Exception:
                        # Defensive backstop only -- _process_ipwork_message
                        # already catches everything it can attribute to a
                        # job_id internally. Same reasoning as that function's
                        # own except-block: don't force 'done' here either, or
                        # a thread that dies unexpectedly (escaping even that
                        # inner try/except) drops its message with zero retry.
                        worker_logger.exception('ipwork worker task raised unexpectedly')
                        outcome = 'error'
                    throughput.record(outcome)
                    # Same lease_busy-vs-delete logic as before, just per
                    # completed future instead of per loop iteration; the
                    # actual delete_message call stays on the main thread
                    # (as does receive_messages above) so there's no
                    # question about QueueClient thread-safety for either.
                    # 'error' (a genuine processing failure, see
                    # _process_ipwork_message) always redelivers rather than
                    # being deleted -- the dequeue_count>IPWORKER_MAX_RETRIES
                    # check at the top of _process_ipwork_message is what
                    # eventually terminates it, not this check.
                    if outcome == 'lease_busy' and int(getattr(message, 'dequeue_count', 0) or 0) < IPWORK_LEASE_RETRY_LIMIT:
                        continue
                    if outcome == 'error':
                        continue
                    if outcome in ('tag_index_retry', 'retry', 'wave_retry'):
                        try:
                            queue_client.update_message(message, visibility_timeout=10)
                        except Exception:
                            worker_logger.exception('Queue retry visibility update failed')
                        continue
                    # A real processing completion ('done', vs a noop/not_found
                    # that changed nothing) counts toward this user's rebuild
                    # milestone. Firing at every IPWORKER_INDEX_REBUILD_MILESTONE
                    # keeps a very large import's indexes fresh mid-flight; the
                    # drain-flush above covers the tail / smaller batches.
                    if outcome == 'done':
                        uid = _ipwork_message_user_id(message)
                        if uid:
                            processed_by_user[uid] = processed_by_user.get(uid, 0) + 1
                            if processed_by_user[uid] >= IPWORKER_INDEX_REBUILD_MILESTONE:
                                _trigger_indexer_rebuild(uid, reason="ipworker", scope="light")
                                processed_by_user[uid] = 0
                    ack_started = time.monotonic()
                    try:
                        queue_client.delete_message(message)
                    except Exception:
                        throughput.record('ack_failed', (time.monotonic() - ack_started) * 1000)
                        worker_logger.exception('Failed to delete ipwork queue message')
                    else:
                        throughput.record('ack', (time.monotonic() - ack_started) * 1000)
                        processing_diagnostics.message_event('vision_acknowledged', message, role='vision', outcome=outcome)
                        collector.observe('receipt_to_ack', (time.monotonic() - received_at) * 1000)
            except Exception:
                worker_logger.exception('ipwork queue polling iteration failed')
                if shutdown_requested.is_set():
                    break
                time.sleep(poll_seconds)
    finally:
        # On a clean exit (no shutdown requested, or shutdown finished
        # draining before the deadline) in_flight is already empty, so a
        # blocking shutdown is instant. On a grace-period timeout there are
        # still-running threads inside the executor -- don't block on them
        # (Azure's own SIGKILL is coming any moment now regardless, so
        # waiting here would just burn the remaining time doing nothing
        # useful) and force-exit immediately after so those stragglers can't
        # hang process termination past what Container Apps allows.
        executor.shutdown(wait=not grace_exhausted, cancel_futures=grace_exhausted)
        if preparation_executor is not None:
            preparation_executor.shutdown(wait=not grace_exhausted, cancel_futures=grace_exhausted)
        # Only finished waves enter the histogram; interrupted waves are not
        # silently represented as successful/complete latency observations.
        close_wave_if_drained()
        throughput.log(len(in_flight), force=True, oldest_task_seconds=oldest_task_seconds())
    flush_all_dirty_filename_buffers()      # marks buffered in this process must reach the table before it exits
    _flush_all_incremental_assign_buffers()  # same reasoning -- a scale-to-zero replica must not strand buffered filenames
    if grace_exhausted:
        os._exit(exit_code)


def _remove_file_quietly(path: str) -> None:
    """Best-effort delete of a temp file; never raise from cleanup paths."""
    try:
        os.remove(path)
    except OSError:
        pass


# Guard other optional startup helpers to avoid import-time failures
# They are independent idempotent round-trips ("already exists" on every boot after the first), so run them
# together: the sole gunicorn worker waits for the slowest one instead of the sum of all of them.
def _run_optional_startup_helper(fn_name):
    fn = globals().get(fn_name)
    if callable(fn):
        try:
            fn()
        except Exception:
            # Ignore errors during optional startup actions
            pass


_OPTIONAL_STARTUP_HELPERS = ('create_blob_containers', 'create_metadata_table', 'create_embeddings_table', 'create_face_embeddings_table', 'create_search_index_dirty_table', 'create_albums_table', 'create_album_token_index_table', 'create_face_table', 'create_person_table', 'create_merge_table', 'create_jobs_table', 'create_workbench_actions_table', 'create_image_names_table', 'create_hash_index_table', 'create_filename_owners_table', 'create_trash_index_table', 'create_people_dirty_set_table', 'create_albums_dirty_set_table')
with ThreadPoolExecutor(max_workers=len(_OPTIONAL_STARTUP_HELPERS), thread_name_prefix='startup-ensure') as _startup_pool:
    list(_startup_pool.map(_run_optional_startup_helper, _OPTIONAL_STARTUP_HELPERS))


# --- Blueprints -------------------------------------------------------
# Route handlers live in backend/routes/<group>.py, grouped by functional
# area (auth, upload, photos, people, albums, public, library, tools,
# admin, system) -- extracted 2026-09-15 from this file's original single
# 16k-line, ~115-endpoint surface as groundwork for eventually splitting
# some of these into their own container apps. Imported here (bottom of the
# file, after every shared helper/cache/table-client global above is fully
# defined) rather than at the top, since each module does `import app` and
# reaches back into this module's globals via app.<name> at request time --
# see routes/__init__.py and any routes/*.py file's module docstring for why
# that access pattern was chosen over `from app import name`.
from routes.auth import auth_bp
from routes.upload import upload_bp
from routes.photos import photos_bp
from routes.people import people_bp
from routes.albums import albums_bp
from routes.public import public_bp
from routes.library import library_bp
from routes.library_operations import library_operations_bp
from routes.tools import tools_bp
from routes.admin import admin_bp
from routes.system import system_bp
from routes.explore import explore_bp
from routes.index_events import index_events_bp
from routes.upload_sessions import upload_sessions_bp
from routes.activity import activity_bp

# 2026-09-15: service splits, following the modularity work above. Each
# split group is registered on its own dedicated container app instead of
# here, so it can be sized/scaled independently of the core API's own
# traffic pattern -- see backend-cpu-optimization-2026-09 memory's coupling
# map for why indexer (workbench action-history logging) and upload were the
# two chosen: indexer has zero shared-cache dependency, and upload's few
# touches (app._invalidate_metadata_scan_cache) only ever invalidate the
# calling process's OWN in-memory cache regardless of which role runs it --
# see _UserScanCache's docstring for why that per-process staleness bound
# was judged an already-accepted risk, not a new one, before this split.
# entrypoint.sh needs no change for either: any role other than
# 'cluster'/'vision' already falls through to gunicorn, so a dedicated
# container just runs this same image with a different APP_ROLE.
_app_role = os.getenv('APP_ROLE', 'core').strip().lower() or 'core'
if _app_role == 'index-worker':
    pass  # Queue-only sidecar, no public routes.
elif _app_role == 'indexer':
    app.register_blueprint(tools_bp)
elif _app_role == 'upload':
    app.register_blueprint(upload_bp)
elif _app_role == 'recovery':
    # Isolated on its own container (2026-09-16, same reasoning as
    # indexer/upload above): recovery's own routes now only ever enqueue to the
    # clustering worker (see _enqueue_admin_repair_job) rather than running
    # full-account scans inline, so there's no shared-cache coupling
    # blocking the split -- and unlike indexer/upload, isolating recovery also
    # keeps its mutate-everything endpoints (recluster, dedupe, purge,
    # backfill) off the gallery-facing replica's attack surface even if
    # auth were ever bypassed there.
    app.register_blueprint(admin_bp)
elif _app_role == 'archive':
    # Compatibility window: older frontend bundles still send management here.
    # Whole-library operations and public traffic remain archive-only.
    for _bp in (library_bp, library_operations_bp, public_bp):
        app.register_blueprint(_bp)
else:
    # system_bp stays here rather than moving to 'archive' -- it's negligible
    # weight (a handful of point lookups, including /health) and Container
    # Apps' default TCP probe doesn't need it, but losing a friendly
    # same-origin /health on core specifically wasn't worth it for zero
    # real memory/CPU savings. people_bp joined this role 2026-10-08; library
    # management joined 2026-11-02, leaving operations/public on archive.
    for _bp in (auth_bp, photos_bp, albums_bp, system_bp, explore_bp, people_bp, library_bp, index_events_bp, upload_sessions_bp, activity_bp):
        app.register_blueprint(_bp)

# Every role answers /health (system_bp only exists on the core role; upload has its own), so the
# browser's warm-up probe and any manual check never see a 404 from archive/indexer/recovery.
if not any(rule.rule == '/health' for rule in app.url_map.iter_rules()):
    @app.route('/health', methods=['GET'])
    def _role_health():
        return jsonify({'status': 'healthy', 'role': _app_role})
