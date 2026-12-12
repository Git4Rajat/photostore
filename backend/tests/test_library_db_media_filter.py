"""The gallery's Photos / Videos / Live Photos filter runs in the query, so paged libraries get full
pages and a true total instead of filtering whatever page happens to be loaded."""
import json
from datetime import datetime, timedelta, timezone

import pytest

import page_rows
import search_db


def _row(i, name, **extra):
    taken = datetime(2024, 1, 1) + timedelta(days=i)
    return {'PartitionKey': 'u', 'RowKey': name,
            'exifData': json.dumps({'DateTimeOriginal': taken.strftime('%Y:%m:%d 10:00:00')}),
            # Settled, so the row has tile data (where the Live Photo clip is read from).
            **{field: 'done' for field in page_rows.STATUS_FIELDS}, **extra}


@pytest.fixture(scope='module')
def db(tmp_path_factory):
    rows = [_row(0, 'a.jpg'), _row(1, 'b.MOV', rating=4), _row(2, 'c.heic', livePhotoClip='c_live.mov'),
            _row(3, 'd.mp4'), _row(4, 'e.png'), _row(5, 'video.mp4.jpg')]
    path = str(tmp_path_factory.mktemp('db') / 'lib.sqlite')
    search_db.build_database(rows, path)
    return search_db.SearchDatabase(path)


@pytest.mark.parametrize('media,expected', [
    ('video', ['d.mp4', 'b.MOV']),
    ('photo', ['video.mp4.jpg', 'e.png', 'c.heic', 'a.jpg']),
    ('live', ['c.heic']),
    ('', ['video.mp4.jpg', 'e.png', 'd.mp4', 'c.heic', 'b.MOV', 'a.jpg']),
    ('nonsense', ['video.mp4.jpg', 'e.png', 'd.mp4', 'c.heic', 'b.MOV', 'a.jpg']),
])
def test_media_filter_narrows_the_list_and_its_total(db, media, expected):
    names, total = db.list_page(limit=100, media=media)
    assert names == expected and total == len(expected)


def test_media_filter_pages_and_combines_with_other_filters(db):
    assert db.list_page(limit=1, offset=1, media='video') == (['b.MOV'], 2)
    assert db.list_page(limit=100, media='video', min_rating=3) == (['b.MOV'], 1)


def test_date_position_counts_only_the_filtered_media(db):
    end = datetime(2024, 1, 2, 23, 59, tzinfo=timezone.utc).timestamp()
    assert db.capture_date_position(date_end_ts=end, media='video') == (1, 2, 'b.MOV')
