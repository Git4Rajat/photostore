#!/bin/bash
# Proves the ipworker image needs no network to load its CLIP weights.
#   docker build -f backend/ipworker.Dockerfile -t ipworker-test .
#   backend/scripts/check_ipworker_offline.sh ipworker-test
# Runs the warm_clip step with --network none; exits non-zero if the weights are
# missing (vision_utils._load_model returns False and the worker would silently
# fall back to hash embeddings) or if loading takes more than 60 s.
set -euo pipefail

IMAGE="${1:?usage: $0 <image>}"

docker run --rm --network none --entrypoint python "$IMAGE" -c '
import time
import vision_utils
t = time.monotonic()
ok = vision_utils._load_model()
elapsed = time.monotonic() - t
print(f"warm_clip loaded={ok} in {elapsed:.1f}s, version={vision_utils.get_text_embedding_version()}")
assert ok, "CLIP weights not available offline"
assert elapsed < 60, f"warm_clip took {elapsed:.0f}s"
'
