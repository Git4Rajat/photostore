"""Shadow check for a carry-forward wave baseline (docs/clustering-carry-forward-baseline-design.md).

Diagnostic only. When enabled, a finished wave records a compact fingerprint of its end-state
baseline (assigned-face candidates and people) next to the library's lease revision token. The next
wave, which still does its normal full capture, compares that capture against the record whenever
the token is unchanged and emits `cluster_baseline_shadow` with the outcome. It never changes what a
wave reads, decides or writes, and never fails a wave: every problem is reported as an outcome.
"""
import gzip
import hashlib
import json
import os
from pathlib import Path
import time

import processing_diagnostics
from upload_waves import digest

# Fields that decide matching and membership; anything else on a row is bookkeeping.
CANDIDATE_FIELDS = ('personId', 'tier', 'embeddingVersion', 'embedding')
PERSON_FIELDS = ('faceIds', 'repEmbedding', 'repEmbeddingTier', 'embeddingVersion')


def enabled():
    return os.getenv('WAVE_CLUSTER_BASELINE_SHADOW_ENABLED', 'false').lower() in ('true', '1', 'yes')


def directory(config):
    share = getattr(config, 'checkpoint_dir', None)
    return Path(share) / 'baseline-shadow' if share else None


def _short(value):
    return digest(value)[:16]


def fingerprint(workspace):
    """Per-key hashes of the workspace baseline: {'candidates': {face: h}, 'people': {person: h}}."""
    candidates = {row['faceId']: _short([row.get(k) for k in CANDIDATE_FIELDS])
                  for row in workspace.rows('candidates')}
    people = {row['RowKey']: _short([row.get(k) for k in PERSON_FIELDS])
              for row in workspace.rows('people')}
    return {'candidates': candidates, 'people': people}


def _path(root, library):
    return Path(root) / (hashlib.sha256(library.encode('utf-8')).hexdigest() + '.json.gz')


def save(root, library, token, wave_id, prints):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    target = _path(root, library)
    if target.is_symlink():
        raise ValueError('Baseline shadow record must not be a symlink')
    temporary = root / ('.tmp-' + target.name + '.' + str(os.getpid()))
    body = json.dumps({'token': token, 'waveId': wave_id, **prints}, separators=(',', ':'))
    with gzip.open(temporary, 'wt', encoding='utf-8') as stream:
        stream.write(body)
    os.replace(temporary, target)


def load(root, library):
    target = _path(root, library)
    if target.is_symlink():
        raise ValueError('Baseline shadow record must not be a symlink')
    try:
        with gzip.open(target, 'rt', encoding='utf-8') as stream:
            return json.load(stream)
    except FileNotFoundError:
        return None


def _diff(recorded, captured):
    only_recorded = sum(key not in captured for key in recorded)
    only_captured = sum(key not in recorded for key in captured)
    differing = sum(key in captured and captured[key] != value for key, value in recorded.items())
    return only_recorded, only_captured, differing


def compare(record, token, prints):
    """Outcome label and counters for a capture against the previous wave's end-state record."""
    if record is None:
        return 'no_record', {}
    if token is None or record.get('token') != token:
        return 'token_changed', {}
    counts = {}
    for kind in ('candidates', 'people'):
        gone, new, differing = _diff(record[kind], prints[kind])
        counts.update({f'{kind}_only_recorded': gone, f'{kind}_only_captured': new,
                       f'{kind}_differing': differing})
    return ('match' if not any(counts.values()) else 'mismatch'), counts


def _token(guard):
    revision = getattr(guard, 'checkpoint_revision', None)
    return list(revision) if revision is not None else None


def check_capture(config, library, wave_id, guard, workspace):
    """Compare the full capture just made against the previous wave's record. Never raises."""
    if not enabled():
        return
    started = time.monotonic()
    try:
        root = directory(config)
        if root is None:
            return
        token = _token(guard)
        outcome, counts = compare(load(root, library), token, fingerprint(workspace))
    except Exception:
        outcome, counts = 'error', {}
    processing_diagnostics.emit('cluster_baseline_shadow', outcome=outcome, wave_id=wave_id,
        milliseconds=(time.monotonic() - started) * 1000, **counts)


def record_end_state(config, library, wave_id, guard, workspace):
    """Record the finished wave's baseline with its final lease token. Never raises."""
    if not enabled():
        return
    started = time.monotonic()
    try:
        root = directory(config)
        token = _token(guard)
        if root is None or token is None:
            return
        prints = fingerprint(workspace)
        save(root, library, token, wave_id, prints)
        processing_diagnostics.emit('cluster_baseline_shadow_saved', wave_id=wave_id,
            faces=len(prints['candidates']), people=len(prints['people']),
            milliseconds=(time.monotonic() - started) * 1000)
    except Exception:
        processing_diagnostics.emit('cluster_baseline_shadow_saved', wave_id=wave_id, error=True)
