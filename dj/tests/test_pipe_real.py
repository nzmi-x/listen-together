"""Real ffmpeg against a local Range-capable HTTP server (no external network). Skipped without ffmpeg."""
import re
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from dj.ffmpeg import FRAME_BYTES, build_args
from dj.pipe import FFmpegPipe

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")


@pytest.fixture(scope="module")
def flac_url(tmp_path_factory):
    d = tmp_path_factory.mktemp("media")
    f = d / "t.flac"
    # 30 s, 24-bit/44.1 stereo, a different tone every second so the position can be verified from the PCM
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "aevalsrc='sin(2*PI*(200+100*floor(t))*t)|sin(2*PI*(200+100*floor(t))*t)':d=30:s=44100",
                    "-c:a", "flac", "-sample_fmt", "s32", "-bits_per_raw_sample", "24", str(f)], check=True, timeout=60)
    body = f.read_bytes()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            rng = self.headers.get("Range")
            if rng and (m := re.match(r"bytes=(\d+)-(\d*)", rng)):
                a = int(m[1])
                b = int(m[2]) if m[2] else len(body) - 1
                chunk = body[a:b + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {a}-{a + len(chunk) - 1}/{len(body)}")
            else:
                chunk = body
                self.send_response(200)
            self.send_header("Content-Type", "audio/flac")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(len(chunk)))
            self.end_headers()
            try:
                self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}/t.flac"
    srv.shutdown()


def wait_audio(p, timeout=10):
    end = time.time() + timeout
    while time.time() < end and not p.has_audio:
        time.sleep(0.02)
    return p.has_audio


@pytest.mark.parametrize("seek", ["output", "input"])
def test_both_seek_modes_decode_from_the_right_place(flac_url, seek):
    p = FFmpegPipe(build_args(flac_url, None, 12_000, seek=seek), 12_000)
    try:
        assert wait_audio(p), p.stderr_tail
        assert p.first_frame_after_ms is not None
        frame = p.ring.pop()
        assert frame is not None and len(frame) == FRAME_BYTES
        # at 12 s the generator plays (200 + 100*12) = 1400 Hz: count zero crossings in this 20 ms frame
        import numpy as np
        pcm = np.frombuffer(frame, dtype="<i2")[::2].astype(float)
        crossings = int(((pcm[:-1] < 0) & (pcm[1:] >= 0)).sum())
        assert 24 <= crossings <= 32, crossings          # 1400 Hz * 0.02 s = 28
    finally:
        p.stop()


def test_no_re_means_ffmpeg_runs_ahead_and_blocks_on_a_full_ring_then_skip_catches_up(flac_url):
    p = FFmpegPipe(build_args(flac_url, None, 0), 0)
    try:
        assert wait_audio(p)
        time.sleep(0.6)  # without -re a real-time pacer would have produced ~30 frames; we fill the ring
        assert p.buffered_frames == p.ring.capacity       # bounded: ffmpeg is blocked, not unbounded
        before = p.position_ms
        n = p.skip(40)
        assert n == 40 and p.position_ms == before + 800 and p.started
        assert not p.aligned                               # the audio source stays silent until the follower aligns
        p.aligned = True
        assert p.read_frame() is not None and p.delivered == 41
    finally:
        p.stop()


def test_pipe_reports_eof_after_the_stream_ends(flac_url):
    p = FFmpegPipe(build_args(flac_url, None, 29_000), 29_000)
    try:
        assert wait_audio(p)
        deadline = time.time() + 15
        while time.time() < deadline and p.alive:
            while p.ring.pop() is not None:
                pass
            time.sleep(0.02)
        assert not p.alive
    finally:
        p.stop()
