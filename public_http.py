"""Bounded HTTP downloads for untrusted feed, article and image URLs.

Resolve and validate every destination at connection time, then connect to the
validated address directly. HTTPS still uses the original hostname for TLS.
Redirects are revalidated and never receive caller credentials or cookies.
"""
import http.client
import ipaddress
import socket
from urllib.parse import urljoin, urlsplit

import requests


class UnsafeURL(requests.RequestException):
    pass


def _public_socket(address, timeout=10, source_address=None):
    host, port = address
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not addresses:
        raise UnsafeURL("Destination has no addresses")
    for _, _, _, _, sockaddr in addresses:
        ip = ipaddress.ip_address(sockaddr[0])
        if (not ip.is_global or ip.is_multicast or getattr(ip, "ipv4_mapped", None)
                or getattr(ip, "sixtofour", None) or getattr(ip, "teredo", None)):
            raise UnsafeURL("Non-public destinations are not allowed")
    last_error = None
    for family, socktype, proto, _, sockaddr in addresses:
        sock = socket.socket(family, socktype, proto)
        try:
            sock.settimeout(timeout)
            sock.connect(sockaddr)
            return sock
        except OSError as exc:
            last_error = exc
            sock.close()
    raise last_error


def safe_get(url, *, headers=None, timeout=10, allow_redirects=True,
             stream=False, params=None, max_bytes=12 * 1024 * 1024):
    """Return a requests-compatible response; no proxy, cookies or decompression."""
    if params:
        url = requests.Request("GET", url, params=params).prepare().url
    clean_headers = {k: v for k, v in (headers or {}).items()
                     if k.lower() in {"user-agent", "accept", "accept-language"}}
    clean_headers["Accept-Encoding"] = "identity"
    for hop in range(6):
        try:
            if not isinstance(url, str) or any(ord(c) < 32 for c in url):
                raise UnsafeURL("Invalid URL")
            parsed = urlsplit(url)
            if (parsed.scheme not in ("http", "https") or not parsed.hostname
                    or parsed.username is not None or parsed.password is not None):
                raise UnsafeURL("Only public HTTP(S) URLs without credentials are allowed")
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
            if port not in (80, 443):
                raise UnsafeURL("Only standard web ports are allowed")
            cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
            conn = cls(parsed.hostname, port=port, timeout=timeout)
            conn._create_connection = _public_socket
            try:
                path = parsed.path or "/"
                if parsed.query:
                    path += "?" + parsed.query
                conn.request("GET", path, headers=clean_headers)
                raw = conn.getresponse()
                if raw.status in (301, 302, 303, 307, 308) and allow_redirects:
                    location = raw.getheader("Location")
                    if not location:
                        raise UnsafeURL("Redirect has no destination")
                    url = urljoin(url, location)
                    continue
                if raw.getheader("Content-Encoding", "identity").lower() != "identity":
                    raise UnsafeURL("Compressed responses are not accepted")
                length = raw.getheader("Content-Length")
                if length and int(length) > max_bytes:
                    raise UnsafeURL("Response exceeds download limit")
                content = raw.read(max_bytes + 1)
                if len(content) > max_bytes:
                    raise UnsafeURL("Response exceeds download limit")
                response = requests.Response()
                response.status_code = raw.status
                response.reason = raw.reason
                response.headers = requests.structures.CaseInsensitiveDict(raw.getheaders())
                response._content = content
                response.url = url
                response.encoding = requests.utils.get_encoding_from_headers(response.headers)
                return response
            finally:
                conn.close()
        except UnsafeURL:
            raise
        except (OSError, ValueError, http.client.HTTPException) as exc:
            raise requests.RequestException("Public HTTP download failed") from exc
    raise UnsafeURL("Too many redirects")
