"""Carry-forward baseline for wave clustering (docs/clustering-carry-forward-baseline-design.md).

A finished wave publishes its end state (slim assigned-face candidates, people and a native FAISS
checkpoint) next to the library lease's revision token. The next wave, which holds the library lease
and reads the token again, reuses that state instead of rescanning the library when the token and
the policy fingerprint are unchanged. Every problem is a cache miss that falls back to the normal
full capture; nothing here can fail a wave except lease loss, which the caller's guard raises.

Layout (per library, on the checkpoint share):
    wave-baselines/<sha256(library)>/MANIFEST.json     pointer to the current generation, written last
    wave-baselines/<sha256(library)>/gen-<id>/manifest.json, baseline.sqlite3, runtime/
The current and the previous generation are kept: a wave that started from the previous one must
still be able to resume against it.
"""
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import time
import uuid

import processing_diagnostics
from upload_waves import digest

BASELINE_FORMAT = 1
MATCHER_FIELDS = ('threshold', 'margin', 'candidates', 'nprobe', 'deltaLimit', 'threads', 'indexConfig')
POLICY_ENVIRONMENT = ('UPLOAD_WAVE_DEPLOYMENT_ID', 'SUSPICIOUS_FACE_CONFIDENCE')
POLICY_ENVIRONMENT_PREFIXES = ('FACE_CLUSTER_', 'IPWORKER_FACE_CLUSTER_')
RETAINED_GENERATIONS = 2
# Safety net on top of the token: every so often rebuild the baseline from the tables, so a state
# that no hook could see (manual table edits, external scripts) cannot persist indefinitely.
MAX_CARRIED_WAVES = 50
MAX_AGE_SECONDS = 24 * 3600


def enabled():
    return os.getenv('WAVE_CLUSTER_BASELINE_CARRY_FORWARD_ENABLED', 'false').lower() in ('true', '1', 'yes')


def policy(binding):
    """Everything besides the lease token that decides what a baseline row means.

    The deployment id covers the eligibility, tier and version code; the environment values are the
    settings those functions read; the matcher fields are the ones already in the wave binding.
    """
    environment = {name: os.getenv(name, '') for name in sorted(os.environ)
                   if name in POLICY_ENVIRONMENT or name.startswith(POLICY_ENVIRONMENT_PREFIXES)}
    return digest(['wave-baseline-policy', BASELINE_FORMAT, environment,
                   {field: binding.get(field) for field in MATCHER_FIELDS}])


def token(guard):
    revision = getattr(guard, 'checkpoint_revision', None)
    return list(revision) if revision is not None else None


def _root(config, library):
    share = getattr(config, 'checkpoint_dir', None)
    if not share:
        return None
    base = Path(share) / 'wave-baselines'
    root = base / hashlib.sha256(library.encode('utf-8')).hexdigest()
    for path in (Path(share), base, root):
        if path.is_symlink():
            raise ValueError('Wave baseline directories must not be symlinks')
    return root


def _checksum(path):
    if path.is_symlink():
        raise ValueError('Wave baseline must not be a symlink')
    checksum = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            checksum.update(chunk)
    return checksum.hexdigest()


def _runtime_revision(sha, policy_value):
    return ['wave-baseline-v1', sha, policy_value]


def _read(path):
    try:
        with open(path, 'r', encoding='utf-8') as stream:
            value = json.load(stream)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except ValueError:
        return None  # A torn or foreign file is a miss, never an error.
    return value if isinstance(value, dict) and value.get('format') == BASELINE_FORMAT else None


def _generations(root):
    for path in sorted(root.glob('gen-*')) if root.is_dir() else []:
        manifest = _read(path / 'manifest.json')
        if manifest is not None and not path.is_symlink():
            yield path, manifest


def _reason(manifest, library, current, wanted_policy):
    if manifest is None:
        return 'no_artifact'
    if manifest.get('libraryId') != library:
        return 'other_library'
    if manifest.get('policy') != wanted_policy:
        return 'policy_changed'
    # An empty source revision means the library was never mutated through a hook (or was cleaned):
    # nothing proves a stored state belongs to this incarnation of the library.
    if current is None or not current[0] or manifest.get('token') != current:
        return 'token_changed'
    if (manifest.get('chain', 0) >= MAX_CARRIED_WAVES
            or time.time() - manifest.get('createdAt', 0) > MAX_AGE_SECONDS):
        return 'refresh_due'
    return None


def find(config, library, *, current_token=None, wanted_policy=None, sha=None):
    """(directory, manifest, miss reason). A resumed wave looks up its frozen artifact by sha."""
    root = _root(config, library)
    if root is None:
        return None, None, 'no_share'
    if sha is not None:
        for path, manifest in _generations(root):
            if manifest.get('sqliteSha256') == sha and manifest.get('libraryId') == library:
                return path, manifest, None
        return None, None, 'no_artifact'
    pointer = _read(root / 'MANIFEST.json')
    path = root / pointer['generation'] if pointer and isinstance(pointer.get('generation'), str) else None
    manifest = _read(path / 'manifest.json') if path is not None and '/' not in pointer['generation'] else None
    reason = _reason(manifest, library, current_token, wanted_policy)
    return (path, manifest, reason) if reason is None else (None, manifest, reason)


def open_baseline(config, library, workspace, local, *, current_token=None, wanted_policy=None, sha=None):
    """Restore the artifact into an empty workspace; returns (reference, runtime) or (None, miss reason).

    The runtime is restored first so that a failure leaves the workspace untouched for the full capture.
    """
    from clustering_runtime import LiveFaceIndex
    path, manifest, reason = find(config, library, current_token=current_token,
                                  wanted_policy=wanted_policy, sha=sha)
    if reason is not None:
        return None, reason
    runtime = None
    try:
        local = Path(local)
        copy = local / 'baseline.sqlite3'
        with (path / 'baseline.sqlite3').open('rb') as source, copy.open('xb') as target:
            shutil.copyfileobj(source, target, length=1024 * 1024)
        if _checksum(copy) != manifest['sqliteSha256']:
            return None, 'corrupt'
        runtime = LiveFaceIndex.restore_checkpoint(path / 'runtime', local / 'baseline-runtime',
            source_revision=_runtime_revision(manifest['sqliteSha256'], manifest['policy']),
            config=config.index_config, candidates=config.candidates, nprobe=config.nprobe,
            delta_limit=config.delta_limit, threads=config.threads)
        if runtime is None:
            return None, 'runtime_unavailable'
        import contextlib
        with contextlib.closing(sqlite3.connect(copy)) as restored:
            if restored.execute('PRAGMA quick_check').fetchone() != ('ok',):
                runtime.close()
                return None, 'corrupt'
            workspace.db.commit()
            restored.backup(workspace.db)
        reference = dict(token=manifest['token'], artifactSha256=manifest['sqliteSha256'],
                         faceCount=manifest['faceCount'], personCount=manifest['personCount'],
                         policy=manifest['policy'], chain=manifest.get('chain', 0))
        return (reference, runtime), None
    except BaseException:
        if runtime is not None:
            runtime.close()
        raise


@processing_diagnostics.wave_phase('baseline_stage')
def stage(config, library, wave_id, final_token, binding, workspace, runtime, local, chain=0):
    """Build the next artifact, unpublished (None if it cannot be built).

    chain counts the consecutive waves that carried this baseline; 0 after a full capture.
    """
    try:
        root = _root(config, library)
        if root is None or final_token is None or not final_token[0]:
            return None
        local = Path(local)
        slim = local / 'baseline-next.sqlite3'
        workspace.db.commit()
        import contextlib
        with contextlib.closing(sqlite3.connect(slim)) as destination:
            workspace.db.backup(destination)
            # Vectors live in the native checkpoint; matching needs only person, tier and version.
            destination.execute('DELETE FROM inputs')
            destination.execute("UPDATE candidates SET payload=json_remove(payload,'$.embedding') "
                                "WHERE json_type(payload,'$.embedding') IS NOT NULL")
            destination.commit()
            destination.execute('VACUUM')
            faces = destination.execute('SELECT count(*) FROM candidates').fetchone()[0]
            people = destination.execute('SELECT count(*) FROM people').fetchone()[0]
        sha = _checksum(slim)
        wanted = policy(binding)
        generation = 'gen-' + uuid.uuid4().hex
        target = root / generation
        target.mkdir(parents=True)
        with slim.open('rb') as source, (target / 'baseline.sqlite3').open('xb') as copy:
            shutil.copyfileobj(source, copy, length=1024 * 1024)
            copy.flush()
            os.fsync(copy.fileno())
        runtime.save_checkpoint(target / 'runtime', source_revision=_runtime_revision(sha, wanted))
        manifest = dict(format=BASELINE_FORMAT, libraryId=library, generation=generation, token=final_token,
                        policy=wanted, faceCount=faces, personCount=people, sqliteSha256=sha, waveId=wave_id,
                        chain=chain, createdAt=time.time())
        with (target / 'manifest.json').open('x', encoding='utf-8') as stream:
            json.dump(manifest, stream)
            stream.flush()
            os.fsync(stream.fileno())
        return root, manifest
    except Exception:
        processing_diagnostics.emit('cluster_baseline_saved', wave_id=wave_id, error=True)
        return None


def publish(staged, wave_id):
    """Point the library at the staged generation (atomic rename), then drop older generations."""
    if staged is None:
        return False
    root, manifest = staged
    try:
        temporary = root / ('.tmp-MANIFEST-' + uuid.uuid4().hex)
        with temporary.open('x', encoding='utf-8') as stream:
            json.dump(dict(format=BASELINE_FORMAT, generation=manifest['generation']), stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, root / 'MANIFEST.json')
        keep = {manifest['generation']}
        previous = [path for path, _ in _generations(root) if path.name != manifest['generation']]
        previous.sort(key=lambda path: path.stat().st_mtime, reverse=True)
        keep.update(path.name for path in previous[:RETAINED_GENERATIONS - 1])
        for path in root.glob('gen-*'):
            if path.name not in keep:
                shutil.rmtree(path, ignore_errors=True)
        processing_diagnostics.emit('cluster_baseline_saved', wave_id=wave_id, faces=manifest['faceCount'],
                                    people=manifest['personCount'])
        return True
    except Exception:
        processing_diagnostics.emit('cluster_baseline_saved', wave_id=wave_id, error=True)
        return False
