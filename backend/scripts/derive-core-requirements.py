#!/usr/bin/env python3
"""Derive requirements-core.txt (the core role's hash-locked closure) from requirements.txt.

The core role serves the API and never runs clustering, face/vision work, reverse geocoding or
image-processing binaries, so its image leaves out the packages only those roles import. Blocks are copied
verbatim, hashes included; nothing is re-resolved. Stdlib only.

    python scripts/derive-core-requirements.py          # rewrite requirements-core.txt
    python scripts/derive-core-requirements.py --check  # exit 1 if it is stale
"""
import re
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
# faiss/scikit-learn (+ their scipy, joblib, threadpoolctl): clustering and the text-embedding fallback.
# reverse-geocoder: offline geocoding on upload/vision; maps_utils tolerates it being absent.
NOT_IN_CORE = {'faiss-cpu', 'scikit-learn', 'scipy', 'joblib', 'threadpoolctl', 'reverse-geocoder'}


def derive(text: str) -> str:
    blocks = re.split(r'\n(?=[A-Za-z0-9])', text)
    kept = []
    for block in blocks:
        match = re.match(r'([A-Za-z0-9_.\-]+)==', block)
        if match and match.group(1).lower() in NOT_IN_CORE:
            continue
        kept.append(block)
    return '\n'.join(kept)


if __name__ == '__main__':
    derived = derive((BACKEND / 'requirements.txt').read_text())
    target = BACKEND / 'requirements-core.txt'
    if '--check' in sys.argv:
        sys.exit(0 if target.exists() and target.read_text() == derived else 1)
    target.write_text(derived)
