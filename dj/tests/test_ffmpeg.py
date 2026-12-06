import pytest

from dj.ffmpeg import FRAME_BYTES, build_args, header_blob, seconds


def after(args, flag):
    return args[args.index(flag) + 1]


def test_start_has_no_ss_and_decodes_to_48k_stereo_s16le_on_stdout():
    a = build_args("https://cdn.example/a.flac")
    assert a[0] == "ffmpeg" and "-ss" not in a
    assert a[a.index("-re") + 1] == "-i" and after(a, "-i") == "https://cdn.example/a.flac"
    tail = a[a.index("-vn"):]
    assert tail == ["-vn", "-f", "s16le", "-ar", "48000", "-ac", "2", "pipe:1"]
    assert FRAME_BYTES == 3840


def test_ss_is_an_input_option_before_re_and_i():
    a = build_args("https://x/y.flac", start_ms=42_500)
    assert after(a, "-ss") == "42.5"
    assert a.index("-ss") < a.index("-re") < a.index("-i")


@pytest.mark.parametrize("ms,txt", [(1, "0.001"), (1000, "1"), (90_250, "90.25"), (3_600_000, "3600"), (-5, "0")])
def test_seconds_formatting(ms, txt):
    assert seconds(ms) == txt


def test_track_seek_pause_resume_are_all_just_new_start_positions():
    track = build_args("https://x/1.flac", None, 0)
    seek = build_args("https://x/1.flac", None, 180_000)
    resume = build_args("https://x/1.flac", None, 61_234)
    assert "-ss" not in track and after(seek, "-ss") == "180" and after(resume, "-ss") == "61.234"
    # everything except -ss/value is identical, so a restart never changes decoding
    strip = lambda a: [x for i, x in enumerate(a) if x != "-ss" and (i == 0 or a[i - 1] != "-ss")]  # noqa: E731
    assert strip(track) == strip(seek) == strip(resume)


def test_headers_are_forwarded_and_sanitised():
    a = build_args("https://x/1.flac", {"Authorization": "Bearer t", "X-A": "1"})
    assert after(a, "-headers") == "Authorization: Bearer t\r\nX-A: 1\r\n"
    assert a.index("-headers") < a.index("-i")
    assert "-headers" not in build_args("https://x/1.flac", {})
    assert header_blob({"Bad Name": "v", "X-Ok": "line1\r\nInjected: 1", "Good": "v"}) == "Good: v\r\n"


@pytest.mark.parametrize("url", ["file:///etc/passwd", "concat:a|b", "rtmp://h/x", "/tmp/x.flac", "ftp://h/x"])
def test_only_http_urls_are_accepted(url):
    with pytest.raises(ValueError):
        build_args(url)


def test_protocol_whitelist_and_no_stdin():
    a = build_args("https://x/1.flac")
    assert after(a, "-protocol_whitelist") == "http,https,tcp,tls,crypto" and "-nostdin" in a


def test_args_are_a_list_not_a_shell_string():
    a = build_args("https://x/a b;rm -rf.flac", {"X": "$(id)"})
    assert all(isinstance(x, str) for x in a) and "https://x/a b;rm -rf.flac" in a
