"""Pure-stdlib secret refusal, privacy redaction, and head+tail truncation for product feedback text (ADR-0008).

Order matters: `scrub_text` looks for secrets in the original text first and refuses it on any hit, and only then
redacts personal details. Redacting first would hide a credential inside a repository URL instead of refusing it.

Every regular expression here must stay linear-time: a repeated class is either bounded or can start at only one
position in a run of its own characters. Detection is by vendor prefix or structure, never by entropy, because
session UUIDs, git SHAs, and SHA-256 hashes are normal evidence in feedback.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path

from antigravity_guard import _git

PUBLIC_REPOS_ENV = "ANTIGRAVITY_GUARD_PUBLIC_REPOS"
DEFAULT_PUBLIC_REPOS = frozenset({"wryenmeek/antigravity-guard"})

HEAD_LINES = 25
TAIL_LINES = 15
MAX_CHARS = 4000

# --- normalization ------------------------------------------------------------------------------------------------

_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_DROPPED = dict.fromkeys(
    [*range(0x00, 0x09), 0x0B, 0x0C, *range(0x0E, 0x20), 0x7F, 0x200B, 0x200C, 0x200D, 0x2060, 0xFEFF]
)


def normalize_text(text: str) -> str:
    """Drops terminal colors and invisible characters, which could split a secret, and unifies line endings."""
    text = _ANSI_RE.sub("", text).translate(_DROPPED)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text.encode("utf-8", errors="replace").decode("utf-8")


# --- secrets ------------------------------------------------------------------------------------------------------

# A token starts after a non-alphanumeric, a percent escape (`%3Dghp_...`), or a JSON escape (`\nghp_...`).
_START = r"(?:(?<![A-Za-z0-9])|(?<=%[0-9A-Fa-f][0-9A-Fa-f])|(?<=\\[nrt]))"
# As above, but also not after `_` or `-`, for patterns whose own characters include them.
_JWT_START = r"(?:(?<![A-Za-z0-9_-])|(?<=%[0-9A-Fa-f][0-9A-Fa-f])|(?<=\\[nrt]))"
_QUOTE = r"(?:\\?[\"'`])"
_CREDENTIAL_NAME = (
    r"(?:passw(?:or)?d|passphrase|passcode|pwd|secret(?:[_-]?(?:access[_-]?)?key)?|token|_auth"
    r"|(?:api|access|account|auth|encryption|master|private|signing)[_-]?key(?:[_-]?id)?)"
)
# Values a reader fills in or a program resolves: `***`, `<token>`, `${TOKEN}`, `$TOKEN`, `%TOKEN%`.
_PLACEHOLDER = r"(?:\*+|<[^<>\s@]{0,60}>|\$?\{[^{}\s@]{1,80}\}|\$[A-Z_][A-Z0-9_]{2,60}|%[A-Z_]{2,60}%)"
_PLACEHOLDER_RE = re.compile(_PLACEHOLDER)
_CODE_CALL_RE = re.compile(r"[A-Za-z_][\w.]*[(\[]")
_NUMERIC_RE = re.compile(r"[\d.,:%+-]+")
_NON_SECRET_WORDS = frozenset(
    {
        "disabled", "enabled", "expired", "invalid", "missing", "not_set", "optional", "placeholder", "redacted",
        "required", "string", "undefined", "unknown",
    }
)  # fmt: skip


def _is_literal_assignment(match: re.Match[str]) -> bool:
    """True when `KEY=value` holds a literal credential rather than a placeholder, count, or code reference."""
    raw = match["value"]
    value = raw.rstrip(").]}\\")
    key = match["key"].lower()
    if len(value) < 6 or value.lower() in _NON_SECRET_WORDS:
        return False
    if _PLACEHOLDER_RE.fullmatch(value) or _PLACEHOLDER_RE.fullmatch(raw.rstrip(").]\\")):
        return False
    if not match["quote"] and _CODE_CALL_RE.match(value):
        return False
    if key == "pwd" and value.startswith(("/", "~")):  # the shell's working-directory variable
        return False
    if key == "token" and _NUMERIC_RE.fullmatch(value):  # a token count, not a credential
        return False
    if any(ch.isdigit() for ch in value):
        return True
    if match["quote"]:
        return len(value) >= 8
    is_password = key.startswith(("pass", "pwd", "secret"))
    return is_password and match["op"] == "=" and "_" not in value and "." not in value


@dataclass(frozen=True)
class SecretPattern:
    """One named secret class: its expressions, and an optional check that accepts or rejects a match."""

    name: str
    sources: tuple[str, ...]
    flags: int = 0
    accepts: Callable[[re.Match[str]], bool] | None = None

    @cached_property
    def regexes(self) -> tuple[re.Pattern[str], ...]:
        """Compiled on first use, because every hook process imports this module and most never scrub."""
        return tuple(re.compile(source, self.flags) for source in self.sources)


def _pattern(
    name: str, *sources: str, flags: int = 0, accepts: Callable[[re.Match[str]], bool] | None = None
) -> SecretPattern:
    return SecretPattern(name, sources, flags, accepts)


SECRET_PATTERNS: tuple[SecretPattern, ...] = (
    _pattern(
        "github_token",
        r"gh[pousr]_[A-Za-z0-9]{36,}",
        r"github_pat_[A-Za-z0-9_]{22,}",
        r"ghs_[0-9]{1,20}_eyJ[A-Za-z0-9_-]{10,}",
    ),
    _pattern("anthropic_key", _START + r"sk-ant-[A-Za-z0-9_-]{20,}"),
    _pattern(
        "openai_key",
        _START + r"sk-(?:proj|svcacct|admin|None)-[A-Za-z0-9_-]{20,}",
        _START + r"sk-[A-Za-z0-9]{32,}",
    ),
    _pattern(
        "google_key",
        _START + r"AIza[A-Za-z0-9_-]{35}",
        _START + r"AQ\.[A-Za-z0-9_-]{30,}",
        _START + r"ya29\.[A-Za-z0-9_-]{20,}",
        _START + r"GOCSPX-[A-Za-z0-9_-]{20,}",
    ),
    _pattern("aws_key", _START + r"(?:AKIA|ASIA|ABIA|ACCA)[A-Z0-9]{16}(?![A-Za-z0-9])"),
    _pattern(
        "slack_token",
        _START + r"xox[a-z]-[A-Za-z0-9-]{10,}",
        _START + r"xoxe\.xox[a-z]-[A-Za-z0-9-]{10,}",
        _START + r"xapp-[0-9]-[A-Za-z0-9-]{10,}",
        r"hooks\.slack\.com/(?:services|workflows|triggers)/[A-Za-z0-9/_-]{20,}",
    ),
    _pattern("stripe_key", _START + r"[rs]k_(?:live|test)_[A-Za-z0-9]{16,}", _START + r"whsec_[A-Za-z0-9+/=]{24,}"),
    _pattern("pypi_token", _START + r"pypi-AgE[A-Za-z0-9_-]{40,}"),
    _pattern("npm_token", _START + r"npm_[A-Za-z0-9]{36,}"),
    _pattern(
        "private_key",
        r"-----BEGIN (?:[A-Z0-9]{1,20} ){0,4}PRIVATE KEY(?: BLOCK)?-----",
        r"PuTTY-User-Key-File-[0-9]",
    ),
    _pattern("jwt", _JWT_START + r"eyJ[A-Za-z0-9_-]{8,}+\.eyJ[A-Za-z0-9_-]{8,}+\."),
    _pattern(
        "auth_header",
        rf"authorization{_QUOTE}?\s{{0,4}}[:=]\s{{0,4}}{_QUOTE}?"
        r"(?:(?:apikey|basic|bearer|digest|negotiate|token)\s{1,4}(?!auth|required)[^\s\"'`<>$*{]{8,}"
        r"|(?=[\w.~+/=-]{0,200}[0-9])[\w.~+/=-]{16,})",
        _START + r"bearer\s{1,4}(?=[\w.~+/=-]{0,200}[0-9])[\w.~+/=-]{16,}",
        _START + r"(?:set-)?cookie\s{0,4}:\s{0,4}[^\s=;\"']{1,64}=(?=[^\s;\"']{0,200}[0-9])[^\s;\"']{12,}",
        flags=re.IGNORECASE,
    ),
    _pattern(
        "url_credentials",
        # `host:8080/...` is a port, not a password; `user:***@` and `user:${TOKEN}@` are already masked.
        rf"://[^\s/?#:@]*:(?![0-9]{{1,5}}[/?#])(?!{_PLACEHOLDER}@)[^\s/@]+@",
        # An unencoded `/` in the password is invalid but common in pasted remotes.
        rf"://[^\s/?#:@\[]+:(?![0-9]{{1,5}}[/?#])(?!{_PLACEHOLDER}@)[^\s@\"'<>]{{1,256}}@",
        r"://[A-Za-z0-9_-]{32,}@",
        r"(?i:[?&](?:sig|signature|x-amz-signature|x-goog-signature)=)[^\s&\"'<>]{20,}",
    ),
    _pattern(
        "secret_assignment",
        rf"(?P<key>{_CREDENTIAL_NAME}){_QUOTE}?(?P<op>\s{{0,4}}(?::=|=>|[:=])\s{{0,4}})(?P<quote>{_QUOTE})?"
        r"(?P<value>(?(quote)[^\s\"'`]{1,512}|[^\s\"'`,;&]{1,512}))",
        rf"(?<!-)--[a-z-]{{0,30}}?(?P<key>{_CREDENTIAL_NAME})(?P<op>[ \t]{{1,4}})(?P<quote>{_QUOTE})?(?P<value>[^\s\"'`]{{1,512}})",
        flags=re.IGNORECASE,
        accepts=_is_literal_assignment,
    ),
)


@dataclass(frozen=True)
class SecretHit:
    """Where a secret was found and which pattern found it. It never carries the matched text."""

    location: str
    pattern_name: str

    def __str__(self) -> str:
        return f"{self.location}: {self.pattern_name}"


class SecretFoundError(ValueError):
    """Raised instead of returning text that holds a secret; its message names locations and patterns only."""

    def __init__(self, hits: Iterable[SecretHit]) -> None:
        self.hits = tuple(hits)
        super().__init__("; ".join(str(hit) for hit in self.hits))


def find_secrets(text: str, *, source: str = "text") -> list[SecretHit]:
    """Returns one hit per secret in `text`, ordered by position, as `<source> line L, column C`."""
    found: set[tuple[int, str]] = set()
    for pattern in SECRET_PATTERNS:
        for regex in pattern.regexes:
            found.update(
                (match.start(), pattern.name)
                for match in regex.finditer(text)
                if pattern.accepts is None or pattern.accepts(match)
            )
    hits: list[SecretHit] = []
    line, line_start, scanned = 1, 0, 0
    for start, name in sorted(found):
        line += text.count("\n", scanned, start)
        line_start = max(line_start, text.rfind("\n", scanned, start) + 1)
        scanned = start
        hits.append(SecretHit(f"{source} line {line}, column {start - line_start + 1}", name))
    return hits


# --- privacy redaction --------------------------------------------------------------------------------------------

_EMAIL_RE = re.compile(r"(?<![\w.+%-])([\w.+%-]++)@(?:[\w-]+\.)+[A-Za-z]{2,}")
_OCTET = r"(?:25[0-5]|2[0-4][0-9]|1?[0-9]?[0-9])"
_LOCAL_IP_RE = re.compile(
    rf"(?<![0-9.])(?:10\.{_OCTET}|172\.(?:1[6-9]|2[0-9]|3[01])|192\.168)\.{_OCTET}\.{_OCTET}(?!\.?[0-9])"
)
_PATH_START = r"(?:(?<![\w./~-])|(?<=://)|(?<=\\[nrt])|(?<=-[IL]))"
_USER_DIR_RES = (
    # /home/alice, /Users/alice, and mounted forms such as /mnt/c/Users/alice.
    re.compile(_PATH_START + r"(?:/[\w.-]+){0,12}/(?:home|Users)/[^/\s\"'`:;,<>()\[\]\\]+"),
    re.compile(_PATH_START + r"/root(?![\w-])"),
    re.compile(
        r"(?:(?<![A-Za-z0-9])|(?<=\\[nrt]))[A-Za-z]:[\\/]{1,2}Users[\\/]{1,2}"
        r"(?:[^\\/\r\n\"'<>|:*?]{1,64}(?=[\\/])|[^\\/\s\"'`:;,<>()|*?]{1,64})",
        re.IGNORECASE,
    ),
    # Harness project directories flatten the path: ~/.claude/projects/-home-alice-app.
    re.compile(r"(?<=[/\\\s\"'`])-(?:home|Users)-[A-Za-z0-9-]+"),
)

_SLUG = r"[A-Za-z0-9][A-Za-z0-9-]*/[\w.-]+"
_SLUG_RE = re.compile(_SLUG)
_URL_TAIL = r"[^\s\"'`<>()\[\]{}\\]"
_SSH_URL_RE = re.compile(rf"\b(?:git|ssh|git\+ssh|git\+https?)://{_URL_TAIL}+")
_SCP_RE = re.compile(r"(?<![\w.+-])(?P<user>[\w.+-]++)@(?P<host>[\w.-]++):(?P<path>[\w.~-][\w./~-]*)")
_HTTP_URL_RE = re.compile(
    rf"\bhttps?://(?:[^\s/@\"'<>]+@)?(?P<host>[\w.-]+)(?::[0-9]+)?/(?P<path>{_URL_TAIL}+)", re.IGNORECASE
)
_GIT_HOST_RE = re.compile(r"(?:^|[.-])git|bitbucket|dev\.azure|visualstudio", re.IGNORECASE)
_CONTEXT_SLUG_RE = re.compile(
    rf"(?P<before>--repo[ =]|-R[ =]|\brepos/|\b(?:repo|uses):\s{{0,4}}|\b(?:repo|repository|fork)\s(?:of\s)?)"
    rf"(?!and/or\b)(?P<slug>{_SLUG})"
)
_ISSUE_SLUG_RE = re.compile(r"(?<![\w./-])(?P<slug>[A-Za-z0-9-]+/[\w.-]+)(?=#[0-9])")
# In prose, `word/word` is usually not a repository (`read/write`), so a bare pair also needs a `-` or `_`, and must
# not start with a common directory, branch, or media type name.
_BARE_SLUG_RE = re.compile(r"(?<![\w./@:~$<-])(?P<owner>[A-Za-z0-9][A-Za-z0-9-]{0,38})/(?P<name>[\w.-]++)(?!/)")
_FILE_SUFFIX_RE = re.compile(r"\.[A-Za-z][A-Za-z0-9]{0,5}$")
_NOT_OWNERS = frozenset(
    {
        "agents", "app", "application", "apps", "assets", "audio", "bin", "bugfix", "build", "chore", "ci", "claude",
        "commands", "config", "dependabot", "dist", "docs", "etc", "examples", "feat", "feature", "fix", "heads",
        "hooks", "hotfix", "image", "integration", "lib", "main", "opt", "origin", "packages", "perf", "phases", "plugin",
        "plugins", "refactor", "references", "refs", "release", "remotes", "rules", "scripts", "skills", "src", "style",
        "tags", "test", "tests", "text", "tmp", "tools", "unit", "upstream", "usr", "var", "vendor", "video", "workflows",
    }
)  # fmt: skip
_PUBLIC_HOSTS = frozenset({"github.com", "www.github.com", "api.github.com", "raw.githubusercontent.com"})

PRIVATE_REPO = "<PRIVATE_REPO>"


@dataclass(frozen=True)
class ScrubContext:
    """The local facts redaction needs. Every field has a safe default, so an empty context still redacts."""

    home: str = ""
    remote_urls: tuple[str, ...] = ()
    public_repos: frozenset[str] = field(default=DEFAULT_PUBLIC_REPOS)

    def is_public(self, slug: str) -> bool:
        return _clean_slug(slug) in self.public_repos


def _clean_slug(slug: str) -> str:
    return slug.lower().rstrip(".,;:!?").removesuffix(".git")


def configured_public_repos() -> frozenset[str]:
    """The offline allowlist: the default plus exact `owner/name` entries in `ANTIGRAVITY_GUARD_PUBLIC_REPOS`."""
    entries = re.split(r"[\s,]+", os.environ.get(PUBLIC_REPOS_ENV, ""))
    return DEFAULT_PUBLIC_REPOS | {_clean_slug(e) for e in entries if _SLUG_RE.fullmatch(e)}


def local_scrub_context(cwd: str | Path) -> ScrubContext:
    """Builds the context for `cwd` from the home directory, local git remotes, and the allowlist (no network)."""
    try:
        home = str(Path.home())
    except RuntimeError:
        home = ""
    listing = _git.run_git_stdout(cwd, "config", "--get-regexp", r"^remote\..*\.(push)?url$") or ""
    urls = [line.split(" ", 1)[1].strip() for line in listing.splitlines() if " " in line]
    return ScrubContext(home=home, remote_urls=tuple(dict.fromkeys(urls)), public_repos=configured_public_repos())


def _slug_of(host: str, path: str) -> str:
    """`owner/name` of a GitHub URL path, or "" when the host is not public GitHub."""
    if host.lower() not in _PUBLIC_HOSTS:
        return ""
    parts = path.split("/")
    if host.lower() == "api.github.com" and parts[0] == "repos":
        parts = parts[1:]
    return "/".join(re.split(r"[?#]", part)[0] for part in parts[:2])


def _redact_urls(text: str, context: ScrubContext) -> str:
    def http(match: re.Match[str]) -> str:
        host, path = match["host"], match["path"]
        is_repo = _GIT_HOST_RE.search(host) or re.search(r"\.git(?:[/?#]|$)", path)
        return PRIVATE_REPO if is_repo and not context.is_public(_slug_of(host, path)) else match[0]

    def ssh(match: re.Match[str]) -> str:
        host, _, path = match[0].split("://", 1)[1].partition("/")
        return match[0] if context.is_public(_slug_of(host.rpartition("@")[2], path)) else PRIVATE_REPO

    def scp(match: re.Match[str]) -> str:
        host, path = match["host"], match["path"]
        is_repo = match["user"] == "git" or _GIT_HOST_RE.search(host) or path.endswith(".git")
        return PRIVATE_REPO if is_repo and not context.is_public(_slug_of(host, path)) else match[0]

    return _SCP_RE.sub(scp, _SSH_URL_RE.sub(ssh, _HTTP_URL_RE.sub(http, text)))


def _redact_local_remotes(text: str, context: ScrubContext) -> str:
    """Redacts this checkout's own remotes, as a whole URL and as a bare `owner/name`."""
    for url in sorted(context.remote_urls, key=len, reverse=True):
        slug = "/".join(re.split(r"[/:]", url.rstrip("/").removesuffix(".git"))[-2:])
        if context.is_public(slug):
            continue
        if len(url) > 3:  # `.` and `..` are valid remotes but not worth redacting
            text = text.replace(url, PRIVATE_REPO)
        if _SLUG_RE.fullmatch(slug):
            text = re.sub(rf"(?<![\w-]){re.escape(slug)}(?:\.git)?(?![\w-])", PRIVATE_REPO, text, flags=re.IGNORECASE)
    return text


def _redact_repos(text: str, context: ScrubContext) -> str:
    def slug(match: re.Match[str]) -> str:
        before = match.groupdict().get("before") or ""
        return match[0] if context.is_public(match["slug"]) else before + PRIVATE_REPO

    def bare(match: re.Match[str]) -> str:
        name = match["name"].rstrip(".")
        is_git = name.lower().endswith(".git") and len(name) > 4
        is_repo = is_git or (re.search(r"[_-]", f"{match['owner']}{name}") and not _FILE_SUFFIX_RE.search(name))
        if not is_repo or match["owner"].lower() in _NOT_OWNERS or context.is_public(match[0]):
            return match[0]
        return PRIVATE_REPO + match["name"][len(name) :]

    text = _redact_local_remotes(_redact_urls(text, context), context)
    text = _ISSUE_SLUG_RE.sub(slug, _CONTEXT_SLUG_RE.sub(slug, text))
    return _BARE_SLUG_RE.sub(bare, text)


def _redact_home(text: str, context: ScrubContext) -> str:
    if len(context.home) > 1 and context.home != "/root":  # `/root` also ends relative paths; see _USER_DIR_RES
        text = re.sub(rf"{re.escape(context.home)}(?![\w-])", "<HOME>", text)
    for regex in _USER_DIR_RES:
        text = regex.sub("<HOME>", text)
    return text


def redact_private_details(text: str, context: ScrubContext) -> str:
    """Replaces repositories, home paths, e-mail addresses, and RFC 1918 addresses. It does not look for secrets."""
    text = _redact_home(_redact_repos(text, context), context)
    text = _EMAIL_RE.sub(lambda m: m[0] if m[1] == "git" else "<EMAIL>", text)
    return _LOCAL_IP_RE.sub("<LOCAL_IP>", text)


def scrub_text(text: str, context: ScrubContext, *, source: str = "text") -> str:
    """Refuses `text` that holds a secret (`SecretFoundError`), else returns it with private details redacted."""
    text = normalize_text(text)
    hits = find_secrets(text, source=source)
    if hits:
        raise SecretFoundError(hits)
    return redact_private_details(text, context)


# --- truncation ---------------------------------------------------------------------------------------------------

_MARKER_START_RE = re.compile(r"<!-- (ANTIGRAVITY-FEEDBACK-(?:META|RECURRENCE))-START")


def _split_markers(text: str) -> tuple[str, list[str]]:
    """Separates complete `ANTIGRAVITY-FEEDBACK-*` HTML JSON markers from the rest of `text`."""
    markers: list[str] = []
    kept: list[str] = []
    pos = 0
    unclosed: set[str] = set()
    for start in _MARKER_START_RE.finditer(text):
        if start.start() < pos or start[1] in unclosed:
            continue
        closing = f"{start[1]}-END -->"
        end = text.find(closing, start.end())
        if end < 0:
            unclosed.add(start[1])
            continue
        kept.append(text[pos : start.start()])
        pos = end + len(closing)
        markers.append(text[start.start() : pos])
    kept.append(text[pos:])
    return "".join(kept).strip("\n") if markers else text, markers


def truncate_text(text: str, *, max_chars: int = MAX_CHARS) -> str:
    """Keeps the first 25 and last 15 lines within `max_chars`, and keeps HTML JSON markers whole at the end.

    Raises `ValueError` when the markers alone do not fit, because a cut marker is no longer valid JSON.
    """
    body, markers = _split_markers(text)
    if len(body.splitlines()) <= HEAD_LINES + TAIL_LINES and len(text) <= max_chars:
        return text
    lines = body.splitlines()
    omitted = len(lines) - HEAD_LINES - TAIL_LINES
    if omitted > 0:
        body = "\n".join([*lines[:HEAD_LINES], f"[... {omitted} lines omitted ...]", *lines[-TAIL_LINES:]])
    tail = "".join(f"\n{marker}" for marker in markers)
    budget = max_chars - len(tail)
    if len(body) > budget:
        body = _cut_middle(body, budget)
    return body + tail


def _cut_middle(body: str, budget: int) -> str:
    notice = "\n[... text omitted ...]\n"
    room = budget - len(notice)
    if room < 0:
        raise ValueError("The feedback markers leave no room for text; shorten them.")
    head = room * HEAD_LINES // (HEAD_LINES + TAIL_LINES)
    tail = room - head
    return body[:head] + notice + (body[-tail:] if tail else "")
