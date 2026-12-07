"""A direct file URL downloaded for an upload: the preparation step before any write."""

from urllib.parse import urlparse

import httpx

from app.business.files import FileRejected, too_large_message
from app.config import config
from app.net_security import OUTBOUND_USER_AGENT, UnsafeURLError, safe_fetch

DOWNLOAD_TIMEOUT_SECONDS = 30.0


async def fetch_url(url: str) -> tuple:
    """Download a direct file URL: (bytes, content type, the name its path gives).

    SSRF-safe streamed download: validates the URL (and every redirect hop)
    against internal/metadata addresses and caps the body at the upload limit
    while reading. A web page is refused: saving it as a "file" would just
    produce a broken attachment.
    """
    try:
        result = await safe_fetch(
            url,
            max_bytes=config.MAX_FILE_SIZE,
            timeout=DOWNLOAD_TIMEOUT_SECONDS,
            headers={"User-Agent": OUTBOUND_USER_AGENT},
            truncate=False,  # a file download must be complete, not truncated
        )
    except UnsafeURLError as e:
        if e.code == "RESPONSE_TOO_LARGE":
            raise FileRejected("invalid", too_large_message(config.MAX_FILE_SIZE), {"error_code": e.code})
        raise FileRejected("invalid", str(e), {"error_code": e.code})
    except httpx.HTTPError as e:
        raise FileRejected("invalid", f"Download failed: {e}", {"error_code": "DOWNLOAD_FAILED"})

    if result.status_code >= 400:
        raise FileRejected("invalid", f"Download failed with HTTP {result.status_code}",
                           {"error_code": "DOWNLOAD_FAILED", "status": result.status_code})
    content_type = result.content_type or "application/octet-stream"
    if content_type.startswith("text/html"):
        raise FileRejected("invalid", "URL returned a web page, not a downloadable file",
                           {"error_code": "NOT_A_FILE", "hint": "Use the page's direct image/file URL."})
    return result.content, content_type, urlparse(url).path.rsplit("/", 1)[-1] or "download"


class UrlFileDownloads:
    async def fetch(self, url):
        # Looked up on each call, so a test can stand in for the download.
        return await fetch_url(url)
