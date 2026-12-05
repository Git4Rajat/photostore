"""The wave-cluster kill switches are deployment parameters whose defaults match the code defaults."""
import json
from pathlib import Path

ROOT = Path(__file__).parents[2]
SWITCHES = {
    'waveClusterLiveFacePrefetchEnabled': ('WAVE_CLUSTER_LIVE_FACE_PREFETCH_ENABLED', True),
    'waveClusterEmbeddingPrefetchEnabled': ('WAVE_CLUSTER_EMBEDDING_PREFETCH_ENABLED', True),
    'waveClusterBaselineShadowEnabled': ('WAVE_CLUSTER_BASELINE_SHADOW_ENABLED', False),
    'waveClusterBaselineCarryForwardEnabled': ('WAVE_CLUSTER_BASELINE_CARRY_FORWARD_ENABLED', False),
    'waveClusterPageApplyEnabled': ('WAVE_CLUSTER_PAGE_APPLY_ENABLED', False),
    'peopleFaissColdReadaheadEnabled': ('PEOPLE_FAISS_COLD_READAHEAD_ENABLED', True),
}


def test_parameters_default_to_the_code_defaults_and_reach_every_backend_role():
    template = json.loads((ROOT / 'deploy' / 'azuredeploy.json').read_text())
    deployment = next(r for r in template['resources'] if r['name'] == 'photostore-resources')
    module = deployment['properties']['template']
    text = json.dumps(module)
    for param, (env, default) in SWITCHES.items():
        assert template['parameters'][param]['defaultValue'] is default
        assert module['parameters'][param]['defaultValue'] is default
        assert deployment['properties']['parameters'][param]['value'] == f"[parameters('{param}')]"
        assert text.count(f"'{env}'") >= 8


def test_bicep_sources_declare_them():
    for filename in ('main.bicep', 'resources.bicep'):
        source = (ROOT / 'deploy' / filename).read_text()
        for param, (_, default) in SWITCHES.items():
            assert f"param {param} bool = {'true' if default else 'false'}" in source


COALESCE = {'waveCoalesceHoldSeconds': ('WAVE_COALESCE_HOLD_SECONDS', 90),
            'waveCoalesceMaxFiles': ('WAVE_COALESCE_MAX_FILES', 4000),
            'waveCoalesceMaxSeconds': ('WAVE_COALESCE_MAX_SECONDS', 900)}


def test_coalescing_parameters_match_the_code_defaults_and_reach_every_backend_role(monkeypatch):
    import sys
    monkeypatch.delenv('WAVE_COALESCE_HOLD_SECONDS')
    sys.path.insert(0, str(ROOT / 'backend'))
    import upload_waves
    assert upload_waves.coalescing() == (90, 4000, 900)
    template = json.loads((ROOT / 'deploy' / 'azuredeploy.json').read_text())
    deployment = next(r for r in template['resources'] if r['name'] == 'photostore-resources')
    text = json.dumps(deployment['properties']['template'])
    for param, (env, default) in COALESCE.items():
        assert template['parameters'][param]['defaultValue'] == default
        assert deployment['properties']['parameters'][param]['value'] == f"[parameters('{param}')]"
        assert text.count(f"'{env}'") >= 8
    for filename in ('main.bicep', 'resources.bicep'):
        source = (ROOT / 'deploy' / filename).read_text()
        for param, (_, default) in COALESCE.items():
            assert f'param {param} int = {default}' in source
