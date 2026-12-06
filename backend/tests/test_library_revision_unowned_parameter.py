"""The unowned-face revision exemption is one deployment parameter, on by default in the template (the code default stays off)."""
import json
from pathlib import Path

ROOT = Path(__file__).parents[2]
NAME = 'libraryRevisionUnownedFaceWritesExempt'


def _template():
    template = json.loads((ROOT / 'deploy' / 'azuredeploy.json').read_text())
    deployment = next(r for r in template['resources'] if r['name'] == 'photostore-resources')
    return template, deployment, deployment['properties']['template']


def test_parameter_defaults_to_true_everywhere_and_is_passed_through():
    template, deployment, module = _template()
    assert template['parameters'][NAME]['defaultValue'] is True
    assert module['parameters'][NAME]['defaultValue'] is True
    assert deployment['properties']['parameters'][NAME]['value'] == f"[parameters('{NAME}')]"


def test_every_backend_role_gets_the_env_var_from_it():
    _, _, module = _template()
    text = json.dumps(module)
    # backendEnv is concatenated into core, upload, archive, indexer, index-worker, cluster, recovery and vision.
    assert text.count("'LIBRARY_REVISION_UNOWNED_FACE_WRITES_EXEMPT'") >= 8
    assert f"parameters('{NAME}')" in text


def test_bicep_sources_declare_it():
    for filename in ('main.bicep', 'resources.bicep'):
        assert f'param {NAME} bool = true' in (ROOT / 'deploy' / filename).read_text()
