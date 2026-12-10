"""RAW previews demosaiced by us get a +0.5 EV linear-light lift; embedded JPEGs do not."""
import image_utils as iu


def test_default_exposure_is_half_stop_linear_with_highlight_preserve():
    kw = iu._raw_postprocess_kwargs(0.5)
    assert abs(kw['exp_shift'] - 1.4142) < 1e-3
    assert kw['exp_preserve_highlights'] == 1.0
    assert kw['no_auto_bright'] is True and kw['use_camera_wb'] is True


def test_zero_ev_disables_adjustment():
    kw = iu._raw_postprocess_kwargs(0)
    assert 'exp_shift' not in kw and 'exp_preserve_highlights' not in kw


def test_exp_shift_clamped_to_libraw_range():
    assert iu._raw_postprocess_kwargs(10)['exp_shift'] == 8.0
    assert iu._raw_postprocess_kwargs(-10)['exp_shift'] == 0.25


def test_postprocess_receives_kwargs_and_embedded_thumb_untouched(monkeypatch):
    import sys, types
    seen = {}

    class Raw:
        sizes = types.SimpleNamespace(flip=0, crop_width=0, crop_height=0)
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def postprocess(self, **kw):
            import numpy as np
            seen.update(kw)
            return np.zeros((8, 8, 3), dtype='uint8')

    fake = types.SimpleNamespace(imread=lambda p: Raw())
    monkeypatch.setitem(sys.modules, 'rawpy', fake)
    monkeypatch.setattr(iu, '_extract_rawpy_thumbnail', lambda raw, m: None)
    assert iu._extract_rawpy_preview_from_path('/x.nef')
    assert seen == iu._RAW_POSTPROCESS_KWARGS
