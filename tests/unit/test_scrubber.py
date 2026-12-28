"""#80: secret refusal, privacy redaction, and truncation in `antigravity_guard.scrubber`.

Every credential-shaped sample is assembled at run time from pieces, so no file holds a string that a secret scanner
would report. None of them is a real credential.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import time
import uuid
from pathlib import Path

import pytest

from antigravity_guard.scrubber import (
    SECRET_PATTERNS,
    ScrubContext,
    SecretFoundError,
    configured_public_repos,
    find_secrets,
    local_scrub_context,
    normalize_text,
    redact_private_details,
    scrub_text,
    truncate_text,
)
from tests.conftest import _clean_git_env

MIXED = "aB3dE6gH9jK2mN5pQ8sT1vW4yZ7" * 4
DIGITS = "0123456789"
DASHES = "-" * 5
CONTEXT = ScrubContext(home="/srv/people/alice", remote_urls=("git@git.corp.example:acme/rocket.git",))


def _join(*parts: str) -> str:
    return "".join(parts)


SECRETS: list[tuple[str, str]] = [
    *(("github_token", _join("gh", kind, "_", MIXED[:36])) for kind in "pousr"),
    ("github_token", _join("github", "_pat_", MIXED[:22], "_", MIXED[:59])),
    ("anthropic_key", _join("sk-", "ant-", "api03-", MIXED[:80])),
    ("openai_key", _join("sk-", "proj-", MIXED[:48])),
    ("openai_key", _join("sk-", MIXED[:48])),
    ("google_key", _join("AI", "za", MIXED[:35])),
    ("google_key", _join("ya", "29.", MIXED[:40])),
    ("google_key", _join("GOC", "SPX-", MIXED[:28])),
    ("aws_key", _join("AK", "IA", "QWERTYUIOPAS", "DF12")),
    ("aws_key", _join("AS", "IA", "QWERTYUIOPAS", "DF12")),
    ("slack_token", _join("xo", "xb-", DIGITS, "-", MIXED[:24])),
    ("slack_token", _join("https://hooks.", "slack.com/services/", "T0000/B0000/", MIXED[:24])),
    ("stripe_key", _join("sk", "_live_", MIXED[:24])),
    ("stripe_key", _join("rk", "_test_", MIXED[:24])),
    ("pypi_token", _join("py", "pi-", "AgE", MIXED[:60])),
    ("npm_token", _join("np", "m_", MIXED[:36])),
    ("private_key", _join(DASHES, "BEGIN ", "PRIVATE KEY", DASHES)),
    ("private_key", _join(DASHES, "BEGIN RSA ", "PRIVATE KEY", DASHES, "\n", MIXED)),
    ("private_key", _join(DASHES, "BEGIN PGP ", "PRIVATE KEY BLOCK", DASHES)),
    ("jwt", _join("ey", "J", MIXED[:30], ".ey", "J", MIXED[:40], ".", MIXED[:43])),
    ("auth_header", _join("Authorization: ", "Bearer ", MIXED[:20])),
    ("auth_header", _join("authorization: ", "Basic ", "dXNlcjpw", "YXNz")),
    ("auth_header", _join('"Authorization": ', '"token ', MIXED[:40], '"')),
    ("auth_header", _join("curl sent bearer ", MIXED[:30])),
    ("auth_header", _join("Cookie: ", "session=", MIXED[:30])),
    ("url_credentials", _join("https://", "user:", "secret", "@github.com/acme/app.git")),
    ("url_credentials", _join("postgres://", "app:", "p#ss?w", "@db.internal:5432/x")),
    ("url_credentials", _join("https://", "user:", "pa/ss", "@github.com/acme/app")),
    ("url_credentials", _join("https://", MIXED[:40], "@github.com/acme/app")),
    ("url_credentials", _join("https://x.blob.example/f?sv=1&", "sig=", MIXED[:40])),
    ("secret_assignment", _join("DB_", "PASSWORD=", "hunter", "2")),
    ("secret_assignment", _join("pass", "word=", "correcthorse")),
    ("secret_assignment", _join('"client_', 'secret": "', MIXED[:12], '"')),
    ("secret_assignment", _join('{\\"api_', 'key\\": \\"', MIXED[:12], '\\"}')),
    ("secret_assignment", _join("AWS_SECRET_", "ACCESS_KEY = ", MIXED[:40])),
    ("secret_assignment", _join("pass", "word=", "$HUNTER", MIXED[:12])),
    ("secret_assignment", _join("tool --", "token ", MIXED[:12])),
    ("secret_assignment", _join("?access_", "token=", MIXED[:12], "&x=1")),
]


def test_all_fourteen_secret_classes_have_a_sample() -> None:
    names = [pattern.name for pattern in SECRET_PATTERNS]
    assert len(names) == len(set(names)) == 14
    assert {name for name, _ in SECRETS} == set(names)


@pytest.mark.parametrize(("name", "sample"), SECRETS, ids=[f"{n}-{i}" for i, (n, _) in enumerate(SECRETS)])
@pytest.mark.parametrize(
    "wrap",
    ["{}", "prefix text\n  value {} then more", "\x1b[32m{}\x1b[0m", 'log: "line\\n{}"', "a\u200b {}"],
    ids=["bare", "in-text", "ansi-colored", "json-escaped", "zero-width"],
)
def test_secrets_are_refused_and_never_repeated(name: str, sample: str, wrap: str) -> None:
    """Every class refuses the text, and neither the error nor its hits hold any part of the secret."""
    with pytest.raises(SecretFoundError) as caught:
        scrub_text(wrap.replace("{}", sample), CONTEXT, source="stdin")
    assert name in {hit.pattern_name for hit in caught.value.hits}
    shown = f"{caught.value} {caught.value.hits!r}"
    assert not any(sample[i : i + 10] in shown for i in range(len(sample) - 9))


def test_secret_split_by_invisible_characters_is_refused() -> None:
    token = _join("gh", "p_", MIXED[:36])
    for splitter in ("\u200b", "\x1b[1m", "\x00"):
        with pytest.raises(SecretFoundError):
            scrub_text(token[:10] + splitter + token[10:], CONTEXT)


def test_percent_encoded_prefix_does_not_hide_a_token() -> None:
    assert find_secrets(_join("redirect?t%3D", "sk-", MIXED[:48]))


def test_hits_report_source_line_and_column_in_order() -> None:
    token = _join("gh", "p_", MIXED[:36])
    aws = _join("AK", "IA", "QWERTYUIOPASDF12")
    hits = find_secrets(f"one\ntwo {token}\n\n{aws} {aws}", source="stdin")
    assert [str(hit) for hit in hits] == [
        "stdin line 2, column 5: github_token",
        "stdin line 4, column 1: aws_key",
        "stdin line 4, column 22: aws_key",
    ]


SHA1 = hashlib.sha1(b"x", usedforsecurity=False).hexdigest()
SHA256 = hashlib.sha256(b"x").hexdigest()


@pytest.mark.parametrize("value", [str(uuid.UUID(int=0x3F2A << 100)), str(uuid.uuid4()), SHA1, SHA1[:12], SHA256])
@pytest.mark.parametrize(
    "wrap",
    [
        "{}",
        "Antigravity-Session-ID: {}",
        "commit {}",
        "sha256:{}",
        "session_id={}",
        '"artifactSha256": "{}"',
        "cache_key={}",
        "https://example.com/x/{}?ref={}",
        "task-{}",
        "disk-{} risk_{}",
        "pip install pkg --hash=sha256:{}",
    ],
)
def test_uuids_and_hashes_are_not_secrets(value: str, wrap: str) -> None:
    text = wrap.replace("{}", value)
    assert find_secrets(text) == []
    assert scrub_text(text, CONTEXT) == text


@pytest.mark.parametrize(
    "text",
    [
        "billed tokens: 1,234,567 (cache token: 40960000)",
        "max_tokens=4096 token_count=123456789",
        "PASSWORD=*** and password: <your-password-1>",
        "export TOKEN=$GITHUB_TOKEN; api_key: ${{ secrets.API_KEY_2 }}",
        "git push https://x-access-token:***@github.com/wryenmeek/antigravity-guard",
        "git push https://x:${GITHUB_TOKEN}@github.com/wryenmeek/antigravity-guard",
        "token = get_token(repo2)",
        "post(token=github_token)",
        "password: required",
        "secret: missing",
        "PWD=/tmp/build123",
        "http://localhost:8080/@scope/pkg@1.2.3",
        "http://localhost:8080?to=a@b",
        "Authorization header is missing; see authorization: docs",
        "-----BEGIN CERTIFICATE-----",
        "use the --token option or --password-file /run/x1234567",
    ],
)
def test_ordinary_log_text_is_not_a_secret(text: str) -> None:
    assert find_secrets(text) == []


def test_repository_docs_and_source_hold_no_false_positives() -> None:
    """The project's own docs and source, which discuss tokens at length, are a realistic negative corpus."""
    root = Path(__file__).resolve().parents[2]
    files = [root / "README.md", *root.glob("docs/**/*.md"), *root.glob("plugin/**/*.md"), *root.glob("src/**/*.py")]
    assert len(files) > 30
    hits = [f"{f.name}: {hit}" for f in files for hit in find_secrets(normalize_text(f.read_text(encoding="utf-8")))]
    assert hits == []


def test_url_credentials_are_refused_before_url_redaction() -> None:
    """Redacting first would turn the URL into a placeholder and let the credential pass unnoticed."""
    url = _join("https://", "user:", "secret", "@github.com/acme/app.git")
    assert redact_private_details(url, CONTEXT) == "<PRIVATE_REPO>"
    with pytest.raises(SecretFoundError, match="url_credentials"):
        scrub_text(url, CONTEXT)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("at /srv/people/alice/app/x.py", "at <HOME>/app/x.py"),
        ("at /srv/people/alice.", "at <HOME>."),
        ("at /srv/people/alicette/x", "at /srv/people/alicette/x"),
        ("open /home/bob/.ssh/config", "open <HOME>/.ssh/config"),
        ("cc -I/home/bob/include", "cc -I<HOME>/include"),
        ("file:///Users/bob/a", "file://<HOME>/a"),
        ('"trace\\n/home/bob/a.py"', '"trace\\n<HOME>/a.py"'),
        ("/mnt/c/Users/bob/a and /root/.gemini", "<HOME>/a and <HOME>/.gemini"),
        (r"C:\Users\Bob Lee\app and C:\\Users\\bob\\app", r"<HOME>\app and <HOME>\\app"),
        ("~/.claude/projects/-home-bob-rocket/s.jsonl", "~/.claude/projects/<HOME>/s.jsonl"),
        ("src/home/page.py and docs/root/x", "src/home/page.py and docs/root/x"),
        ("mail bob.lee+x@mail.example.com, thanks", "mail <EMAIL>, thanks"),
        ("npm pkg@1.2.3 and actions/checkout@v4", "npm pkg@1.2.3 and actions/checkout@v4"),
        ("10.0.0.7, 172.16.3.4:80, 172.31.0.1, 192.168.1.20.", "<LOCAL_IP>, <LOCAL_IP>:80, <LOCAL_IP>, <LOCAL_IP>."),
        ("8.8.8.8 172.32.0.1 192.169.0.1 110.0.0.1 10.0.0.256", "8.8.8.8 172.32.0.1 192.169.0.1 110.0.0.1 10.0.0.256"),
    ],
)
def test_private_details_are_redacted(text: str, expected: str) -> None:
    assert scrub_text(text, CONTEXT) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("https://github.com/acme/app/pull/3 failed", "<PRIVATE_REPO> failed"),
        ("https://alice@dev.azure.com/acme/p/_git/app", "<PRIVATE_REPO>"),
        ("https://gitlab.corp.example/a/b/c.git", "<PRIVATE_REPO>"),
        ("https://code.corp.example/team/app.git", "<PRIVATE_REPO>"),
        ("https://api.github.com/repos/acme/app/issues", "<PRIVATE_REPO>"),
        ("git@github.com:acme/app.git (fetch)", "<PRIVATE_REPO> (fetch)"),
        ("ssh://git@git.corp.example:2222/acme/app.git", "<PRIVATE_REPO>"),
        ("closes acme/app#12", "closes <PRIVATE_REPO>#12"),
        ("gh pr view 3 --repo acme/app", "gh pr view 3 --repo <PRIVATE_REPO>"),
        ("gh api repos/acme/app/issues", "gh api repos/<PRIVATE_REPO>/issues"),
        ("uses: acme/action@v1", "uses: <PRIVATE_REPO>@v1"),
        ("in the repo acme/app, a fork of bob/app", "in the repo <PRIVATE_REPO>, a fork of <PRIVATE_REPO>"),
        ("saw it in acme/secret-app.", "saw it in <PRIVATE_REPO>."),
        ("cloned acme/secret-app.git and acme/app.git", "cloned <PRIVATE_REPO> and <PRIVATE_REPO>"),
        ("(big-corp/app)", "(<PRIVATE_REPO>)"),
        # This checkout's own remote is also recognized as a bare slug.
        ("the acme/rocket build, Acme/Rocket.git", "the <PRIVATE_REPO> build, <PRIVATE_REPO>"),
        ("acme/rockets differs", "acme/rockets differs"),
    ],
)
def test_repositories_are_redacted_by_default(text: str, expected: str) -> None:
    assert scrub_text(text, CONTEXT) == expected


@pytest.mark.parametrize(
    "text",
    [
        "see https://github.com/wryenmeek/antigravity-guard/issues/80, please",
        "https://github.com/wryenmeek/antigravity-guard.git",
        "https://api.github.com/repos/wryenmeek/antigravity-guard/issues/80",
        "git@github.com:Wryenmeek/Antigravity-Guard.git",
        "ssh://git@github.com/wryenmeek/antigravity-guard.git",
        "wryenmeek/antigravity-guard#80 and --repo wryenmeek/antigravity-guard",
        "https://docs.python.org/3/library/re.html",
        "feat/foo-bar, origin/my-branch, the repo and/or read/write, src/cli.py, hooks/pre-commit",
        "acme-dir/my-file.json, a-b/c-d/e, ./x-y/z, wryenmeek/antigravity-guard.",
        "src/foo.git and repo/.git",
    ],
)
def test_public_repository_and_ordinary_paths_are_kept(text: str) -> None:
    assert scrub_text(text, CONTEXT) == text


def test_allowlisted_name_on_another_host_is_still_private() -> None:
    assert scrub_text("https://git.corp.example/wryenmeek/antigravity-guard", CONTEXT) == "<PRIVATE_REPO>"


def test_public_repos_env_extends_the_default_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTIGRAVITY_GUARD_PUBLIC_REPOS", "Acme/App, other/tool.git  bad */* a/b/c")
    public = configured_public_repos()
    assert public == {"wryenmeek/antigravity-guard", "acme/app", "other/tool"}
    context = ScrubContext(public_repos=public)
    assert scrub_text("acme/app#1 acme/other#1", context) == "acme/app#1 <PRIVATE_REPO>#1"


def test_local_context_reads_home_and_every_remote_offline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "me"))
    monkeypatch.delenv("ANTIGRAVITY_GUARD_PUBLIC_REPOS", raising=False)
    repo = tmp_path / "repo"
    for args in (
        ["init", "-q", str(repo)],
        ["-C", str(repo), "remote", "add", "origin", "https://code.example/acme/app"],
        ["-C", str(repo), "remote", "add", "mirror", "/srv/mirrors/app.git"],
    ):
        subprocess.run(["git", *args], check=True, capture_output=True, env=_clean_git_env())
    context = local_scrub_context(repo)
    assert context.home == str(tmp_path / "me")
    assert set(context.remote_urls) == {"https://code.example/acme/app", "/srv/mirrors/app.git"}
    text = f"{tmp_path}/me/x: https://code.example/acme/app/x and acme/app and /srv/mirrors/app.git"
    assert scrub_text(text, context) == "<HOME>/x: <PRIVATE_REPO>/x and <PRIVATE_REPO> and <PRIVATE_REPO>"
    assert local_scrub_context(tmp_path / "missing").remote_urls == ()


ADVERSARIAL = [
    "a", "-", "/", ".", "\\n", "%3D", "a@", "a.", "eyJ", "_eyJ", "eyJaaaaaaaa.", "sk-", "sk-ant-", "xoxb-", "://", "://a:",
    "https://a@", "https://github.com/", "git@a:", "bearer a", "authorization: bearer ", "cookie: a=", "token='",
    'password="', "--a-", "/home", "-home-", "C:\\Users\\", "a/b#", "repos/a", "\x1b[0", "-----BEGIN A ",
    "<!-- ANTIGRAVITY-FEEDBACK-META-START",
]  # fmt: skip


def test_scrubbing_is_linear_on_adversarial_input() -> None:
    """Quadratic behavior on 100,000 characters takes minutes; linear takes well under a second per fragment."""
    context = ScrubContext(home="/home/alice", remote_urls=("git@github.com:acme/app.git",))
    for fragment in ADVERSARIAL:
        text = (fragment * (100_000 // len(fragment) + 1))[:100_000] + "!"
        started = time.perf_counter()
        find_secrets(normalize_text(text))
        redact_private_details(text, context)
        truncate_text(text)
        assert time.perf_counter() - started < 20, f"slow on repeated {fragment!r}"


def _marker(kind: str = "META", **payload: object) -> str:
    name = f"ANTIGRAVITY-FEEDBACK-{kind}"
    return f"<!-- {name}-START\n{json.dumps(payload)}\n{name}-END -->"


def test_truncate_keeps_short_text_unchanged() -> None:
    text = "\n".join(str(i) for i in range(40))
    assert truncate_text(text) == text
    assert truncate_text(f"{_marker(a=1)}\n{text}") == f"{_marker(a=1)}\n{text}"


def test_truncate_keeps_first_25_and_last_15_lines() -> None:
    lines = [f"line {i}" for i in range(100)]
    out = truncate_text("\n".join(lines)).split("\n")
    assert out == [*lines[:25], "[... 60 lines omitted ...]", *lines[-15:]]


def test_truncate_bounds_characters_and_keeps_both_ends() -> None:
    out = truncate_text("START" + "x" * 50_000 + "END")
    assert len(out) == 4000
    assert out.startswith("START") and out.endswith("END") and "[... text omitted ...]" in out


@pytest.mark.parametrize("position", ["start", "middle", "end"])
def test_truncate_preserves_json_markers_whole(position: str) -> None:
    markers = [_marker("META", id="a" * 300), _marker("RECURRENCE", n=[1, 2])]
    chunks = {"start": ["", "y" * 6000], "middle": ["x" * 3000, "y" * 3000], "end": ["x" * 6000, ""]}[position]
    out = truncate_text(chunks[0] + "\n".join(markers) + chunks[1])
    assert len(out) <= 4000
    assert all(marker in out for marker in markers)


def test_truncate_refuses_markers_that_leave_no_room() -> None:
    with pytest.raises(ValueError, match="no room"):
        truncate_text(_marker(id="a" * 5000))


def test_truncate_treats_an_unclosed_marker_as_text() -> None:
    out = truncate_text(_marker(a=1).removesuffix("-END -->") + "z" * 9000)
    assert len(out) == 4000
