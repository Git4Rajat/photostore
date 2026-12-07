"""Pins app.py's APP_ROLE-conditional blueprint registration: the indexer and
upload service splits (2026-09-15) mean tools_bp/upload_bp routes must be
registered on their own dedicated APP_ROLE containers and NOT on the
default/core role, or the "split" would just be a redundant duplicate
rather than an actual narrower service. Re-imports app.py in a fresh
subprocess per role since blueprint registration only runs once, at module
import time.
"""
from __future__ import annotations

import os
import subprocess
import sys

_SCRIPT = "import app\nprint('\\n'.join(sorted({r.rule for r in app.app.url_map.iter_rules()})))\n"


def _rule_paths_for_role(role: str | None) -> set[str]:
    env = dict(os.environ)
    if role:
        env['APP_ROLE'] = role
    else:
        env.pop('APP_ROLE', None)
    result = subprocess.run(
        [sys.executable, '-c', _SCRIPT],
        cwd=__file__.rsplit('/tests/', 1)[0],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return {line for line in result.stdout.splitlines() if line.strip()}


def test_core_role_does_not_serve_tools_routes():
    paths = _rule_paths_for_role(None)
    assert '/api/tools/workbench/actions' not in paths
    assert '/api/photos' in paths  # sanity: other groups still registered


def test_subscription_negotiation_is_core_with_legacy_indexer_compatibility():
    core = _rule_paths_for_role('core')
    indexer = _rule_paths_for_role('indexer')
    assert '/api/index-events/negotiate' in core
    assert '/api/tools/index-events/negotiate' not in core
    assert '/api/index-events/negotiate' not in indexer
    assert '/api/tools/index-events/negotiate' in indexer


def test_core_role_does_not_serve_upload_routes():
    paths = _rule_paths_for_role(None)
    assert '/api/upload/init' not in paths
    assert '/api/photos' in paths  # sanity: other groups still registered


def test_core_role_does_not_serve_admin_routes():
    paths = _rule_paths_for_role(None)
    assert '/api/admin/people/dedupe-faces' not in paths
    assert '/api/photos' in paths  # sanity: other groups still registered


def test_core_role_serves_management_but_not_archive_operations():
    """Management is core; whole-library operations/public stay on archive."""
    paths = _rule_paths_for_role(None)
    assert '/api/persons/page' in paths  # people_bp moved here 2026-10-08
    assert '/api/faces/delete' in paths
    assert '/api/library/mine' in paths
    assert {
        '/api/library/members', '/api/library/switch', '/api/library/rename',
        '/api/library/invite', '/api/library/invite/info',
        '/api/library/invite/accept', '/api/library/invite/revoke',
        '/api/library/members/remove', '/api/library/leave',
        '/api/library/verify-password',  # the delete-library password check answers from core
    } <= paths
    assert not {
        '/api/library', '/api/library/export/manifest',
        '/api/library/download/request', '/api/library/download/status',
        '/api/library/download/manifest', '/api/library/download/token', '/api/library/download/info',
        '/api/library/clean/request', '/api/library/clean/confirm',
        '/api/library/clean/status', '/api/library/cleanup-info',
        '/api/library/clean/confirmation-status',
        '/api/library/cleanup-info/',
    } & paths
    assert '/public/albums/<token>' not in paths
    assert '/api/photos' in paths  # sanity: other groups still registered
    assert '/health' in paths  # system_bp stays on core -- see app.py's comment


def test_archive_role_does_not_serve_people_routes():
    """people_bp left 'archive' 2026-10-08 -- pin that it's actually gone, not
    just that core gained a copy (blueprints could in principle be
    registered on both)."""
    paths = _rule_paths_for_role('archive')
    assert '/api/persons/page' not in paths
    assert '/api/faces/delete' not in paths
    assert '/api/library/mine' in paths  # sanity: archive still serves its own routes


def test_indexer_role_serves_only_tools_routes():
    paths = _rule_paths_for_role('indexer')
    non_static = {p for p in paths if not p.startswith('/static') and p != '/health'}   # /health is on every role (warm-up probe)
    assert non_static == {
        '/api/tools/workbench/actions',
        '/api/tools/workbench/actions/<action_id>',
        # The derived-index builder moved here from core (2026-09-30): indexer
        # is the 2vCPU/4Gi role that can safely scan a full metadata partition.
        '/api/tools/indexes/build',
        '/api/tools/indexes/status',
        '/api/tools/indexes/rebuild/<index_kind>',
        '/api/tools/indexes/recover-pending',
        '/api/tools/index-events/negotiate',
        '/api/tools/pending-edits/reconcile',
        '/api/tools/people/reconcile-faces',
        '/api/tools/live-photos/attach',
        '/api/tools/indexes/maintenance/<scope>',
        # Opt-in shadow-wave diagnostic (disabled by default via
        # UPLOAD_WAVE_SHADOW_ENABLED) -- see docs/indexing-clustering-
        # target-state.md step 3, "validate real uploads in shadow mode".
        # Manual counterparts to the automatic release/flush triggers.
        '/api/tools/ipwork/release',
        '/api/tools/cluster/flush',
        # jobs_status moved here from core (2026-10-01): polled
        # continuously by every session, indefinitely -- competed with
        # interactive gallery traffic for core's thin GUNICORN_WORKERS=2/
        # THREADS=2 pool. See routes/tools.py's comment on jobs_status.
        '/api/jobs/status',
        '/jobs/status',
    }


def test_index_worker_registers_no_public_api_routes():
    paths = _rule_paths_for_role('index-worker')
    assert {p for p in paths if not p.startswith('/static')} == {'/health'}


def test_core_role_does_not_serve_jobs_status():
    """jobs_status moved to indexer (2026-10-01) -- see the indexer-role test
    above. Core must not keep serving it too, or the move wouldn't
    actually relieve core's thread pool of this continuous poll."""
    paths = _rule_paths_for_role(None)
    assert '/api/jobs/status' not in paths
    assert '/jobs/status' not in paths
    assert '/health' in paths  # sanity: system_bp's other routes still registered


def test_upload_role_serves_only_upload_routes():
    paths = _rule_paths_for_role('upload')
    non_static = {p for p in paths if not p.startswith('/static')}
    assert non_static  # non-empty
    assert '/health' in non_static  # own health route -- frontend's warm-up probe hits this origin directly
    non_health = non_static - {'/health'}
    assert all(p.startswith(('/upload', '/api/upload', '/uploads', '/api/uploads')) for p in non_health)
    assert '/api/upload/init' in non_static


def test_recovery_role_serves_only_admin_routes():
    paths = _rule_paths_for_role('recovery')
    non_static = {p for p in paths if not p.startswith('/static') and p != '/health'}   # /health is on every role (warm-up probe)
    assert non_static  # non-empty
    assert all(p.startswith(('/admin', '/api/admin')) for p in non_static)
    assert '/api/admin/people/dedupe-faces' in non_static


def test_archive_role_serves_only_library_and_public_routes():
    """people_bp moved to 'core' 2026-10-08 -- archive now carries only
    library/public (see app.py's 'archive' branch comment)."""
    paths = _rule_paths_for_role('archive')
    non_static = {p for p in paths if not p.startswith('/static') and p != '/health'}   # /health is on every role (warm-up probe)
    assert non_static  # non-empty
    archive_prefixes = ('/api/library', '/public', '/api/public')
    assert all(p.startswith(archive_prefixes) for p in non_static)
    assert '/api/library/mine' in non_static
    assert {
        '/api/library', '/api/library/export/manifest',
        '/api/library/download/request', '/api/library/download/status',
        '/api/library/download/manifest', '/api/library/download/token', '/api/library/download/info',
        '/api/library/clean/request', '/api/library/clean/confirm',
        '/api/library/clean/status', '/api/library/cleanup-info',
        '/api/library/clean/confirmation-status',
        '/api/library/cleanup-info/',
    } <= non_static
    assert '/public/albums/<token>' in non_static


def test_upload_reconciliation_is_core_only():
    path='/api/upload-sessions/reconcile'
    assert path in _rule_paths_for_role('core')
    assert path not in _rule_paths_for_role('upload')
    assert path not in _rule_paths_for_role('indexer')


def test_job_reads_are_core_only():
    core = _rule_paths_for_role('core')
    indexer = _rule_paths_for_role('indexer')
    assert {'/api/jobs', '/api/jobs/active'} <= core
    assert '/api/jobs/active' not in indexer
    assert '/api/jobs/status' not in core  # the older list stays on the indexer
    assert '/api/jobs/status' in indexer
