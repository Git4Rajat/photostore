import cloudflare_proxy as cp


def test_visitor_taken_from_header_when_peer_is_cloudflare():
    assert cp.client_ip_from_cloudflare('172.69.10.1', '203.0.113.9') == '203.0.113.9'
    assert cp.client_ip_from_cloudflare('2606:4700::1', '2001:db8::5') == '2001:db8::5'


def test_header_ignored_when_peer_is_not_cloudflare():
    assert cp.client_ip_from_cloudflare('198.51.100.7', '203.0.113.9') is None
    assert cp.client_ip_from_cloudflare('', '203.0.113.9') is None


def test_bad_or_missing_header_is_ignored():
    assert cp.client_ip_from_cloudflare('172.69.10.1', 'not-an-ip') is None
    assert cp.client_ip_from_cloudflare('172.69.10.1', None) is None


def test_middleware_rewrites_remote_addr_only_for_cloudflare_peers():
    seen = []
    app = cp.CloudflareClientIP(lambda environ, sr: seen.append(environ['REMOTE_ADDR']) or [])
    app({'REMOTE_ADDR': '172.69.10.1', 'HTTP_CF_CONNECTING_IP': '203.0.113.9'}, None)
    app({'REMOTE_ADDR': '198.51.100.7', 'HTTP_CF_CONNECTING_IP': '203.0.113.9'}, None)
    assert seen == ['203.0.113.9', '198.51.100.7']


def _call(app, path='/api/x', header=None):
    environ = {'PATH_INFO': path}
    if header is not None:
        environ['HTTP_X_ORIGIN_AUTH'] = header
    status = []
    body = app(environ, lambda s, h: status.append(s))
    return status[0] if status else None, body


def test_origin_gate_blocks_requests_without_the_secret():
    ok = lambda environ, sr: sr('200 OK', []) or [b'ok']
    gate = cp.OriginSecretGate(ok, 's3cret')
    assert _call(gate)[0] == '403 Forbidden'
    assert _call(gate, header='wrong')[0] == '403 Forbidden'
    assert _call(gate, header='s3cret')[0] == '200 OK'


def test_origin_gate_leaves_health_open_and_is_off_without_a_secret():
    ok = lambda environ, sr: sr('200 OK', []) or [b'ok']
    assert _call(cp.OriginSecretGate(ok, 's3cret'), path='/health')[0] == '200 OK'
    assert _call(cp.OriginSecretGate(ok, ''), path='/api/x')[0] == '200 OK'


def test_origin_auth_headers():
    assert cp.origin_auth_headers('abc') == {'X-Origin-Auth': 'abc'}
    assert cp.origin_auth_headers('') == {}
