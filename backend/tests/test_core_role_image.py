"""The core role may run its own image; every other backend role keeps sharing the backend image."""
import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

import wave_policy
import wave_upgrade
from upload_waves import digest
from wave_bootstrap import deployment_contract

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'deploy'))
from wave_release import release_contract, validate_release  # noqa: E402

spec = importlib.util.spec_from_file_location('pin_images', ROOT / 'deploy' / 'pin_images.py')
pin_images = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pin_images)


def image(name, char):
    return f'ghcr.io/test/photostore-{name}@sha256:' + char * 64


IMAGES = {'backend': image('backend', 'a'), 'frontend': image('frontend', 'b'), 'ipworker': image('ipworker', 'c')}
FOUR = dict(IMAGES, core=image('core', 'e'))


def test_core_role_gets_its_own_image_and_nothing_else_changes():
    deployments = deployment_contract(IMAGES['backend'], IMAGES['ipworker'], FOUR['core'])
    assert deployments['core'] == FOUR['core']
    assert deployments['vision'] == IMAGES['ipworker']
    assert {v for role, v in deployments.items() if role not in ('core', 'vision')} == {IMAGES['backend']}
    # No separate image: identical to the contract every earlier release was certified with.
    assert deployment_contract(IMAGES['backend'], IMAGES['ipworker']) == deployment_contract(
        IMAGES['backend'], IMAGES['ipworker'], IMAGES['backend'])


def test_release_with_four_images_binds_core_to_its_image_and_three_image_releases_still_validate():
    four = dict(release_contract(FOUR, 'd' * 40), qualification='wave-unit-tests-passed')
    assert four['deployments']['core'] == FOUR['core'] and four['deployments']['upload'] == IMAGES['backend']
    assert validate_release(four)['capabilityId'] == four['capabilityId']
    three = dict(release_contract(IMAGES, 'd' * 40), qualification='wave-unit-tests-passed')
    assert three['deployments']['core'] == IMAGES['backend']
    assert validate_release(three)['capabilityId'] != four['capabilityId']
    with pytest.raises(ValueError):
        release_contract(dict(IMAGES, other=image('other', 'f')), 'd' * 40)
    with pytest.raises(ValueError):
        release_contract(dict(FOUR, core='ghcr.io/test/photostore-core:latest'), 'd' * 40)
    tampered = dict(four, deployments=dict(four['deployments'], core=IMAGES['backend']))
    with pytest.raises(ValueError):
        validate_release(tampered)


def test_runtime_derives_the_same_capability_as_the_release():
    four = release_contract(FOUR, 'd' * 40)
    env = {'UPLOAD_WAVE_AUTO_BOOTSTRAP': 'true', 'UPLOAD_WAVE_CORE_IMAGE': IMAGES['backend'],
           'UPLOAD_WAVE_VISION_IMAGE': IMAGES['ipworker'], 'UPLOAD_WAVE_CORE_ROLE_IMAGE': FOUR['core']}
    assert wave_policy.capability_id(env) == four['capabilityId']
    del env['UPLOAD_WAVE_CORE_ROLE_IMAGE']
    assert wave_policy.capability_id(env) == release_contract(IMAGES, 'd' * 40)['capabilityId']
    env['UPLOAD_WAVE_CORE_ROLE_IMAGE'] = ''
    assert wave_policy.capability_id(env) == release_contract(IMAGES, 'd' * 40)['capabilityId']


def test_upgrade_accepts_a_split_core_image_and_still_rejects_other_mismatches():
    four = release_contract(FOUR, 'd' * 40)
    wave_upgrade.validate_contract(four['deployments'], four['capabilityId'])
    old = release_contract(IMAGES, 'd' * 40)
    wave_upgrade.validate_contract(old['deployments'], old['capabilityId'])
    for role in ('upload', 'cluster', 'archive'):
        broken = dict(four['deployments'], **{role: FOUR['core']})
        with pytest.raises(ValueError):
            wave_upgrade.validate_contract(broken, digest([wave_policy.PROTOCOL, broken]))


def test_pinning_a_four_image_release_sets_core_in_every_template_and_leaves_old_releases_alone():
    for name in ('main.bicep', 'resources.bicep', 'azuredeploy.json'):
        text = (ROOT / 'deploy' / name).read_text()
        pinned = pin_images.pin(text, FOUR)
        assert FOUR['core'] in pinned, name
        assert f"'{FOUR['core']}'" in pinned or f'"{FOUR["core"]}"' in pinned, name
        # A release without a core image leaves whatever the parameter currently holds alone.
        assert pin_images.pin(text, IMAGES).count('coreRoleImage') == text.count('coreRoleImage'), name
        assert re.findall(r"coreRoleImage string = '[^']*'", pin_images.pin(text, IMAGES)) == re.findall(r"coreRoleImage string = '[^']*'", text), name


def test_compiled_template_runs_core_on_the_core_image_and_gives_it_that_identity():
    template = (ROOT / 'deploy' / 'azuredeploy.json').read_text()
    assert '"coreAppImage": "[if(empty(parameters(\'coreRoleImage\')), parameters(\'coreImage\'), parameters(\'coreRoleImage\'))]"' in template
    assert template.count("variables('coreAppImage')") >= 1
    assert "'UPLOAD_WAVE_DEPLOYMENT_ID', 'value', variables('coreAppImage')" in template
    assert "'UPLOAD_WAVE_CORE_ROLE_IMAGE', 'value', parameters('coreRoleImage')" in template
