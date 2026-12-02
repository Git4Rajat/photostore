"""Photo names with emoji are accepted, stored under one canonical key, and keep distinct photos apart."""
import unicodedata

import pytest

import app
import storage_utils


@pytest.mark.parametrize('name', [
    'Birthday 🎂.HEIC',
    '🎉.jpg',
    'family 👨‍👩‍👧 trip.jpg',
    'thumbs 👍🏽.png',
    'heart ❤️.jpg',
    'flag 🇸🇪.jpeg',
])
def test_emoji_names_are_accepted(name):
    assert app._validate_media_filename(name) == unicodedata.normalize('NFC', name)
    assert storage_utils._is_table_key_name(app._validate_media_filename(name))


def test_decomposed_and_composed_names_share_one_key():
    composed = 'café \U0001F600.jpg'
    decomposed = 'café \U0001F600.jpg'
    assert composed != decomposed
    assert app._validate_media_filename(decomposed) == app._validate_media_filename(composed) == composed


def test_emoji_name_over_table_key_limit_is_rejected():
    assert app._validate_media_filename('😀' * 129 + '.jpg') is None
    assert app._validate_media_filename('😀' * 100 + '.jpg') is not None


def test_emoji_with_path_separator_is_still_rejected():
    assert app._validate_media_filename('🎂/../x.jpg') is None
    assert app._validate_media_filename('🎂\\x.jpg') is None


def test_proxy_url_percent_encodes_emoji_and_reserved_characters():
    assert app.make_proxy_url('🎂 #1?.jpg') == '/api/photos/thumbnail/%F0%9F%8E%82%20%231%3F.jpg'


class FakeOwners:
    def __init__(self):
        self.rows = {}

    def create_entity(self, entity):
        key = (entity['PartitionKey'], entity['RowKey'])
        if key in self.rows:
            raise storage_utils.ResourceExistsError('exists')
        self.rows[key] = entity

    def get_entity(self, partition_key, row_key):
        return self.rows[(partition_key, row_key)]


def test_same_emoji_name_with_different_content_gets_a_suffix(monkeypatch):
    owners = FakeOwners()
    monkeypatch.setattr(storage_utils, '_require_context', lambda: None)
    monkeypatch.setitem(storage_utils._CTX, 'filename_owners_table_client', owners)
    monkeypatch.setitem(storage_utils._CTX, 'metadata_table_client', None)
    monkeypatch.setattr(storage_utils, '_query_filename_owners',
                        lambda name: [{'owner': o, 'fileHash': e['fileHash']}
                                      for (p, o), e in owners.rows.items() if p == name])
    monkeypatch.setattr(storage_utils, '_begin_face_filename_write', lambda *a, **k: (0, []), raising=False)
    monkeypatch.setattr(storage_utils, '_finish_face_filename_write', lambda *a, **k: None, raising=False)

    name = 'Birthday 🎂.HEIC'
    first = storage_utils._resolve_filename_for_upload('u1', name, 'hash-a')
    second = storage_utils._resolve_filename_for_upload('u1', name, 'hash-b')
    again = storage_utils._resolve_filename_for_upload('u1', name, 'hash-a')

    assert first == name
    assert second != name and second.startswith('Birthday 🎂-') and second.endswith('.HEIC')
    assert again == name


@pytest.mark.parametrize('name, expected', [
    ('Mello Yello - # 63521565.png', 'Mello Yello - _ 63521565.png'),
    ('what?.jpg', 'what_.jpg'),
    ('tab\there.jpg', 'tab_here.jpg'),
])
def test_table_key_forbidden_characters_are_replaced(name, expected):
    assert app._validate_media_filename(name) == expected
    assert storage_utils._is_table_key_name(expected)
