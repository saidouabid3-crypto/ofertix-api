"""Verified ProDirect Spain offer URLs and images."""

import re
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

_IMG = re.compile(r"/s/files/1/0781/2900/4760/files/[A-Za-z0-9._%~-]+\.(?:png|jpe?g|webp)", re.IGNORECASE)
_PATH = re.compile(r"/products/[A-Za-z0-9-]+")
def _direct_link(value: Any) -> str | None:
    try:
        track = urlsplit(str(value or "").strip())
        if track.scheme != "https" or track.netloc != "prodirectsportes.pxf.io":
            return None
        values = parse_qs(track.query).get("u", [])
        if len(values) != 1:
            return None
        return _validated_direct_link(values[0])
    except ValueError:
        return None


def _validated_direct_link(value: Any) -> str | None:
    try:
        target = urlsplit(str(value or "").strip())
        q = parse_qs(target.query).get("variant", [])
        if (target.scheme != "https" or target.netloc != "www.prodirectsport.es"
            or not _PATH.fullmatch(target.path) or len(q) != 1
            or not re.fullmatch(r"[0-9]{8,18}", q[0])):
            return None
        return urlunsplit(("https", target.netloc, target.path, urlencode({"variant": q[0]}), ""))
    except ValueError:
        return None


def _photo(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        img = urlsplit(value.strip())
        if img.scheme == "https" and img.netloc == "cdn.shopify.com" and _IMG.fullmatch(img.path):
            q = parse_qs(img.query).get("v", [])
            timestamp = urlencode({"v": q[0]}) if len(q) == 1 and q[0].isdigit() else ""
            return urlunsplit(("https", img.netloc, img.path, timestamp, ""))
    except ValueError:
        pass
    return None


