"""Compositional, zero-dependency soft-claim intent detector for OSS issue/PR comments.

Replaces brittle single-regex keyword lists with a linear-time, negation-aware
clause analyzer that strips quoted Markdown/code blocks, filters out invitations
and questions, and combines:
  1. Explicit bot/assignment commands (`take`, `/take`, `/assign`, `dibs`, `assign me`),
  2. First-person commitment frames (stance + action verb + target/follow-up), and
  3. In-progress artifact frames (`have a local patch`, `drafted a PR`, `started a fix`).
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any

_FENCED_CODE_RE = re.compile(r"```.*?```", re.DOTALL)
_CLAUSE_SPLIT_RE = re.compile(r"[\n.!?;]+")
_WORD_RE = re.compile(r"[a-z0-9_/'’-]+")
_UNCHECKED_BOX_RE = re.compile(r"^(?:[-*+]\s+)?\[\s\]\s+")
_CHECKED_BOX_RE = re.compile(r"^(?:[-*+]\s+)?\[[xX]\]\s+")
_FIELD_PREFIX_RE = re.compile(r"^[a-z][a-z0-9 _-]{1,32}:\s+")

# Bot commands & direct assignment requests (matched on short lines or clean clauses)
_EXACT_BOT_COMMANDS = frozenset(
    {
        "take",
        "/take",
        "take this",
        "/claim",
        "claim",
        "/assign",
        "/assign-me",
        "dibs",
        "on it",
        "i got this",
        "i've got this",
        "ive got this",
    }
)

_ASSIGN_REQUEST_PHRASES = (
    "assign me",
    "assign this to me",
    "assign it to me",
    "assign to me",
    "please assign",
    "could you assign",
    "can you assign",
    "rustbot claim",
    "bot claim",
)

# Clauses expressing negation, release, invitation to others, or inquiry -> NEVER a claim
_GUARD_PHRASES = (
    "not working on",
    "no longer working",
    "not started",
    "haven't started",
    "have not started",
    "didn't work on",
    "not fixing",
    "won't fix",
    "will not fix",
    "not going to",
    "not planning to",
    "don't plan to",
    "do not plan to",
    "won't be able to",
    "will not be able to",
    "can't work on",
    "cannot work on",
    "can't take",
    "cannot take",
    "unable to work",
    "unable to take",
    "stepping back",
    "freeing this up",
    "up for grabs",
    "open for grabs",
    "unassign me",
    "feel free to",
    "anyone can",
    "anyone else",
    "anyone want",
    "anyone interested",
    "anyone working",
    "anyone taking",
    "anyone planning",
    "someone wants",
    "someone else",
    "someone working",
    "if anyone",
    "if someone",
    "would anyone",
    "is anyone",
    "is someone",
    "you can take",
    "you are welcome to",
    "welcome to take",
    "welcome to pick",
    "welcome to work",
    "happy to review",
    "glad to review",
    "ping me if",
    "let me know if you",
    "good first issue",
    "would love a pr",
    "pr welcome",
    "prs welcome",
    "contributions welcome",
)

_FIRST_PERSON = frozenset(
    {
        "i",
        "i'm",
        "im",
        "i'll",
        "ill",
        "i'd",
        "id",
        "i've",
        "ive",
        "we",
        "we're",
        "we'll",
        "we've",
        "my",
        "me",
        "myself",
    }
)

_IMPLICIT_VOLUNTEER_STARTS = (
    "happy to ",
    "glad to ",
    "keen to ",
    "planning to ",
    "plan to ",
    "going to ",
    "working on ",
    "looking into ",
    "taking ",
    "picking up ",
    "grabbing ",
    "started ",
    "starting ",
    "drafted ",
    "drafting ",
    "preparing ",
    "opened ",
    "opening ",
    "submitted ",
    "submitting ",
    "let me ",
    "will ",
    "can take",
    "can work on",
    "can fix",
    "can handle",
    "can pick",
)

_INTENT_MODALS = frozenset(
    {
        "will",
        "plan",
        "planning",
        "planned",
        "intend",
        "intending",
        "going",
        "like",
        "love",
        "happy",
        "glad",
        "keen",
        "want",
        "wanting",
        "hoping",
        "hope",
        "aim",
        "aiming",
        "looking",
        "trying",
        "starting",
        "started",
        "preparing",
        "about",
        "mind",
        "could",
        "can",
        "let",
    }
)

_CLAIM_ACTIONS = frozenset(
    {
        "take",
        "taking",
        "claim",
        "claiming",
        "grab",
        "grabbing",
        "pick",
        "picking",
        "tackle",
        "tackling",
        "handle",
        "handling",
        "work",
        "working",
        "contribute",
        "contributing",
        "implement",
        "implementing",
        "fix",
        "fixing",
        "patch",
        "patching",
        "solve",
        "solving",
        "address",
        "addressing",
        "open",
        "opening",
        "submit",
        "submitting",
        "prepare",
        "preparing",
        "draft",
        "drafting",
        "prototype",
        "prototyping",
        "write",
        "writing",
        "do",
        "doing",
    }
)

_CLAIM_TARGETS = frozenset(
    {
        "this",
        "it",
        "that",
        "one",
        "issue",
        "bug",
        "ticket",
        "task",
        "pr",
        "pull",
        "fix",
        "patch",
        "branch",
        "draft",
        "solution",
        "implementation",
        "change",
        "changes",
        "follow-up",
        "followup",
        "independently",
        "locally",
        "local",
    }
)

_ARTIFACT_VERBS = frozenset(
    {
        "have",
        "got",
        "wrote",
        "written",
        "made",
        "built",
        "created",
        "pushed",
        "drafted",
        "opened",
        "opening",
        "submitted",
        "submitting",
        "started",
        "prototyped",
        "prototyping",
        "working",
        "preparing",
    }
)

_ARTIFACT_NOUNS = frozenset(
    {
        "patch",
        "fix",
        "pr",
        "pull",
        "branch",
        "draft",
        "implementation",
        "solution",
        "prototype",
        "wip",
    }
)

_INQUIRY_STARTS = ("is ", "are ", "does ", "did ", "has ", "have any", "was ", "who ", "what ", "why ", "when ", "where ")


@dataclass(frozen=True)
class ClaimMatch:
    kind: str  # "bot_command" | "commitment" | "artifact"
    excerpt: str


def _strip_markdown_noise(text: str) -> str:
    """Remove fenced code blocks, quoted lines (`> ...`), and unchecked issue-template boxes (`- [ ] ...`)."""
    no_code = _FENCED_CODE_RE.sub(" ", text or "")
    kept_lines: list[str] = []
    for raw_line in no_code.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith(">"):
            continue
        if _UNCHECKED_BOX_RE.match(stripped):
            continue
        stripped = _CHECKED_BOX_RE.sub("", stripped)
        kept_lines.append(stripped)
    return "\n".join(kept_lines)


def _normalize_clause(clause: str) -> tuple[str, list[str]]:
    norm = clause.replace("’", "'").replace("`", " ").strip().lower()
    norm = " ".join(norm.split())
    norm = _FIELD_PREFIX_RE.sub("", norm)
    tokens = _WORD_RE.findall(norm)
    return norm, tokens


def _has_guard(norm: str) -> bool:
    for phrase in _GUARD_PHRASES:
        if phrase in norm:
            return True
    # Polite inquiry like "is there a fix?" or "who is working on this?"
    if any(norm.startswith(prefix) for prefix in _INQUIRY_STARTS):
        return True
    return False


def _format_excerpt(raw_clause: str, max_len: int = 72) -> str:
    cleaned = " ".join(raw_clause.strip().split())
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 1].rstrip() + "…"


def detect_claim_in_text(text: str) -> ClaimMatch | None:
    """Detect contributor claim intent in an issue or PR comment without brittle regexes."""
    cleaned_body = _strip_markdown_noise(text)
    if not cleaned_body:
        return None

    for raw_clause in _CLAUSE_SPLIT_RE.split(cleaned_body):
        norm, tokens = _normalize_clause(raw_clause)
        if not norm or not tokens:
            continue

        # 1. Exact bot commands / short claim lines (`take`, `/take`, `/assign`, `dibs`, `on it`)
        if norm in _EXACT_BOT_COMMANDS:
            return ClaimMatch(kind="bot_command", excerpt=_format_excerpt(raw_clause))

        if _has_guard(norm):
            continue

        # Direct assignment request phrases (`please assign me`, `@rustbot claim`)
        if any(phrase in norm for phrase in _ASSIGN_REQUEST_PHRASES):
            return ClaimMatch(kind="bot_command", excerpt=_format_excerpt(raw_clause))

        # Ignore long prose paragraphs (>40 tokens in one clause is usually technical discussion)
        if len(tokens) > 40:
            continue

        tok_set = set(tokens)
        has_first_person = bool(tok_set & _FIRST_PERSON)
        has_implicit_start = any(norm.startswith(prefix) for prefix in _IMPLICIT_VOLUNTEER_STARTS)

        if not (has_first_person or has_implicit_start):
            continue

        # 2. In-progress artifact frame (`I have a local patch`, `drafted a PR`, `working on a fix`, `have it working locally`)
        if (tok_set & {"have", "got", "already"}) and ("working" in tok_set) and (tok_set & {"locally", "local"}):
            return ClaimMatch(kind="artifact", excerpt=_format_excerpt(raw_clause))
        if (tok_set & _ARTIFACT_VERBS) and (tok_set & _ARTIFACT_NOUNS):
            # Guard against passive observations like "I have a bug in my PR" -> require claim-like verb or local/wip/draft/fix/patch
            if (tok_set & {"patch", "fix", "draft", "wip", "prototype", "solution", "implementation"}) or (
                tok_set & {"opened", "opening", "submitted", "submitting", "drafted", "pushed", "preparing", "working", "started"}
            ):
                return ClaimMatch(kind="artifact", excerpt=_format_excerpt(raw_clause))

        # 3. Compositional commitment frame:
        #    (first-person / volunteer start) + (intent modal OR progressive action) + action + target/follow-up
        has_action = bool(tok_set & _CLAIM_ACTIONS)
        has_modal = bool(tok_set & _INTENT_MODALS) or any(t in {"i'll", "ill", "i'd", "id", "we'll", "i'm", "im", "we're"} for t in tokens)
        has_target = bool(tok_set & _CLAIM_TARGETS) or ("follow up" in norm)

        if has_action and has_target and (has_modal or has_implicit_start or bool(tok_set & {"taking", "working", "picking", "grabbing", "tackling", "handling", "implementing", "contributing", "opening", "submitting"})):
            # Guard against casual browsing ("I'll take a look at this") without fix/patch/PR intent
            if ("take a look" in norm or "taking a look" in norm) and not (
                tok_set & {"fix", "fixing", "patch", "patching", "pr", "pull", "implement", "implementing", "contribute", "contributing"}
            ):
                continue
            # Guard against generic non-claim sentences like "I did that test" or "I do this in Python"
            if tok_set & {"do", "doing"} and not (has_modal and (("follow" in norm) or ("this" in tok_set) or ("that" in tok_set)) and ("like" in tok_set or "will" in tok_set or "plan" in tok_set or "planning" in tok_set or "happy" in tok_set or "can" in tok_set or "i'll" in tok_set or "i'd" in tok_set)):
                continue
            return ClaimMatch(kind="commitment", excerpt=_format_excerpt(raw_clause))

    return None


def extract_claim_signals(
    comments: list[dict[str, Any]],
    *,
    issue_body: str = "",
    issue_author: str = "",
    max_signals: int = 5,
) -> list[str]:
    """Detect informal contributor claim intent across an issue body and GitHub issue/PR comments."""
    signals: list[str] = []
    seen_authors: set[str] = set()

    # Scan the issue body itself (catches e.g. DataFusion's "Willingness to contribute: I plan to contribute a fix...")
    if issue_body:
        body_match = detect_claim_in_text(issue_body)
        if body_match is not None:
            author = str(issue_author or "author").strip()
            low_author = author.lower()
            if not (low_author.endswith("[bot]") or low_author.endswith("-bot")):
                seen_authors.add(low_author)
                signals.append(f"@{author} (issue body): '{body_match.excerpt}'")

    for cm in comments:
        if len(signals) >= max_signals:
            break
        if not isinstance(cm, dict):
            continue
        body = str(cm.get("body") or "")
        match = detect_claim_in_text(body)
        if match is None:
            continue
        user = cm.get("user") or {}
        login = str(user.get("login") or "contributor").strip()
        low_login = login.lower()
        if low_login.endswith("[bot]") or low_login.endswith("-bot"):
            continue
        if low_login in seen_authors:
            continue
        seen_authors.add(low_login)
        signals.append(f"@{login} commented: '{match.excerpt}'")
    return signals


# --- Compositional Maintainer Deprecation / Roadmap Hold Detector ---

_DEPRECATION_GUARD_PHRASES = (
    "not deprecated",
    "not deprecating",
    "not going to deprecate",
    "not going to remove",
    "won't deprecate",
    "will not deprecate",
    "won't remove",
    "will not remove",
    "not obsolete",
    "still maintained",
    "still supported",
    "don't deprecate",
    "do not deprecate",
    "avoid deprecating",
)

_DEPRECATION_PHRASES = (
    "being deprecated",
    "is deprecated",
    "are deprecated",
    "will be deprecated",
    "plan to deprecate",
    "planning to deprecate",
    "going to deprecate",
    "deprecated in favor of",
    "deprecate this",
    "deprecating this",
    "deprecate the",
    "deprecating the",
    "phasing out",
    "phase out",
    "moving away from",
    "move away from",
    "scheduled for removal",
    "planned for removal",
    "going to remove",
    "plan to remove",
    "planning to remove",
    "will remove",
    "being removed",
    "to be removed",
    "superseded by",
    "replaced by",
    "no longer maintained",
    "no longer supported",
    "end of life",
    "eol",
    "is obsolete",
    "now obsolete",
    "closing as obsolete",
    "obsoleted by",
)

_ROADMAP_HOLD_PHRASES = (
    "not worth fixing",
    "not worth changing",
    "hold off on",
    "wait for the rewrite",
    "being rewritten",
    "in the middle of rewriting",
    "redesigning this",
    "complete redesign",
    "major refactor underway",
    "won't accept",
    "will not accept",
    "on the roadmap to remove",
    "on the roadmap to replace",
    "roadmap is to remove",
    "roadmap is to replace",
    "roadmap is to deprecate",
)

_MAINTAINER_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})


@dataclass(frozen=True)
class DeprecationMatch:
    kind: str  # "deprecation" | "roadmap_hold"
    excerpt: str


def detect_deprecation_in_text(text: str) -> DeprecationMatch | None:
    """Detect deprecation, obsolescence, or roadmap-hold signals in a comment without brittle regexes."""
    cleaned_body = _strip_markdown_noise(text)
    if not cleaned_body:
        return None

    for raw_clause in _CLAUSE_SPLIT_RE.split(cleaned_body):
        norm, tokens = _normalize_clause(raw_clause)
        if not norm or not tokens or len(tokens) > 50:
            continue
        if any(norm.startswith(prefix) for prefix in _INQUIRY_STARTS):
            continue
        if any(guard in norm for guard in _DEPRECATION_GUARD_PHRASES):
            continue
        if any(phrase in norm for phrase in _DEPRECATION_PHRASES):
            return DeprecationMatch(kind="deprecation", excerpt=_format_excerpt(raw_clause, max_len=90))
        if any(phrase in norm for phrase in _ROADMAP_HOLD_PHRASES):
            return DeprecationMatch(kind="roadmap_hold", excerpt=_format_excerpt(raw_clause, max_len=90))
        # Compositional fallback: deprecation/removal intent verb + target/timeframe
        tok_set = set(tokens)
        if (tok_set & {"deprecate", "deprecating", "deprecated", "obsolete", "sunset", "sunsetting"}) and (
            tok_set & {"soon", "future", "release", "version", "roadmap", "favor", "favour", "replace", "replaced", "remove", "removed", "removing", "module", "crate", "api", "feature", "command", "script", "legacy"}
        ):
            return DeprecationMatch(kind="deprecation", excerpt=_format_excerpt(raw_clause, max_len=90))
    return None


def extract_deprecation_signals(
    comments: list[dict[str, Any]],
    *,
    governance_logins: set[str] | frozenset[str] | None = None,
    max_signals: int = 3,
) -> list[str]:
    """Extract maintainer/committer deprecation or roadmap-hold signals from issue comments."""
    gov_low = {g.strip().lower() for g in (governance_logins or set()) if g and g.strip()}
    signals: list[str] = []
    seen_authors: set[str] = set()
    for cm in comments:
        if len(signals) >= max_signals:
            break
        if not isinstance(cm, dict):
            continue
        user = cm.get("user") or {}
        login = str(user.get("login") or "").strip()
        low_login = login.lower()
        if not login or low_login.endswith("[bot]") or low_login.endswith("-bot"):
            continue
        assoc = str(cm.get("author_association") or "").strip().upper()
        is_maintainer = assoc in _MAINTAINER_ASSOCIATIONS or low_login in gov_low
        if not is_maintainer:
            continue
        match = detect_deprecation_in_text(str(cm.get("body") or ""))
        if match is None or low_login in seen_authors:
            continue
        seen_authors.add(low_login)
        role_label = assoc.lower() if assoc in _MAINTAINER_ASSOCIATIONS else "maintainer"
        signals.append(f"@{login} ({role_label}): '{match.excerpt}'")
    return signals
