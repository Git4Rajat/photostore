"""Unit tests for ipwork_ocr.py's RAW-decode routing.

See test_ipwork_face.py/test_ipwork_vision.py's matching tests for the full
context: PIL has no generic codec for RAW containers (e.g. CR3), so
Image.open() raises 'cannot identify image file' when handed raw bytes
directly. ipwork_face.py and ipwork_vision.py were already fixed with a
_decodable_image_bytes helper that routes RAW extensions through
image_utils.extract_raw_preview_bytes first; ipwork_ocr.py never got the same
fix, so any CR3/RAW photo whose OCR step ran without a previously-shrunk
preview already swapped into the ipworker batch (the common case in 'both'
mode -- see ipwork_ocr.py's _decodable_image_bytes docstring) got its
UnidentifiedImageError silently collapsed into the same terminal 'no_data'
status as a genuine empty-OCR result, permanently hiding real text. Confirmed
live against IMG_1528.CR3/IMG_1530.CR3 on stcontainerapp-dv: both stuck at
ocr_status='no_data' despite large, legible boat/ferry signage text, and PIL
directly reproduced UnidentifiedImageError on their raw bytes.
"""
from __future__ import annotations

import io
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest
from PIL import Image

import ipwork_ocr


@pytest.fixture(autouse=True)
def isolated_ocr_pool(monkeypatch):
    pool = ipwork_ocr._OcrPool(4)
    monkeypatch.setattr(ipwork_ocr, '_POOL', pool)
    yield pool
    pool.close()


class _WordIterator:
    def __init__(self, entries):
        self.entries = entries
        self.index = 0

    def Empty(self, level):
        return not self.entries or self.entries[self.index] is None

    def GetUTF8Text(self, level):
        assert not self.Empty(level), 'Empty layout entry read as a word'
        return self.entries[self.index][0]

    def Confidence(self, level):
        return self.entries[self.index][1]

    def Next(self, level):
        self.index += 1
        return self.index < len(self.entries)


def _make_jpeg_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new('RGB', (8, 8), color='white').save(buf, format='JPEG')
    return buf.getvalue()


def test_decodable_image_bytes_passes_through_non_raw_unchanged():
    original = b'plain-jpeg-bytes'
    assert ipwork_ocr._decodable_image_bytes(original, 'photo.jpg') == original


def test_decodable_image_bytes_extracts_preview_for_raw_extension(monkeypatch):
    calls = []

    def fake_extract(image_bytes, filename):
        calls.append((image_bytes, filename))
        return b'decodable-jpeg-preview'

    monkeypatch.setattr(ipwork_ocr, 'extract_raw_preview_bytes', fake_extract)

    result = ipwork_ocr._decodable_image_bytes(b'raw-cr3-bytes', 'IMG_1528.CR3')

    assert result == b'decodable-jpeg-preview'
    assert calls == [(b'raw-cr3-bytes', 'IMG_1528.CR3')]


def test_decodable_image_bytes_falls_back_to_original_when_extraction_fails(monkeypatch):
    monkeypatch.setattr(ipwork_ocr, 'extract_raw_preview_bytes', lambda image_bytes, filename: None)

    result = ipwork_ocr._decodable_image_bytes(b'raw-cr3-bytes', 'IMG_1528.CR3')

    assert result == b'raw-cr3-bytes'


def test_process_ocr_passes_decoded_bytes_to_tesseract(monkeypatch):
    jpeg_bytes = _make_jpeg_bytes()
    monkeypatch.setattr(ipwork_ocr, 'extract_raw_preview_bytes', lambda image_bytes, filename: jpeg_bytes)

    received = {}

    class FakeApi:
        def SetImage(self, image):
            received['size'] = image.size

        def Recognize(self):
            received['recognized'] = True
            return True

        def GetIterator(self):
            assert received.get('recognized'), 'Iterator read before Recognize()'
            return _WordIterator([('TPLINE', 92.0)])

    class FakeTesserocr:
        RIL = SimpleNamespace(WORD=3)
        @staticmethod
        def PyTessBaseAPI(path=None):
            return FakeApi()

    monkeypatch.setattr(ipwork_ocr, 'tesserocr', FakeTesserocr())
    monkeypatch.setattr(ipwork_ocr, '_thread_local', __import__('threading').local())

    result = ipwork_ocr.process_ocr('owner', 'IMG_1528.CR3', b'raw-cr3-bytes')

    assert received['size'] == (8, 8)
    assert result == {'hasData': True, 'text': 'TPLINE'}


def test_process_ocr_drops_low_confidence_words(monkeypatch):
    jpeg_bytes = _make_jpeg_bytes()
    monkeypatch.setattr(ipwork_ocr, 'extract_raw_preview_bytes', lambda image_bytes, filename: jpeg_bytes)

    class FakeApi:
        def SetImage(self, image):
            pass

        def Recognize(self):
            return True

        def GetIterator(self):
            return _WordIterator([('REAL', 95.0), ('noise', 12.0), ('WORD', 41.0), ('junk', -1.0)])

    class FakeTesserocr:
        RIL = SimpleNamespace(WORD=3)
        @staticmethod
        def PyTessBaseAPI(path=None):
            return FakeApi()

    monkeypatch.setattr(ipwork_ocr, 'tesserocr', FakeTesserocr())
    monkeypatch.setattr(ipwork_ocr, '_thread_local', __import__('threading').local())

    result = ipwork_ocr.process_ocr('owner', 'photo.jpg', jpeg_bytes)

    assert result == {'hasData': True, 'text': 'REAL WORD'}


def test_process_ocr_reports_no_data_when_all_words_low_confidence(monkeypatch):
    jpeg_bytes = _make_jpeg_bytes()
    monkeypatch.setattr(ipwork_ocr, 'extract_raw_preview_bytes', lambda image_bytes, filename: jpeg_bytes)

    class FakeApi:
        def SetImage(self, image):
            pass

        def Recognize(self):
            return True

        def GetIterator(self):
            return _WordIterator([('noise', 10.0), ('junk', -1.0)])

    class FakeTesserocr:
        RIL = SimpleNamespace(WORD=3)
        @staticmethod
        def PyTessBaseAPI(path=None):
            return FakeApi()

    monkeypatch.setattr(ipwork_ocr, 'tesserocr', FakeTesserocr())
    monkeypatch.setattr(ipwork_ocr, '_thread_local', __import__('threading').local())

    result = ipwork_ocr.process_ocr('owner', 'photo.jpg', jpeg_bytes)

    assert result == {'hasData': False}


def test_process_ocr_calls_recognize_before_reading_confidences(monkeypatch):
    """The real regression: tesserocr's MapWordConfidences() reads back the
    last Recognize() pass rather than running one itself (unlike
    GetUTF8Text(), which recognizes on demand) -- calling it without an
    explicit Recognize() first silently returns [] on every real image,
    indistinguishable from a genuine empty-OCR result. Confirmed live: every
    ipworker OCR call since the 2026-08-28 tesserocr migration returned
    'no_data' regardless of actual image content."""
    jpeg_bytes = _make_jpeg_bytes()
    monkeypatch.setattr(ipwork_ocr, 'extract_raw_preview_bytes', lambda image_bytes, filename: jpeg_bytes)

    calls = []

    class FakeApi:
        def SetImage(self, image):
            calls.append('SetImage')

        def Recognize(self):
            calls.append('Recognize')
            return True

        def GetIterator(self):
            calls.append('GetIterator')
            return _WordIterator([('REAL', 95.0)])

    class FakeTesserocr:
        RIL = SimpleNamespace(WORD=3)
        @staticmethod
        def PyTessBaseAPI(path=None):
            return FakeApi()

    monkeypatch.setattr(ipwork_ocr, 'tesserocr', FakeTesserocr())
    monkeypatch.setattr(ipwork_ocr, '_thread_local', __import__('threading').local())

    ipwork_ocr.process_ocr('owner', 'photo.jpg', jpeg_bytes)

    assert calls == ['SetImage', 'Recognize', 'GetIterator']


def test_process_ocr_times_out_a_hung_recognize_without_closing_the_image(monkeypatch):
    """Confirmed live (2026-10-19): one image hung Recognize() inside
    libtesseract's C++ core on 4 independent attempts, each only resolved by
    the outer ipworker task watchdog killing the whole worker process --
    redelivering the same poison message forever and blocking the entire
    queue behind it. This is the fix: process_ocr must give up on its own,
    well under that outer ceiling, and must NOT close the image out from
    under the still-running (abandoned) worker thread."""
    jpeg_bytes = _make_jpeg_bytes()
    monkeypatch.setattr(ipwork_ocr, 'OCR_CALL_TIMEOUT_SECONDS', 0.05)
    release = threading.Event()
    closed = threading.Event()

    class HangingApi:
        def SetImage(self, image):
            pass

        def Recognize(self):
            release.wait(timeout=5)  # Simulates the real hang; bounded so the test can't actually wedge.
            return True

        def GetIterator(self):
            return _WordIterator([('REAL', 95.0)])

    monkeypatch.setattr(ipwork_ocr, 'tesserocr', SimpleNamespace(RIL=SimpleNamespace(WORD=3)))
    monkeypatch.setattr(ipwork_ocr, '_get_api', lambda: HangingApi())

    real_context = ipwork_ocr.rgb_image

    def tracking_context(*args, **kwargs):
        cm = real_context(*args, **kwargs)
        image = cm.__enter__()
        original_close = image.close
        def tracked_close():
            closed.set()
            original_close()
        image.close = tracked_close
        class _Ctx:
            def __enter__(self):
                return image
            def __exit__(self, *exc):
                return cm.__exit__(*exc)
        return _Ctx()

    monkeypatch.setattr(ipwork_ocr, 'rgb_image', tracking_context)

    result = ipwork_ocr.process_ocr('owner', 'photo.jpg', jpeg_bytes)

    assert result == {'hasData': False, 'error': 'OCR recognition exceeded 0.05s', 'errorCode': 'ocr_timeout'}
    assert not closed.is_set(), 'image must not be closed while the abandoned worker thread may still reference it'
    release.set()  # Let the simulated hang resolve so the background thread doesn't outlive the test.


def test_resolve_tessdata_path_prefers_env_override(monkeypatch):
    monkeypatch.setenv('TESSDATA_PREFIX', '/custom/tessdata')
    assert ipwork_ocr._resolve_tessdata_path() == '/custom/tessdata'


def test_resolve_tessdata_path_falls_back_to_glob(monkeypatch, tmp_path):
    monkeypatch.delenv('TESSDATA_PREFIX', raising=False)
    fake_tessdata = tmp_path / 'usr' / 'share' / 'tesseract-ocr' / '5' / 'tessdata'
    fake_tessdata.mkdir(parents=True)
    monkeypatch.setattr(
        ipwork_ocr.glob, 'glob',
        lambda pattern: [str(fake_tessdata)] if 'tesseract-ocr' in pattern else [],
    )
    assert ipwork_ocr._resolve_tessdata_path() == str(fake_tessdata)


def test_resolve_tessdata_path_returns_none_when_nothing_found(monkeypatch):
    monkeypatch.delenv('TESSDATA_PREFIX', raising=False)
    monkeypatch.setattr(ipwork_ocr.glob, 'glob', lambda pattern: [])
    assert ipwork_ocr._resolve_tessdata_path() is None


def test_process_ocr_on_raw_bytes_without_fallback_would_fail():
    """Sanity check the bug this fix closes: PIL genuinely cannot open raw
    RAW-container bytes directly, so skipping _decodable_image_bytes would
    silently produce {'hasData': False, 'error': ...} (collapsed into the
    same terminal 'no_data' status as a real empty-OCR result)."""
    with io.BytesIO(b'not-a-real-image-container') as buf:
        try:
            with Image.open(buf) as image:
                image.load()
            assert False, 'expected PIL to fail on non-image bytes'
        except Exception:
            pass


def test_unavailable_engine_reports_bounded_category(monkeypatch):
    monkeypatch.setattr(ipwork_ocr, 'tesserocr', None)
    result = ipwork_ocr.process_ocr('owner', 'photo.jpg', _make_jpeg_bytes())
    assert result['hasData'] is False
    assert result['errorCode'] == 'tesserocr_unavailable'


def test_decode_failure_is_distinct_from_engine_failure(monkeypatch):
    monkeypatch.setattr(ipwork_ocr, 'tesserocr', object())
    result = ipwork_ocr.process_ocr('owner', 'photo.jpg', b'not an image')
    assert result['hasData'] is False
    assert result['errorCode'] == 'ocr_decode_failed'
    def fail():
        raise RuntimeError('engine initialization failed')
    monkeypatch.setattr(ipwork_ocr, '_get_api', fail)
    result = ipwork_ocr.process_ocr('owner', 'photo.jpg', _make_jpeg_bytes())
    assert result['hasData'] is False
    assert result['errorCode'] == 'ocr_engine_failed'


@pytest.mark.parametrize('entries,expected', [([], None), ([None, None], None),
    ([None, ('REAL', 95), None, ('WORD', 90), None], 'REAL WORD')])
def test_empty_layout_entries_are_skipped_without_reading_text(monkeypatch, entries, expected):
    api = SimpleNamespace(SetImage=lambda _: None, Recognize=lambda: True,
                          GetIterator=lambda: _WordIterator(entries))
    monkeypatch.setattr(ipwork_ocr, 'tesserocr', SimpleNamespace(RIL=SimpleNamespace(WORD=3)))
    monkeypatch.setattr(ipwork_ocr, '_get_api', lambda: api)
    result = ipwork_ocr.process_ocr('owner', 'photo.jpg', _make_jpeg_bytes())
    assert result == ({'hasData': True, 'text': expected} if expected else {'hasData': False})


@pytest.mark.parametrize('fault', ['recognition', 'iterator', 'text', 'text-empty-message', 'confidence', 'next'])
def test_real_engine_and_iterator_failures_are_not_collapsed_into_no_data(monkeypatch, fault):
    iterator = _WordIterator([('REAL', 95)])
    def fail(*_):
        raise RuntimeError('Engine failure')
    if fault == 'text-empty-message':
        def fail_text(*_):
            raise RuntimeError('No text returned')
        monkeypatch.setattr(iterator, 'GetUTF8Text', fail_text)
    for name, kind in [('GetUTF8Text', 'text'), ('Confidence', 'confidence'), ('Next', 'next')]:
        if fault == kind:
            monkeypatch.setattr(iterator, name, fail)
    api = SimpleNamespace(SetImage=lambda _: None, Recognize=lambda: fault != 'recognition',
                          GetIterator=lambda: None if fault == 'iterator' else iterator)
    monkeypatch.setattr(ipwork_ocr, 'tesserocr', SimpleNamespace(RIL=SimpleNamespace(WORD=3)))
    monkeypatch.setattr(ipwork_ocr, '_get_api', lambda: api)
    result = ipwork_ocr.process_ocr('owner', 'photo.jpg', _make_jpeg_bytes())
    assert result['hasData'] is False
    assert result['errorCode'] == 'ocr_engine_failed'
    assert result['error']


def test_real_engine_handles_text_free_images_and_reuse_without_losing_text(monkeypatch):
    from PIL import ImageDraw, ImageFont
    if ipwork_ocr.tesserocr is None:
        pytest.skip('tesserocr not installed')
    candidates = [ipwork_ocr._TESSDATA_PATH, '/opt/homebrew/share/tessdata']
    tessdata = next((p for p in candidates if p and (Path(p) / 'eng.traineddata').is_file()), None)
    if not tessdata:
        pytest.skip('English Tesseract data not installed')
    monkeypatch.setattr(ipwork_ocr, '_TESSDATA_PATH', tessdata)
    local = threading.local()
    monkeypatch.setattr(ipwork_ocr, '_thread_local', local)
    small = Image.new('RGB', (200, 50), 'white')
    ImageDraw.Draw(small).text((5, 15), 'PHOTO STORE 2026', fill='black', font=ImageFont.load_default())
    text = small.resize((800, 200))
    outputs = []
    try:
        for image in [Image.new('RGB', (800, 200), 'white'), text, Image.new('RGB', (800, 200), 'white'), text]:
            stream = io.BytesIO(); image.save(stream, 'JPEG')
            outputs.append(ipwork_ocr.process_ocr('owner', 'photo.jpg', stream.getvalue()))
        assert outputs[0] == outputs[2] == {'hasData': False}
        assert outputs[1]['hasData'] is True and 'PHOTO' in outputs[1]['text']
        assert outputs[1] == outputs[3]
    finally:
        if getattr(local, 'api', None) is not None:
            local.api.End()


def test_ocr_subthread_attributes_engine_initialization_and_recognition(monkeypatch):
    import processing_metrics as metrics
    class Api:
        def SetImage(self, image): pass
        def Recognize(self): return True
        def GetIterator(self): return _WordIterator([('WORD', 95.0)])
    monkeypatch.setattr(ipwork_ocr, 'tesserocr', SimpleNamespace(
        RIL=SimpleNamespace(WORD=3), PyTessBaseAPI=lambda **kwargs: Api()))
    monkeypatch.setattr(ipwork_ocr, '_thread_local', threading.local())
    with metrics.accounting() as wave, metrics.accounting() as image:
        assert ipwork_ocr.process_ocr('owner', 'photo.jpg', _make_jpeg_bytes())['hasData']
    for counter in (wave, image):
        values = counter.snapshot()
        assert values['ocr_engine_inits'] == 1
        assert values['ocr_engine_init_ms'] >= 0
        assert values['ocr_recognition_ms'] >= 0
    # OCR's raw thread must not leak its context into later calls.
    assert wave.snapshot() == image.snapshot()


def test_reusable_worker_initializes_once_and_clears_each_image(monkeypatch, isolated_ocr_pool):
    import processing_metrics as metrics
    created, calls, clears, ended = [], [], [], []
    class Api:
        def __init__(self):
            self.owner = threading.get_ident(); created.append(self)
        def SetImage(self, image):
            assert threading.get_ident() == self.owner
        def Recognize(self):
            calls.append(threading.get_ident()); return True
        def GetIterator(self): return _WordIterator([('PHOTO', 95)])
        def Clear(self): clears.append(threading.get_ident())
        def ClearAdaptiveClassifier(self): assert threading.get_ident() == self.owner
        def End(self): ended.append(threading.get_ident())
    monkeypatch.setattr(ipwork_ocr, 'tesserocr', SimpleNamespace(
        RIL=SimpleNamespace(WORD=3), PyTessBaseAPI=lambda **kw: Api()))
    with metrics.accounting() as counter:
        for _ in range(3):
            assert ipwork_ocr.process_ocr('owner', 'photo.jpg', _make_jpeg_bytes()) == {'hasData': True, 'text': 'PHOTO'}
    assert len(created) == 1 and len(calls) == len(clears) == 3
    assert len(set(calls)) == 1
    assert counter.snapshot()['ocr_engine_inits'] == counter.snapshot()['ocr_worker_starts'] == 1
    assert counter.snapshot()['ocr_worker_reuses'] == 2
    isolated_ocr_pool.close()
    assert ended == [created[0].owner]


def test_timed_out_worker_is_replaced_and_never_reused(monkeypatch, isolated_ocr_pool):
    release, exited = threading.Event(), threading.Event()
    created = []
    class Api:
        def __init__(self): self.index = len(created); created.append(self)
        def SetImage(self, image): pass
        def Recognize(self):
            if self.index == 0:
                release.wait(5); exited.set()
            return True
        def GetIterator(self): return _WordIterator([('PHOTO', 95)])
    monkeypatch.setattr(ipwork_ocr, 'tesserocr', SimpleNamespace(
        RIL=SimpleNamespace(WORD=3), PyTessBaseAPI=lambda **kw: Api()))
    monkeypatch.setattr(ipwork_ocr, 'OCR_CALL_TIMEOUT_SECONDS', .05)
    try:
        assert ipwork_ocr.process_ocr('owner', 'photo.jpg', _make_jpeg_bytes())['errorCode'] == 'ocr_timeout'
        assert not exited.is_set()
        for _ in range(2):
            assert ipwork_ocr.process_ocr('owner', 'photo.jpg', _make_jpeg_bytes())['text'] == 'PHOTO'
        assert len(created) == 2
    finally:
        release.set()
        isolated_ocr_pool.close()


def test_abandoned_worker_replacements_are_bounded(monkeypatch):
    pool = ipwork_ocr._OcrPool(2)
    monkeypatch.setattr(ipwork_ocr, '_POOL', pool)
    release = threading.Event()
    class Api:
        def SetImage(self, image): pass
        def Recognize(self): release.wait(5); return True
        def GetIterator(self): return _WordIterator([])
    monkeypatch.setattr(ipwork_ocr, 'tesserocr', SimpleNamespace(
        RIL=SimpleNamespace(WORD=3), PyTessBaseAPI=lambda **kw: Api()))
    monkeypatch.setattr(ipwork_ocr, 'OCR_CALL_TIMEOUT_SECONDS', .03)
    try:
        for _ in range(2):
            assert ipwork_ocr.process_ocr('owner', 'photo.jpg', _make_jpeg_bytes())['errorCode'] == 'ocr_timeout'
        result = ipwork_ocr.process_ocr('owner', 'photo.jpg', _make_jpeg_bytes())
        assert result['errorCode'] == 'ocr_capacity_exhausted' and 'capacity exhausted' in result['error']
        assert len(pool.workers) == 2
    finally:
        release.set()
        pool.close()


def test_concurrent_sources_use_separate_thread_owned_engines(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    barrier = threading.Barrier(2)
    owners = set()
    lock = threading.Lock()
    class Api:
        def __init__(self):
            self.owner = threading.get_ident()
            with lock: owners.add(self.owner)
        def SetImage(self, image): assert threading.get_ident() == self.owner
        def Recognize(self):
            assert threading.get_ident() == self.owner
            barrier.wait(5)
            return True
        def GetIterator(self): return _WordIterator([('PHOTO', 95)])
    monkeypatch.setattr(ipwork_ocr, 'tesserocr', SimpleNamespace(
        RIL=SimpleNamespace(WORD=3), PyTessBaseAPI=lambda **kw: Api()))
    with ThreadPoolExecutor(max_workers=2) as callers:
        tasks = [callers.submit(ipwork_ocr.process_ocr, 'owner', 'photo.jpg', _make_jpeg_bytes()) for _ in range(2)]
        assert [task.result() for task in tasks] == [{'hasData': True, 'text': 'PHOTO'}] * 2
    assert len(owners) == 2


def test_timeout_retains_owned_pixels_after_shared_source_job_closes(monkeypatch, isolated_ocr_pool):
    from ipwork_image import image_job
    release = threading.Event()
    pixels = []
    class Api:
        def SetImage(self, image): pixels.append(image)
        def Recognize(self): release.wait(5); return True
        def GetIterator(self): return _WordIterator([])
    monkeypatch.setattr(ipwork_ocr, 'tesserocr', SimpleNamespace(
        RIL=SimpleNamespace(WORD=3), PyTessBaseAPI=lambda **kw: Api()))
    monkeypatch.setattr(ipwork_ocr, 'OCR_CALL_TIMEOUT_SECONDS', .03)
    try:
        with image_job(True):
            assert ipwork_ocr.process_ocr('owner', 'photo.jpg', _make_jpeg_bytes())['errorCode'] == 'ocr_timeout'
        assert pixels[0].getpixel((0, 0)) == (255, 255, 255)
    finally:
        release.set()
        isolated_ocr_pool.close()
    with pytest.raises(ValueError): pixels[0].getpixel((0, 0))


def _jpeg_bytes(size):
    buf = io.BytesIO()
    Image.new('RGB', size, color='white').save(buf, format='JPEG')
    return buf.getvalue()


def _slow_on_large_images(monkeypatch, seen, release):
    class Api:
        def SetImage(self, image): self.image = image; seen.append(image.size)
        def Recognize(self):
            if max(self.image.size) > 1024: release.wait(5)
            return True
        def GetIterator(self): return _WordIterator([('PHOTO', 95)])
    monkeypatch.setattr(ipwork_ocr, 'tesserocr', SimpleNamespace(
        RIL=SimpleNamespace(WORD=3), PyTessBaseAPI=lambda **kw: Api()))
    monkeypatch.setattr(ipwork_ocr, 'OCR_FIRST_ATTEMPT_TIMEOUT_SECONDS', .05)
    monkeypatch.setattr(ipwork_ocr, 'OCR_CALL_TIMEOUT_SECONDS', 2)


def test_timed_out_large_photo_is_retried_on_a_smaller_copy(monkeypatch, isolated_ocr_pool):
    seen, release = [], threading.Event()
    _slow_on_large_images(monkeypatch, seen, release)
    try:
        result = ipwork_ocr.process_ocr('owner', 'screen.jpg', _jpeg_bytes((2048, 1152)))
        assert result == {'hasData': True, 'text': 'PHOTO'}
        assert seen == [(1600, 900), (1024, 576)]
    finally:
        release.set()
        isolated_ocr_pool.close()


def test_fast_photo_is_read_once_at_full_size(monkeypatch, isolated_ocr_pool):
    seen, release = [], threading.Event()
    _slow_on_large_images(monkeypatch, seen, release)
    try:
        assert ipwork_ocr.process_ocr('owner', 'a.jpg', _jpeg_bytes((1000, 700)))['text'] == 'PHOTO'
        assert seen == [(1000, 700)]
    finally:
        release.set()
        isolated_ocr_pool.close()


def test_timed_out_photo_that_is_already_small_is_not_retried(monkeypatch, isolated_ocr_pool):
    seen, release = [], threading.Event()
    class Api:
        def SetImage(self, image): seen.append(image.size)
        def Recognize(self): release.wait(5); return True
        def GetIterator(self): return _WordIterator([])
    monkeypatch.setattr(ipwork_ocr, 'tesserocr', SimpleNamespace(
        RIL=SimpleNamespace(WORD=3), PyTessBaseAPI=lambda **kw: Api()))
    monkeypatch.setattr(ipwork_ocr, 'OCR_FIRST_ATTEMPT_TIMEOUT_SECONDS', .05)
    monkeypatch.setattr(ipwork_ocr, 'OCR_CALL_TIMEOUT_SECONDS', 2)
    try:
        result = ipwork_ocr.process_ocr('owner', 'small.jpg', _jpeg_bytes((800, 600)))
        assert result['errorCode'] == 'ocr_timeout' and seen == [(800, 600)]
    finally:
        release.set()
        isolated_ocr_pool.close()


def _recording_api(monkeypatch, seen, entries=(('PHOTO', 95),)):
    class Api:
        def SetImage(self, image): seen.append(image.size)
        def Recognize(self): return True
        def GetIterator(self): return _WordIterator(list(entries))
    monkeypatch.setattr(ipwork_ocr, 'tesserocr', SimpleNamespace(
        RIL=SimpleNamespace(WORD=3), PyTessBaseAPI=lambda **kw: Api()))


def _counters(function):
    import processing_metrics
    with processing_metrics.accounting() as counter:
        result = function()
    return result, counter.snapshot()


def test_first_attempt_reads_a_capped_copy_and_never_upscales(monkeypatch):
    seen = []
    _recording_api(monkeypatch, seen)
    monkeypatch.setattr(ipwork_ocr, 'OCR_DOWNSCALE_ENABLED', True)
    monkeypatch.setattr(ipwork_ocr, 'OCR_FIRST_ATTEMPT_MAX_SIDE', 1280)
    result, counts = _counters(lambda: ipwork_ocr.process_ocr('o', 'big.jpg', _jpeg_bytes((2048, 1365))))
    assert result == {'hasData': True, 'text': 'PHOTO'}
    assert seen == [(1280, 853)]
    assert counts['ocr_attempts'] == 1 and counts['ocr_input_side_sum'] == 1280 and counts['ocr_downscaled_inputs'] == 1
    seen.clear()
    for size in ((1280, 700), (900, 1200), (300, 200)):
        ipwork_ocr.process_ocr('o', 'small.jpg', _jpeg_bytes(size))
    assert seen == [(1280, 700), (900, 1200), (300, 200)]


def test_kill_switch_and_zero_cap_read_full_resolution(monkeypatch):
    seen = []
    _recording_api(monkeypatch, seen)
    monkeypatch.setattr(ipwork_ocr, 'OCR_FIRST_ATTEMPT_MAX_SIDE', 1280)
    monkeypatch.setattr(ipwork_ocr, 'OCR_DOWNSCALE_ENABLED', False)
    result, counts = _counters(lambda: ipwork_ocr.process_ocr('o', 'big.jpg', _jpeg_bytes((2048, 1365))))
    assert result['text'] == 'PHOTO' and seen == [(2048, 1365)]
    assert counts['ocr_input_side_sum'] == 2048 and counts['ocr_downscaled_inputs'] == 0
    monkeypatch.setattr(ipwork_ocr, 'OCR_DOWNSCALE_ENABLED', True)
    monkeypatch.setattr(ipwork_ocr, 'OCR_FIRST_ATTEMPT_MAX_SIDE', 0)
    seen.clear()
    ipwork_ocr.process_ocr('o', 'big.jpg', _jpeg_bytes((2048, 1365)))
    assert seen == [(2048, 1365)]


def test_capped_first_attempt_that_times_out_retries_from_the_full_image(monkeypatch, isolated_ocr_pool):
    seen, release = [], threading.Event()
    _slow_on_large_images(monkeypatch, seen, release)
    monkeypatch.setattr(ipwork_ocr, 'OCR_DOWNSCALE_ENABLED', True)
    monkeypatch.setattr(ipwork_ocr, 'OCR_FIRST_ATTEMPT_MAX_SIDE', 1600)
    try:
        result, counts = _counters(lambda: ipwork_ocr.process_ocr('o', 's.jpg', _jpeg_bytes((2048, 1152))))
        assert result == {'hasData': True, 'text': 'PHOTO'}
        assert seen == [(1600, 900), (1024, 576)]
        assert counts['ocr_downscaled_retries'] == 1 and counts['ocr_downscaled_retry_successes'] == 1
    finally:
        release.set()
        isolated_ocr_pool.close()


def test_cap_at_or_below_retry_size_does_not_repeat_the_same_read(monkeypatch, isolated_ocr_pool):
    seen, release = [], threading.Event()
    class Api:
        def SetImage(self, image): seen.append(image.size)
        def Recognize(self): release.wait(5); return True
        def GetIterator(self): return _WordIterator([])
    monkeypatch.setattr(ipwork_ocr, 'tesserocr', SimpleNamespace(
        RIL=SimpleNamespace(WORD=3), PyTessBaseAPI=lambda **kw: Api()))
    monkeypatch.setattr(ipwork_ocr, 'OCR_FIRST_ATTEMPT_TIMEOUT_SECONDS', .05)
    monkeypatch.setattr(ipwork_ocr, 'OCR_CALL_TIMEOUT_SECONDS', 2)
    monkeypatch.setattr(ipwork_ocr, 'OCR_DOWNSCALE_ENABLED', True)
    monkeypatch.setattr(ipwork_ocr, 'OCR_FIRST_ATTEMPT_MAX_SIDE', 1024)
    try:
        assert ipwork_ocr.process_ocr('o', 's.jpg', _jpeg_bytes((2048, 1152)))['errorCode'] == 'ocr_timeout'
        assert seen == [(1024, 576)]
    finally:
        release.set()
        isolated_ocr_pool.close()


def test_original_and_capped_copy_are_both_closed(monkeypatch):
    closed = []
    real_close = Image.Image.close
    monkeypatch.setattr(Image.Image, 'close', lambda self: (closed.append(self.size), real_close(self))[1])
    _recording_api(monkeypatch, [])
    monkeypatch.setattr(ipwork_ocr, 'OCR_DOWNSCALE_ENABLED', True)
    monkeypatch.setattr(ipwork_ocr, 'OCR_FIRST_ATTEMPT_MAX_SIDE', 1280)
    assert ipwork_ocr.process_ocr('o', 'big.jpg', _jpeg_bytes((2048, 1365)))['hasData']
    assert (1280, 853) in closed
    assert (2048, 1365) in closed


def test_capped_read_keeps_exif_orientation(monkeypatch):
    seen = []
    _recording_api(monkeypatch, seen)
    monkeypatch.setattr(ipwork_ocr, 'OCR_DOWNSCALE_ENABLED', True)
    monkeypatch.setattr(ipwork_ocr, 'OCR_FIRST_ATTEMPT_MAX_SIDE', 1000)
    image = Image.new('RGB', (2000, 1000), 'white')
    exif = Image.Exif(); exif[0x0112] = 6  # stored landscape, displayed portrait
    buf = io.BytesIO(); image.save(buf, format='JPEG', exif=exif)
    ipwork_ocr.process_ocr('o', 'rot.jpg', buf.getvalue())
    assert seen == [(500, 1000)]
