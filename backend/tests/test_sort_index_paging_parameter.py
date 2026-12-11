"""Core pages the gallery from the server above a row threshold (no whole-library sort-index download first)."""
import json
from pathlib import Path

ROOT = Path(__file__).parents[2]


def test_parameter_defaults_to_10000_and_reaches_the_core_env():
    template = json.loads((ROOT / 'deploy' / 'azuredeploy.json').read_text())
    deployment = next(r for r in template['resources'] if r['name'] == 'photostore-resources')
    module = deployment['properties']['template']
    assert template['parameters']['sortIndexClientMaxRows']['defaultValue'] == 10000
    assert module['parameters']['sortIndexClientMaxRows']['defaultValue'] == 10000
    assert deployment['properties']['parameters']['sortIndexClientMaxRows']['value'] == "[parameters('sortIndexClientMaxRows')]"
    assert "'SORT_INDEX_CLIENT_MAX_ROWS', 'value', string(parameters('sortIndexClientMaxRows'))" in json.dumps(module)


def test_bicep_sources_declare_it_and_only_the_core_app_sets_it():
    for filename in ('main.bicep', 'resources.bicep'):
        assert 'param sortIndexClientMaxRows int = 10000' in (ROOT / 'deploy' / filename).read_text()
    resources = (ROOT / 'deploy' / 'resources.bicep').read_text()
    assert resources.count("name: 'SORT_INDEX_CLIENT_MAX_ROWS'") == 1
    assert resources.index("name: 'SORT_INDEX_CLIENT_MAX_ROWS'") > resources.index("{ name: 'APP_ROLE', value: 'core' }")
