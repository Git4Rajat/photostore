import os
import threading
from typing import Dict

try:
    import reverse_geocoder as _offline_geocoder
except Exception:
    _offline_geocoder = None

try:
    import pycountry
except Exception:
    pycountry = None

# GeoNames/reverse_geocoder emit a couple of user-assigned country codes that
# aren't in the official ISO 3166-1 list pycountry ships, so they'd otherwise
# resolve to ''.
_COUNTRY_CODE_OVERRIDES = {
    'XK': 'Kosovo',
}

# reverse_geocoder's own RGeocoder is a bare check-then-set singleton (not
# thread-safe): two gunicorn threads racing to build the K-D tree on first
# use would both do the ~1s build redundantly. This lock makes that build
# happen exactly once regardless of whether prewarm_offline_geocoder() was
# called ahead of time or a request just happens to be first.
_offline_geocoder_lock = threading.Lock()
_offline_geocoder_ready = False


def _country_name(country_code: str) -> str:
    code = (country_code or '').strip().upper()
    if not code:
        return ''
    if code in _COUNTRY_CODE_OVERRIDES:
        return _COUNTRY_CODE_OVERRIDES[code]
    if pycountry is not None:
        country = pycountry.countries.get(alpha_2=code)
        if country is not None:
            return country.name
    return code


def prewarm_offline_geocoder() -> None:
    """Builds the offline city K-D tree once, up front. Cheap (~1s) but
    avoids every request/ipwork thread racing to build it concurrently on
    first use, and removes first-call latency from the request path. Safe to
    call from multiple threads/processes and multiple times (idempotent)."""
    global _offline_geocoder_ready
    if _offline_geocoder is None or _offline_geocoder_ready:
        return
    with _offline_geocoder_lock:
        if _offline_geocoder_ready:
            return
        _offline_geocoder.search((0.0, 0.0), mode=1, verbose=False)
        _offline_geocoder_ready = True


def _reverse_geocode_offline(latitude: str, longitude: str) -> Dict[str, str]:
    if _offline_geocoder is None:
        return {}
    try:
        lat = float(latitude)
        lon = float(longitude)
    except (TypeError, ValueError):
        return {}
    prewarm_offline_geocoder()
    try:
        result = _offline_geocoder.search((lat, lon), mode=1, verbose=False)[0]
    except Exception:
        return {}

    city = result.get('name') or result.get('admin2') or result.get('admin1') or ''
    admin1 = result.get('admin1') or ''
    country = _country_name(result.get('cc', ''))
    address_bits = [city, admin1, country]
    return {
        'address': ', '.join(dict.fromkeys(bit for bit in address_bits if bit)),
        'city': city,
        # Previously computed only as a city fallback (when name/admin2 are
        # missing) and folded into the address string, then discarded as its
        # own field -- so a query like "california" or "provence" could never
        # match a photo whose city/country fields don't happen to repeat the
        # region name, even though this exact value was already sitting in
        # `result` on every call.
        'region': admin1 if admin1 != city else '',
        'country': country,
    }


def reverse_geocode(latitude: str, longitude: str) -> Dict[str, str]:
    """A place for these coordinates ({address, city, region, country}, or {}),
    with city/region in local spelling: the offline GeoNames data is ASCII-
    only ("Malmoe"), which is not a name anyone wants to see."""
    import place_names
    place = _reverse_geocode_raw(latitude, longitude)
    return place_names.localize_place(place) if place else place


def _reverse_geocode_raw(latitude: str, longitude: str) -> Dict[str, str]:
    # Always offline: a local K-D tree over a GeoNames city database, no network
    # call. Coordinates never leave the deployment, so there is no online
    # geocoder (Nominatim, Photon) to opt into. City/country-level precision is
    # all any current feature depends on (smart albums, search, the photo info
    # panel all prefer city/country over a full street address).
    # GEOCODER_MODE=off|disabled|none turns place lookup off entirely.
    mode = os.getenv('GEOCODER_MODE', 'offline').lower().strip()
    if mode in ('disabled', 'off', 'none'):
        return {}
    return _reverse_geocode_offline(latitude, longitude)
