"""Bound poster work per worker, per file and per authenticated requester."""
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections import OrderedDict
from pathlib import Path
from threading import Lock

from app import cache
from app.storage import LocalFileStore

BUDGET = 4
_lock = Lock()
_active = {}
_stills, _misses = OrderedDict(), OrderedDict()


def _remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("poster deadline")
    return left


def _sample(store, key, size, out, deadline):
    # The storage SDK can block inside connect/read/retries. A separate process
    # can be killed and reaped at the deadline without leaving a request thread.
    root = str(store.base_dir.resolve()) if isinstance(store, LocalFileStore) else None
    proc = subprocess.run([sys.executable, "-m", "app.services.poster_sample"],
                          cwd=Path(__file__).resolve().parents[2],
                          input=json.dumps([root, key, size]).encode(), stdout=out,
                          stderr=subprocess.DEVNULL, timeout=_remaining(deadline))
    if proc.returncode not in (0, 3):
        raise OSError("poster storage read failed")
    return proc.returncode == 0


def _decode(source, deadline):
    exe = shutil.which("ffmpeg")
    if not exe:
        raise FileNotFoundError("ffmpeg")
    argv = [exe, "-v", "error", "-nostdin", "-max_alloc", "67108864",
            "-protocol_whitelist", "fd", "-format_whitelist", "mov,matroska,webm,avi",
            "-codec_whitelist", "h264,hevc,vp8,vp9,av1,libdav1d,mpeg4", "-threads", "1",
            "-max_pixels", "16777216", "-i", "fd:", "-map", "0:v:0", "-frames:v", "1",
            "-an", "-sn", "-filter_threads", "1", "-vf", "scale=320:224:force_original_aspect_ratio=decrease",
            "-threads", "1", "-f", "image2pipe", "-c:v", "mjpeg", "pipe:1"]
    options = {}
    if sys.platform == "linux":
        argv = ["/usr/bin/prlimit", "--as=805306368:805306368", "--cpu=2:3", "--core=0:0", "--", *argv]
        if os.geteuid() == 0:
            options.update(user="nobody", group="nogroup", extra_groups=[])
    proc = subprocess.run(argv, stdin=source, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          env={"PATH": os.path.dirname(exe)}, close_fds=True, timeout=_remaining(deadline), **options)
    if proc.returncode < 0:
        raise OSError("decoder interrupted")
    return proc.stdout if proc.returncode == 0 and proc.stdout.startswith(b"\xff\xd8") and len(proc.stdout) <= 128 * 1024 else b""


def _local(ck):
    for pool in (_stills, _misses):
        if ck in pool:
            until, jpeg = pool[ck]
            if time.monotonic() < until:
                pool.move_to_end(ck)
                return jpeg
            del pool[ck]
    return None


def poster(store, file_id, key, size, requester):
    # Video uploads are immutable: a replacement upload has a new file UUID
    # and object key. Only markdown supports editing bytes under the same key.
    ck = "file-poster:v3:" + hashlib.sha256(json.dumps([file_id, key, size]).encode()).hexdigest()
    with _lock:
        jpeg = _local(ck)
    if jpeg is None:
        jpeg = cache.get_bytes(ck)
    if jpeg is None and size:
        with _lock:
            jpeg = _local(ck)
            if jpeg is None:
                if ck in _active or requester in _active.values() or len(_active) >= 2:
                    return None
                _active[ck] = requester
        if jpeg is None:
            try:
                deadline = time.monotonic() + BUDGET
                try:
                    with tempfile.TemporaryFile() as source:
                        ok = _sample(store, key, size, source, deadline)
                        source.seek(0)
                        jpeg = _decode(source, deadline) if ok else b""
                        _remaining(deadline)
                    ttl = 600 if jpeg else 86400
                except (OSError, subprocess.TimeoutExpired):
                    jpeg, ttl = b"", 60
                with _lock:
                    pool, limit = (_stills, 32) if jpeg else (_misses, 512)
                    pool[ck] = time.monotonic() + ttl, jpeg
                    if len(pool) > limit:
                        pool.popitem(last=False)
            finally:
                with _lock:
                    del _active[ck]
            cache.set_bytes(ck, jpeg, ttl)
    return "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii") if jpeg else None
