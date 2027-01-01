"""Which way `message list` pages, and what it names as the next page.

History comes back oldest-first. The cursor used to be taken from the last
element of a page on the belief that the page was newest-first, so "the next
page older" actually asked for everything before the NEWEST message just
read — very nearly the page already in hand. An agent following
`data.pagination.next` re-read the same window each time, advancing about one
message per request instead of a page, with duplicates on every page. The
output looked right, which is the part an agent cannot catch for itself.

The fake mirrors the endpoints these tests care about: a history page is
ascending by `created_at`, `latest` and `oldest` are message ids meaning
strictly before and strictly after that message, and `has_more` is a full page.
The thread endpoint is faked one layer down, at the HTTP client: it pages by
offset from the oldest reply, and drops parameters it doesn't know.
"""

from __future__ import annotations

import json
import sys
from typing import Any

import pytest

from popcorn_cli import cli
from popcorn_core import operations
from popcorn_core.errors import EXIT_VALIDATION

# A followed cursor should exhaust a stubbed history in a handful of requests.
# The bug this file pins advanced one message per request, so an unbounded
# loop would run as long as the history is tall.
_MAX_REQUESTS = 12


def _mid(index: int) -> str:
    return f"00000000-0000-4000-8000-{index:012d}"


def _msg(index: int) -> dict[str, Any]:
    """A history message carrying only what the pager and formatter read."""
    return {
        "id": _mid(index),
        "created_at": f"2026-01-01T{index // 3600:02d}:{index // 60 % 60:02d}:{index % 60:02d}Z",
        "content": {"parts": [{"type": "text", "content": f"message {index}"}]},
        "author": {"username": "example-user", "display_name": "Example User"},
    }


class FakeHistory:
    """The slice of the message endpoints that paging depends on."""

    def __init__(self, messages: list[dict[str, Any]]) -> None:
        self.messages = list(messages)
        self.calls: list[dict[str, Any]] = []

    def read(
        self,
        client: Any,
        conversation: str,
        thread_id: str = "",
        limit: int = 25,
        latest: str = "",
        oldest: str = "",
    ) -> dict[str, Any]:
        self.calls.append({"limit": limit, "latest": latest, "oldest": oldest, "thread": thread_id})
        if len(self.calls) > _MAX_REQUESTS:
            raise AssertionError("paging did not terminate")

        window = self.messages
        if latest:
            edge = self._anchor(latest)
            window = [m for m in window if m["created_at"] < edge]
        if oldest:
            edge = self._anchor(oldest)
            window = [m for m in window if m["created_at"] > edge]
        # Ascending either way: forward reads take the first `limit`, backward
        # reads take the newest `limit` and hand them back oldest-first.
        page = window[:limit] if oldest else window[-limit:] if limit else []
        return {"ok": True, "messages": page, "has_more": len(page) == limit}

    def _anchor(self, message_id: str) -> str:
        found = next((m for m in self.messages if m["id"] == message_id), None)
        if found is None:
            raise AssertionError(f"cursor named a message the history does not hold: {message_id}")
        return str(found["created_at"])


@pytest.fixture()
def page(monkeypatch, mock_client, capsys):
    """Run `message list` against a stubbed history, and hand back its envelope."""

    def _run(history: FakeHistory, argv: list[str]) -> dict[str, Any]:
        monkeypatch.setattr(cli, "_check_and_update", lambda: None)
        monkeypatch.setattr(cli, "_get_client", lambda args: mock_client)
        monkeypatch.setattr(operations, "read_messages", history.read)
        monkeypatch.setattr(sys, "argv", ["popcorn", "message", "list", *argv, "--json"])
        cli.main()
        return dict(json.loads(capsys.readouterr().out)["data"])

    return _run


def _follow(page, history: FakeHistory, argv: list[str]) -> list[str]:
    """Walk `pagination.next` the way SPEC.md tells an agent to, once per page."""
    ids: list[str] = []
    flags: list[str] = []
    while True:
        data = page(history, [*argv, *flags])
        ids.extend(m["id"] for m in data["messages"])
        nxt = data["pagination"]["next"]
        if nxt is None:
            return ids
        flags = [part for key, value in nxt.items() for part in (f"--{key}", value)]


class TestBackwardPaging:
    def test_the_next_page_resumes_at_the_oldest_message_read(self, page):
        history = FakeHistory([_msg(i) for i in range(1, 61)])

        data = page(history, ["#example-channel", "--limit", "10"])

        messages = data["messages"]
        oldest = min(messages, key=lambda m: m["created_at"])
        assert data["pagination"]["next"] == {"before": oldest["id"]}
        # Stated by position too: the page is oldest-first, so that is its head.
        assert oldest is messages[0]

    def test_following_the_cursor_reads_each_message_exactly_once(self, page):
        """The regression. Anchoring on the newest message re-read the same
        window, so the walk both duplicated and crawled."""
        history = FakeHistory([_msg(i) for i in range(1, 121)])

        ids = _follow(page, history, ["#example-channel", "--limit", "50"])

        assert sorted(ids) == sorted(_mid(i) for i in range(1, 121))
        assert len(ids) == len(set(ids))
        # 120 messages at 50 a page: two full pages, then a short one that ends it.
        assert [c["latest"] for c in history.calls] == ["", _mid(71), _mid(21)]

    def test_a_history_that_ends_names_no_next_page(self, page):
        history = FakeHistory([_msg(1), _msg(2)])

        data = page(history, ["#example-channel", "--limit", "50"])

        assert [m["id"] for m in data["messages"]] == [_mid(1), _mid(2)]
        assert data["pagination"]["next"] is None

    def test_an_empty_channel_names_no_next_page(self, page):
        data = page(FakeHistory([]), ["#example-channel", "--limit", "50"])

        assert data["messages"] == []
        assert data["pagination"]["next"] is None


class TestForwardPaging:
    def test_after_keeps_walking_forward_rather_than_turning_around(self, page):
        """`--after` asks for what followed a message, so its next page has to
        resume at the newest one read. A `before` cursor here would send the
        walk back over history the caller has already passed."""
        history = FakeHistory([_msg(i) for i in range(1, 121)])

        data = page(history, ["#example-channel", "--limit", "50", "--after", _mid(1)])

        messages = data["messages"]
        newest = max(messages, key=lambda m: m["created_at"])
        assert data["pagination"]["next"] == {"after": newest["id"]}
        assert newest is messages[-1]

    def test_following_a_forward_cursor_reads_each_message_exactly_once(self, page):
        history = FakeHistory([_msg(i) for i in range(1, 121)])

        ids = _follow(page, history, ["#example-channel", "--limit", "50", "--after", _mid(1)])

        assert sorted(ids) == sorted(_mid(i) for i in range(2, 121))
        assert len(ids) == len(set(ids))
        assert [c["oldest"] for c in history.calls] == [_mid(1), _mid(51), _mid(101)]


_ROOT = _mid(0)
_THREAD = ["#example-channel", "--thread", _ROOT]


class FakeThread:
    """The thread endpoint, holding replies 1..`count` to message 0."""

    def __init__(self, count: int, page_cap: int = 1000) -> None:
        self.replies = [_msg(i) for i in range(1, count + 1)]
        self.page_cap = page_cap
        self.requests: list[tuple[int, int]] = []

    def get(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        assert path == "/api/messages/thread"
        assert params["thread_ts"] == _ROOT
        # The server refuses a limit outside this range.
        assert 1 <= params["limit"] <= 1000
        self.requests.append((params["offset"], params["limit"]))
        size = min(params["limit"], self.page_cap)
        page = self.replies[params["offset"] : params["offset"] + size]
        return {"ok": True, "messages": page, "has_more": len(page) == size}


@pytest.fixture()
def run(monkeypatch, mock_client, capsys):
    """Run `message list` over a fake thread: exit code, stdout and stderr."""

    def _run(thread: FakeThread, *argv: str) -> tuple[int, str, str]:
        mock_client.get.side_effect = thread.get
        monkeypatch.setattr(cli, "_check_and_update", lambda: None)
        monkeypatch.setattr(cli, "_get_client", lambda args: mock_client)
        monkeypatch.setattr(operations, "resolve_conversation", lambda client, ref: ref)
        monkeypatch.setattr(sys, "argv", ["popcorn", "message", "list", *_THREAD, *argv])
        code = 0
        try:
            cli.main()
        except SystemExit as e:
            code = int(e.code or 0)
        out = capsys.readouterr()
        return code, out.out, out.err

    return _run


@pytest.fixture()
def read(run):
    """The reply numbers a thread read returns, with `has_more` and `next`."""

    def _read(thread: FakeThread, *argv: str) -> tuple[list[int], bool, dict[str, str] | None]:
        code, out, err = run(thread, *argv, "--json")
        assert code == 0, err or out
        data = json.loads(out)["data"]
        numbers = [int(m["id"][-12:]) for m in data["messages"]]
        return numbers, data["has_more"], data["pagination"]["next"]

    return _read


def _span(first: int, last: int) -> list[int]:
    return list(range(first, last + 1))


class TestThreadReplies:
    """A thread's replies used to stop at the first page: `--before` and
    `--after` were dropped, so paging re-read the same replies forever."""

    def test_a_plain_read_is_the_oldest_replies_and_continues_forward(self, read):
        thread = FakeThread(184)

        assert read(thread) == (_span(1, 25), True, {"after": _mid(25)})
        assert len(thread.requests) == 1

    @pytest.mark.parametrize("limit", ["184", "500", "5000"])
    def test_a_limit_that_covers_the_thread_returns_all_of_it(self, read, limit):
        assert read(FakeThread(184), "--limit", limit) == (_span(1, 184), False, None)

    def test_a_limit_larger_than_a_server_page_reads_on(self, read):
        thread = FakeThread(2500)

        assert read(thread, "--limit", "2400") == (_span(1, 2400), True, {"after": _mid(2400)})
        assert thread.requests == [(0, 1000), (1000, 1000), (2000, 401)]
        assert read(thread, "--limit", "9999") == (_span(1, 2500), False, None)

    def test_a_server_that_returns_fewer_than_asked_is_still_read_to_the_end(self, read):
        thread = FakeThread(250, page_cap=100)

        assert read(thread, "--limit", "9999") == (_span(1, 250), False, None)

    @pytest.mark.parametrize(
        "start, expected",
        [([], _span(1, 184)), (["--before", _mid(184)], _span(1, 183))],
        ids=["forward", "backward"],
    )
    def test_following_the_cursor_reads_each_reply_exactly_once(self, read, start, expected):
        thread = FakeThread(184, page_cap=60)
        seen: list[int] = []
        flags = start
        for _ in range(_MAX_REQUESTS):
            numbers, has_more, nxt = read(thread, "--limit", "50", *flags)
            seen += numbers
            assert has_more is (nxt is not None)
            if nxt is None:
                break
            flags = [part for key, value in nxt.items() for part in (f"--{key}", value)]

        assert sorted(seen) == expected

    def test_before_returns_the_replies_nearest_it(self, read):
        """As in a channel: the page just before the message, not the oldest."""
        assert read(FakeThread(184), "--before", _mid(150), "--limit", "10") == (
            _span(140, 149),
            True,
            {"before": _mid(140)},
        )

    def test_after_returns_the_replies_that_follow_it(self, read):
        thread = FakeThread(2500)

        assert read(thread, "--after", _mid(2100), "--limit", "10") == (
            _span(2101, 2110),
            True,
            {"after": _mid(2110)},
        )

    def test_before_and_after_bound_a_window_that_walks_forward(self, read):
        window = ["--after", _mid(10), "--before", _mid(40), "--limit", "20"]

        assert read(FakeThread(184), *window) == (_span(11, 30), True, {"after": _mid(30)})
        window[1] = _mid(30)
        assert read(FakeThread(184), *window) == (_span(31, 39), False, None)
        window[1] = _mid(50)
        assert read(FakeThread(184), *window) == ([], False, None)

    def test_the_root_message_comes_before_every_reply(self, read):
        thread = FakeThread(30)

        assert read(thread, "--after", _ROOT) == (_span(1, 25), True, {"after": _mid(25)})
        assert read(thread, "--before", _ROOT) == ([], False, None)

    @pytest.mark.parametrize("flags", [[], ["--after", _ROOT], ["--before", _mid(26)]])
    def test_a_page_that_ends_exactly_at_the_end_says_nothing_is_left(self, read, flags):
        """The server calls any full page `has_more`; 25 replies read 25 at a
        time leave none."""
        count = 26 if "--before" in flags else 25

        assert read(FakeThread(count), *flags) == (_span(1, 25), False, None)

    def test_the_printed_hint_names_the_flag_that_continues(self, run):
        _, out, _ = run(FakeThread(184), "--limit", "100")
        assert f"... more messages (continue with --after {_mid(100)}, or raise --limit)" in out

        _, out, _ = run(FakeThread(184), "--before", _mid(150))
        assert f"(continue with --before {_mid(125)}, or raise --limit)" in out

        _, out, _ = run(FakeThread(184), "--limit", "184")
        assert "more messages" not in out

    @pytest.mark.parametrize(
        "argv, message",
        [
            (["--before", _mid(999)], f"Message {_mid(999)} is not in thread"),
            (["--after", _mid(999)], f"Message {_mid(999)} is not in thread"),
            (["--watch"], "can't follow a thread"),
            (["--limit", "0"], "--limit must be at least 1"),
            (["--limit", "-5"], "--limit must be at least 1"),
        ],
    )
    def test_what_a_thread_cannot_do_is_refused(self, run, argv, message):
        code, out, err = run(FakeThread(184), *argv)

        assert code == EXIT_VALIDATION
        assert message in out + err

    def test_a_thread_that_never_ends_is_an_error_not_a_short_answer(self, run, monkeypatch):
        monkeypatch.setattr(operations, "_THREAD_MAX_PAGES", 2)

        code, out, err = run(FakeThread(2500), "--limit", "2400")

        assert code == EXIT_VALIDATION
        assert "too long to read" in out + err


class TestNextPageHelper:
    def test_a_page_without_ids_names_no_next_page(self):
        assert (
            cli._messages_next_page(
                [{"created_at": "2026-01-01T00:00:00Z"}],
                has_more=True,
                forward=False,
            )
            is None
        )

    def test_has_more_gates_the_cursor(self):
        assert cli._messages_next_page([_msg(1)], has_more=False, forward=False) is None
        assert cli._messages_next_page([_msg(1)], has_more=True, forward=False) == {
            "before": _mid(1)
        }
