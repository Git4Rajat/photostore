"""The deployment is internet sealed: models are baked into images at build
time, and nothing at runtime downloads a model, loads a third-party script or
sends image data / coordinates to an outside API."""
import re
from pathlib import Path

ROOT = Path(__file__).parents[2]
BACKEND = ROOT / 'backend'
FRONTEND = ROOT / 'frontend'

OUTSIDE_HOSTS = re.compile(
    r'huggingface\.co|hf\.co|unpkg\.com|cdn\.jsdelivr|cdnjs\.|storage\.googleapis\.com|'
    r'nominatim\.openstreetmap|photon\.komoot|tessdata_fast|raw\.githubusercontent',
    re.I)


def _runtime_python_files():
    for path in BACKEND.rglob('*.py'):
        rel = path.relative_to(BACKEND).parts
        if rel[0] in {'tests', 'scripts'} or '.venv' in rel or 'venv' in rel:
            continue
        yield path


def test_backend_runtime_code_names_no_outside_model_or_geocoder_host():
    offenders = [f'{p.relative_to(ROOT)}:{n}' for p in _runtime_python_files()
                 for n, line in enumerate(p.read_text().splitlines(), 1)
                 if OUTSIDE_HOSTS.search(line) and not line.lstrip().startswith('#')]
    assert offenders == []


def test_frontend_source_loads_nothing_from_outside_hosts():
    offenders = []
    for path in list((FRONTEND / 'src').rglob('*.ts*')) + [FRONTEND / 'index.html']:
        if '__tests__' in path.parts or '.test.' in path.name:
            continue
        for n, line in enumerate(path.read_text().splitlines(), 1):
            if OUTSIDE_HOSTS.search(line):
                offenders.append(f'{path.relative_to(ROOT)}:{n}')
    assert offenders == []


# libheif-js / libraw-wasm are bundled thumbnail decoders, not models.
def test_frontend_has_no_in_browser_model_dependency():
    package = (FRONTEND / 'package.json').read_text()
    for name in ('onnxruntime', '@huggingface', '@xenova', 'tesseract', 'mediapipe',
                 'tensorflow', 'heic2any'):
        assert name not in package, name


def test_ipworker_image_bakes_models_and_forbids_runtime_downloads():
    dockerfile = (BACKEND / 'ipworker.Dockerfile').read_text()
    assert re.search(r'^ENV\b[^\n]*HF_HUB_OFFLINE=1', dockerfile, re.M)
    assert 'open_clip.create_model_and_transforms' in dockerfile


def test_no_processing_mode_switch_remains_in_backend_runtime():
    offenders = [p.name for p in _runtime_python_files()
                 if re.search(r'PROCESSING_MODE|processingMode', p.read_text())]
    assert offenders == []
