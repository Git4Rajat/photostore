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
