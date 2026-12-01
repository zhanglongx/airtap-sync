import base64

import pytest

from airtap_sync.gitsync.git import GitAuth, parse_git_version, parse_ls_remote


def config_entries(env: dict[str, str]) -> list[tuple[str, str]]:
    count = int(env["GIT_CONFIG_COUNT"])
    return [(env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"]) for i in range(count)]


def test_auth_header_is_basic_and_the_token_appears_only_there() -> None:
    env = GitAuth("s3cret").env()
    headers = [v for k, v in config_entries(env) if k == "http.extraHeader" and v]
    assert len(headers) == 1 and headers[0].startswith("Authorization: Basic ")
    encoded = headers[0].removeprefix("Authorization: Basic ")
    assert base64.b64decode(encoded).decode() == "oauth2:s3cret"
    assert not any("s3cret" in v for v in env.values())  # not in clear text anywhere
    assert [k for k, v in env.items() if encoded in v] == [
        f"GIT_CONFIG_VALUE_{i}" for i, (_k, v) in enumerate(config_entries(env)) if encoded in v
    ]


def test_user_config_is_reset_before_ours_is_applied() -> None:
    entries = config_entries(GitAuth("t").env())
    # empty values reset multi-valued settings inherited from the user's git config
    assert ("credential.helper", "") in entries
    assert entries.index(("http.extraHeader", "")) < next(
        i for i, (k, v) in enumerate(entries) if k == "http.extraHeader" and v
    )


def test_never_prompts() -> None:
    env = GitAuth("t").env()
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_ASKPASS"] == "" and env["SSH_ASKPASS"] == ""
    assert env["GCM_INTERACTIVE"] == "never"


def test_without_proxy_the_system_proxy_is_ignored() -> None:
    env = GitAuth("t").env()
    assert env["NO_PROXY"] == env["no_proxy"] == "*"
    assert not any(k == "http.proxy" for k, _ in config_entries(env))


def test_with_proxy_it_is_configured_and_no_proxy_cleared() -> None:
    env = GitAuth("t", proxy="http://proxy:8080").env()
    assert ("http.proxy", "http://proxy:8080") in config_entries(env)
    assert env["NO_PROXY"] == env["no_proxy"] == ""


def test_low_speed_settings() -> None:
    entries = dict(config_entries(GitAuth("t", low_speed_limit=500, low_speed_time=20).env()))
    assert entries["http.lowSpeedLimit"] == "500" and entries["http.lowSpeedTime"] == "20"


def test_config_count_matches_entries() -> None:
    for auth in (GitAuth("t"), GitAuth("t", proxy="http://p")):
        env = auth.env()
        assert int(env["GIT_CONFIG_COUNT"]) == len(
            [k for k in env if k.startswith("GIT_CONFIG_KEY_")]
        )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("git version 2.43.0\n", (2, 43, 0)),
        ("git version 2.43.0.windows.1", (2, 43, 0)),
        ("git version 2.31", (2, 31, 0)),
        ("git version 2.39.5 (Apple Git-154)", (2, 39, 5)),
    ],
)
def test_parse_git_version(text: str, expected: tuple[int, int, int]) -> None:
    assert parse_git_version(text) == expected


def test_parse_git_version_garbage() -> None:
    with pytest.raises(ValueError):
        parse_git_version("not git")


def test_parse_ls_remote_drops_peeled_lines_and_keeps_utf8() -> None:
    out = (
        "aaa\trefs/heads/main\n"
        "bbb\trefs/tags/v1\n"
        "ccc\trefs/tags/v1^{}\n"
        "ddd\trefs/heads/特性/测试\n"
        "\n"
    )
    assert parse_ls_remote(out) == {
        "refs/heads/main": "aaa",
        "refs/tags/v1": "bbb",
        "refs/heads/特性/测试": "ddd",
    }
