"""Block fetches of private, local, and cloud-metadata addresses."""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlparse

from fastapi import HTTPException

_BLOCKED_HOSTS = {
    "localhost",
    "metadata",
    "metadata.google.internal",
    "metadata.google",
}


def _is_blocked_ip(value: str) -> bool:
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return False
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def assert_public_http_url(url: str) -> str:
    """Return the URL when it is a public http(s) address. Otherwise raise 400."""
    parsed = urlparse((url or "").strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise HTTPException(status_code=400, detail="Only public http(s) URLs can be read")
    host = parsed.hostname.lower().rstrip(".")
    if host in _BLOCKED_HOSTS or host.endswith(".local") or host.endswith(".internal"):
        raise HTTPException(status_code=400, detail="That address cannot be read")
    if _is_blocked_ip(host):
        raise HTTPException(status_code=400, detail="That address cannot be read")
    try:
        port = parsed.port
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid URL port") from exc
    if port not in {None, 80, 443}:
        raise HTTPException(status_code=400, detail="Only ports 80 and 443 can be read")
    try:
        addresses = socket.getaddrinfo(host, port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror as exc:
        raise HTTPException(status_code=400, detail="That address could not be resolved") from exc
    for entry in addresses:
        ip = entry[4][0]
        if _is_blocked_ip(ip):
            raise HTTPException(status_code=400, detail="That address cannot be read")
    return parsed.geturl()
