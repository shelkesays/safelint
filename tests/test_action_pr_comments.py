"""Tests for the action's pull request comments: ``scripts/action/pr_comments.py`` and its use by the entry point.

The GitHub API is replaced by :class:`_FakeApi`, an in-memory stand-in that
keeps comments the way GitHub does (ids, logins, bodies, positions). The
property that matters most is checked end to end: running the action again on
an unchanged pull request writes nothing, and a push that only moves lines
edits a comment rather than deleting and reposting it.
"""

from __future__ import annotations

from email.message import Message
import hashlib
import json
import re
from typing import TYPE_CHECKING, Any, Self
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.test_action_lint_changed_lines import _BARE, _commit, _git, _Project, _run_main, _write, action


if TYPE_CHECKING:
    from pathlib import Path
    import urllib.request


pr_comments = action.pr_comments
_BOT = "github-actions[bot]"
_APP = "acme-lint[bot]"


@pytest.fixture()
def project(tmp_path: Path) -> _Project:
    """A merged pull request checkout in a fresh repository."""
    return _Project(tmp_path.joinpath("repo"))


class _Reply:
    """What ``urlopen`` returns: a context manager with ``read``."""

    def __init__(self, raw: bytes) -> None:
        self.raw = raw

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def read(self) -> bytes:
        return self.raw


class _FakeApi:
    """An in-memory GitHub holding one pull request's comments."""

    def __init__(self) -> None:
        self.issue: list[dict] = []
        self.review: list[dict] = []
        self.calls: list[tuple[str, str, dict | None]] = []
        self.fail: dict[tuple[str, str], int] = {}
        self.diff_lines: set[int] | None = None
        self.next_id = 100
        # Who the token posts as: the default token's bot, or an app's.
        self.login = _BOT
        # The pull request's current head, which a run checks before writing.
        self.head = "abc123"
        # Heads to report on successive checks, before falling back to ``head``.
        self.heads: list[str] = []
        # Files GitHub will not take any review comment on.
        self.refused_paths: set[str] = set()
        # What ``GET /user`` says, or ``None`` for a token that cannot say.
        self.user: str | None = None
        self.routes = (
            ("GET", r"/pulls/\d+$", lambda _m, _p: {"head": {"sha": self.heads.pop(0) if self.heads else self.head}}),
            ("GET", r"/user$", lambda _m, _p: self._user()),
            ("GET", r"/issues/\d+/comments$", lambda _m, _p: self.issue),
            ("POST", r"/issues/\d+/comments$", lambda _m, p: self._add(self.issue, p)),
            ("PATCH", r"/issues/comments/(\d+)$", lambda m, p: self._edit(self.issue, m, p)),
            ("GET", r"/pulls/\d+/comments$", lambda _m, _p: self.review),
            ("POST", r"/pulls/\d+/comments$", lambda _m, p: self._review(p)),
            ("PATCH", r"/pulls/comments/(\d+)$", lambda m, p: self._edit(self.review, m, p)),
            ("DELETE", r"/pulls/comments/(\d+)$", lambda m, _p: self._drop(m)),
            ("DELETE", r"/issues/comments/(\d+)$", lambda m, _p: self._drop_issue(m)),
        )

    def writes(self) -> list[tuple[str, str, dict | None]]:
        return [call for call in self.calls if call[0] != "GET"]

    def __call__(self, request: urllib.request.Request, timeout: float) -> _Reply:
        assert timeout > 0
        assert request.get_header("Authorization") == "Bearer secret-token"
        url = urlsplit(request.full_url)
        method = request.get_method()
        payload = json.loads(request.data) if isinstance(request.data, bytes) else None
        self.calls.append((method, url.path, payload))
        status = next((code for (verb, fragment), code in self.fail.items() if verb == method and fragment in url.path), None)
        if status is not None:
            raise HTTPError(request.full_url, status, "refused", Message(), None)
        if method == "GET" and parse_qs(url.query).get("page", ["1"]) != ["1"]:
            return _Reply(b"[]")
        reply = self._route(method, url.path, payload or {})
        return _Reply(b"" if reply is None else json.dumps(reply).encode())

    def _route(self, method: str, path: str, payload: dict) -> object:
        for route_method, pattern, handler in self.routes:
            match = re.search(pattern, path)
            if route_method == method and match:
                return handler(match, payload)
        msg = f"no route for {method} {path}"
        raise AssertionError(msg)

    def _user(self) -> dict:
        if self.user is None:
            url = "https://api.example.test/user"
            raise HTTPError(url, 403, "Resource not accessible by integration", Message(), None)
        return {"login": self.user}

    def _add(self, store: list[dict], payload: dict, **extra: object) -> dict:
        self.next_id += 1
        comment = {"id": self.next_id, "body": payload["body"], "user": {"login": self.login}, **extra}
        store.append(comment)
        return comment

    def _review(self, payload: dict) -> dict:
        if payload["path"] in self.refused_paths:
            url = "https://api.example.test"
            raise HTTPError(url, 422, "path not in the pull request", Message(), None)
        line = payload.get("line")
        if line is not None and self.diff_lines is not None and line not in self.diff_lines:
            url = "https://api.example.test"
            raise HTTPError(url, 422, "line not in diff", Message(), None)
        return self._add(self.review, payload, path=payload["path"], line=line, subject_type=payload.get("subject_type", "line"))

    def _edit(self, store: list[dict], match: re.Match[str], payload: dict) -> dict:
        comment = next(item for item in store if item["id"] == int(match.group(1)))
        comment["body"] = payload["body"]
        return comment

    def _drop(self, match: re.Match[str]) -> None:
        self.review = [item for item in self.review if item["id"] != int(match.group(1))]

    def _drop_issue(self, match: re.Match[str]) -> None:
        self.issue = [item for item in self.issue if item["id"] != int(match.group(1))]


def _context(**overrides: object) -> Any:
    values: dict[str, object] = {
        "api_url": "https://api.example.test",
        "server_url": "https://example.test",
        "repository": "o/r",
        "number": 7,
        "head_sha": "abc123",
        "token": "secret-token",
        "scope": "0123abcd",
        "max_comments": 50,
    }
    values.update(overrides)
    return pr_comments.Context(**values)


def _placement(key: str = "a" * 16, line: int | None = 4, **overrides: object) -> Any:
    values: dict[str, object] = {"key": key, "path": "a.py", "shown": "a.py", "line": line, "title": "SAFE201 bare_except", "message": "Bare except"}
    values.update(overrides)
    return pr_comments.Placement(**values)


def _finding(**overrides: object) -> object:
    values: dict[str, object] = {
        "code": "SAFE101",
        "rule": "function_length",
        "severity": "error",
        "path": "a.py",
        "lineno": 3,
        "end_lineno": 80,
        "column_start": None,
        "message": 'Function "load" is 78 lines (max 60)',
    }
    values.update(overrides)
    return action.Finding(**values)


def _own(body: str, **extra: object) -> dict:
    return {"id": extra.pop("id", 1), "body": body, "user": {"login": _BOT}, **extra}


# ── Keys and markers ──────────────────────────────────────────────────────────


def test_scope_differs_per_job_and_checkout() -> None:
    scope = pr_comments.scope_of("ci", "lint", "")
    assert re.fullmatch(r"[0-9a-f]{8}", scope)
    assert scope == pr_comments.scope_of("ci", "lint", "")
    assert scope != pr_comments.scope_of("ci", "lint-js", "")
    assert scope != pr_comments.scope_of("ci", "lint", "sub")


def test_finding_key_survives_lines_moving_and_the_count_changing() -> None:
    before = pr_comments.finding_keys([_finding()])
    after = pr_comments.finding_keys([_finding(lineno=9, end_lineno=95, message='Function "load" is 87 lines (max 60)')])
    assert before == after


def test_finding_key_tells_apart_files_rules_and_names() -> None:
    keys = pr_comments.finding_keys([_finding(), _finding(path="b.py"), _finding(code="SAFE102"), _finding(message='Function "save" is 78 lines (max 60)')])
    assert len(set(keys)) == 4


def test_findings_sharing_an_identity_are_keyed_by_their_order_down_the_file() -> None:
    first, second = _finding(lineno=3), _finding(lineno=90, end_lineno=170)
    keys = pr_comments.finding_keys([second, first])
    assert keys == list(reversed(pr_comments.finding_keys([first, second])))
    assert keys[0] != keys[1]


def test_own_key_needs_the_login_the_marker_at_the_start_and_this_scope() -> None:
    marker = pr_comments.finding_marker("0123abcd", "f" * 16)
    assert pr_comments.own_key(_own(marker + "\nbody"), "0123abcd") == "f" * 16
    assert pr_comments.own_key(_own(marker), "ffffffff") is None
    assert pr_comments.own_key({"body": marker, "user": {"login": "someone"}}, "0123abcd") is None
    assert pr_comments.own_key(_own(f"> quoting\n{marker}"), "0123abcd") is None
    assert pr_comments.own_key({"body": marker, "user": None}, "0123abcd") is None


def test_is_own_summary() -> None:
    marker = pr_comments.summary_marker("0123abcd")
    assert pr_comments.is_own_summary(_own(marker + "\n<h2>"), "0123abcd")
    assert not pr_comments.is_own_summary({"body": marker, "user": {"login": "someone"}}, "0123abcd")
    assert not pr_comments.is_own_summary(_own(pr_comments.summary_marker("ffffffff")), "0123abcd")


# ── Rendering ─────────────────────────────────────────────────────────────────


def test_code_keeps_untrusted_text_inert() -> None:
    assert pr_comments.code('<img src=x> @someone\n"x"') == "<code>&lt;img src=x&gt; @someone &quot;x&quot;</code>"


def test_blob_link_encodes_the_path() -> None:
    link = pr_comments.blob_link(_context(), "dir/a b#c.py", 12)
    assert link == "https://example.test/o/r/blob/abc123/dir/a%20b%23c.py#L12"
    assert pr_comments.blob_link(_context(), "a.py", None).endswith("/a.py")


def test_inline_body_in_place_has_no_link_and_moved_says_where() -> None:
    context = _context()
    still = pr_comments.inline_body(context, _placement(), moved=False)
    assert still.startswith(pr_comments.finding_marker("0123abcd", "a" * 16) + "\n")
    assert "href" not in still
    moved = pr_comments.inline_body(context, _placement(), moved=True)
    assert 'This finding is now at <a href="https://example.test/o/r/blob/abc123/a.py#L4"><code>a.py:4</code></a>.' in moved
    on_file = pr_comments.inline_body(context, _placement(line=None), moved=True)
    assert "<code>a.py</code></a>" in on_file


# ── Planning ──────────────────────────────────────────────────────────────────


def _standing(placement: object, comment_id: int = 1, **position: object) -> dict:
    where = {"path": "a.py", "line": 4, "subject_type": "line", **position}
    return _own(pr_comments.inline_body(_context(), placement, moved=False), id=comment_id, **where)


def test_plan_leaves_a_comment_in_place_alone() -> None:
    placement = _placement()
    plan = pr_comments.plan_inline(_context(), [_standing(placement)], [placement])
    assert (plan.create, plan.update, plan.delete, plan.kept) == ([], [], [], 1)


def test_plan_edits_a_comment_whose_finding_moved() -> None:
    placement = _placement(line=9)
    plan = pr_comments.plan_inline(_context(), [_standing(_placement())], [placement])
    assert plan.update == [(1, pr_comments.inline_body(_context(), placement, moved=True))]
    outdated = pr_comments.plan_inline(_context(), [_standing(_placement(), line=None)], [_placement()])
    assert len(outdated.update) == 1


def test_plan_edits_a_file_comment_only_when_it_is_not_on_the_file() -> None:
    on_file = _placement(line=None)
    assert pr_comments.plan_inline(_context(), [_standing(on_file, line=None, subject_type="file")], [on_file]).update == []
    assert len(pr_comments.plan_inline(_context(), [_standing(on_file)], [on_file]).update) == 1
    assert len(pr_comments.plan_inline(_context(), [_standing(on_file, path="b.py", subject_type="file")], [on_file]).update) == 1


def test_plan_deletes_fixed_findings_and_duplicates_but_not_other_peoples_comments() -> None:
    placement = _placement()
    fixed = _standing(_placement(key="b" * 16), comment_id=2)
    foreign = {"id": 3, "body": pr_comments.finding_marker("0123abcd", "c" * 16), "user": {"login": "someone"}}
    plan = pr_comments.plan_inline(_context(), [_standing(placement), fixed, foreign, _standing(placement, comment_id=4)], [placement])
    assert sorted(plan.delete) == [2, 4]


_GROUP = "a.py\0SAFE201\0Bare except"


def _twin(ordinal: int, line: int | None) -> Any:
    """The *ordinal*-th of a group of identical findings, at *line*."""
    return _placement(key=pr_comments.ordinal_key(_GROUP, ordinal), line=line, group=_GROUP)


def _twin_comment(ordinal: int, line: int | None, comment_id: int) -> dict:
    """The comment a run left for ``_twin(ordinal, line)``, now shown by GitHub at *line*."""
    return _standing(_twin(ordinal, line or 1), comment_id=comment_id, line=line)


def test_keys_are_unchanged_so_an_upgrade_reposts_nothing() -> None:
    """``ordinal_key`` hashes exactly what the first version of ``finding_keys`` hashed."""
    finding = _finding()
    raw = "\0".join(("a.py", "SAFE101", 'Function "load" is N lines (max N)', "0"))
    assert pr_comments.finding_keys([finding]) == [hashlib.sha256(raw.encode()).hexdigest()[:16]]
    assert pr_comments.finding_identity(finding) == 'a.py\0SAFE101\0Function "load" is N lines (max N)'


def test_fixing_the_first_of_two_identical_findings_keeps_the_survivors_comment() -> None:
    """#307: the survivor takes ordinal 0, but its own comment (ordinal 1) is the one kept."""
    survivor = _twin(0, 50)
    plan = pr_comments.plan_inline(_context(), [_twin_comment(0, 10, 1), _twin_comment(1, 50, 2)], [survivor])

    assert (plan.delete, plan.create, plan.kept) == ([1], [], 1)
    # Edited only to carry the survivor's new key; it has not moved, so no link.
    assert plan.update == [(2, pr_comments.inline_body(_context(), survivor, moved=False))]


def test_the_comment_given_a_new_key_is_left_alone_on_the_next_run() -> None:
    survivor = _twin(0, 50)
    edited = _standing(survivor, comment_id=2, line=50)
    plan = pr_comments.plan_inline(_context(), [edited], [survivor])
    assert (plan.update, plan.delete, plan.create) == ([], [], [])


def test_fixing_the_middle_of_three_deletes_only_its_comment() -> None:
    comments = [_twin_comment(0, 10, 1), _twin_comment(1, 30, 2), _twin_comment(2, 50, 3)]
    plan = pr_comments.plan_inline(_context(), comments, [_twin(0, 10), _twin(1, 50)])
    assert plan.delete == [2]
    assert [comment_id for comment_id, _ in plan.update] == [3]


def test_identical_findings_that_only_moved_are_not_edited() -> None:
    """Lines shifting is the churn phase 2 removed; matching by line must not bring it back."""
    comments = [_twin_comment(0, 14, 1), _twin_comment(1, 54, 2)]
    plan = pr_comments.plan_inline(_context(), comments, [_twin(0, 14), _twin(1, 54)])
    assert (plan.update, plan.delete, plan.create, plan.kept) == ([], [], [], 2)


def test_outdated_identical_comments_pair_in_order_down_the_file() -> None:
    """With no line to go on, the keys' own order decides, as before."""
    comments = [_twin_comment(1, None, 2), _twin_comment(0, None, 1)]
    plan = pr_comments.plan_inline(_context(), comments, [_twin(0, 20)])
    assert plan.delete == [2]
    assert [comment_id for comment_id, _ in plan.update] == [1]


def test_a_new_identical_finding_gets_a_new_comment_and_the_old_ones_stay() -> None:
    comments = [_twin_comment(0, 10, 1)]
    plan = pr_comments.plan_inline(_context(), comments, [_twin(0, 5), _twin(1, 10)])
    assert plan.delete == []
    assert [placement.line for placement in plan.create] == [5]
    assert [comment_id for comment_id, _ in plan.update] == [1]


def test_a_raced_copy_within_a_group_is_deleted() -> None:
    comments = [_twin_comment(0, 10, 1), _twin_comment(0, 10, 2)]
    plan = pr_comments.plan_inline(_context(), comments, [_twin(0, 10)])
    assert (plan.delete, plan.kept) == ([2], 1)


def test_plan_cap_never_evicts_a_standing_comment() -> None:
    old = [_placement(key=f"{n:016x}") for n in range(3)]
    new = [_placement(key=f"{n:016x}") for n in range(3, 6)]
    standing = [_standing(placement, comment_id=n) for n, placement in enumerate(old)]
    plan = pr_comments.plan_inline(_context(max_comments=2), standing, [*new, *old])
    assert plan.kept == 3
    assert plan.create == []
    assert plan.over_cap == 3
    roomy = pr_comments.plan_inline(_context(max_comments=4), standing, [*new, *old])
    assert roomy.create == new[:1]
    assert roomy.over_cap == 2


# ── The API ───────────────────────────────────────────────────────────────────


def test_call_sends_json_and_reads_json() -> None:
    api = _FakeApi()
    github = pr_comments.GitHub(_context(), api)
    reply = github.call("POST", "/repos/o/r/issues/7/comments", {"body": "hi"})
    assert isinstance(reply, dict)
    assert reply["body"] == "hi"
    assert github.call("DELETE", f"/repos/o/r/pulls/comments/{reply['id']}") is None


def test_call_turns_failures_into_api_errors() -> None:
    api = _FakeApi()
    api.fail[("GET", "/issues/")] = 403
    with pytest.raises(pr_comments.ApiError) as caught:
        pr_comments.GitHub(_context(), api).call("GET", "/repos/o/r/issues/7/comments?page=1")
    assert caught.value.status == 403

    def offline(_request: object, timeout: float) -> object:
        msg = f"no network within {timeout}"
        raise URLError(msg)

    with pytest.raises(pr_comments.ApiError) as offline_caught:
        pr_comments.GitHub(_context(), offline).call("GET", "/x")
    assert offline_caught.value.status == 0


def test_every_page_reads_until_a_short_page() -> None:
    pages = {1: [{"id": n} for n in range(100)], 2: [{"id": 100}, "junk"]}

    def opener(request: urllib.request.Request, timeout: float) -> _Reply:
        assert timeout > 0
        page = int(parse_qs(urlsplit(request.full_url).query)["page"][0])
        return _Reply(json.dumps(pages.get(page, {"message": "not a list"})).encode())

    github = pr_comments.GitHub(_context(), opener)
    assert len(github.every_page("/list")) == 101
    # A page that is not a list ends nothing quietly: the listing is refused.
    pages[2] = [{"id": n} for n in range(100, 200)]
    with pytest.raises(pr_comments.ApiError, match="page 3 is not a list"):
        github.every_page("/list")


def test_every_page_refuses_a_listing_past_the_page_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    def full(_request: urllib.request.Request, timeout: float) -> _Reply:
        assert timeout > 0
        return _Reply(json.dumps([{"id": n} for n in range(100)]).encode())

    monkeypatch.setattr(pr_comments, "MAX_PAGES", 2)
    with pytest.raises(pr_comments.ApiError, match="more than 200 comments"):
        pr_comments.GitHub(_context(), full).every_page("/list")


class _CutShort(_Reply):
    def read(self) -> bytes:
        raise pr_comments.http.client.IncompleteRead(b"[")


@pytest.mark.parametrize("reply", (_CutShort(b""), _Reply(b"[{")))
def test_a_reply_cut_short_or_not_json_is_an_api_error(reply: _Reply) -> None:
    with pytest.raises(pr_comments.ApiError) as caught:
        pr_comments.GitHub(_context(), lambda _request, timeout: reply).call("GET", "/x")
    assert caught.value.status == 0


@pytest.mark.parametrize(["head", "expected"], (["abc123", "current"], ["def456", "stale"]))
def test_is_current_compares_the_pull_requests_head(head: str, expected: str) -> None:
    api = _FakeApi()
    api.head = head
    assert pr_comments.GitHub(_context(), api).fetch_is_current() is (expected == "current")
    assert pr_comments.GitHub(_context(head_sha=""), api).fetch_is_current()


def test_summary_is_created_only_when_worth_it_and_then_edited_in_place() -> None:
    api = _FakeApi()
    github = pr_comments.GitHub(_context(), api)
    pr_comments.post_summary(github, "clean", worth_posting=False)
    assert api.issue == []
    pr_comments.post_summary(github, "two errors", worth_posting=True)
    pr_comments.post_summary(github, "two errors", worth_posting=True)
    pr_comments.post_summary(github, "clean", worth_posting=False)
    assert [comment["body"] for comment in api.issue] == [pr_comments.summary_marker("0123abcd") + "\nclean"]
    assert [call[0] for call in api.writes()] == ["POST", "PATCH"]


def test_a_second_summary_left_by_a_race_is_deleted() -> None:
    api = _FakeApi()
    marker = pr_comments.summary_marker("0123abcd")
    api.issue = [_own(f"{marker}\nold", id=1), {"id": 2, "body": f"{marker}\nnot ours", "user": {"login": "someone"}}, _own(f"{marker}\nrace", id=3)]
    pr_comments.post_summary(pr_comments.GitHub(_context(), api), "now", worth_posting=True)
    assert [(comment["id"], comment["body"]) for comment in api.issue] == [(1, f"{marker}\nnow"), (2, f"{marker}\nnot ours")]


def test_a_line_github_will_not_take_gets_a_file_comment_that_says_where() -> None:
    api = _FakeApi()
    api.diff_lines = {1}
    pr_comments.post_inline(pr_comments.GitHub(_context(), api), [_placement(), _placement(key="b" * 16, line=None)])
    assert [(comment["subject_type"], comment["line"]) for comment in api.review] == [("file", None), ("file", None)]
    assert "now at" in api.review[0]["body"]
    assert "now at" not in api.review[1]["body"]


def test_a_comment_github_will_not_take_anywhere_is_counted_and_the_rest_still_post() -> None:
    api = _FakeApi()
    api.diff_lines = {1}
    api.refused_paths = {"gone.py"}
    plan = pr_comments.post_inline(pr_comments.GitHub(_context(), api), [_placement(key="b" * 16, path="gone.py"), _placement()])
    assert plan.unplaced == 1
    assert [comment["path"] for comment in api.review] == ["a.py"]


def test_a_refused_comment_that_is_not_a_diff_problem_is_raised() -> None:
    api = _FakeApi()
    api.fail[("POST", "/pulls/")] = 500
    with pytest.raises(pr_comments.ApiError):
        pr_comments.post_inline(pr_comments.GitHub(_context(), api), [_placement()])


# ── Wiring in the entry point ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ["env", "fragment"],
    ([{"INPUT_COMMENTS": "all"}, "comments"], [{"INPUT_MAX_COMMENTS": "-1"}, "max-comments"], [{"INPUT_MAX_COMMENTS": "5000"}, "max-comments"]),
)
def test_comment_inputs_are_validated(env: dict[str, str], fragment: str) -> None:
    with pytest.raises(action.ActionError, match=fragment):
        action.read_inputs(env)


def test_comment_inputs_default_and_read() -> None:
    assert (action.read_inputs({}).comments, action.read_inputs({}).max_comments) == ("errors", 50)
    inputs = action.read_inputs({"INPUT_COMMENTS": " None ", "INPUT_MAX_COMMENTS": "0"})
    assert (inputs.comments, inputs.max_comments) == ("none", 0)


@pytest.mark.parametrize(
    ["line", "expected"],
    ([2, 2], [5, None], [6, None], [7, 6], [10, 9], [11, 14], [12, 15]),
)
def test_translate_line_across_hunks(line: int, expected: int | None) -> None:
    # Lines 5-6 became one line; four lines were inserted after line 10.
    assert action.translate_line(line, [(5, 2, 1), (10, 0, 4)]) == expected


@pytest.mark.parametrize(
    ["lineno", "end", "ranges", "expected"],
    ([3, 80, [(40, 42)], 40], [3, 80, [(1, 5), (40, 42)], 3], [3, None, [(3, 3)], 3], [3, 80, [(90, 95)], None], [0, None, [(1, 9)], None]),
)
def test_anchor_line_is_the_first_added_line_of_the_span(lineno: int, end: int | None, ranges: list[tuple[int, int]], expected: int | None) -> None:
    assert action.anchor_line(_finding(lineno=lineno, end_lineno=end), ranges) == expected


def _comment_env(**extra: str) -> dict[str, str]:
    return {
        "SAFELINT_PR_NUMBER": "7",
        "SAFELINT_TOKEN": "secret-token",
        "GITHUB_REPOSITORY": "o/r",
        "SAFELINT_PR_HEAD_REPO": "o/r",
        "GITHUB_ACTOR": "someone",
        "GITHUB_WORKFLOW": "ci",
        "GITHUB_JOB": "lint",
        "GITHUB_API_URL": "https://api.example.test",
        "GITHUB_SERVER_URL": "https://example.test",
        **extra,
    }


@pytest.mark.parametrize(
    ["extra", "reason"],
    (
        [{"INPUT_COMMENTS": "none"}, ""],
        [{"SAFELINT_PR_NUMBER": ""}, ""],
        [{"SAFELINT_PR_HEAD_REPO": "fork/r"}, "fork"],
        [{"GITHUB_ACTOR": "dependabot[bot]"}, "Dependabot"],
        [{"SAFELINT_TOKEN": ""}, "github-token"],
    ),
)
def test_comment_context_says_why_it_will_not_comment(extra: dict[str, str], reason: str) -> None:
    env = _comment_env(**extra)
    context, why = action.comment_context(action.read_inputs(env), env, env["SAFELINT_TOKEN"])
    assert context is None
    assert (reason in why) if reason else why == ""


def test_comment_context_for_a_pull_request() -> None:
    env = _comment_env(SAFELINT_PR_HEAD_SHA="abc123", GITHUB_API_URL="https://ghe.example/api/v3/")
    context, why = action.comment_context(action.read_inputs(env), env, "secret-token")
    assert why == ""
    assert context == pr_comments.Context("https://ghe.example/api/v3", "https://example.test", "o/r", 7, "abc123", "secret-token", pr_comments.scope_of("ci", "lint", ""), 50)


_APP_ENV = {"INPUT_APP_ID": "Iv23li", "SAFELINT_APP_KEY_GIVEN": "true", "SAFELINT_APP_OUTCOME": "success", "SAFELINT_APP_SLUG": "acme-lint"}


@pytest.mark.parametrize(
    ["env", "warning"],
    (
        [{}, ""],
        [{"INPUT_APP_ID": "", "SAFELINT_APP_KEY_GIVEN": "false", "SAFELINT_APP_OUTCOME": "", "SAFELINT_APP_SLUG": ""}, ""],
        [{**_APP_ENV, "SAFELINT_APP_KEY_GIVEN": "false"}, "`app-id` was given without `private-key`"],
        [{**_APP_ENV, "INPUT_APP_ID": " "}, "`private-key` was given without `app-id`"],
        [{**_APP_ENV, "SAFELINT_APP_OUTCOME": "failure"}, "No token could be created for the app"],
        [{**_APP_ENV, "SAFELINT_APP_SLUG": "acme\n::error::x"}, "No token could be created for the app"],
    ),
)
def test_poster_falls_back_to_the_default_token(env: dict[str, str], warning: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert action.poster(env) == (_BOT, frozenset())
    out = capsys.readouterr().out
    assert (warning in out and out.startswith("::warning title=safelint comments::")) if warning else out == ""


def test_a_callers_own_token_is_looked_up_unless_an_app_posts(capsys: pytest.CaptureFixture[str]) -> None:
    assert action.poster({"SAFELINT_TOKEN_IS_DEFAULT": "false"}) == ("", frozenset())
    assert action.poster({**_APP_ENV, "SAFELINT_TOKEN_IS_DEFAULT": "false"}) == (_APP, frozenset({_BOT}))
    assert action.poster({**_APP_ENV, "SAFELINT_TOKEN_IS_DEFAULT": "false", "SAFELINT_APP_OUTCOME": "failure"})[0] == ""
    capsys.readouterr()


def test_scope_follows_the_workflow_file_not_its_display_name() -> None:
    env = _comment_env(GITHUB_WORKFLOW_REF="o/r/.github/workflows/a.yml@refs/pull/7/merge")
    other = _comment_env(GITHUB_WORKFLOW_REF="o/r/.github/workflows/b.yml@refs/pull/7/merge")
    rerun = _comment_env(GITHUB_WORKFLOW_REF="o/r/.github/workflows/a.yml@refs/heads/x")
    scopes = [action.comment_context(action.read_inputs(e), e, "t")[0].scope for e in (env, other, rerun)]  # type: ignore[union-attr]
    assert scopes[0] != scopes[1]
    assert scopes[0] == scopes[2] == pr_comments.scope_of("o/r/.github/workflows/a.yml", "lint", "")


def test_comment_context_posts_as_the_app_and_retires_the_default_tokens_comments(capsys: pytest.CaptureFixture[str]) -> None:
    env = _comment_env(**_APP_ENV)
    context, _why = action.comment_context(action.read_inputs(env), env, "secret-token")
    assert context is not None
    assert (context.login, context.former) == (_APP, frozenset({_BOT}))
    assert capsys.readouterr().out == ""


def test_plan_retires_the_former_logins_comments_and_reposts_their_findings() -> None:
    standing, moved_over = _placement(), _placement(key="b" * 16)
    context = _context(login=_APP, former=frozenset({_BOT}))
    existing = [
        {**_standing(standing, 1), "user": {"login": _APP}},
        _standing(moved_over, 2),
        _standing(_placement(key="c" * 16), 3),
        {**_standing(moved_over, 4), "user": {"login": "someone"}},
    ]
    plan = pr_comments.plan_inline(context, existing, [standing, moved_over])
    assert (plan.retire, plan.delete, plan.update, plan.kept) == ([2, 3], [], [], 1)
    assert plan.create == [moved_over]


def test_a_moving_comment_is_replaced_before_a_new_finding_takes_the_last_place() -> None:
    new, standing = _placement(key="b" * 16), _placement(key="a" * 16)
    plan = pr_comments.plan_inline(_context(login=_APP, former=frozenset({_BOT}), max_comments=1), [_standing(standing, 1)], [new, standing])
    assert (plan.retire, plan.create, plan.over_cap) == ([1], [standing], 1)


def test_the_default_token_never_retires_anything() -> None:
    plan = pr_comments.plan_inline(_context(former=frozenset({_BOT})), [_standing(_placement(), 1)], [_placement()])
    assert (plan.retire, plan.kept) == ([], 1)


@pytest.mark.parametrize(["status", "stuck"], ([403, 1], [404, 0]))
def test_a_former_comment_that_cannot_be_deleted_is_counted_not_raised(status: int, stuck: int) -> None:
    api = _FakeApi()
    api.login = _APP
    api.review = [_standing(_placement(), 1)]
    marker = pr_comments.summary_marker("0123abcd")
    api.issue = [_own(f"{marker}\nold", id=2)]
    api.fail[("DELETE", "/comments/")] = status
    github = pr_comments.GitHub(_context(login=_APP, former=frozenset({_BOT})), api)
    assert pr_comments.post_summary(github, "now", worth_posting=True) == stuck
    assert pr_comments.post_inline(github, [_placement()]).stuck == stuck
    # Whatever the deletion said, the app's own comments are still posted. The
    # fake refuses every DELETE, so the former ones stay in it even for a 404,
    # where on GitHub they would already be gone; only the count is about them.
    assert [comment["body"].split("\n", 1)[0] for comment in api.issue + api.review if comment["user"]["login"] == _APP] == [
        marker,
        pr_comments.finding_marker("0123abcd", "a" * 16),
    ]


def _layout(project: _Project, head: str) -> Any:
    names = {"old.py": "old.py"}
    return action.Layout(project.repo, names, lambda _shown: [(78, 81)], head)


def test_layout_carries_a_line_across_a_base_that_changed_the_same_file(project: _Project) -> None:
    # The base branch adds two lines at the top of old.py after the pull request
    # branched, so in the merge commit every line of the file is two lower down
    # than in the pull request's head.
    _git(project.root, "checkout", "-q", "-b", "moved-base", project.base)
    _write(project.root, "old.py", "# one\n# two\n" + (project.root / "old.py").read_text(encoding="utf-8"))
    _commit(project.root, "base moves on")
    _git(project.root, "merge", "-q", "--no-ff", "feature", "-m", "merge again")
    layout = _layout(project, project.head)
    assert layout.to_head("old.py", 80) == 78
    assert layout.to_head("old.py", 1) is None
    assert _layout(project, "").to_head("old.py", 80) == 80
    assert _layout(project, _git(project.root, "rev-parse", "HEAD")).to_head("old.py", 80) == 80


def test_summary_comment_shows_the_head_line_it_links_to(project: _Project) -> None:
    _git(project.root, "checkout", "-q", "-b", "moved-base", project.base)
    _write(project.root, "old.py", "# one\n# two\n" + (project.root / "old.py").read_text(encoding="utf-8"))
    _commit(project.root, "base moves on")
    _git(project.root, "merge", "-q", "--no-ff", "feature", "-m", "merge again")
    report = action.Report(fail_on="error", findings=[_finding(path="old.py", lineno=80, end_lineno=81)])
    body = action.summary_comment(report, _layout(project, project.head), _context())
    assert '<a href="https://example.test/o/r/blob/abc123/old.py#L78"><code>old.py:78</code></a>' in body
    # The job summary, which has no links, keeps the line of the commit the job ran on.
    assert "<code>old.py:80</code>" in action.summary_html(report)


def test_a_file_the_base_renamed_gets_no_review_comment_and_no_link(project: _Project) -> None:
    # The base renames old.py to renamed.py after the pull request branched, so
    # the merge commit has renamed.py while the pull request's head has old.py.
    _git(project.root, "checkout", "-q", "-b", "renamed-base", project.base)
    _git(project.root, "mv", "old.py", "renamed.py")
    _commit(project.root, "base renames")
    _git(project.root, "merge", "-q", "--no-ff", "feature", "-m", "merge again")
    layout = action.Layout(project.repo, {"renamed.py": "renamed.py", "old.py": "old.py"}, lambda _shown: [(78, 81)], project.head)
    assert (layout.in_head("renamed.py"), layout.in_head("old.py")) == (False, True)
    report = action.Report(fail_on="error", findings=[_finding(path="renamed.py", lineno=78)])
    assert action.placements(report, layout) == []
    body = action.summary_comment(report, layout, _context())
    assert "<code>renamed.py:78</code>" in body
    assert "renamed.py#L" not in body


def test_layout_without_the_head_commit_places_nothing_on_a_line(project: _Project) -> None:
    assert _layout(project, "f" * 40).to_head("old.py", 80) is None


def test_placements_skip_warnings_and_names_the_api_cannot_take(project: _Project) -> None:
    report = action.Report(
        fail_on="error",
        findings=[_finding(path="old.py", lineno=78, end_lineno=81), _finding(path="old.py", severity="warning", code="SAFE203"), _finding(path="odd\udcff.py")],
    )
    layout = action.Layout(project.repo, {"old.py": "old.py", "odd\udcff.py": "odd\udcff.py"}, lambda _shown: [(78, 81)], "")
    found = action.placements(report, layout)
    assert [(placement.path, placement.line) for placement in found] == [("old.py", 78)]


def test_summary_comment_links_locations_and_fits_the_limit(project: _Project, monkeypatch: pytest.MonkeyPatch) -> None:
    report = action.Report(fail_on="error", findings=[_finding(path="old.py", lineno=78), _finding(path="gone.py", lineno=0)])
    body = action.summary_comment(report, _layout(project, ""), _context())
    assert '<a href="https://example.test/o/r/blob/abc123/old.py#L78"><code>old.py:78</code></a>' in body
    assert "<td><code>gone.py</code></td>" in body
    monkeypatch.setattr(pr_comments, "BODY_LIMIT", 300)
    short = action.summary_comment(report, _layout(project, ""), _context())
    assert "<table>" not in short
    assert "2 more finding(s) are not listed here." in short
    # Even a body that never fits is returned at its shortest, for the caller to cut.
    monkeypatch.setattr(pr_comments, "BODY_LIMIT", 10)
    assert action.summary_comment(report, _layout(project, ""), _context()) == short


@pytest.mark.parametrize(["status", "expected"], ([403, "::notice title=safelint comments::Not commenting: the token cannot write"], [502, "::warning title=safelint comments::"]))
def test_post_comments_reports_an_api_failure_without_failing(project: _Project, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], status: int, expected: str) -> None:
    api = _FakeApi()
    api.fail[("POST", "/issues/")] = status
    monkeypatch.setattr(pr_comments.urllib.request, "urlopen", api)
    action.post_comments(action.Report(fail_on="error", findings=[_finding(path="old.py", lineno=78)]), _layout(project, ""), _context())
    assert expected in capsys.readouterr().out


def test_post_comments_reads_both_listings_before_changing_anything(project: _Project, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    api = _FakeApi()
    api.issue = [_own(pr_comments.summary_marker("0123abcd") + "\nold", id=2)]
    api.fail[("GET", "/pulls/7/comments")] = 502
    monkeypatch.setattr(pr_comments.urllib.request, "urlopen", api)
    action.post_comments(action.Report(fail_on="error", findings=[_finding(path="old.py", lineno=78)]), _layout(project, ""), _context())
    assert "::warning title=safelint comments::" in capsys.readouterr().out
    assert api.writes() == []


def test_post_comments_checks_the_head_again_before_the_review_comments(project: _Project, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    api = _FakeApi()
    api.heads = ["abc123", "newer"]
    monkeypatch.setattr(pr_comments.urllib.request, "urlopen", api)
    action.post_comments(action.Report(fail_on="error", findings=[_finding(path="old.py", lineno=78)]), _layout(project, ""), _context())
    assert "the pull request has moved on" in capsys.readouterr().out
    assert len(api.issue) == 1
    assert api.review == []


def test_post_comments_leaves_a_newer_runs_comments_alone(project: _Project, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    api = _FakeApi()
    api.head = "newer"
    monkeypatch.setattr(pr_comments.urllib.request, "urlopen", api)
    action.post_comments(action.Report(fail_on="error", findings=[_finding(path="old.py", lineno=78)]), _layout(project, ""), _context())
    assert "the pull request has moved on since this run started" in capsys.readouterr().out
    assert api.writes() == []


def test_post_comments_with_a_callers_token_posts_as_its_account(project: _Project, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    api = _FakeApi()
    api.login = api.user = "someone"
    monkeypatch.setattr(pr_comments.urllib.request, "urlopen", api)
    report = action.Report(fail_on="error", findings=[_finding(path="old.py", lineno=78)])
    for _run in range(2):
        action.post_comments(report, _layout(project, ""), _context(login=""))
    # The second run recognised the first run's comments, so nothing doubled.
    assert (len(api.issue), len(api.review)) == (1, 1)
    assert "review comments as someone: 0 posted" in capsys.readouterr().out


def test_post_comments_will_not_guess_who_an_installation_token_is(project: _Project, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    api = _FakeApi()
    monkeypatch.setattr(pr_comments.urllib.request, "urlopen", api)
    action.post_comments(action.Report(fail_on="error", findings=[_finding(path="old.py", lineno=78)]), _layout(project, ""), _context(login=""))
    assert "the account `github-token` posts as cannot be found out" in capsys.readouterr().out
    assert api.writes() == []


def test_post_comments_says_how_many_errors_the_cap_left_out(project: _Project, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(pr_comments.urllib.request, "urlopen", _FakeApi())
    action.post_comments(action.Report(fail_on="error", findings=[_finding(path="old.py", lineno=78)]), _layout(project, ""), _context(max_comments=0))
    assert "1 error(s) have no review comment because of `max-comments`" in capsys.readouterr().out


def _comment_run(project: _Project, monkeypatch: pytest.MonkeyPatch, api: _FakeApi, head: str, **extra: str) -> int:
    monkeypatch.setattr(pr_comments.urllib.request, "urlopen", api)
    for name in ("INPUT_COMMENTS", "INPUT_MAX_COMMENTS"):
        monkeypatch.delenv(name, raising=False)
    # Set here rather than passed on, so a value can never be read as one of
    # ``_run_main``'s own keywords. The head sha has to be passed: the
    # project's environment would otherwise put its own head back.
    for name, value in _comment_env(**extra).items():
        monkeypatch.setenv(name, value)
    api.head = head
    return _run_main(project, monkeypatch, INPUT_BASE=project.base, SAFELINT_PR_HEAD_SHA=head, keep=True)


def test_main_comments_once_then_edits_and_removes_but_never_reposts(project: _Project, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _git(project.root, "checkout", "-q", "feature")
    api = _FakeApi()
    assert _comment_run(project, monkeypatch, api, project.head) == action.ExitCode.BLOCKING
    assert {(comment["path"], comment["line"]) for comment in api.review} >= {("new.py", 4), ("old.py", 78)}
    assert len(api.issue) == 1
    capsys.readouterr()

    # The same pull request again: nothing is written.
    before = len(api.writes())
    _comment_run(project, monkeypatch, api, project.head)
    assert api.writes()[before:] == []

    # A push that moves new.py's error down two lines edits its comment in place.
    _write(project.root, "new.py", "# a\n# b\n" + (project.root / "new.py").read_text(encoding="utf-8"))
    moved_head = _commit(project.root, "move lines")
    before = len(api.writes())
    _comment_run(project, monkeypatch, api, moved_head)
    written = api.writes()[before:]
    # new.py has two errors on that line (SAFE201 and SAFE202): both are edited, none reposted.
    assert [method for method, path, _payload in written if "/pulls/" in path] == ["PATCH", "PATCH"]
    assert all("new.py#L6" in comment["body"] for comment in api.review if comment["path"] == "new.py")

    # Fixing it removes the comment.
    _write(project.root, "new.py", "def b():\n    return 1\n")
    fixed_head = _commit(project.root, "fix")
    _comment_run(project, monkeypatch, api, fixed_head)
    assert "new.py" not in {comment["path"] for comment in api.review}
    # Nothing in the environment carried the token past the comment step.
    assert "SAFELINT_TOKEN" not in action.os.environ


def test_main_moves_the_comments_to_the_app_once(project: _Project, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _git(project.root, "checkout", "-q", "feature")
    api = _FakeApi()
    _comment_run(project, monkeypatch, api, project.head)
    first = len(api.review)

    # The organisation switches to its own app: each comment is replaced once.
    api.login = _APP
    capsys.readouterr()
    _comment_run(project, monkeypatch, api, project.head, **_APP_ENV)
    assert {comment["user"]["login"] for comment in api.issue + api.review} == {_APP}
    assert (len(api.issue), len(api.review)) == (1, first)
    assert f"review comments as {_APP}: {first} posted, 0 edited, {first} removed." in capsys.readouterr().out

    # After that the app's comments are its own and nothing is written.
    before = len(api.writes())
    _comment_run(project, monkeypatch, api, project.head, **_APP_ENV)
    assert api.writes()[before:] == []


def test_post_comments_warns_about_comments_it_could_not_retire(project: _Project, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    api = _FakeApi()
    api.login = _APP
    api.issue = [_own(pr_comments.summary_marker("0123abcd") + "\nold", id=2)]
    api.fail[("DELETE", "/issues/comments/")] = 403
    monkeypatch.setattr(pr_comments.urllib.request, "urlopen", api)
    action.post_comments(action.Report(fail_on="error", findings=[_finding(path="old.py", lineno=78)]), _layout(project, ""), _context(login=_APP, former=frozenset({_BOT})))
    assert f"::warning title=safelint comments::1 comment(s) posted earlier as {_BOT} could not be deleted" in capsys.readouterr().out


def test_main_keeps_safelint_and_git_away_from_the_token(project: _Project, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    real_check = action._check

    def spy(command: list[str], inputs: object, cwd: Path) -> dict:
        seen.append(action.os.environ.get("SAFELINT_TOKEN", ""))
        return real_check(command, inputs, cwd)

    monkeypatch.setattr(action, "_check", spy)
    _comment_run(project, monkeypatch, _FakeApi(), project.head, INPUT_COMMENTS="none")
    assert seen == [""]


def test_main_says_why_it_did_not_comment(project: _Project, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    api = _FakeApi()
    _comment_run(project, monkeypatch, api, project.head, SAFELINT_PR_HEAD_REPO="fork/r")
    assert "::notice title=safelint comments::Not commenting: a pull request from a fork" in capsys.readouterr().out
    assert api.calls == []


def test_main_turns_a_git_failure_while_commenting_into_a_warning(project: _Project, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def broken(*_args: object) -> None:
        msg = "git diff failed: boom"
        raise action.ActionError(msg)

    monkeypatch.setattr(action, "post_comments", broken)
    assert _comment_run(project, monkeypatch, _FakeApi(), project.head) == action.ExitCode.BLOCKING
    assert "::warning title=safelint comments::The pull request comments could not be updated: git diff failed: boom" in capsys.readouterr().out


def test_main_comments_on_a_bare_except_in_a_new_file(project: _Project, monkeypatch: pytest.MonkeyPatch) -> None:
    _git(project.root, "checkout", "-q", "-b", "fresh", project.base)
    _write(project.root, "fresh.py", _BARE)
    head = _commit(project.root, "new file")
    api = _FakeApi()
    _comment_run(project, monkeypatch, api, head)
    assert [(comment["path"], comment["line"]) for comment in api.review] == [("fresh.py", 4)]
