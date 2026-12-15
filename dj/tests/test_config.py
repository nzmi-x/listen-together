import pytest

from dj.config import ConfigError, load

ENV = {"DISCORD_TOKEN": "SUPERSECRETTOKEN.abc.def", "GUILD_ID": "123456789012345678",
       "ORIGIN_BASE": "https://origin.example/addon/ADDONSECRET/"}


def test_defaults_and_parsing():
    c = load(ENV)
    assert c.session_base == "https://listen.tinymong.dev" and c.channel_id is None
    assert c.origin_base == "https://origin.example/addon/ADDONSECRET"  # trailing slash stripped
    assert c.guild_id == 123456789012345678
    assert load({**ENV, "CHANNEL_ID": "99999999999", "SESSION_BASE": "http://localhost:8100"}).channel_id == 99999999999


def test_secrets_never_in_repr_or_str():
    c = load(ENV)
    for text in (repr(c), str(c), f"{c}", f"{c!r}", f"{[c]}"):
        assert "SUPERSECRETTOKEN" not in text and "ADDONSECRET" not in text
    assert "origin.example" in repr(c)  # the host is fine to show


@pytest.mark.parametrize("bad", [{"DISCORD_TOKEN": ""}, {"GUILD_ID": ""}, {"GUILD_ID": "abc"}, {"ORIGIN_BASE": ""},
                                 {"ORIGIN_BASE": "ftp://x"}, {"SESSION_BASE": "nope"}, {"CHANNEL_ID": "12"}])
def test_bad_config_is_rejected(bad):
    with pytest.raises(ConfigError):
        load({**ENV, **bad})


def test_error_messages_do_not_leak_values():
    with pytest.raises(ConfigError) as e:
        load({**ENV, "GUILD_ID": "SUPERSECRETTOKEN"})
    assert "SUPERSECRETTOKEN" not in str(e.value)


def test_together_base_optional_and_validated():
    c = load(ENV)
    assert c.together_base is None and c.session_base == "https://listen.tinymong.dev"  # absent = legacy
    assert load({**ENV, "TOGETHER_BASE": "  "}).together_base is None
    t = load({**ENV, "TOGETHER_BASE": "https://together.tinymong.dev/", "BOT_KEY": "BOTKEYSECRET"})
    assert t.together_base == "https://together.tinymong.dev" and t.session_base == "https://listen.tinymong.dev"
    assert "together.tinymong.dev" in repr(t) and "BOTKEYSECRET" not in repr(t)
    with pytest.raises(ConfigError):
        load({**ENV, "TOGETHER_BASE": "ws://nope"})
