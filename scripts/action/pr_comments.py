"""Post the action's findings on the pull request without churning the comments (#230, phase 2).

Imported by ``lint_changed_lines.py``. Standard library only, like the rest of
the action: it runs in the caller's workflow with whatever Python uv finds.

Two kinds of comment are kept up to date:

* **One summary comment** on the conversation, edited in place on every run.
  It is only created once there is something to say, so a clean pull request
  gets no comment at all.
* **One review comment per error**, on the line. Each carries a hidden key
  built from the file, the rule, the message with its numbers taken out, and
  its position among the findings that share all three. Lines moving, the
  flagged line being edited and the count in a message changing all leave the
  key alone, so the comment is edited (which notifies nobody) instead of being
  deleted and posted again. It is deleted when the finding is fixed.

A comment is only ever edited or deleted when it was written by the action's
own login *and* starts with the action's marker for this job, so a marker
quoted in somebody else's comment, or the comments of another safelint job on
the same pull request, are never touched.

The login is ``github-actions[bot]`` with the default token, or
``<slug>[bot]`` when an organisation's own app posts (#231). Moving to an app
leaves the earlier comments under the old login, which the app cannot edit as
its own. They are recognised by the same marker and deleted, and the app posts
its own in their place, once.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import html
import http.client
from itertools import product
import json
import re
from typing import TYPE_CHECKING, Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import quote
import urllib.request


if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence


class Mode:
    """Values of the ``comments`` input."""

    ERRORS = "errors"
    NONE = "none"
    ALL = (ERRORS, NONE)


# The login the default ``GITHUB_TOKEN`` posts as.
DEFAULT_LOGIN = "github-actions[bot]"

# GitHub refuses a comment body over 65536 characters; this leaves room for the marker.
BODY_LIMIT = 60000

# At 100 comments a page this reads up to 3000 of them, far more than any one
# job keeps, and it puts a bound on a pull request flooded by someone else.
MAX_PAGES = 30


class FindingLike(Protocol):
    """The parts of a finding this module reads (read-only, so a frozen dataclass satisfies it)."""

    @property
    def code(self) -> str:
        """The rule's code, such as ``SAFE101``."""

    @property
    def rule(self) -> str:
        """The rule's name."""

    @property
    def path(self) -> str:
        """The file, as safelint printed it."""

    @property
    def lineno(self) -> int:
        """The first line of the finding."""

    @property
    def end_lineno(self) -> int | None:
        """The last line of the finding, when it has a span."""

    @property
    def message(self) -> str:
        """What safelint said."""


class ApiError(Exception):
    """A GitHub API call failed. ``status`` is the HTTP status, or 0 when there was no response."""

    def __init__(self, status: int, message: str) -> None:
        """Record *status* alongside *message*."""
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Context:
    """The pull request the comments go on, and how to reach it."""

    api_url: str
    server_url: str
    repository: str
    number: int
    head_sha: str
    token: str
    scope: str
    max_comments: int = 50
    # Who the token posts as, and the logins whose comments this job left
    # earlier and now only deletes (the default token's, once an app posts).
    login: str = DEFAULT_LOGIN
    former: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Placement:
    """Where one error's review comment belongs, in the pull request head's coordinates.

    ``path`` is the file's real name in git, which is what the API wants;
    ``shown`` is the name as safelint printed it, which is what a person reads.
    ``line`` is ``None`` for a comment on the file rather than a line.
    """

    key: str
    path: str
    shown: str
    line: int | None
    title: str
    message: str
    # The finding's identity (:func:`finding_identity`). Findings sharing one
    # are matched to comments by line, so fixing one of them keeps the right
    # comment. Empty means the key alone identifies the finding.
    group: str = ""


@dataclass
class InlinePlan:
    """What to do to the review comments, worked out before any of it is done."""

    create: list[Placement] = field(default_factory=list)
    update: list[tuple[int, str]] = field(default_factory=list)
    delete: list[int] = field(default_factory=list)
    retire: list[int] = field(default_factory=list)
    kept: int = 0
    over_cap: int = 0
    # New comments GitHub would not take on the line or on the file.
    unplaced: int = 0
    # Comments under a former login that could not be deleted.
    stuck: int = 0


# ── Keys and markers ──────────────────────────────────────────────────────────


def scope_of(workflow: str, job: str, path: str) -> str:
    """Return the short id that keeps one job's comments apart from another's on the same pull request.

    *workflow* is the workflow's file, not its display name, which two files
    can share.
    """
    return hashlib.sha256(f"{workflow}\0{job}\0{path}".encode("utf-8", "surrogateescape")).hexdigest()[:8]


def finding_identity(finding: FindingLike) -> str:
    """Return what makes *finding* the same finding from push to push.

    The file, the code and the message with every run of digits replaced, so
    ``Function "load" is 72 lines`` and ``... is 75 lines`` are the same
    finding. Line numbers and the text of the flagged line are never part of it.
    """
    return "\0".join((finding.path, finding.code or finding.rule, re.sub(r"\d+", "N", finding.message)))


def ordinal_key(identity: str, ordinal: int) -> str:
    """Return the key of the *ordinal*-th finding down the file with *identity*."""
    return hashlib.sha256(f"{identity}\0{ordinal}".encode("utf-8", "surrogateescape")).hexdigest()[:16]


def finding_keys(findings: Sequence[FindingLike]) -> list[str]:
    """Return a key for each of *findings*, in the same order.

    Findings that share an identity are told apart by their order down the
    file. When one of them is fixed the order of the rest shifts, so
    :func:`plan_inline` matches them to comments by line rather than by key.
    """
    order = sorted(range(len(findings)), key=lambda index: (findings[index].lineno, findings[index].end_lineno or 0, index))
    seen: dict[str, int] = {}
    keys = [""] * len(findings)
    for index in order:
        identity = finding_identity(findings[index])
        ordinal = seen.get(identity, 0)
        seen[identity] = ordinal + 1
        keys[index] = ordinal_key(identity, ordinal)
    return keys


def summary_marker(scope: str) -> str:
    """Return the hidden first line of this job's summary comment."""
    return f"<!-- safelint:summary:{scope} -->"


def finding_marker(scope: str, key: str) -> str:
    """Return the hidden first line of the review comment for the finding *key*."""
    return f"<!-- safelint:finding:{scope}:{key} -->"


def author(comment: Mapping[str, object]) -> str | None:
    """Return the login that wrote *comment*."""
    user = comment.get("user")
    login = user.get("login") if isinstance(user, dict) else None
    return login if isinstance(login, str) else None


def own_key(comment: Mapping[str, object], scope: str, logins: frozenset[str] = frozenset({DEFAULT_LOGIN})) -> str | None:
    """Return the finding key of *comment* when this job wrote it as one of *logins*, else ``None``."""
    if author(comment) not in logins:
        return None
    match = re.match(r"<!-- safelint:finding:([0-9a-f]{8}):([0-9a-f]{16}) -->", str(comment.get("body", "")))
    return match.group(2) if match and match.group(1) == scope else None


def is_own_summary(comment: Mapping[str, object], scope: str, logins: frozenset[str] = frozenset({DEFAULT_LOGIN})) -> bool:
    """Whether *comment* is this job's summary comment, written as one of *logins*."""
    return author(comment) in logins and str(comment.get("body", "")).startswith(summary_marker(scope))


# ── Rendering ─────────────────────────────────────────────────────────────────


def code(text: str) -> str:
    """Return *text* as inert HTML inside ``<code>``: escaped, and on one line.

    Messages and paths come from the pull request. Inside an escaped code
    element none of it is read as markup, a link or a mention.
    """
    return f"<code>{html.escape(' '.join(text.split()), quote=True)}</code>"


def blob_link(context: Context, path: str, line: int | None) -> str:
    """Return the address of *path* (at *line*) in the pull request's head commit."""
    anchor = f"#L{line}" if line else ""
    return f"{context.server_url}/{context.repository}/blob/{context.head_sha}/{quote(path, safe='/')}{anchor}"


def inline_body(context: Context, placement: Placement, *, moved: bool) -> str:
    """Return the body of the review comment for *placement*.

    A comment that is no longer where the finding is (its lines moved, or
    GitHub marked it outdated) says where the finding is now. A comment that is
    still in place carries no link, so its body stays the same from push to
    push and is not edited for nothing.
    """
    lines = [finding_marker(context.scope, placement.key), f"**safelint** {code(placement.title)}", "", code(placement.message)]
    if moved:
        where = f"{placement.shown}:{placement.line}" if placement.line else placement.shown
        href = html.escape(blob_link(context, placement.path, placement.line), quote=True)
        lines += ["", f'This finding is now at <a href="{href}">{code(where)}</a>.']
    return "\n".join(lines)


def _is_moved(comment: Mapping[str, object], placement: Placement) -> bool:
    """Whether *comment* no longer sits where *placement* says the finding is."""
    if comment.get("path") != placement.path:
        return True
    if placement.line is None:
        return comment.get("subject_type") != "file"
    return comment.get("line") != placement.line


# ── Planning ──────────────────────────────────────────────────────────────────


_Ranked = list[tuple[int, Any]]


def _ordinals(desired: Sequence[Placement], depth: int) -> dict[str, tuple[str, int]]:
    """Map every key a group of *desired* findings could carry to ``(group, ordinal)``.

    A comment may carry the key of a higher ordinal than any finding has now
    (one of the group was fixed), so the table runs *depth* past the group's
    size. A placement with no group stands alone under its own key.
    """
    sizes: dict[str, int] = {}
    for placement in desired:
        sizes[placement.group] = sizes.get(placement.group, 0) + 1
    table = {placement.key: (placement.key, 0) for placement in desired if not placement.group}
    for group, size in sizes.items():
        table.update({ordinal_key(group, ordinal): (group, ordinal) for ordinal in range(size + depth) if group})
    return table


def _shown_line(comment: Mapping[str, object], placement: Placement) -> int | None:
    """Return the line GitHub shows *comment* on, when it can be compared with *placement*'s."""
    line = comment.get("line")
    if not isinstance(line, int) or placement.line is None or comment.get("path") != placement.path:
        return None
    return line


def _pair(comments: _Ranked, placements: _Ranked) -> tuple[list[tuple[Mapping[str, object], Placement]], list[Mapping[str, object]]]:
    """Pair one group's comments with its findings; return the pairs and the comments left over.

    GitHub moves a comment with its line as the pull request changes, so a
    comment is paired with the finding nearest the line it shows on. A
    comment GitHub marked outdated has no line, and those are paired in their
    order down the file, as the keys alone would pair them.
    """
    pairs = sorted(
        (abs(line - placement.line), abs(c_ord - p_ord), c_index, p_index)
        for (c_index, (c_ord, comment)), (p_index, (p_ord, placement)) in product(enumerate(comments), enumerate(placements))
        if (line := _shown_line(comment, placement)) is not None and placement.line is not None
    )
    chosen: dict[int, int] = {}
    for _, _, c_index, p_index in pairs:
        if c_index not in chosen and p_index not in chosen.values():
            chosen[c_index] = p_index
    rest_c = sorted((c_ord, c_index) for c_index, (c_ord, _) in enumerate(comments) if c_index not in chosen)
    rest_p = sorted((p_ord, p_index) for p_index, (p_ord, _) in enumerate(placements) if p_index not in chosen.values())
    chosen.update({c_index: p_index for (_, c_index), (_, p_index) in zip(rest_c, rest_p, strict=False)})
    matched = [(comments[c_index][1], placements[p_index][1]) for c_index, p_index in chosen.items()]
    left = [comments[c_index][1] for c_index in range(len(comments)) if c_index not in chosen]
    return matched, left


def _match(own: Sequence[tuple[Mapping[str, object], str]], desired: Sequence[Placement]) -> tuple[list[tuple[Mapping[str, object], Placement]], list[Mapping[str, object]]]:
    """Pair this job's comments (with their keys) with the findings that stand.

    Returns the pairs and the comments that pair with nothing: fixed findings,
    and second copies left by two runs that raced.
    """
    table = _ordinals(desired, len(own))
    placements: dict[str, _Ranked] = {}
    for placement in desired:
        group, ordinal = table.get(placement.key, (placement.key, 0))
        placements.setdefault(group, []).append((ordinal, placement))
    comments: dict[str, _Ranked] = {}
    left: list[Mapping[str, object]] = []
    for comment, key in own:
        if key not in table:
            left.append(comment)
            continue
        group, ordinal = table[key]
        comments.setdefault(group, []).append((ordinal, comment))
    matched: list[tuple[Mapping[str, object], Placement]] = []
    for group, ranked in comments.items():
        pairs, extra = _pair(ranked, placements.get(group, []))
        matched += pairs
        left += extra
    return matched, left


def plan_inline(context: Context, existing: Sequence[Mapping[str, object]], desired: Sequence[Placement]) -> InlinePlan:
    """Work out which review comments to create, edit and delete.

    A standing finding keeps its comment whatever the cap, so a new error can
    never push an old comment out. New comments are posted while the total is
    under ``max_comments``. Findings that share an identity are matched to
    comments by the line GitHub shows each comment on (:func:`_pair`), so
    fixing one of them keeps the others' comments and threads. A second
    comment for one finding (two runs that raced) is deleted. A comment this job left under a former login is
    retired, and its finding, if it stands, gets a new comment.
    """
    plan = InlinePlan()
    current = frozenset({context.login})
    former = context.former - current
    plan.retire = [int(str(comment.get("id", 0))) for comment in existing if own_key(comment, context.scope, former) is not None]
    own = [(comment, key) for comment in existing if (key := own_key(comment, context.scope, current)) is not None]
    matched, left = _match(own, desired)
    plan.delete = [int(str(comment.get("id", 0))) for comment in left]
    handled = {placement.key for _, placement in matched}
    plan.kept = len(matched)
    for comment, placement in matched:
        # A comment paired with another of its group's findings is given that
        # finding's key in the edit, so the next run pairs it the same way.
        body = inline_body(context, placement, moved=_is_moved(comment, placement))
        if body != comment.get("body"):
            plan.update.append((int(str(comment.get("id", 0))), body))
    room = max(context.max_comments - plan.kept, 0)
    # A finding whose comment is being moved to the new login was standing, so
    # it is replaced before any new finding takes a place under the cap.
    moving = {own_key(comment, context.scope, former) for comment in existing}
    fresh = sorted((placement for placement in desired if placement.key not in handled), key=lambda placement: placement.key not in moving)
    plan.create = fresh[:room]
    plan.over_cap = len(fresh) - len(plan.create)
    return plan


# ── The API ───────────────────────────────────────────────────────────────────


class GitHub:
    """A minimal GitHub REST client. *opener* is ``urllib.request.urlopen`` unless a test replaces it."""

    def __init__(self, context: Context, opener: Callable[..., Any] | None = None) -> None:
        """Reach the API described by *context* through *opener*."""
        self.context = context
        self.opener = opener or urllib.request.urlopen

    def call(self, method: str, path: str, payload: Mapping[str, object] | None = None) -> object:
        """Send one request and return the decoded JSON reply (``None`` for an empty one)."""
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(f"{self.context.api_url}{path}", data=data, method=method)  # noqa: S310
        request.add_header("Accept", "application/vnd.github+json")
        request.add_header("Authorization", f"Bearer {self.context.token}")
        request.add_header("X-GitHub-Api-Version", "2022-11-28")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with self.opener(request, timeout=30) as response:
                raw = response.read()
            # A reply cut short or not JSON is a failed call like any other, so
            # it reaches the caller's warning rather than failing the job.
            return json.loads(raw) if raw else None
        except HTTPError as err:
            raise ApiError(err.code, f"{method} {path}: HTTP {err.code} {err.reason}") from err
        except (URLError, OSError, http.client.HTTPException, ValueError) as err:
            raise ApiError(0, f"{method} {path}: {err}") from err

    def every_page(self, path: str) -> list[dict]:
        """Return every item of the list at *path*.

        Raises :class:`ApiError` when a page is not a list, or when the list
        runs past ``MAX_PAGES`` pages. A partial listing is never returned:
        a comment missing from it would be taken for one that does not exist,
        and posted again or left in place when it should go.
        """
        items: list[dict] = []
        for page in range(1, MAX_PAGES + 1):
            batch = self.call("GET", f"{path}?per_page=100&page={page}")
            if not isinstance(batch, list):
                msg = f"GET {path}: page {page} is not a list"
                raise ApiError(0, msg)
            items.extend(item for item in batch if isinstance(item, dict))
            if len(batch) < 100:
                return items
        msg = f"GET {path}: more than {MAX_PAGES * 100} comments, too many to read them all; not updating any"
        raise ApiError(0, msg)

    def fetch_is_current(self) -> bool:
        """Whether the pull request's head is still the commit this run linted.

        A run that finishes after a newer push must not overwrite the newer
        run's comments with its older findings.
        """
        context = self.context
        reply = self.call("GET", f"/repos/{context.repository}/pulls/{context.number}")
        head = reply.get("head") if isinstance(reply, dict) else None
        sha = head.get("sha") if isinstance(head, dict) else None
        return not context.head_sha or sha == context.head_sha


# ── Applying ──────────────────────────────────────────────────────────────────


def retire(github: GitHub, path: str) -> bool:
    """Delete the comment at *path*, left under a former login, and say whether it is gone.

    Deleting another account's comment needs more than posting does, so a
    refusal is counted rather than raised: it must not stop this job's own
    comments being brought up to date.
    """
    try:
        github.call("DELETE", path)
    except ApiError as err:
        return err.status == 404
    return True


def read_comments(github: GitHub) -> tuple[list[dict], list[dict]]:
    """Return the pull request's conversation comments and review comments, both read in full.

    Both are read before anything is changed, so a listing that fails leaves
    every comment as it was rather than half brought up to date.
    """
    context = github.context
    base = f"/repos/{context.repository}"
    return github.every_page(f"{base}/issues/{context.number}/comments"), github.every_page(f"{base}/pulls/{context.number}/comments")


def post_summary(github: GitHub, body: str, *, worth_posting: bool, comments: Sequence[Mapping[str, object]] | None = None) -> int:
    """Edit this job's summary comment to *body*, or create it when there is something to say.

    *comments* is the conversation as :func:`read_comments` read it (read
    here when not given). Returns how many summaries under a former login
    could not be deleted.
    """
    context = github.context
    issue = f"/repos/{context.repository}/issues/{context.number}/comments"
    text = f"{summary_marker(context.scope)}\n{body}"[:BODY_LIMIT]
    if comments is None:
        comments = github.every_page(issue)
    current_login = frozenset({context.login})
    own = [comment for comment in comments if is_own_summary(comment, context.scope, current_login)]
    former = [comment for comment in comments if is_own_summary(comment, context.scope, context.former - current_login)]
    stuck = sum(not retire(github, f"/repos/{context.repository}/issues/comments/{old.get('id')}") for old in former)
    # A second copy is left by two runs that raced; only the first is kept.
    for extra in own[1:]:
        github.call("DELETE", f"/repos/{context.repository}/issues/comments/{extra.get('id')}")
    current = own[0] if own else None
    if current is None:
        if worth_posting:
            github.call("POST", issue, {"body": text})
        return stuck
    if current.get("body") != text:
        github.call("PATCH", f"/repos/{context.repository}/issues/comments/{current.get('id')}", {"body": text})
    return stuck


def _post_unless_refused(github: GitHub, path: str, payload: Mapping[str, object]) -> bool:
    """POST *payload*, and say whether GitHub took it. A 422 (it will not take that place) is not raised."""
    try:
        github.call("POST", path, payload)
    except ApiError as err:
        if err.status != 422:
            raise
        return False
    return True


def _create(github: GitHub, placement: Placement) -> bool:
    """Post the review comment for *placement*, on the file when GitHub will not take the line.

    Returns ``False`` when GitHub takes neither, so one finding it will not
    place does not stop the comments after it.
    """
    context = github.context
    pulls = f"/repos/{context.repository}/pulls/{context.number}/comments"
    payload: dict[str, object] = {"commit_id": context.head_sha, "path": placement.path, "body": inline_body(context, placement, moved=False)}
    # The line, when there is one; else (or when the line is not part of the
    # pull request's diff as GitHub computes it) the file, saying where.
    if placement.line is not None and _post_unless_refused(github, pulls, {**payload, "line": placement.line, "side": "RIGHT"}):
        return True
    moved = placement.line is not None
    return _post_unless_refused(github, pulls, {**payload, "body": inline_body(context, placement, moved=moved), "subject_type": "file"})


def post_inline(github: GitHub, desired: Sequence[Placement], existing: Sequence[Mapping[str, object]] | None = None) -> InlinePlan:
    """Bring the review comments in line with *desired* and return what was planned.

    *existing* is the review comments as :func:`read_comments` read them (read
    here when not given).
    """
    context = github.context
    if existing is None:
        existing = github.every_page(f"/repos/{context.repository}/pulls/{context.number}/comments")
    plan = plan_inline(context, existing, desired)
    plan.stuck = sum(not retire(github, f"/repos/{context.repository}/pulls/comments/{comment_id}") for comment_id in plan.retire)
    for comment_id in plan.delete:
        github.call("DELETE", f"/repos/{context.repository}/pulls/comments/{comment_id}")
    for comment_id, body in plan.update:
        github.call("PATCH", f"/repos/{context.repository}/pulls/comments/{comment_id}", {"body": body})
    plan.unplaced = sum(not _create(github, placement) for placement in plan.create)
    return plan
