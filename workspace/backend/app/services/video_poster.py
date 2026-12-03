"""Make a small still from the start of a video. Never retrieve the whole movie to find a frame."""
import base64
import hashlib
import subprocess
from contextlib import closing
from threading import BoundedSemaphore

from app import cache

PREFIX = 256 * 1024
_workers = BoundedSemaphore(2)


def poster(store, file_id, key, size):
    cache_key = "file-poster:v1:" + hashlib.sha256(f"{file_id}/{key}/{size}".encode()).hexdigest()
    jpeg = cache.get_bytes(cache_key)
    if jpeg is None and size and _workers.acquire(blocking=False):
        try:
            length = min(size, PREFIX)
            with closing(store.open_stream(key, (0, length - 1), size)) as body:
                data = body.read(length)
            # Only local pipe input, even if a container references external media.
            proc = subprocess.run([
                "ffmpeg", "-v", "error", "-nostdin", "-max_alloc", "67108864",
                "-protocol_whitelist", "pipe", "-format_whitelist", "mov,matroska,webm,avi",
                "-probesize", str(PREFIX), "-threads", "1", "-max_pixels", "16777216",
                "-i", "pipe:0", "-map", "0:v:0", "-frames:v", "1", "-an", "-sn",
                "-filter_threads", "1", "-vf", "scale=320:224:force_original_aspect_ratio=decrease",
                "-threads", "1", "-f", "image2pipe", "-c:v", "mjpeg", "pipe:1"
            ], input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=3, check=False)
            jpeg = proc.stdout if proc.stdout.startswith(b"\xff\xd8") and len(proc.stdout) <= 128 * 1024 else b""
            cache.set_bytes(cache_key, jpeg, 600)
        except (subprocess.TimeoutExpired, FileNotFoundError):
            jpeg = b""
        finally:
            _workers.release()
    # A late index, unsupported codec or busy worker leaves a tappable generic cover.
    return "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii") if jpeg else None
