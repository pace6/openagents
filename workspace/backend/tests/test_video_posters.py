"""Exercise the actual decoder arguments on both common MP4 index layouts."""
import base64
import subprocess
from unittest.mock import Mock

import pytest
from app.services import video_poster as vp
from app.services import poster_sample as sample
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
    assert size > sample.MEDIA
    with video.open("rb") as f:
        while True:
            at = f.tell()
            box = f.read(8)
            assert len(box) == 8
            n = int.from_bytes(box[:4], "big")
            if box[4:] == b"moov":
                assert at > sample.MEDIA if tail else n > 256 * 1024 and at < 256 * 1024
                break
            f.seek(at + n)
    store = LocalFileStore(tmp_path)
    store.open_stream = Mock(wraps=store.open_stream)
    with (tmp_path / "sample").open("w+b") as out:
        assert sample.write_sample(store, video.name, size, out)
    result = vp.poster(store, str(tmp_path), video.name, size, "mia")
    jpeg = base64.b64decode(result.split(",", 1)[1], validate=True)
    assert jpeg.startswith(b"\xff\xd8") and jpeg.endswith(b"\xff\xd9")
    assert sum(end - start + 1 for (_, (start, end), _), _kw in store.open_stream.call_args_list) < size


@pytest.mark.parametrize("fault", [
    StoredSizeMismatch("short"),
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
        monkeypatch.setattr(vp, "_sample", work)
    for _ in range(2):
        assert vp.poster(store, str(tmp_path), key, 6, "mia") is None
    assert work.call_count == 1
    assert write.call_args.args[1:] == (b"", 60)


def test_one_requester_cannot_take_both_slots_even_with_different_files(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    store = LocalFileStore(tmp_path)
    key = store.save("team", "clip", "a", b"sample")
    started, release = Event(), Event()
    def decode(_, deadline):
        if started.is_set():
            return b"\xff\xd8other"
        started.set()
        assert release.wait(3)
        return b"\xff\xd8ok"
    monkeypatch.setattr(vp, "_decode", decode)
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(vp.poster, store, str(tmp_path), key, 6, "mia")
        try:
            assert started.wait(3)
            with pytest.raises(vp.PosterBusy):
                vp.poster(store, str(tmp_path), key, 6, "bob")
            with pytest.raises(vp.PosterBusy):
                vp.poster(store, "other-file", key, 6, "mia")
            assert vp.poster(store, "other-file", key, 6, "bob")
        finally:
            release.set()
        assert first.result(timeout=3)


def test_real_av1(tmp_path):
    video = tmp_path / "video.mp4"
    encode("-f", "lavfi", "-i", "color=s=64x64", "-frames:v", "1", "-c:v", "libaom-av1",
           "-cpu-used", "8", "-threads", "1", str(video))
    result = vp.poster(LocalFileStore(tmp_path), str(tmp_path), video.name, video.stat().st_size, "mia")
    assert base64.b64decode(result.split(",", 1)[1]).startswith(b"\xff\xd8")


@pytest.mark.parametrize("image,ttl", [(b"", 86400), (b"\xff\xd8poster", 600)])
def test_per_content_cache_without_redis(tmp_path, monkeypatch, image, ttl):
    store = LocalFileStore(tmp_path)
    key = store.save("team", "v", "a", b"abc")
    other = store.save("team", "v2", "a", b"def")
    decode, saved = Mock(return_value=image), Mock()
    monkeypatch.setattr(vp, "_decode", decode)
    monkeypatch.setattr(vp.cache, "get_bytes", lambda _: None)
    monkeypatch.setattr(vp.cache, "set_bytes", saved)
    for name in (key, key, other):
        assert bool(vp.poster(store, str(tmp_path), name, 3, "mia")) == bool(image)
    assert decode.call_count == saved.call_count == 2
    assert saved.call_args.args[-1] == ttl


def test_blocked_storage_is_killed_at_shared_deadline(tmp_path, monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Event, Thread
    arrived, release = Event(), Event()
    timed_out, killed = Event(), Event()
    processes = []

    class Stall(BaseHTTPRequestHandler):
        def do_GET(self):
            arrived.set()
            release.wait(20)

    class ReadySampler(subprocess.Popen):
        def __init__(self, args, **kwargs):
            assert args[1:3] == ["-m", "app.services.poster_sample"]
            super().__init__(args, **kwargs)
            processes.append(self)

        def communicate(self, input=None, timeout=None):
            if input is None:
                return super().communicate(timeout=timeout)
            # Feed the real child first so its storage request, rather than its
            # startup time, determines when this test starts the timeout.
            self.stdin.write(input)
            self.stdin.close()
            self.stdin = None
            assert arrived.wait(15), "sampler never reached the stalled S3 server"
            try:
                return super().communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out.set()
                raise

        def kill(self):
            super().kill()
            killed.set()

    with ThreadingHTTPServer(("127.0.0.1", 0), Stall) as server:
        t = Thread(target=server.serve_forever, daemon=True)
        t.start()
        for k, v in dict(FILE_STORAGE_BACKEND="s3", S3_BUCKET="test", S3_ACCESS_KEY="test",
                         S3_SECRET_KEY="test", FILE_STORAGE_PATH=str(tmp_path),
                         S3_ENDPOINT=f"http://127.0.0.1:{server.server_port}").items():
            monkeypatch.setenv(k, v)
        spy = Mock()
        monkeypatch.setattr(vp, "_decode", spy)
        monkeypatch.setattr(vp.subprocess, "Popen", ReadySampler)
        monkeypatch.setattr(vp.cache, "get_bytes", lambda _: None)
        miss = Mock()
        monkeypatch.setattr(vp.cache, "set_bytes", miss)
        try:
            assert vp.poster(None, str(tmp_path), "clip", 80, "mia") is None
            assert arrived.is_set() and timed_out.is_set() and killed.is_set()
            (process,) = processes
            assert process.returncode is not None and process.returncode != 0
            spy.assert_not_called()
            assert "mia" not in vp._active.values()
            assert miss.call_args.args[1:] == (b"", 60)
        finally:
            release.set()
            server.shutdown()
            t.join(2)


def test_superseded_decode_finishing_last_cannot_replace_current_poster(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    store = LocalFileStore(tmp_path)
    old = store.save("w", "f", "clip.mp4", b"old")
    new = store.save("w", "f", "revision-new", b"new")
    started, release = Event(), Event()
    redis = {}
    monkeypatch.setattr(vp.cache, "get_bytes", redis.get)
    monkeypatch.setattr(vp.cache, "set_bytes", lambda k, v, ttl: redis.update({k: v}))

    def sample_revision(source_store, key, size, output, _deadline):
        data = (source_store.base_dir / key).read_bytes()
        assert len(data) == size
        output.write(data)
        return True

    def decode(src, _deadline):
        data = src.read()
        if data == b"old":
            started.set()
            assert release.wait(15)
        return b"\xff\xd8" + data

    monkeypatch.setattr(vp, "_sample", sample_revision)
    monkeypatch.setattr(vp, "_decode", decode)
    with ThreadPoolExecutor(1) as pool:
        previous = pool.submit(vp.poster, store, "f", old, 3, "a")
        try:
            assert started.wait(15)
            store.delete(old)
            current = vp.poster(store, "f", new, 3, "b")
        finally:
            release.set()
        assert current and previous.result(timeout=15) != current
    assert vp.poster(store, "f", new, 3, "b") == current
    monkeypatch.setattr(vp, "_local", lambda _: None)
    assert vp.poster(store, "f", new, 3, "b") == current


def test_same_deadline_reaches_both_subprocesses(tmp_path, monkeypatch):
    # Simulate spending three seconds reading the object, then inspect the
    # timeout passed to the actual subprocess boundary for FFmpeg.
    store = LocalFileStore(tmp_path)
    now = [100.0]
    monkeypatch.setattr(vp, "time", Mock(monotonic=lambda: now[0]))
    def run(args, **opts):
        if args[0] == vp.sys.executable:
            assert opts["timeout"] == 4
            now[0] += 3
            return subprocess.CompletedProcess(args, 0)
        assert opts["timeout"] == 1
        return subprocess.CompletedProcess(args, 0, b"\xff\xd8ok")
    monkeypatch.setattr(vp.subprocess, "run", run)
    assert vp.poster(store, str(tmp_path), "clip", 6, "mia")


def test_truncated_source_in_real_sampler_is_transient(tmp_path, monkeypatch):
    store = LocalFileStore(tmp_path)
    key = store.save("team", "clip", "clip.mp4", b"bad")
    saved = Mock()
    monkeypatch.setattr(vp.cache, "set_bytes", saved)
    assert vp.poster(store, str(tmp_path), key, 900, "mia") is None
    assert saved.call_args.args[1:] == (b"", 60)


def test_presigned_sampler_checks_range_and_only_falls_back_on_missing_object(tmp_path):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    import time
    from app.storage import S3FileStore, FallbackFileStore
    class Fixture(BaseHTTPRequestHandler):
        mode = "ok"
        def do_GET(self):
            from urllib.parse import urlsplit
            assert urlsplit(self.path).query
            assert self.headers["Range"] == "bytes=0-2"
            if self.mode == "missing":
                self.send_response(404); self.end_headers(); return
            self.send_response(206)
            self.send_header("Content-Range", "bytes 0-2/3" if self.mode == "ok" else "bytes 0-2/9")
            self.send_header("Content-Length", "3")
            self.end_headers()
            self.wfile.write(b"obj")
        def log_message(self, *_):
            pass
    with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as srv:
        thread = Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        local = LocalFileStore(tmp_path)
        key = local.save("w", "f", "v", b"loc")
        s3 = S3FileStore("fixture", endpoint=f"http://127.0.0.1:{srv.server_port}", access_key="fixture", secret_key="fixture")
        store = FallbackFileStore(s3, local)
        try:
            for mode, expected in (("ok", b"obj"), ("missing", b"loc"), ("wrong-size", None)):
                Fixture.mode = mode
                with (tmp_path / "sample").open("w+b") as out:
                    if expected is None:
                        with pytest.raises(OSError):
                            vp._sample(store, key, 3, out, time.monotonic() + 4)
                    else:
                        assert vp._sample(store, key, 3, out, time.monotonic() + 4)
                        out.seek(0)
                        assert out.read() == expected
        finally:
            srv.shutdown()
            thread.join(2)
