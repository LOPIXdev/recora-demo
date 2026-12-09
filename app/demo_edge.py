"""Public-ingress helpers: base path, trusted-proxy authentication and prefix-aware pages.

The browser origin (scheme, host, port) and the application base path are separate
settings. The reverse proxy strips the base path before forwarding, so backend routes
stay rooted at ``/``. Only the HTML a visitor receives and the frontend URL helper know
the public prefix.
"""

from hashlib import sha256
import hmac
import ipaddress
import re
from urllib.parse import urlsplit

PROXY_HEADER = b"x-recora-proxy-secret"
CLIENT_HEADER = b"x-recora-client-ip"
SEGMENT = re.compile(r"[A-Za-z0-9_~-][A-Za-z0-9._~-]{0,63}")
SECRET = re.compile(r"[\x21-\x7e]{32,256}")
BASE_META = '<meta name="recora-base" content="">'
ROOT_LINK = re.compile(r'(\b(?:href|src)=")/(?!/)')


def normalize_base_path(value: str | None) -> str:
    """Return ``""`` for the site root, otherwise ``/segment[/segment...]`` without a trailing slash."""
    value = (value or "").strip()
    if value in {"", "/"}:
        return ""
    trimmed = value.rstrip("/")
    segments = trimmed.split("/")
    if (not trimmed or segments[0] or len(trimmed) > 128
            or not all(SEGMENT.fullmatch(segment) for segment in segments[1:])):
        raise ValueError("RECORA_DEMO_BASE_PATH must be empty or a slash-separated path such as /live/recora-demo.")
    return trimmed


def normalize_origin(value: str | None) -> str | None:
    """A browser origin has a scheme, host and optional port. It never has a path."""
    value = (value or "").strip()
    if not value:
        return None
    parts = urlsplit(value)
    if (parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None
            or parts.path or parts.query or parts.fragment or value.endswith("/")):
        raise ValueError("RECORA_DEMO_ORIGIN must be a bare origin such as https://example.com "
                         "(put the path prefix in RECORA_DEMO_BASE_PATH).")
    return value.lower()


def validate_proxy_secret(value: str | None) -> str | None:
    if value is None or value == "":
        return None
    if not SECRET.fullmatch(value):
        raise ValueError("RECORA_DEMO_PROXY_SECRET must be 32-256 printable ASCII characters without spaces.")
    return value


def secret_digest(secret: str | None) -> bytes | None:
    return sha256(secret.encode("ascii")).digest() if secret else None


def proxy_authorized(headers, digest: bytes) -> bool:
    """Exactly one credential header, compared in constant time over equal-length digests."""
    presented = [value for name, value in headers if name.lower() == PROXY_HEADER]
    return len(presented) == 1 and hmac.compare_digest(sha256(presented[0]).digest(), digest)


def forwarded_client(headers) -> str | None:
    """The proxy-supplied client address. Call only after ``proxy_authorized`` succeeded."""
    values = [value for name, value in headers if name.lower() == CLIENT_HEADER]
    if len(values) != 1:
        return None
    try:
        return str(ipaddress.ip_address(values[0].decode("ascii").strip()))
    except (UnicodeDecodeError, ValueError):
        return None


def render_page(html: str, base: str) -> str:
    """Prefix root-relative page references and publish the base path to the page scripts."""
    if BASE_META not in html:
        raise RuntimeError("Page is missing the recora-base marker.")
    html = html.replace(BASE_META, f'<meta name="recora-base" content="{base}">')
    return ROOT_LINK.sub(lambda match: match.group(1) + base + "/", html)


def public_location(value: str, base: str) -> str:
    """Keep redirects under the public prefix and never expose the backend host."""
    parts = urlsplit(value)
    path = parts.path if parts.path.startswith("/") else "/" + parts.path
    return base + path + ("?" + parts.query if parts.query else "")
