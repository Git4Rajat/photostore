"""Dataset-driven tests for deterministic gallery ordering.

These reproduce the "gallery shows a different shuffle every load" bug and lock
in the fix. They exercise ``ordering_utils`` directly (standard-library only),
so they run without the Flask / Azure / vision stack installed.

The dataset below deliberately mixes the states a real library contains:
  * photos with a persisted uploadDate,
  * photos with only upload_started_at (the /upload/init state, before the
    finalize fix persisted uploadDate),
  * photos with EXIF capture dates and photos without,
  * photos with no date information at all,
  * ties (same timestamp) that must resolve deterministically.
"""
import json

import ordering_utils


def _exif(capture: str) -> str:
    """Serialize an EXIF map the way metadata rows store it (a JSON string)."""
    return json.dumps({'DateTimeOriginal': capture})


# A photo library snapshot. RowKey (filename) order below is intentionally NOT
# the display order for any sort, so a passing test proves ordering comes from
# the sort keys, not from however the rows happen to be listed.
DATASET = {
    # Recent upload, older capture. uploadDate present.
    'p_a.jpg': {'uploadDate': '2026-01-05T09:00:00+00:00', 'exifData': _exif('2020:06:01 12:00:00')},
    # Most recent upload. uploadDate present.
    'p_b.jpg': {'uploadDate': '2026-03-10T09:00:00+00:00', 'exifData': _exif('2019:01:01 08:00:00')},
    # No uploadDate yet (pre-finalize row) but a stable upload_started_at; no EXIF.
    'p_c.jpg': {'upload_started_at': '2026-02-01T09:00:00+00:00'},
    # No date information at all.
    'p_d.jpg': {},
    # Ties p_b on upload date; no EXIF, so no capture date.
    'p_e.jpg': {'uploadDate': '2026-03-10T09:00:00+00:00'},
}

ENTRIES = list(DATASET.keys())


def _order(sort, entries=None, data=None):
    return ordering_utils.order_photo_entries(entries or ENTRIES, data or DATASET, sort)


def test_recent_upload_first():
    # 'date' sort = most recently uploaded first. Ties (p_b/p_e) break by
    # filename ascending; the dateless photo (p_d) sinks to the bottom.
    assert _order('date') == ['p_b.jpg', 'p_e.jpg', 'p_c.jpg', 'p_a.jpg', 'p_d.jpg']


def test_capture_chronology_puts_undated_photos_last():
    # 'capture' sort = most recently captured first. A photo with no capture date
    # is undated, not "captured when it was uploaded": p_c, p_d and p_e sink below
    # every dated photo, in filename order, however recently they were uploaded.
    assert _order('capture') == ['p_a.jpg', 'p_b.jpg', 'p_c.jpg', 'p_d.jpg', 'p_e.jpg']


def test_order_is_independent_of_input_row_order():
    # The table backend gives no ordering guarantee across loads; the output must
    # not depend on the order rows arrive in.
    for rotation in range(len(ENTRIES)):
        shuffled = ENTRIES[rotation:] + ENTRIES[:rotation]
        assert _order('date', entries=shuffled) == _order('date')
        assert _order('capture', entries=shuffled) == _order('capture')


def test_processing_updates_do_not_reshuffle_dated_photos():
    # Regression for the root bug: for any row with a stable upload signal
    # (uploadDate or upload_started_at), last_processing_update churn from
    # background processing must not affect its position. Only p_d.jpg — a
    # legacy row with no date fields at all — may pick up the churned value
    # (that is the documented last-resort fallback).
    baseline = [name for name in _order('date') if name != 'p_d.jpg']
    churned = {
        name: {**row, 'last_processing_update': f'2026-07-26T10:{idx:02d}:00+00:00'}
        for idx, (name, row) in enumerate(DATASET.items())
    }
    reordered = ordering_utils.order_photo_entries(ENTRIES, churned, 'date')
    assert [name for name in reordered if name != 'p_d.jpg'] == baseline


def test_legacy_rows_sort_chronologically_via_processing_fallback():
    # Rows uploaded before finalize persisted uploadDate have only
    # last_processing_update. They must still order newest-first rather than
    # collapsing into filename order (the "gallery shows oldest to newest" bug).
    legacy = {
        'img_001.jpg': {'last_processing_update': '2023-05-01T00:00:00+00:00'},
        'img_002.jpg': {'last_processing_update': '2025-05-01T00:00:00+00:00'},
        'img_003.jpg': {'last_processing_update': '2024-05-01T00:00:00+00:00'},
    }
    names = list(legacy.keys())
    expected = ['img_002.jpg', 'img_003.jpg', 'img_001.jpg']
    assert ordering_utils.order_photo_entries(names, legacy, 'date') == expected
    # They have no capture date, so capture order is undated, in filename order.
    assert ordering_utils.order_photo_entries(names, legacy, 'capture') == sorted(names)


def test_newest_first_directionality():
    # Explicit guard for sort direction: the most recent timestamp must be the
    # FIRST item for both 'date' and 'capture', never the last.
    assert _order('date')[0] == 'p_b.jpg'    # newest uploadDate in DATASET
    assert _order('capture')[0] == 'p_a.jpg'  # newest capture date
    assert _order('date')[-1] == 'p_d.jpg'    # dateless sinks to the bottom


def test_upload_date_preferred_over_upload_started_at():
    row = {
        'uploadDate': '2026-05-01T00:00:00+00:00',
        'upload_started_at': '2020-01-01T00:00:00+00:00',
    }
    assert ordering_utils.metadata_upload_datetime(row).year == 2026


def test_unknown_sort_falls_back_to_recent_upload():
    assert _order('banana') == _order('date')


def test_repeated_calls_are_stable():
    first = _order('date')
    for _ in range(5):
        assert _order('date') == first


def test_capture_parser_supports_fractional_and_timezone_formats():
    # Regression: EXIF timestamps with fractional seconds and timezone offsets
    # used to miss parsing in ordering_utils and collapse rows into fallback
    # filename order (appearing oldest-first).
    dataset = {
        'older.jpg': {'exifData': _exif('2021:01:01 10:00:00.123+00:00')},
        'newer.jpg': {'exifData': _exif('2024:01:01 10:00:00.456+00:00')},
    }
    ordered = ordering_utils.order_photo_entries(list(dataset.keys()), dataset, 'capture')
    assert ordered == ['newer.jpg', 'older.jpg']


def test_capture_parser_supports_fractional_no_timezone_format():
    dataset = {
        'older.jpg': {'exifData': _exif('2021:01:01 10:00:00.123')},
        'newer.jpg': {'exifData': _exif('2024:01:01 10:00:00.456')},
    }
    ordered = ordering_utils.order_photo_entries(list(dataset.keys()), dataset, 'capture')
    assert ordered == ['newer.jpg', 'older.jpg']


def test_upload_and_file_modified_times_are_not_capture_dates():
    # A photo downloaded from the web or scanned has no EXIF capture date. The
    # browser's File.lastModified and the upload instant say when the file reached
    # the library, so they must not make it look new: it is undated and sorts last.
    dataset = {
        'downloaded.jpg': {
            'uploadDate': '2026-01-05T09:00:00+00:00',
            'clientLastModified': '2026-01-05T12:00:00+00:00',
        },
        'old_exif.jpg': {
            'uploadDate': '2026-01-05T09:00:00+00:00',
            'exifData': _exif('1999:01:04 08:00:00'),
        },
    }
    ordered = ordering_utils.order_photo_entries(list(dataset.keys()), dataset, 'capture')
    assert ordered == ['old_exif.jpg', 'downloaded.jpg']
    assert ordering_utils.metadata_capture_datetime(dataset['downloaded.jpg']) is None
    assert ordering_utils.metadata_capture_source(dataset['downloaded.jpg']) == (None, 'none')


def test_capture_source_names_where_the_date_came_from():
    exif_row = {'exifData': _exif('2020:06:01 12:00:00')}
    assert ordering_utils.metadata_capture_source(exif_row)[1] == 'exif'
    assert ordering_utils.metadata_capture_source({'RowKey': 'IMG_20240105_101112.jpg'})[1] == 'filename'
    assert ordering_utils.metadata_capture_source({'RowKey': 'scan.jpg'})[1] == 'none'


def test_user_date_beats_exif_and_filename_and_is_wall_clock():
    row = {
        'RowKey': 'IMG_20240105_101112.jpg',
        'exifData': _exif('2020:06:01 12:00:00'),
        'userCaptureDate': '1998-07-14',
    }
    captured, source = ordering_utils.metadata_capture_source(row)
    assert source == 'user'
    # "1998-07-14" is that day wherever the viewer is: no zone shift onto the 13th.
    assert ordering_utils.capture_iso(captured) == '1998-07-14T12:00:00'
    assert captured.tzinfo is ordering_utils.FLOATING


def test_blank_or_invalid_user_date_is_ignored():
    for value in ('', None, 'not-a-date', '1900-01-01'):
        row = {'userCaptureDate': value, 'exifData': _exif('2020:06:01 12:00:00')}
        assert ordering_utils.metadata_capture_source(row)[1] == 'exif'


def test_capture_parser_supports_mediainfo_dash_utc_dates_for_video():
    # Regression: browser-read videos store "2025-01-27 22:37:42 UTC"; the
    # colon-only parser dropped these to the clientLastModified fallback, so
    # new uploads sorted at the file's modified date instead of capture date.
    dataset = {
        'old.mov': {'exifData': _exif('2022-08-04 15:49:57 UTC'), 'clientLastModified': '2026-10-14T20:00:00+00:00'},
        'new.mp4': {'exifData': _exif('2025-01-27 22:37:42 UTC'), 'clientLastModified': '2026-10-14T20:00:00+00:00'},
    }
    ordered = ordering_utils.order_photo_entries(list(dataset.keys()), dataset, 'capture')
    assert ordered == ['new.mp4', 'old.mov']
    assert ordering_utils.metadata_capture_datetime(dataset['old.mov']).year == 2022


def test_placeholder_1904_video_date_falls_through():
    row = {
        'exifData': json.dumps({'CreateDate': '1904-01-01 00:33:24 UTC'}),
        'clientLastModified': '2026-10-14T18:55:53+00:00',
    }
    assert ordering_utils.metadata_capture_datetime(row) is None
    row['exifData'] = json.dumps({'CreateDate': '1904-01-01 00:33:24 UTC', 'MediaCreateDate': '2024-03-02 10:00:00 UTC'})
    assert ordering_utils.metadata_capture_datetime(row).year == 2024


def test_client_last_modified_never_dates_a_photo():
    for row in ({}, {'clientLastModified': ''}, {'clientLastModified': '2024-02-02T00:00:00+00:00'}):
        row_with_upload = {**row, 'uploadDate': '2026-01-05T09:00:00+00:00'}
        assert ordering_utils.metadata_capture_datetime(row_with_upload) is None


def test_creation_date_preferred_over_container_create_date_for_video():
    # Regression: video container atoms (CreateDate/MediaCreateDate/
    # TrackCreateDate) get silently rewritten to the export/transfer time
    # whenever a video is re-saved, shared, or re-encoded, while exiftool's
    # "CreationDate" (com.apple.quicktime.creationdate) is the local-time
    # field iOS writes and survives that -- it must outrank the container
    # atoms, not be ignored entirely.
    dataset = {
        'reshared.mov': {
            'exifData': json.dumps({
                'CreationDate': '2020:06:01 12:00:00-07:00',
                'CreateDate': '2026:01:05 09:00:00',
                'MediaCreateDate': '2026:01:05 09:00:00',
            }),
        },
    }
    captured = ordering_utils.metadata_capture_datetime(dataset['reshared.mov'])
    assert captured.year == 2020


def test_exif_offset_places_photo_at_its_real_moment():
    # iPhones write DateTimeOriginal as local time and the zone in OffsetTimeOriginal. Read as UTC,
    # a 23:32 shot in India (+05:30) sorted 5.5 h late and showed on the next day in Europe.
    row = {'exifData': json.dumps({'DateTimeOriginal': '2021:09:07 23:32:34', 'OffsetTimeOriginal': '+05:30'})}
    captured = ordering_utils.metadata_capture_datetime(row)
    assert captured.utcoffset().total_seconds() == 5.5 * 3600
    assert captured.date().isoformat() == '2021-09-07'
    assert ordering_utils.capture_iso(captured) == '2021-09-07T23:32:34+05:30'


def test_live_photo_still_and_clip_share_one_moment():
    still = {'exifData': json.dumps({'DateTimeOriginal': '2024:01:01 00:02:07', 'OffsetTimeOriginal': '+01:00'})}
    clip = {'exifData': json.dumps({'CreateDate': '2024-01-01 00:02:07+01:00'})}
    assert ordering_utils.metadata_capture_datetime(still) == ordering_utils.metadata_capture_datetime(clip)


def test_exif_time_without_offset_stays_on_the_camera_clock():
    # No zone recorded: the time is kept as written and emitted without an offset, so the browser
    # shows the clock time rather than shifting it into the viewer's zone.
    captured = ordering_utils.metadata_capture_datetime({'exifData': _exif('2015:05:10 22:59:21')})
    assert captured.tzinfo is ordering_utils.FLOATING
    assert ordering_utils.capture_iso(captured) == '2015-05-10T22:59:21'
    # Naive container atoms (exiftool on a video) are UTC by the QuickTime spec.
    utc = ordering_utils.metadata_capture_datetime({'exifData': json.dumps({'MediaCreateDate': '2024:03:02 10:00:00'})})
    assert ordering_utils.capture_iso(utc) == '2024-03-02T10:00:00+00:00'


def test_filename_date_outranks_file_modified_time():
    # DJI Fly exports carry no EXIF date; their modified time is the download, years after the flight.
    row = {
        'RowKey': 'dji_fly_20220910_160714_5_1662823272461_photo_optimized.jpeg',
        'clientLastModified': '2026-11-10T21:53:14+00:00',
        'uploadDate': '2026-11-11T08:41:49+00:00',
    }
    assert ordering_utils.capture_iso(ordering_utils.metadata_capture_datetime(row)) == '2022-09-10T16:07:14'
    # Real EXIF still wins over the filename.
    row['exifData'] = _exif('2022:09:10 18:00:00')
    assert ordering_utils.metadata_capture_datetime(row).hour == 18


def test_filename_date_patterns():
    parse = ordering_utils.parse_filename_capture_date
    expected = {
        'IMG_20240105_101112.jpg': '2024-01-05T10:11:12',
        'PXL_20231231_235959123.MP.jpg': '2023-12-31T23:59:59',
        'VID_20240105_101112.mp4': '2024-01-05T10:11:12',
        'Screenshot 2024-01-05 at 10.11.12.png': '2024-01-05T10:11:12',
        'Screenshot_20240105-101112.png': '2024-01-05T10:11:12',
        'PHOTO-2024-01-05-10-11-12.jpg': '2024-01-05T10:11:12',
        'IMG-20231112-WA0001.jpg': '2023-11-12T00:00:00',
    }
    for name, iso in expected.items():
        assert ordering_utils.capture_iso(parse(name)) == iso, name
    for name in ('0C1D7F9D-B143-4929-808C-066DEF39DBB7.mov', '1335645234-picsay_Original.jpg', 'IMG_4430.MOV',
                 '75674322768__A9409009-B676-4889-AA75-1EF6F3DB6365.mov', 'IMG_20241305_101112.jpg',
                 'IMG_19800105_101112.jpg', 'IMG_20990105_101112.jpg'):
        assert parse(name) is None, name


def test_epoch_millis_to_iso():
    assert ordering_utils.epoch_millis_to_iso(1717200000000).startswith('2024-06-01')
    assert ordering_utils.epoch_millis_to_iso(None) is None
    assert ordering_utils.epoch_millis_to_iso('') is None
    assert ordering_utils.epoch_millis_to_iso('not-a-number') is None
    assert ordering_utils.epoch_millis_to_iso(0) is None
    assert ordering_utils.epoch_millis_to_iso(-1000) is None
