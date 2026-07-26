# lib_mentions.py — unit-testable core of the mention authorization gate.
#
# This module holds the *pure, deterministic, no-network, no-LLM* logic that
# bin/poll-mentions depends on (DESIGN §2.1, §5.4; PAIN-POINTS P10). Keeping it
# import-only and side-effect-free is deliberate: authorization is the security
# gate, so it must be trivially readable and testable in isolation. Run this
# file directly (`python3 lib_mentions.py`) to execute the built-in self-tests.
#
# Three responsibilities:
#   1. A Markdown-safe mention matcher that fires on @<handle> ONLY when it sits
#      in live prose — never inside fenced/indented/inline code or blockquotes,
#      and never as part of an email/path/longer handle. Errs toward NOT firing.
#   2. Deterministic authorization: every principal resolved to a NUMERIC id;
#      authorized iff id in (allowlist ∪ CODEOWNERS-ids ∪ team-ids) − denylist,
#      author is not a [bot], the comment was not edited, and author_association
#      is OWNER/MEMBER (computed by the caller against the canonical org repo).
#   3. Small pure helpers: CODEOWNERS owner extraction, a minimal YAML-subset
#      loader (stdlib-only, no PyYAML dependency), a seen-id ring buffer, and an
#      org-URL validator. None of these touch the network.
#
# NB: free text from GitHub reaches this module only as *data* to be classified
# (does it contain a trigger?) — never as instruction. bin/poll-mentions emits a
# record of enums/IDs/paths; the comment body itself is re-fetched downstream.

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

# ---------------------------------------------------------------------------
# Constants and enums (kept as plain strings so records serialise directly).
# ---------------------------------------------------------------------------

DEFAULT_HANDLE = "epiaware-agent"

# author_association values GitHub emits; only OWNER/MEMBER may command the bot.
ORG_MEMBER_ASSOCIATIONS = frozenset({"OWNER", "MEMBER"})
KNOWN_ASSOCIATIONS = frozenset({
    "OWNER", "MEMBER", "COLLABORATOR", "CONTRIBUTOR",
    "FIRST_TIMER", "FIRST_TIME_CONTRIBUTOR", "MANNEQUIN", "NONE",
})

# Authorization decision enum (actionable field in the emitted record).
DECISION_AUTHORIZED = "authorized"            # schedule the mention job
DECISION_DECLINED_MEMBER = "declined_member"  # verified member, not authorized
DECISION_IGNORED_OUTSIDER = "ignored_outsider"  # true outsider → silent
DECISION_REJECTED_BOT = "rejected_bot"        # author is a [bot]
DECISION_REJECTED_EDITED = "rejected_edited"  # edited comment → ignore entirely
DECISION_REJECTED_DENYLISTED = "rejected_denylisted"

DECISIONS = frozenset({
    DECISION_AUTHORIZED, DECISION_DECLINED_MEMBER, DECISION_IGNORED_OUTSIDER,
    DECISION_REJECTED_BOT, DECISION_REJECTED_EDITED, DECISION_REJECTED_DENYLISTED,
})

# Reason codes explain a decision for the audit log (enum, never free text).
REASON_ALLOWLIST = "allowlist"
REASON_CODEOWNER = "codeowner"
REASON_TEAM = "team"
REASON_AUTHOR_IS_BOT = "author_is_bot"
REASON_COMMENT_EDITED = "comment_edited"
REASON_DENYLISTED = "denylisted"
REASON_NOT_ORG_MEMBER = "not_org_member"
REASON_NOT_AUTHORIZED = "not_in_authorized_set"

# Where a principal's authority came from (subset reported on AUTHORIZED).
MATCH_SOURCES = frozenset({REASON_ALLOWLIST, REASON_CODEOWNER, REASON_TEAM})


# ===========================================================================
# 1. Markdown-safe mention matcher
# ===========================================================================

def _build_handle_re(handle: str) -> "re.Pattern[str]":
    # A trigger is @handle where:
    #   * the char before '@' is NOT part of a word/email/path (blocks
    #     foo@handle, path/@handle, @@handle, run-on words), and
    #   * the char after the handle is NOT a handle char (blocks @handlex and
    #     @handle-bot from counting as our handle).
    # GitHub handles are [A-Za-z0-9-]; matching is case-insensitive.
    return re.compile(
        r"(?<![A-Za-z0-9._@/\-])@" + re.escape(handle) + r"(?![A-Za-z0-9\-])",
        re.IGNORECASE,
    )


def _strip_inline_code(line: str) -> str:
    """Replace CommonMark inline code spans with spaces on a single line.

    A code span is opened by a run of N backticks and closed by the next run of
    exactly N backticks. An unterminated run is literal text (CommonMark), so
    the backticks are left in place and any @mention after them still counts.
    """
    out = []
    i, n = 0, len(line)
    while i < n:
        if line[i] == "`":
            j = i
            while j < n and line[j] == "`":
                j += 1
            run = j - i
            # scan for a closing backtick run of exactly `run` length
            k = j
            closed_at = -1
            while k < n:
                if line[k] == "`":
                    m = k
                    while m < n and line[m] == "`":
                        m += 1
                    if m - k == run:
                        closed_at = m
                        break
                    k = m
                else:
                    k += 1
            if closed_at == -1:
                out.append(line[i:j])  # unterminated → literal backticks
                i = j
            else:
                out.append(" " * (closed_at - i))  # blank out the code span
                i = closed_at
        else:
            out.append(line[i])
            i += 1
    return "".join(out)


def _opening_fence(stripped: str) -> Optional[tuple]:
    """Return (fence_char, run_length) if `stripped` opens a code fence."""
    if not stripped:
        return None
    ch = stripped[0]
    if ch not in ("`", "~"):
        return None
    run = len(stripped) - len(stripped.lstrip(ch))
    if run < 3:
        return None
    # A ``` fence's info string may not contain a backtick (CommonMark); a lone
    # inline `` `x` `` therefore does not open a block. Keep this guard.
    rest = stripped[run:]
    if ch == "`" and "`" in rest:
        return None
    return (ch, run)


def _is_closing_fence(stripped: str, fence: tuple) -> bool:
    ch, run = fence
    if not stripped or stripped[0] != ch:
        return False
    only = stripped.rstrip()
    return set(only) == {ch} and len(only) >= run


def markdown_visible_text(body: str) -> str:
    """Return `body` with code and quoted spans removed (replaced by newlines).

    The result contains only prose that GitHub would render as ordinary text
    (where a mention actually links a user). Fenced/indented code and blockquote
    lines are dropped; inline code spans are blanked. Used by mention_present().
    """
    if not body:
        return ""
    kept = []
    fence: Optional[tuple] = None
    for raw in body.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        stripped = raw.lstrip(" ")
        indent = len(raw) - len(stripped)
        if fence is not None:
            if _is_closing_fence(stripped, fence):
                fence = None
            continue  # everything inside a fenced block is code
        opener = _opening_fence(stripped) if indent < 4 else None
        if opener is not None:
            fence = opener
            continue
        if indent >= 4:
            # Indented code block. This can occasionally be list continuation,
            # but treating it as code only ever suppresses a trigger, which is
            # the safe direction (§4.10 "errs toward not firing").
            continue
        if stripped.startswith(">"):
            continue  # blockquote — quoted content is never a trigger
        kept.append(_strip_inline_code(raw))
    return "\n".join(kept)


def mention_present(body: str, handle: str = DEFAULT_HANDLE) -> bool:
    """True iff @handle appears as a live trigger in `body` (Markdown-safe)."""
    visible = markdown_visible_text(body)
    if not visible:
        return False
    return _build_handle_re(handle).search(visible) is not None


# ===========================================================================
# 2. Authorization
# ===========================================================================

@dataclass(frozen=True)
class Principal:
    """The comment author + edit metadata, as read from the canonical repo.

    All identity is by numeric `author_id`; `author_login` is display-only
    (usernames are reusable after rename/deletion — PAIN-POINTS P10).
    """
    author_id: int
    author_login: str
    author_type: str            # "User" | "Bot" | "Organization" | ...
    author_association: str     # OWNER|MEMBER|... computed against canonical repo
    created_at: str             # ISO8601
    updated_at: str             # ISO8601 (bumps on edit)
    last_editor_id: Optional[int] = None  # if known (e.g. GraphQL); else None
    edited_flag: Optional[bool] = None    # explicit override if known


@dataclass(frozen=True)
class AuthzConfig:
    """Resolved numeric-id sets that decide authority for one repo."""
    allowlist_ids: frozenset          # from policy/authorized-users.yaml
    denylist_ids: frozenset           # explicit deny (wins over everything)
    team_ids: frozenset               # resolved org-team member ids
    codeowner_ids: Optional[frozenset]  # None => CODEOWNERS unavailable (fail closed)


@dataclass(frozen=True)
class AuthzResult:
    decision: str
    reason_code: str
    matched_via: tuple = field(default_factory=tuple)  # subset of MATCH_SOURCES


def _is_bot(p: Principal) -> bool:
    if (p.author_type or "").lower() == "bot":
        return True
    login = (p.author_login or "").lower()
    return login.endswith("[bot]")


def _was_edited(p: Principal) -> bool:
    # Reject if edited by ANY route (PAIN-POINTS P10): a write-access member can
    # edit another user's comment without changing the author field, laundering
    # a command onto a trusted author. We reject on the union of all signals:
    #   * an explicit edited_flag (e.g. GraphQL userContentEdits present),
    #   * a last editor different from the author, or
    #   * updated_at later than created_at (REST — any post-creation change).
    # This is a superset of "last editor != author": strictly fail-closed.
    if p.edited_flag is True:
        return True
    if p.last_editor_id is not None and p.last_editor_id != p.author_id:
        return True
    if p.created_at and p.updated_at and p.updated_at != p.created_at:
        return True
    return False


def authorized_id_set(cfg: AuthzConfig) -> frozenset:
    """The effective authorized numeric-id set (for enumeration/audit — M9).

    Fail-closed: when CODEOWNERS could not be fetched, codeowner_ids is None and
    contributes nothing, leaving the static allowlist (∪ teams) only.
    """
    ids = set(cfg.allowlist_ids)
    if cfg.codeowner_ids is not None:
        ids |= set(cfg.codeowner_ids)
    ids |= set(cfg.team_ids)
    ids -= set(cfg.denylist_ids)
    return frozenset(ids)


def authorize(p: Principal, cfg: AuthzConfig) -> AuthzResult:
    """Deterministic authorization decision for one candidate mention.

    Check order is security-ordered (each early-out is strictly safe):
      1. bot author            -> rejected_bot        (never authorize a [bot])
      2. edited comment        -> rejected_edited     (ignore entirely, P10)
      3. denylisted id         -> rejected_denylisted (deny wins over any grant)
      4. authorized id + org member -> authorized
      5. verified org member, not authorized -> declined_member (canned reply)
      6. otherwise (true outsider)          -> ignored_outsider (silent)
    """
    if _is_bot(p):
        return AuthzResult(DECISION_REJECTED_BOT, REASON_AUTHOR_IS_BOT)
    if _was_edited(p):
        return AuthzResult(DECISION_REJECTED_EDITED, REASON_COMMENT_EDITED)
    if p.author_id in cfg.denylist_ids:
        return AuthzResult(DECISION_REJECTED_DENYLISTED, REASON_DENYLISTED)

    is_member = p.author_association in ORG_MEMBER_ASSOCIATIONS

    matched = []
    if p.author_id in cfg.allowlist_ids:
        matched.append(REASON_ALLOWLIST)
    if cfg.codeowner_ids is not None and p.author_id in cfg.codeowner_ids:
        matched.append(REASON_CODEOWNER)
    if p.author_id in cfg.team_ids:
        matched.append(REASON_TEAM)

    if matched and is_member:
        # allowlist is the strongest single reason; report it first if present.
        reason = REASON_ALLOWLIST if REASON_ALLOWLIST in matched else matched[0]
        return AuthzResult(DECISION_AUTHORIZED, reason, tuple(matched))

    if is_member:
        # In the authorized set only via a non-member path, or not at all, but a
        # verified org member: eligible for the one rate-limited canned reply.
        return AuthzResult(DECISION_DECLINED_MEMBER, REASON_NOT_AUTHORIZED)

    return AuthzResult(DECISION_IGNORED_OUTSIDER, REASON_NOT_ORG_MEMBER)


# ===========================================================================
# 3. Pure helpers: CODEOWNERS, minimal YAML, ring buffer, URL check
# ===========================================================================

@dataclass(frozen=True)
class CodeownersOwners:
    users: frozenset   # bare handles, no leading '@' (e.g. "seabbs")
    teams: frozenset   # "org/team-slug" (no leading '@')


_OWNER_TOKEN_RE = re.compile(r"@([A-Za-z0-9][A-Za-z0-9-]*(?:/[A-Za-z0-9._-]+)?)")


def parse_codeowners(text: str) -> CodeownersOwners:
    """Extract the set of owner users and teams referenced in a CODEOWNERS file.

    Mention authority is not path-scoped: any code owner of the repo may command
    the bot, so we union owners across every rule. Email owners are ignored here
    (they cannot be resolved to a GitHub numeric id via the users API).
    """
    users, teams = set(), set()
    for raw in (text or "").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        # first field is the path pattern; the rest are owners
        parts = line.split()
        for tok in parts[1:]:
            m = _OWNER_TOKEN_RE.fullmatch(tok)
            if not m:
                continue  # email owner or malformed token → skip
            owner = m.group(1)
            if "/" in owner:
                teams.add(owner)
            else:
                users.add(owner)
    return CodeownersOwners(frozenset(users), frozenset(teams))


def ring_add(seen: list, key: str, maxlen: int = 500) -> list:
    """FIFO ring buffer add: append `key`, dedupe, cap to the newest `maxlen`."""
    if key in seen:
        # move-to-end keeps genuinely-recent ids from ageing out prematurely
        seen = [k for k in seen if k != key]
    seen.append(key)
    if len(seen) > maxlen:
        seen = seen[-maxlen:]
    return seen


_ORG_URL_RE_TMPL = r"^https://github\.com/{org}/[A-Za-z0-9._-]+/"


def is_org_url(url: str, org: str) -> bool:
    """True iff `url` is an org-public github.com URL under `org` (renderer/audit
    safety — DESIGN §6.5: every emitted url must be an EpiAware github.com URL)."""
    if not url or not org:
        return False
    return re.match(_ORG_URL_RE_TMPL.format(org=re.escape(org)), url) is not None


# ---- minimal YAML-subset loader (stdlib only; no PyYAML dependency) --------
#
# Supports exactly the constructs the fleet's policy files use: block mappings,
# block sequences (including maps as sequence items), flow sequences/maps on one
# line, scalars (int/float/true/false/null/quoted/plain), and '#' comments. It
# is intentionally small and strict — not a general YAML implementation. Tabs in
# indentation are rejected. See the manifest notes for the exact expected shape
# of repos.yaml / authorized-users.yaml.

class YamlError(ValueError):
    pass


def _yaml_scalar(s: str):
    s = s.strip()
    if s == "":
        return None
    if len(s) >= 2 and s[0] in "\"'" and s[-1] == s[0]:
        return s[1:-1]
    low = s.lower()
    if low in ("null", "~"):
        return None
    if low == "true":
        return True
    if low == "false":
        return False
    try:
        return int(s)
    except ValueError:
        pass
    try:
        return float(s)
    except ValueError:
        pass
    return s


def _split_top_commas(inner: str):
    parts, depth, buf, q = [], 0, [], None
    for c in inner:
        if q:
            buf.append(c)
            if c == q:
                q = None
            continue
        if c in "\"'":
            q = c
            buf.append(c)
        elif c in "[{":
            depth += 1
            buf.append(c)
        elif c in "]}":
            depth -= 1
            buf.append(c)
        elif c == "," and depth == 0:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(c)
    if buf:
        parts.append("".join(buf))
    return [p.strip() for p in parts if p.strip() != ""]


def _yaml_flow_or_scalar(s: str):
    s = s.strip()
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        return [] if not inner else [_yaml_flow_or_scalar(x) for x in _split_top_commas(inner)]
    if s.startswith("{") and s.endswith("}"):
        inner = s[1:-1].strip()
        d = {}
        for part in _split_top_commas(inner):
            k, _, v = part.partition(":")
            d[_yaml_unquote_key(k)] = _yaml_flow_or_scalar(v)
        return d
    return _yaml_scalar(s)


def _yaml_unquote_key(k: str) -> str:
    k = k.strip()
    if len(k) >= 2 and k[0] in "\"'" and k[-1] == k[0]:
        return k[1:-1]
    return k


def _yaml_strip_comment(line: str) -> str:
    q = None
    for i, c in enumerate(line):
        if q:
            if c == q:
                q = None
        elif c in "\"'":
            q = c
        elif c == "#" and (i == 0 or line[i - 1] in " \t"):
            return line[:i]
    return line


def _yaml_preprocess(text: str):
    out = []
    for raw in (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if "\t" in (raw[: len(raw) - len(raw.lstrip(" \t"))]):
            raise YamlError("tab in indentation is not supported")
        line = _yaml_strip_comment(raw)
        if line.strip() == "":
            continue
        indent = len(line) - len(line.lstrip(" "))
        if line.strip() == "---":
            continue  # document marker
        out.append((indent, line.strip()))
    return out


def _yaml_split_kv(text: str):
    q = None
    for i, c in enumerate(text):
        if q:
            if c == q:
                q = None
        elif c in "\"'":
            q = c
        elif c == ":" and (i + 1 == len(text) or text[i + 1] in " \t"):
            return _yaml_unquote_key(text[:i]), text[i + 1:].strip()
    return _yaml_unquote_key(text), None


def _yaml_node(lines, i, indent):
    if lines[i][1] == "-" or lines[i][1].startswith("- "):
        return _yaml_seq(lines, i, indent)
    return _yaml_map(lines, i, indent)


def _yaml_map(lines, i, indent):
    result = {}
    while i < len(lines):
        ind, text = lines[i]
        if ind < indent:
            break
        if ind > indent:
            raise YamlError("unexpected indentation in mapping")
        key, val = _yaml_split_kv(text)
        if val is None or val == "":
            if i + 1 < len(lines) and lines[i + 1][0] > indent:
                child, i = _yaml_node(lines, i + 1, lines[i + 1][0])
                result[key] = child
            elif (i + 1 < len(lines) and lines[i + 1][0] == indent
                  and (lines[i + 1][1] == "-" or lines[i + 1][1].startswith("- "))):
                # a block sequence whose '-' sits at the mapping key's indent
                child, i = _yaml_seq(lines, i + 1, indent)
                result[key] = child
            else:
                result[key] = None
                i += 1
        else:
            result[key] = _yaml_flow_or_scalar(val)
            i += 1
    return result, i


def _yaml_seq(lines, i, indent):
    result = []
    while i < len(lines):
        ind, text = lines[i]
        if ind != indent or not (text == "-" or text.startswith("- ")):
            break
        after = text[1:]
        lead = len(after) - len(after.lstrip(" "))
        item_text = after.strip()
        item_indent = indent + 1 + lead
        if item_text == "":
            if i + 1 < len(lines) and lines[i + 1][0] > indent:
                child, i = _yaml_node(lines, i + 1, lines[i + 1][0])
                result.append(child)
            else:
                result.append(None)
                i += 1
        elif item_text[0] in "[{":
            result.append(_yaml_flow_or_scalar(item_text))
            i += 1
        elif _looks_like_mapping(item_text):
            lines[i] = (item_indent, item_text)  # re-anchor the map's first key
            child, i = _yaml_map(lines, i, item_indent)
            result.append(child)
        else:
            result.append(_yaml_scalar(item_text))
            i += 1
    return result, i


def _looks_like_mapping(text: str) -> bool:
    return _yaml_split_kv(text)[1] is not None


def parse_yaml(text: str):
    """Parse a YAML document. Returns dict/list/scalar (or {} if empty).

    Prefers PyYAML's safe_load when available — the real policy files use folded
    block scalars (``notes: >``) and nested sequences-of-maps that the stdlib
    subset parser below does not accept, and poll-mentions fatally die()s if
    load fails (integration-review blocker 2). safe_load builds only plain
    dict/list/str/number/bool/None, so it stays deterministic and injection-safe.
    Falls back to the subset parser so a host without PyYAML still parses simple
    configs. install.sh ensures PyYAML on the host; this is the shared contract,
    fixed here rather than per-caller.
    """
    try:
        import yaml as _pyyaml  # noqa: WPS433 (deliberate optional dependency)
    except ImportError:
        _pyyaml = None
    if _pyyaml is not None:
        loaded = _pyyaml.safe_load(text)
        return {} if loaded is None else loaded
    lines = _yaml_preprocess(text)
    if not lines:
        return {}
    value, _ = _yaml_node(lines, 0, lines[0][0])
    return value


# ===========================================================================
# Built-in self-tests (run: python3 lib_mentions.py)
# ===========================================================================

def _selftest() -> None:
    H = DEFAULT_HANDLE

    # --- matcher: positives -------------------------------------------------
    assert mention_present(f"hey @{H} please design this")
    assert mention_present(f"@{H} at line start")
    assert mention_present(f"- list item @{H} do it")
    assert mention_present(f"# heading @{H}")
    assert mention_present(f"text `code` then @{H} after inline code")
    assert mention_present(f"(@{H}) in parens")
    assert mention_present(f"multi\nline\n@{H} on its own line")

    # --- matcher: negatives (must NOT fire) ---------------------------------
    assert not mention_present(f"`@{H}` inside inline code")
    assert not mention_present(f"```\n@{H}\n```")
    assert not mention_present(f"~~~\n@{H}\n~~~")
    assert not mention_present(f"    @{H} indented code block")
    assert not mention_present(f"> quoting @{H} from someone")
    assert not mention_present(f"email foo@{H} is not a mention")
    assert not mention_present(f"@{H}x is a different handle")
    assert not mention_present(f"@{H}-bot is a different handle")
    assert not mention_present(f"path/@{H} is not a mention")
    assert not mention_present("no mention here at all")
    assert not mention_present(f"```python\ncode line\n@{H}\nmore\n```after fence closes")
    # fenced block then a real mention after it
    assert mention_present(f"```\n@{H} hidden\n```\nreal @{H} out here")

    # --- authorization ------------------------------------------------------
    cfg = AuthzConfig(
        allowlist_ids=frozenset({111}),
        denylist_ids=frozenset({999}),
        team_ids=frozenset({222}),
        codeowner_ids=frozenset({333}),
    )

    def prin(**kw):
        base = dict(author_id=111, author_login="seabbs", author_type="User",
                    author_association="OWNER", created_at="t0", updated_at="t0")
        base.update(kw)
        return Principal(**base)

    assert authorize(prin(), cfg).decision == DECISION_AUTHORIZED
    assert authorize(prin(author_id=333, author_association="MEMBER"), cfg).decision == DECISION_AUTHORIZED
    assert authorize(prin(author_id=222, author_association="MEMBER"), cfg).decision == DECISION_AUTHORIZED
    # member but unknown id -> canned reply
    r = authorize(prin(author_id=444, author_association="MEMBER"), cfg)
    assert r.decision == DECISION_DECLINED_MEMBER
    # outsider -> silent
    assert authorize(prin(author_id=444, author_association="NONE"), cfg).decision == DECISION_IGNORED_OUTSIDER
    # allowlisted id but not an org member (left org) -> not authorized, silent
    assert authorize(prin(author_id=111, author_association="CONTRIBUTOR"), cfg).decision == DECISION_DECLINED_MEMBER \
        or authorize(prin(author_id=111, author_association="NONE"), cfg).decision == DECISION_IGNORED_OUTSIDER
    # bot -> rejected even if id is allowlisted
    assert authorize(prin(author_type="Bot"), cfg).decision == DECISION_REJECTED_BOT
    assert authorize(prin(author_login="epiaware-agent[bot]", author_type="User"), cfg).decision == DECISION_REJECTED_BOT
    # edited comment -> rejected (updated_at moved)
    assert authorize(prin(updated_at="t1"), cfg).decision == DECISION_REJECTED_EDITED
    # edited by a third party -> rejected
    assert authorize(prin(last_editor_id=777), cfg).decision == DECISION_REJECTED_EDITED
    # denylist wins over allowlist
    assert authorize(prin(author_id=999), cfg).decision == DECISION_REJECTED_DENYLISTED

    # fail-closed CODEOWNERS: id only present via codeowners, now unavailable
    cfg_fc = AuthzConfig(allowlist_ids=frozenset({111}), denylist_ids=frozenset(),
                         team_ids=frozenset(), codeowner_ids=None)
    assert authorize(prin(author_id=333, author_association="MEMBER"), cfg_fc).decision == DECISION_DECLINED_MEMBER
    assert authorize(prin(author_id=111), cfg_fc).decision == DECISION_AUTHORIZED

    # --- CODEOWNERS parse ---------------------------------------------------
    co = parse_codeowners("# c\n*  @seabbs @EpiAware/maintainers\n/x  @alice mail@x.io\n")
    assert co.users == frozenset({"seabbs", "alice"})
    assert co.teams == frozenset({"EpiAware/maintainers"})

    # --- ring buffer --------------------------------------------------------
    s = []
    for k in range(600):
        s = ring_add(s, f"ic:{k}", maxlen=500)
    assert len(s) == 500 and "ic:599" in s and "ic:0" not in s
    s2 = ring_add(["a", "b", "c"], "a", maxlen=500)
    assert s2 == ["b", "c", "a"]

    # --- org URL ------------------------------------------------------------
    assert is_org_url("https://github.com/EpiAware/EpiNow2/issues/1", "EpiAware")
    assert not is_org_url("https://evil.example/EpiAware/x/1", "EpiAware")
    assert not is_org_url("https://github.com/Other/x/1", "EpiAware")

    # --- YAML subset --------------------------------------------------------
    doc = parse_yaml(
        "org: EpiAware\n"
        "handle: epiaware-agent\n"
        "repos:\n"
        "  - name: EpiAware/EpiNow2\n"
        "    poll_mentions: true\n"
        "  - name: EpiAware/EpiAware.jl\n"
        "allowlist:\n"
        "  - { id: 12345, login: seabbs }\n"
        "  - 67890\n"
        "denylist:\n"
        "  - 11111\n"
        "teams: [EpiAware/maintainers, EpiAware/core]\n"
    )
    assert doc["org"] == "EpiAware"
    assert doc["repos"][0] == {"name": "EpiAware/EpiNow2", "poll_mentions": True}
    assert doc["repos"][1] == {"name": "EpiAware/EpiAware.jl"}
    assert doc["allowlist"][0] == {"id": 12345, "login": "seabbs"}
    assert doc["allowlist"][1] == 67890
    assert doc["denylist"] == [11111]
    assert doc["teams"] == ["EpiAware/maintainers", "EpiAware/core"]

    print("lib_mentions self-tests: OK")


if __name__ == "__main__":
    _selftest()
