"""Tag-embedding merges publish a 6 MB generation every few minutes; GC must keep up.

Live keepsake held 163 generations because the manifest was rewritten within the
24 h reader grace, which deferred the whole kind on every pass.
"""
from datetime import timedelta
import json

import index_artifact_cleanup as gc
import storage_utils as su
from tests.test_index_artifact_cleanup import NOW, USER, add, env, run  # noqa: F401


def publish_churn(env, count=80, *, step=timedelta(minutes=20)):
    scope = next(s for s in gc.scopes(su, USER) if s.kind == 'tag_embedding')
    current = count + 1
    stamp = lambda generation: NOW - timedelta(hours=2) - step * (current - generation)
    manifest = {'userId': USER, 'sourceVersion': 'base', 'embeddingVersion': 'm', 'schemaVersion': scope.schema,
                'tagCount': 5, 'dirty': False, 'updatedAt': 'base',
                'npzBlobName': scope.prefix + f'{current:032x}.npz',
                'contributionBlobName': scope.prefix + f'{current:032x}.sqlite', 'contributionVersion': 1}
    env.service.put(scope.container, scope.manifest, json.dumps(manifest).encode(), modified=stamp(current))
    for generation in range(1, current + 1):
        for suffix in ('.npz', '.sqlite'):
            add(env, scope, generation, suffix=suffix, modified=stamp(generation))
    return scope


def remaining(env, scope):
    return sorted(n for c, n in env.service.data if c == scope.container and n != scope.manifest)


def test_recent_manifest_rewrite_does_not_defer_tag_generations_forever(env):
    scope = publish_churn(env)
    for _ in range(3):
        result = run(env, 'tag_embedding')
    assert result['status'] == 'complete', result
    # Current + the one just-retired generation; everything older than the
    # tag reader grace is gone.
    assert len(remaining(env, scope)) < 10, len(remaining(env, scope))
    assert scope.prefix + f'{81:032x}.npz' in remaining(env, scope)
    assert scope.prefix + f'{80:032x}.sqlite' in remaining(env, scope)


def test_other_kinds_keep_the_long_grace(env):
    scope = next(s for s in gc.scopes(su, USER) if s.kind == 'vector')
    env.service.put(scope.container, scope.manifest, json.dumps(dict(
        userId=USER, schemaVersion=scope.schema, sourceVersion='base',
        blobName=scope.prefix + f'{3:032x}.npz')).encode(), modified=NOW - timedelta(hours=2))
    env.service.put(scope.container, scope.prefix + f'{3:032x}.npz', modified=NOW - timedelta(hours=2))
    add(env, scope, 1, modified=NOW - timedelta(days=2))
    result = run(env, 'vector')
    assert result['deleted'] == 0
    assert 'reader grace' in result['reason']


def test_manifest_rewritten_minutes_ago_still_defers_tag_gc(env):
    scope = publish_churn(env, count=5)
    manifest = env.service.data[scope.container, scope.manifest]
    env.service.data[scope.container, scope.manifest] = manifest[:2] + (NOW - timedelta(minutes=10),)
    result = run(env, 'tag_embedding')
    assert result['deleted'] == 0 and 'reader grace' in result['reason']
