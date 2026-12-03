"""Read the first video samples and their index, without downloading the whole movie."""
import base64
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections import OrderedDict
from contextlib import closing
from threading import Lock

from botocore.exceptions import BotoCoreError, ClientError

from app import cache
from app.storage import StoredSizeMismatch

MEDIA = 2 * 1024 * 1024
INDEX = 16 * 1024 * 1024
_lock = Lock()
_active = set()
_misses = OrderedDict()


def _sample(store, key, size):
    def read(at, length):
        if not length:
            return b""
        with closing(store.open_stream(key, (at, at + length - 1), size)) as body:
            data = body.read(length)
        if len(data) != length:
            raise StoredSizeMismatch(key)
        return data

    head = read(0, min(MEDIA, size))
    if len(head) == size or head[4:8] not in (b"ftyp", b"moov", b"free", b"wide", b"mdat"):
        return head

    def span(at, length):
        prefix = head[at:at + length]
        return prefix + read(at + len(prefix), length - len(prefix))

    # ISO BMFF box lengths let us skip the movie payload even for a trailing moov.
    at = 0
    movie = media = None
    for _ in range(32):
        if at + 8 > size:
            break
        header = span(at, min(16, size - at))
        n = int.from_bytes(header[:4], "big")
        wide = n == 1
        n = int.from_bytes(header[8:16], "big") if wide else n or size - at
        if n < (16 if wide else 8) or n > size - at:
            return b""
        if header[4:8] == b"moov" and movie is None:
            movie = at, n
        if header[4:8] == b"mdat" and media is None:
            media = at, n, wide
        if movie and media:
            break
        at += n
    if not movie or not media:
        return head
    moov_at, moov_size = movie
    data_at, data_size, wide = media
    if moov_size > INDEX or data_at > INDEX:
        return b""
    kept = min(data_size, MEDIA)
    prefix = span(0, data_at + kept)
    if moov_at < data_at:
        return prefix
    # Keep the offsets of the first samples unchanged. Put the complete index
    # just after the shortened mdat so the decoder can seek back to those samples.
    field, width = (data_at + 8, 8) if wide else (data_at, 4)
    return prefix[:field] + kept.to_bytes(width, "big") + prefix[field + width:] + span(moov_at, moov_size)


def _decode(sample):
    exe = shutil.which("ffmpeg")
    if not exe:
        raise FileNotFoundError("ffmpeg")
    argv = [exe, "-v", "error", "-nostdin", "-max_alloc", "67108864",
            "-protocol_whitelist", "fd", "-format_whitelist", "mov,matroska,webm,avi",
            "-codec_whitelist", "h264,hevc,vp8,vp9,av1,mpeg4", "-threads", "1",
            "-max_pixels", "16777216", "-i", "fd:", "-map", "0:v:0", "-frames:v", "1",
            "-an", "-sn", "-filter_threads", "1", "-vf", "scale=320:224:force_original_aspect_ratio=decrease",
            "-threads", "1", "-f", "image2pipe", "-c:v", "mjpeg", "pipe:1"]
    options = {}
    if sys.platform == "linux":
        # prlimit applies hard and soft limits before exec without running Python
        # between fork and exec in the threaded ASGI process.
        argv = ["/usr/bin/prlimit", "--as=805306368:805306368", "--cpu=2:3", "--core=0:0", "--", *argv]
        if os.geteuid() == 0:
            options.update(user="nobody", group="nogroup", extra_groups=[])
    with tempfile.TemporaryFile() as source:
        source.write(sample)
        source.seek(0)
        proc = subprocess.run(argv, stdin=source, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              env={"PATH": os.path.dirname(exe)}, close_fds=True, timeout=4, **options)
    return proc.stdout if proc.returncode == 0 and proc.stdout.startswith(b"\xff\xd8") and len(proc.stdout) <= 128 * 1024 else b""


def poster(store, file_id, key, size):
    ck = "file-poster:v2:" + hashlib.sha256(f"{file_id}/{key}/{size}".encode()).hexdigest()
    jpeg = cache.get_bytes(ck)
    if jpeg is None and size:
        with _lock:
            if _misses.get(ck, 0) > time.monotonic() or ck in _active or len(_active) >= 2:
                return None
            _active.add(ck)
        try:
            try:
                sample = _sample(store, key, size)
                jpeg = _decode(sample) if sample else b""
            except (OSError, BotoCoreError, ClientError, subprocess.TimeoutExpired):
                jpeg = b""
            if not jpeg:
                # Also protect a self-hosted worker with no Redis.
                with _lock:
                    _misses[ck] = time.monotonic() + 60
                    _misses.move_to_end(ck)
                    if len(_misses) > 512:
                        _misses.popitem(last=False)
            cache.set_bytes(ck, jpeg, 600 if jpeg else 60)
        finally:
            with _lock:
                _active.remove(ck)
    return "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii") if jpeg else None
