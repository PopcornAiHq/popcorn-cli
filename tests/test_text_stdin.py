"""Free text on stdin, the route that keeps the shell's hands off it.

Inside double quotes a shell runs backticks and `$(...)` before the CLI starts
and hands over their output, which nothing in the CLI can detect. So the text
commands take `-`, and the help shows a quoted here-document first. The round
trip is tested through a real shell: the claim is about the shell, and a faked
stdin would prove nothing.
"""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import sys
from typing import Any
from unittest.mock import MagicMock

import pytest

from popcorn_cli import cli
from popcorn_core import operations
from popcorn_core.errors import EXIT_VALIDATION

_ID = "00000000-0000-4000-8000-000000000001"

# Everything a shell would rewrite, and an indented first line and a blank one,
# which trimming would lose.
_TRICKY = """\
    Run `make test`, not $(echo make all).

It's in $HOME, "quoted" and 'quoted', with a \\ and 100% of a \\n.
\tLast line, é and 🍿"""

# Runs the CLI with a stand-in API client, and prints what it would have posted.
_HARNESS = """
import json, sys
from unittest.mock import MagicMock
from popcorn_cli import cli
from popcorn_core import operations
client = MagicMock()
client.post.return_value = {}
cli._check_and_update = lambda: None
cli._get_client = lambda args: client
operations.resolve_conversation = lambda client, ref: ref
sys.argv = ["popcorn", *sys.argv[1:], "--json"]
cli.main()
sys.stderr.write(json.dumps(client.post.call_args.kwargs["data"]["content"]["parts"]))
"""


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs a shell")
@pytest.mark.parametrize(
    "command", ["message send '#example' -", f"message edit '#example' {_ID} -"]
)
def test_a_quoted_here_document_arrives_exactly_as_written(tmp_path, command):
    harness = tmp_path / "harness.py"
    harness.write_text(_HARNESS, encoding="utf-8")
    script = f"'{sys.executable}' '{harness}' {command} <<'EOF'\n{_TRICKY}\nEOF\n"

    done = subprocess.run(["bash", "-c", script], capture_output=True, encoding="utf-8")

    assert done.returncode == 0, done.stderr
    assert json.loads(done.stderr) == [{"type": "text", "content": _TRICKY}]


class _Stdin(io.StringIO):
    def __init__(self, text: str = "", tty: bool = False) -> None:
        super().__init__(text)
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


@pytest.fixture()
def run(monkeypatch, mock_client, capsys):
    """Run one command with the given stdin: exit code, output, API client."""

    def _run(stdin: _Stdin, *argv: str) -> tuple[int, str, MagicMock]:
        mock_client.post.return_value = {}
        monkeypatch.setattr(cli, "_check_and_update", lambda: None)
        monkeypatch.setattr(cli, "_get_client", lambda args: mock_client)
        monkeypatch.setattr(operations, "resolve_conversation", lambda client, ref: ref)
        monkeypatch.setattr(sys, "stdin", stdin)
        monkeypatch.setattr(sys, "argv", ["popcorn", *argv])
        code = 0
        try:
            cli.main()
        except SystemExit as e:
            code = int(e.code or 0)
        out = capsys.readouterr()
        return code, out.out + out.err, mock_client

    return _run


def _text(client: MagicMock) -> Any:
    return client.post.call_args.kwargs["data"]["content"]["parts"][0]["content"]


@pytest.mark.parametrize(
    "argv",
    [
        ["edit", "#example", _ID, "-"],
        ["edit", "#example", _ID],
        ["edit", "--channel", "#example", _ID, "-"],
        ["edit", "--channel", "#example", _ID],
        ["edit", _ID, "--channel", "#example"],
        ["send", "#example", "-"],
        ["send", "#example"],
        ["send", "#example", "--thread", _ID, "-"],
    ],
)
def test_send_and_edit_read_a_dash_or_a_pipe(run, argv):
    code, out, client = run(_Stdin("piped `text`\n"), "message", *argv)

    assert code == 0, out
    assert _text(client) == "piped `text`"
    data = client.post.call_args.kwargs["data"]
    assert data["conversation"] == "#example"
    if argv[0] == "edit":
        assert data["message"] == _ID


@pytest.mark.parametrize(
    "argv",
    [
        ["edit", "#example", _ID, "typed"],
        ["edit", "--channel", "#example", _ID, "typed"],
        # A flag before the text, which argparse before 3.12 rejects wherever
        # the text is an optional positional.
        ["edit", "--channel", "#example", _ID, "--no-mentions", "typed"],
        ["edit", _ID, "--channel", "#example", "typed"],
        ["send", "#example", "--thread", _ID, "typed"],
        ["send", "--channel", "#example", "typed"],
    ],
)
def test_text_given_as_an_argument_wins_over_stdin(run, argv):
    code, out, client = run(_Stdin("not this"), "message", *argv)

    assert code == 0, out
    assert _text(client) == "typed"
    assert client.post.call_args.kwargs["data"]["conversation"] == "#example"


@pytest.mark.parametrize("extra", [["typed", "again"], ["--unknown"]])
def test_arguments_that_fit_nowhere_are_still_refused(run, extra):
    code, out, client = run(_Stdin(), "message", "edit", "#example", _ID, *extra)

    assert code != 0
    assert "unrecognized arguments" in out
    client.post.assert_not_called()


@pytest.mark.parametrize(
    "stdin, argv, message",
    [
        (_Stdin(" \n"), ["edit", "#example", _ID, "-"], "stdin was empty"),
        (_Stdin(""), ["edit", "#example", _ID], "stdin was empty"),
        (_Stdin(tty=True), ["edit", "#example", _ID], "Provide the new content"),
        (_Stdin(" \n"), ["send", "#example", "-"], "Provide a message"),
    ],
)
def test_no_text_is_an_error_not_a_blank_message(run, stdin, argv, message):
    code, out, client = run(stdin, "message", *argv)

    assert code == EXIT_VALIDATION
    assert message in out
    client.post.assert_not_called()


def test_channel_description_reads_a_dash(run, monkeypatch):
    update = MagicMock(return_value={})
    monkeypatch.setattr(operations, "update_conversation", update)

    run(_Stdin("About `x`\n"), "channel", "edit", "#example", "--description", "-")
    assert update.call_args.kwargs["description"] == "About `x`"

    run(_Stdin("not this"), "channel", "edit", "#example", "--name", "example-two")
    assert update.call_args.kwargs["description"] == ""


def test_webhook_descriptions_read_a_dash(run, monkeypatch):
    create, update = MagicMock(return_value={}), MagicMock(return_value={})
    monkeypatch.setattr(operations, "create_webhook", create)
    monkeypatch.setattr(operations, "update_webhook", update)

    run(_Stdin("For `x`\n"), "webhook", "create", "#example", "hook", "--description", "-")
    assert create.call_args.kwargs["description"] == "For `x`"

    code, out, _ = run(_Stdin("For `y`\n"), "webhook", "update", _ID, "--description", "-")
    assert code == 0, out
    assert "For `y`" in str(update.call_args)


@pytest.mark.parametrize("command", ["send", "edit", "answer"])
def test_help_shows_the_here_document_before_the_argument_form(run, command):
    code, out, _ = run(_Stdin(), "message", command, "--help")

    assert code == 0
    # Flush left, or a pasted example never finds its closing EOF.
    assert " - <<'EOF'\n" in out and "\nEOF\n" in out
    assert out.index("<<'EOF'") < out.index("Short plain text")
