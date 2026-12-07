"""Wave publishes rewrite the lexical manifest every few minutes; GC must keep up.

Live keepsake held ~127 lexical generations because the manifest was rewritten
within the 24 h reader grace, which deferred the whole kind on every pass. Readers
re-read the manifest per request and load its blob immediately, so 1 h is ample.
"""
from datetime import timedelta
import json

import index_artifact_cleanup as gc
import storage_utils as su
from tests.test_index_artifact_cleanup import NOW, USER, add, env, run, setup_scope  # noqa: F401


def names(env, scope):
    return sorted(n for c, n in env.service.data if c == scope.container and n.startswith(scope.prefix)
                  and scope.generation(n))


def test_recent_manifest_rewrite_does_not_defer_lexical_generations_forever(env):
    scope, current, _ = setup_scope(env, 'lexical_artifact')
    for generation in range(1, 40):
        add(env, scope, generation, modified=NOW - timedelta(hours=3) - timedelta(minutes=20) * (40 - generation))
    manifest = env.service.data[scope.container, scope.manifest]
    env.service.data[scope.container, scope.manifest] = manifest[:2] + (NOW - timedelta(hours=2),)
    for _ in range(3):
        result = run(env, 'lexical_artifact')
    assert result['status'] == 'complete', result
    assert (scope.container, current) in env.service.data
    assert len(names(env, scope)) < 5, len(names(env, scope))


def test_lexical_manifest_rewritten_minutes_ago_still_defers(env):
    scope, _, _ = setup_scope(env, 'lexical_artifact')
    add(env, scope, 1)
    manifest = env.service.data[scope.container, scope.manifest]
    env.service.data[scope.container, scope.manifest] = manifest[:2] + (NOW - timedelta(minutes=10),)
    result = run(env, 'lexical_artifact')
    assert result['deleted'] == 0 and 'reader grace' in result['reason']
