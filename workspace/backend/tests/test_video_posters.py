"""Exercise the actual decoder arguments on both common MP4 index layouts."""
import base64
import subprocess
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError, ReadTimeoutError

from app.services import video_poster as vp
from app.storage import LocalFileStore, StoredSizeMismatch


def encode(*args):
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *args], check=True, timeout=25)


@pytest.mark.parametrize("tail", [True, False], ids=["720p-trailing-moov", "10min-large-faststart-moov"])
def test_real_poster(tmp_path, tail):
    seed, video = tmp_path / "seed.mp4", tmp_path / "video.mp4"
    source = "testsrc2=size=1280x720:rate=30" if tail else "testsrc2=size=160x90:rate=60"
    encode("-f", "lavfi", "-i", source, "-t", "1", "-c:v", "libx264", "-threads", "1",
           "-preset", "ultrafast", "-bf", "2", str(seed))
    encode("-stream_loop", "-1", "-i", str(seed), "-t", "20" if tail else "600", "-c", "copy",
           *([] if tail else ["-movflags", "+faststart"]), str(video))
    size = video.stat().st_size
    assert size > vp.MEDIA
    with video.open("rb") as f:
        while True:
            at = f.tell()
            box = f.read(8)
            assert len(box) == 8
            n = int.from_bytes(box[:4], "big")
            if box[4:] == b"moov":
                assert at > vp.MEDIA if tail else n > 256 * 1024 and at < 256 * 1024
                break
            f.seek(at + n)
    store = LocalFileStore(tmp_path)
    store.open_stream = Mock(wraps=store.open_stream)
    result = vp.poster(store, str(tmp_path), video.name, size)
    jpeg = base64.b64decode(result.split(",", 1)[1], validate=True)
    assert jpeg.startswith(b"\xff\xd8") and jpeg.endswith(b"\xff\xd9")
    assert sum(end - start + 1 for (_, (start, end), _), _kw in store.open_stream.call_args_list) < size


@pytest.mark.parametrize("fault", [
    StoredSizeMismatch("short"), ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject"),
    ReadTimeoutError(endpoint_url="https://store.invalid"), EndpointConnectionError(endpoint_url="https://store.invalid"),
    subprocess.TimeoutExpired("ffmpeg", 4),
])
def test_poster_fault_returns_null_and_temporarily_blocks_retries(fault, tmp_path, monkeypatch):
    store = LocalFileStore(tmp_path)
    key = store.save("team", "clip", "clip.mp4", b"sample")
    monkeypatch.setattr(vp.cache, "get_bytes", lambda _: None)
    write = Mock()
    monkeypatch.setattr(vp.cache, "set_bytes", write)
    if isinstance(fault, subprocess.TimeoutExpired):
        work = Mock(side_effect=fault)
        monkeypatch.setattr(vp, "_decode", work)
    else:
        work = Mock(side_effect=fault)
        monkeypatch.setattr(store, "open_stream", work)
    for _ in range(2):
        assert vp.poster(store, str(tmp_path), key, 6) is None
    assert work.call_count == 1
    assert write.call_args.args[1:] == (b"", 60)


def test_concurrent_requests_for_one_file_use_only_one_decoder(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    store = LocalFileStore(tmp_path)
    key = store.save("team", "clip", "a", b"sample")
    started, release = Event(), Event()
    def decode(_):
        started.set()
        assert release.wait(3)
        return b"\xff\xd8ok"
    monkeypatch.setattr(vp, "_decode", decode)
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(vp.poster, store, str(tmp_path), key, 6)
        try:
            assert started.wait(3)
            assert vp.poster(store, str(tmp_path), key, 6) is None
        finally:
            release.set()
        assert first.result(timeout=3)
