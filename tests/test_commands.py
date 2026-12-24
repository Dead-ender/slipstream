import pytest

from slipstream.commands import Command, LineParser, ParseError, is_risky


def one(line):
    [cmd] = LineParser().feed(line + "\n")
    return cmd


def test_command_emitted_only_at_newline():
    p = LineParser()
    assert p.feed("click 10 2") == []
    [cmd] = p.feed('0 "OK"\n')
    assert (cmd.kind, cmd.x, cmd.y, cmd.label) == ("click", 10, 20, "OK")


def test_several_commands_in_one_delta():
    cmds = LineParser().feed('key cmd+l\ntype "hi"\nkey ret')
    assert [c.kind for c in cmds] == ["key", "type"]


def test_type_roundtrips_quotes_newline_unicode():
    assert one('type "say \\"hi\\"\\nनमस्ते"').text == 'say "hi"\nनमस्ते'


@pytest.mark.parametrize("line,expected", [
    ("move 5 6", Command("move", x=5, y=6)),
    ("key cmd+shift+s", Command("key", text="cmd+shift+s")),
    ("scroll 100 200 -300", Command("scroll", x=100, y=200, dy=-300)),
    ('open "Safari"', Command("open", text="Safari")),
    ("look", Command("look")),
    ('done "Sent it"', Command("done", text="Sent it")),
])
def test_each_verb(line, expected):
    assert one(line) == expected
    assert str(expected) == line


@pytest.mark.parametrize("line", ["explode 1 2", "click ten 20", "click 10", 'type "open', "key"])
def test_malformed_line_raises_parse_error(line):
    with pytest.raises(ParseError):
        one(line)


def test_blank_lines_and_code_fences_ignored():
    assert LineParser().feed("\n```\n\n") == []


def test_unterminated_line_dropped_on_close():
    p = LineParser()
    p.feed('type "half a sent')
    assert p.close() == []


def test_complete_last_line_without_newline_kept_on_close():
    p = LineParser()
    p.feed('done "ok"')
    assert p.close() == [Command("done", text="ok")]


@pytest.mark.parametrize("label", ["Send", "Delete", "Buy now", "Pay $5", "Submit"])
def test_risky_labels(label):
    assert is_risky(Command("click", x=1, y=1, label=label), "")


@pytest.mark.parametrize("label", ["Search", "Payload viewer", "Sender name"])
def test_ordinary_labels_not_risky(label):
    assert not is_risky(Command("click", x=1, y=1, label=label), "open it")


def test_keys_that_can_commit_are_risky_only_for_a_risky_request():
    assert is_risky(Command("key", text="return"), "send the message")
    assert not is_risky(Command("key", text="return"), "search for cats")
    assert is_risky(Command("key", text="cmd+delete"), "tidy up")


def test_typed_newline_is_risky_for_a_risky_request():
    assert is_risky(Command("type", text="hi\n"), "send hi to Sam")
    assert not is_risky(Command("type", text="hi"), "send hi to Sam")


def test_unlabelled_click_is_risky_for_a_risky_request():
    assert is_risky(Command("click", x=1, y=1), "delete this file")
    assert not is_risky(Command("click", x=1, y=1, label="File"), "delete this file")


def test_commands_before_a_malformed_line_are_not_lost():
    p = LineParser()
    assert p.feed("look\nexplode\n") == [Command("look")]
    with pytest.raises(ParseError):
        p.close()


@pytest.mark.parametrize("line", ['done "Saved it"', "done Saved it"])
def test_done_summary_needs_no_quotes(line):
    assert one(line) == Command("done", text="Saved it")
