"""Copy only the first samples and MP4 index to a seekable file for FFmpeg."""
from contextlib import closing
import json
import sys

from app.storage import LocalFileStore, StoredSizeMismatch, get_file_store

MEDIA = 2 * 1024 * 1024
INDEX = 16 * 1024 * 1024


def write_sample(store, key, size, out):
    def stream(at, length):
        with closing(store.open_stream(key, (at, at + length - 1), size)) as body:
            while length:
                data = body.read(min(length, 128 * 1024))
                if not data:
                    raise StoredSizeMismatch(key)
                yield data
                length -= len(data)

    head = b"".join(stream(0, min(MEDIA, size)))
    def span(at, length):
        prefix = memoryview(head)[at:at + length]
        if prefix:
            yield prefix
        if length > len(prefix):
            yield from stream(at + len(prefix), length - len(prefix))

    if len(head) == size or head[4:8] not in (b"ftyp", b"moov", b"free", b"wide", b"mdat"):
        out.write(head)
        return True
    at = 0
    movie = media = None
    for _ in range(32):
        if at + 8 > size:
            break
        header = b"".join(span(at, min(16, size - at)))
        n = int.from_bytes(header[:4], "big")
        wide = n == 1
        n = int.from_bytes(header[8:16], "big") if wide else n or size - at
        if n < (16 if wide else 8) or n > size - at:
            return False
        if header[4:8] == b"moov" and movie is None:
            movie = at, n
        if header[4:8] == b"mdat" and media is None:
            media = at, n, wide
        if movie and media:
            break
        at += n
    if not movie or not media:
        out.write(head)
        return True
    moov_at, moov_size = movie
    data_at, data_size, wide = media
    if moov_size > INDEX or data_at > INDEX:
        return False
    kept = min(data_size, MEDIA)
    out.writelines(span(0, data_at + kept))
    if moov_at > data_at:
        # Append the index after the shortened mdat. First sample offsets stay valid.
        out.writelines(span(moov_at, moov_size))
        field, width = (data_at + 8, 8) if wide else (data_at, 4)
        out.seek(field)
        out.write(kept.to_bytes(width, "big"))
    return True


class SignedObject:
    """Read ranges of one pre-authorized object. Never follow redirects."""
    def __init__(self, url, fallback):
        from http.client import HTTPConnection, HTTPSConnection
        from urllib.parse import urlsplit
        import os
        import ssl
        u = urlsplit(url)
        if u.scheme == "https":
            self.conn = HTTPSConnection(u.hostname, u.port, context=ssl.create_default_context(cafile=os.getenv("AWS_CA_BUNDLE") or None))
        elif u.scheme == "http":
            self.conn = HTTPConnection(u.hostname, u.port)
        else:
            raise ValueError("unsupported storage scheme")
        self.target = u.path + "?" + u.query
        self.fallback = fallback

    def open_stream(self, key, span, size):
        start, end = span
        self.conn.request("GET", self.target, headers={"Range": f"bytes={start}-{end}"})
        resp = self.conn.getresponse()
        if resp.status == 206 and resp.getheader("Content-Range") == f"bytes {start}-{end}/{size}":
            return resp
        resp.close()
        self.conn.close()
        if resp.status == 404 and self.fallback is not None:
            return self.fallback.open_stream(key, span, size)
        raise OSError("object storage did not serve the requested range")


if __name__ == "__main__":
    root, key, size, url = json.load(sys.stdin)
    local = LocalFileStore(root) if root is not None else None
    store = SignedObject(url, local) if url else local or get_file_store()
    sys.exit(0 if write_sample(store, key, size, sys.stdout.buffer) else 3)
