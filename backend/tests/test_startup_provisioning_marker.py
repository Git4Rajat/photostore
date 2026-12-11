"""A boot of an image that already provisioned storage skips the "already exists" create calls."""
import app as app_module


class _Config:
    def __init__(self, rows=None, fail_read=False, fail_write=False):
        self.rows, self.fail_read, self.fail_write = dict(rows or {}), fail_read, fail_write
        self.reads = []

    def get_entity(self, pk, rk):
        self.reads.append((pk, rk))
        if self.fail_read:
            raise RuntimeError('boom')
        if (pk, rk) not in self.rows:
            raise KeyError(rk)
        return self.rows[(pk, rk)]

    def upsert_entity(self, entity):
        if self.fail_write:
            raise RuntimeError('boom')
        self.rows[(entity['PartitionKey'], entity['RowKey'])] = entity


def test_first_boot_of_an_image_runs_the_creates_then_records_it(monkeypatch):
    monkeypatch.setenv('UPLOAD_WAVE_DEPLOYMENT_ID', 'ghcr.io/x/core@sha256:aaa')
    table = _Config()
    assert app_module._startup_ensures_already_done(table) is False
    app_module._record_startup_ensures_done(table)
    assert app_module._startup_ensures_already_done(table) is True


def test_a_new_image_runs_the_creates_again(monkeypatch):
    table = _Config()
    monkeypatch.setenv('UPLOAD_WAVE_DEPLOYMENT_ID', 'ghcr.io/x/core@sha256:aaa')
    app_module._record_startup_ensures_done(table)
    monkeypatch.setenv('UPLOAD_WAVE_DEPLOYMENT_ID', 'ghcr.io/x/core@sha256:bbb')
    assert app_module._startup_ensures_already_done(table) is False


def test_no_image_id_never_skips_and_never_writes(monkeypatch):
    monkeypatch.delenv('UPLOAD_WAVE_DEPLOYMENT_ID', raising=False)
    table = _Config()
    app_module._record_startup_ensures_done(table)
    assert table.rows == {}
    assert app_module._startup_ensures_already_done(table) is False
    assert table.reads == []


def test_an_unreadable_config_table_runs_the_creates(monkeypatch):
    monkeypatch.setenv('UPLOAD_WAVE_DEPLOYMENT_ID', 'img')
    assert app_module._startup_ensures_already_done(_Config(fail_read=True)) is False
    assert app_module._startup_ensures_already_done(None) is False


def test_a_failed_marker_write_is_harmless(monkeypatch):
    monkeypatch.setenv('UPLOAD_WAVE_DEPLOYMENT_ID', 'img')
    app_module._record_startup_ensures_done(_Config(fail_write=True))


def test_the_kill_switch_forces_the_creates(monkeypatch):
    monkeypatch.setenv('UPLOAD_WAVE_DEPLOYMENT_ID', 'img')
    table = _Config()
    app_module._record_startup_ensures_done(table)
    monkeypatch.setenv('STARTUP_PROVISIONING_MARKER', 'false')
    assert app_module._startup_ensures_already_done(table) is False


def test_boot_stages_are_recorded_in_order():
    labels = [label for label, _ in app_module._BOOT_MARKS]
    assert labels[-1] == 'blueprints_registered'
    assert 'ensures_2_done' in labels
    assert [ms for _, ms in app_module._BOOT_MARKS] == sorted(ms for _, ms in app_module._BOOT_MARKS)


def test_each_role_keeps_its_own_marker(monkeypatch):
    monkeypatch.setenv('UPLOAD_WAVE_DEPLOYMENT_ID', 'img')
    table = _Config()
    monkeypatch.setenv('APP_ROLE', 'archive')
    app_module._record_startup_ensures_done(table)
    monkeypatch.setenv('APP_ROLE', 'core')
    assert app_module._startup_ensures_already_done(table) is False


def test_kill_switch_is_wired_into_every_template():
    import json
    from pathlib import Path
    deploy = Path(__file__).parents[2] / 'deploy'
    assert 'param startupProvisioningMarker bool = true' in (deploy / 'main.bicep').read_text()
    assert 'param startupProvisioningMarker bool = true' in (deploy / 'resources.bicep').read_text()
    assert "name: 'STARTUP_PROVISIONING_MARKER'" in (deploy / 'resources.bicep').read_text()
    template = json.loads((deploy / 'azuredeploy.json').read_text())
    assert template['parameters']['startupProvisioningMarker']['defaultValue'] is True
    assert 'STARTUP_PROVISIONING_MARKER' in json.dumps(template)
