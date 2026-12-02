"""Recover the real client address when requests arrive through Cloudflare.

ProxyFix trusts the single Container Apps ingress hop, so behind Cloudflare
REMOTE_ADDR becomes a Cloudflare edge address and every visitor of that edge
shares one login throttle and one anonymous rate limit. Cloudflare reports the
visitor in CF-Connecting-IP; the header is honoured only when the peer really
is a Cloudflare address, so a client reaching the app directly cannot forge it.
"""
import ipaddress

# https://www.cloudflare.com/ips/ (change rarely; refresh from that page).
CLOUDFLARE_NETWORKS = tuple(ipaddress.ip_network(n) for n in (
    '173.245.48.0/20', '103.21.244.0/22', '103.22.200.0/22', '103.31.4.0/22',
    '141.101.64.0/18', '108.162.192.0/18', '190.93.240.0/20', '188.114.96.0/20',
    '197.234.240.0/22', '198.41.128.0/17', '162.158.0.0/15', '104.16.0.0/13',
    '104.24.0.0/14', '172.64.0.0/13', '131.0.72.0/22',
    '2400:cb00::/32', '2606:4700::/32', '2803:f800::/32', '2405:b500::/32',
    '2405:8100::/32', '2a06:98c0::/29', '2c0f:f248::/32',
))


def _parse(value):
    try:
        return ipaddress.ip_address((value or '').strip())
    except ValueError:
        return None


def client_ip_from_cloudflare(remote_addr, cf_connecting_ip):
    """Return the visitor address, or None when the request is not a trusted Cloudflare one."""
    peer = _parse(remote_addr)
    if peer is None or not any(peer in net for net in CLOUDFLARE_NETWORKS):
        return None
    visitor = _parse(cf_connecting_ip)
    return str(visitor) if visitor is not None else None


class CloudflareClientIP:
    """WSGI middleware; install after ProxyFix so REMOTE_ADDR is the edge address."""

    def __init__(self, wsgi_app):
        self.wsgi_app = wsgi_app

    def __call__(self, environ, start_response):
        visitor = client_ip_from_cloudflare(environ.get('REMOTE_ADDR'), environ.get('HTTP_CF_CONNECTING_IP'))
        if visitor:
            environ['REMOTE_ADDR'] = visitor
        return self.wsgi_app(environ, start_response)
