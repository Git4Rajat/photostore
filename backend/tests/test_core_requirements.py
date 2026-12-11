import subprocess
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent


def test_requirements_core_matches_derivation():
    """Regenerate with `python scripts/derive-core-requirements.py` after changing requirements.txt."""
    result = subprocess.run([sys.executable, str(BACKEND / 'scripts' / 'derive-core-requirements.py'), '--check'])
    assert result.returncode == 0


def test_core_closure_omits_role_specific_packages_and_keeps_the_rest():
    text = (BACKEND / 'requirements-core.txt').read_text()
    for name in ('faiss-cpu', 'scikit-learn', 'scipy', 'reverse-geocoder', 'joblib', 'threadpoolctl'):
        assert f'\n{name}==' not in '\n' + text
    for name in ('flask', 'numpy', 'pillow', 'rawpy', 'azure-storage-blob', 'gunicorn'):
        assert f'\n{name}==' in '\n' + text
