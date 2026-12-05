"""The inline-packet kill switch is a deployment parameter, off by default, in both bicep and the template."""
import json
from pathlib import Path

ROOT = Path(__file__).parents[2]


def test_parameter_is_off_by_default_and_reaches_the_env():
    template = json.loads((ROOT / 'deploy' / 'azuredeploy.json').read_text())
    deployment = next(r for r in template['resources'] if r['name'] == 'photostore-resources')
    module = deployment['properties']['template']
    assert template['parameters']['uploadMetadataInlineEnabled']['defaultValue'] is False
    assert module['parameters']['uploadMetadataInlineEnabled']['defaultValue'] is False
    assert deployment['properties']['parameters']['uploadMetadataInlineEnabled']['value'] == "[parameters('uploadMetadataInlineEnabled')]"
    assert "'UPLOAD_METADATA_INLINE_ENABLED', 'value', if(parameters('uploadMetadataInlineEnabled')" in json.dumps(module)


def test_bicep_sources_declare_it():
    for filename in ('main.bicep', 'resources.bicep'):
        assert 'param uploadMetadataInlineEnabled bool = false' in (ROOT / 'deploy' / filename).read_text()
