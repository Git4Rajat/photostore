"""The wave-cluster kill switches are deployment parameters whose defaults match the code defaults."""
import json
from pathlib import Path

ROOT = Path(__file__).parents[2]
SWITCHES = {
    'waveClusterLiveFacePrefetchEnabled': ('WAVE_CLUSTER_LIVE_FACE_PREFETCH_ENABLED', True),
    'waveClusterEmbeddingPrefetchEnabled': ('WAVE_CLUSTER_EMBEDDING_PREFETCH_ENABLED', True),
    'waveClusterBaselineShadowEnabled': ('WAVE_CLUSTER_BASELINE_SHADOW_ENABLED', False),
    'waveClusterBaselineCarryForwardEnabled': ('WAVE_CLUSTER_BASELINE_CARRY_FORWARD_ENABLED', False),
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
