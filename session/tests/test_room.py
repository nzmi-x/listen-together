import pytest

from session import protocol as p
from session.room import Room


def T(i, dur=200_000):
    return {"key": f"mono:{i}", "durationMs": dur, "title": f"t{i}"}


def room(n=3, members=("a", "b")):
    r = Room(code="X")
    for i, m in enumerate(members):
        r.apply({"type": "join", "name": m.upper()}, 0, m)
    if n:
        r.apply({"type": "queue.add", "tracks": [T(i) for i in range(n)]}, 0, "a")
    return r


def kinds(ev):
    return [e[1]["type"] for e in ev]


# ---- position math -----------------------------------------------------------
def test_position_across_pause_resume_seek():
    r = room()
    r.apply({"type": "play", "index": 0}, 1_000, "a")
    assert r.current_position(1_000) == 0
    assert r.current_position(4_500) == 3_500
    r.apply({"type": "pause"}, 5_000, "a")
    assert r.current_position(5_000) == 4_000
    assert r.current_position(99_000) == 4_000  # frozen
    r.apply({"type": "resume"}, 10_000, "a")
    assert r.current_position(12_000) == 6_000
    r.apply({"type": "seek", "positionMs": 50_000}, 20_000, "a")
    assert r.current_position(20_000) == 50_000 and r.current_position(21_000) == 51_000
    r.apply({"type": "pause"}, 22_000, "a")
    r.apply({"type": "seek", "positionMs": 7_000}, 23_000, "a")  # seek while paused stays paused
    assert not r.playing and r.current_position(60_000) == 7_000


def test_position_clamped_to_duration():
    r = room()
    r.apply({"type": "play", "index": 0}, 0, "a")
    assert r.current_position(10**9) == 200_000
    r.apply({"type": "seek", "positionMs": 10**9}, 0, "a")
    assert r.current_position(0) == 200_000


def test_pause_resume_idempotent():
    r = room()
    r.apply({"type": "play", "index": 0}, 0, "a")
    r.apply({"type": "pause"}, 1_000, "a")
    r.apply({"type": "pause"}, 9_000, "a")
    assert r.current_position(9_000) == 1_000
    r.apply({"type": "resume"}, 10_000, "a")
    r.apply({"type": "resume"}, 15_000, "a")
    assert r.current_position(16_000) == 7_000  # second resume didn't re-anchor


def test_play_and_skip_restart_at_zero_and_stop_at_end():
    r = room()
    ev = r.apply({"type": "play", "index": 1}, 100, "a")
    assert kinds(ev) == ["track"] and ev[0][1]["index"] == 1 and ev[0][1]["at"] == 100
    r.apply({"type": "skip"}, 500, "a")
    assert r.index == 2 and r.current_position(500) == 0 and r.playing
    ev = r.apply({"type": "skip"}, 900, "a")  # end of queue
    assert kinds(ev) == ["timeline"] and not r.playing and r.index == 2


# ---- queue ------------------------------------------------------------------------
def test_queue_add_remove_and_index_tracking():
    r = room(n=4)
    r.apply({"type": "play", "index": 2}, 0, "a")
    ev = r.apply({"type": "queue.remove", "index": 0}, 10, "a")  # before current
    assert r.index == 1 and r.queue[1].key == "mono:2"
    assert kinds(ev) == ["queue", "state"] and ev[0][1]["index"] == 1 and ev[1][1]["index"] == 1  # index travels with it
    ev = r.apply({"type": "queue.remove", "index": 1}, 20, "a")  # current: next one takes over
    assert kinds(ev) == ["queue", "track"] and r.queue[r.index].key == "mono:3" and r.playing
    r.apply({"type": "queue.remove", "index": 1}, 30, "a")  # current & last
    assert r.index == 0 and not r.playing and r.current_position(99) == 0
    assert [t.key for t in r.queue] == ["mono:1"]


def test_queue_errors():
    r = room()
    assert r.apply({"type": "queue.remove", "index": 9}, 0, "a")[0][1]["code"] == "bad_index"
    assert r.apply({"type": "play", "index": -1}, 0, "a")[0][1]["code"] == "bad_index"
    bad = {"key": "nocolon", "durationMs": 1}
    assert r.apply({"type": "queue.add", "tracks": [bad]}, 0, "a")[0][1]["code"] == "bad_message"
    empty = room(n=0)
    assert empty.apply({"type": "pause"}, 0, "a")[0][1]["code"] == "empty_queue"
    assert empty.apply({"type": "skip"}, 0, "a")[0][1]["code"] == "empty_queue"


def test_trackref_key_is_the_whole_reference():
    with pytest.raises(Exception):
        p.TrackRef()  # key required
    for bad in ("nocolon", ":x", "mono:", "a b:1"):
        with pytest.raises(Exception):
            p.TrackRef(key=bad)
    ref = p.TrackRef(key="qobuz:9140031")  # from an origin search result: nothing else needed
    assert ref.durationMs is None and not hasattr(ref, "addonBase")
    assert p.TrackRef(key="mono:a:b").key == "mono:a:b"
    assert p.TrackRef(key="UP:1").key == "up:1"  # uppercase scheme is accepted and normalised


def test_track_without_duration_plays_and_seeks_unclamped():
    r = room(n=0)
    r.apply({"type": "queue.add", "tracks": [{"key": "mono:1"}]}, 0, "a")
    r.apply({"type": "play", "index": 0}, 0, "a")
    r.apply({"type": "seek", "positionMs": 10**7}, 0, "a")
    assert r.current_position(1_000) == 10**7 + 1_000


def test_track_stored_verbatim_with_extras():
    r = room(n=0)
    r.apply({"type": "queue.add", "tracks": [{**T(1), "cover": "c", "custom": 7}]}, 0, "a")
    assert r.snapshot(0)["queue"][0]["custom"] == 7


# ---- host / membership ------------------------------------------------------------
def test_first_member_is_host_and_non_host_rejected():
    r = room()
    assert r.host_id == "a"
    for m in ({"type": "play", "index": 0}, {"type": "pause"}, {"type": "skip"},
              {"type": "queue.add", "tracks": [T(9)]}, {"type": "seek", "positionMs": 1}):
        assert r.apply(m, 0, "b")[0][1]["code"] == "not_host"
    assert r.apply({"type": "play", "index": 0}, 0, "ghost")[0][1]["code"] == "not_member"


def test_host_reassigned_to_earliest_remaining_member():
    r = room(members=("a", "b", "c"))
    ev = r.apply({"type": "leave"}, 5, "a")
    assert r.host_id == "b" and ev[0][0] == "all" and ev[0][1]["hostId"] == "b"
    r.apply({"type": "join", "name": "D"}, 6, "d")
    r.apply({"type": "leave"}, 7, "c")  # non-host leaving changes nothing
    assert r.host_id == "b"
    r.apply({"type": "leave"}, 8, "b")
    assert r.host_id == "d"


def test_claim_host_only_when_absent():
    r = room()
    assert r.apply({"type": "claimHost"}, 0, "b")[0][1]["code"] == "host_present"
    r.host_id = None
    ev = r.apply({"type": "claimHost"}, 0, "b")
    assert r.host_id == "b" and ev[0][1]["type"] == "state"


def test_room_with_no_members_keeps_queue_freezes_timeline_and_next_joiner_hosts():
    r = room()
    r.apply({"type": "play", "index": 1}, 0, "a")
    r.apply({"type": "leave"}, 3_000, "a")
    r.apply({"type": "leave"}, 4_000, "b")
    assert r.host_id is None and not r.playing and r.current_position(10**6) == 4_000
    assert len(r.queue) == 3
    r.apply({"type": "join", "name": "N"}, 9, "n")
    assert r.host_id == "n"


def test_bot_and_link_messages_are_deferred_not_crashes():
    r = room()
    ev = r.apply({"type": "bot.join", "guildId": "1", "channelId": "2"}, 0, "a")
    assert ev[0][1]["code"] == "unsupported"
    assert r.apply({"type": "bot.volume", "gain": 5}, 0, "a")[0][1]["code"] == "bad_message"  # old shape is gone
    assert r.apply({"type": "nope"}, 0, "a")[0][1]["code"] == "bad_message"


def test_ping_pong():
    r = room()
    ev = r.apply({"type": "ping", "t0": 12.5}, 777, "b")
    assert ev == [("sender", {"type": "pong", "t0": 12.5, "serverTime": 777})]


# ---- reconnect --------------------------------------------------------------------
def test_reconnect_returns_identical_timeline():
    r = room()
    r.apply({"type": "play", "index": 1}, 1_000, "a")
    r.apply({"type": "seek", "positionMs": 30_000}, 2_000, "a")
    before = r.snapshot(5_000, viewer="b")
    r.apply({"type": "leave"}, 6_000, "b")
    r.apply({"type": "join", "name": "B"}, 20_000, "b")
    after = r.snapshot(20_000, viewer="b")
    for k in ("queue", "index", "playing", "positionMs", "at", "hostId"):
        assert before[k] == after[k]
    # and the shared formula agrees with the server's own position
    pos = lambda s, now: s["positionMs"] + (now - s["at"]) if s["playing"] else s["positionMs"]
    assert pos(after, 20_000) == r.current_position(20_000) == 48_000


def test_snapshot_validates_against_protocol_model():
    s = room().snapshot(10, viewer="a")
    assert p.State.model_validate(s).you == "a"


def test_join_is_one_state_event_for_everyone_and_leave_goes_to_all_remaining():
    r = Room(code="X")
    ev = r.apply({"type": "join", "name": "A"}, 0, "a")
    assert [(t, m["type"]) for t, m in ev] == [("all", "state")]       # one event: the dispatcher adds `you` per receiver
    assert ev[0][1]["name"] == "A" and [m["id"] for m in ev[0][1]["members"]] == ["a"]
    ev = r.apply({"type": "join", "name": "B"}, 1, "b")
    assert [t for t, _ in ev] == ["all"] and [m["name"] for m in ev[0][1]["members"]] == ["A", "B"]
    ev = r.apply({"type": "join", "name": "B2"}, 2, "b")  # same-seat rejoin: still exactly one event
    assert [t for t, _ in ev] == ["all"] and [m["name"] for m in ev[0][1]["members"]] == ["A", "B2"]
    ev = r.apply({"type": "leave"}, 3, "b")
    assert ev[0][0] == "all" and [m["name"] for m in ev[0][1]["members"]] == ["A"]  # the leaver is already gone
    assert r.snapshot(4)["hostName"] == "A"
    # the join snapshot already answered a's first hello (no duplicate); a later hello is a refresh
    assert r.apply({"type": "hello"}, 5, "a") == []
    ev = r.apply({"type": "hello"}, 6, "a")
    assert [(t, m["type"]) for t, m in ev] == [("sender", "state")]
    # a first hello that renames still answers: the state the client holds is out of date
    r.apply({"type": "join", "name": "C"}, 7, "c")
    ev = r.apply({"type": "hello", "name": "Cee"}, 8, "c")
    assert [t for t, _ in ev] == ["sender", "others"]



def test_queue_add_and_remove_answer_with_queue_events_only():
    r = room(n=0)
    ev = r.apply({"type": "queue.add", "tracks": [T(1)]}, 0, "a")
    assert [(t, m["type"]) for t, m in ev] == [("all", "queue")] and len(ev[0][1]["queue"]) == 1
    ev = r.apply({"type": "queue.remove", "index": 0}, 1, "a")  # idle room: nothing else changed
    assert [(t, m["type"]) for t, m in ev] == [("all", "queue")] and ev[0][1]["queue"] == []


# ---- track keys ---------------------------------------------------------------
@pytest.mark.parametrize("raw,stored", [("YouTube:abc", "youtube:abc"), ("ytm:track:xyz", "ytm:track:xyz"),
                                        ("qobuz:4456425", "qobuz:4456425"), ("mono:Ab_C.d-1", "mono:Ab_C.d-1"),
                                        ("YTM:Track:XyZ", "ytm:Track:XyZ")])
def test_keys_are_accepted_with_the_scheme_lowercased_and_the_rest_untouched(raw, stored):
    r = room(n=0)
    ev = r.apply({"type": "queue.add", "tracks": [{"key": raw}]}, 0, "a")
    assert "error" not in kinds(ev)
    assert r.queue[0].key == stored


@pytest.mark.parametrize("bad", ["nocolon", ":abc", "yt:", "yt:a b", "yt :abc", "", "yt:a\tb", ":"])
def test_broken_keys_are_rejected_with_bad_message(bad):
    r = room(n=0)
    ev = r.apply({"type": "queue.add", "tracks": [{"key": bad}]}, 0, "a")
    assert kinds(ev) == ["error"] and ev[0][1]["code"] == "bad_message" and r.queue == []


def test_rejected_key_is_logged_truncated(caplog):
    r = room(n=0)
    with caplog.at_level("INFO", logger="session"):
        r.apply({"type": "queue.add", "tracks": [{"key": "bad key " + "x" * 100}]}, 0, "a")
    msg = next(m for m in caplog.messages if "bad key" in m)
    assert "bad key xxxx" in msg and "x" * 60 not in msg and "room=X" in msg


def test_remove_below_the_current_track_broadcasts_state_with_the_new_index():
    r = room(n=3)
    r.apply({"type": "play", "index": 1}, 0, "a")
    ev = r.apply({"type": "queue.remove", "index": 0}, 5, "a")
    assert kinds(ev) == ["queue", "state"]
    assert ev[0][1]["index"] == 0 and ev[1][1]["index"] == 0 and r.queue[r.index].key == "mono:1"
    assert [t["key"] for t in ev[1][1]["queue"]] == ["mono:1", "mono:2"] and all(e[0] == "all" for e in ev)


def test_remove_above_the_current_track_keeps_the_index_and_still_reports_it():
    r = room(n=3)
    r.apply({"type": "play", "index": 0}, 0, "a")
    ev = r.apply({"type": "queue.remove", "index": 2}, 5, "a")
    assert kinds(ev) == ["queue"] and ev[0][1]["index"] == 0


def test_removing_the_last_current_track_reports_the_clamped_index_in_a_state():
    r = room(n=3)
    r.apply({"type": "play", "index": 2}, 0, "a")
    ev = r.apply({"type": "queue.remove", "index": 2}, 5, "a")
    assert r.index == 1 and kinds(ev)[0] == "queue" and kinds(ev)[-1] == "state" and ev[-1][1]["index"] == 1


def test_queue_add_carries_the_current_index():
    r = room(n=2)
    r.apply({"type": "play", "index": 1}, 0, "a")
    ev = r.apply({"type": "queue.add", "tracks": [T(9)]}, 5, "a")
    assert ev[0][1]["type"] == "queue" and ev[0][1]["index"] == 1
