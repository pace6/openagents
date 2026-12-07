"""UrlSplitter for Files publications: a URL's parts, as the standard library reads them."""

from urllib.parse import urlsplit

from app.business.file_publications import UrlParts


def split_url(url: str) -> UrlParts:
    """Raises ValueError when `url` is not a valid URL (urlsplit refuses it, or its port is bad)."""
    parts = urlsplit(url)
    parts.port
    return UrlParts(parts.scheme, (parts.hostname or "").lower(), bool(parts.username or parts.password))
