import pytest

from slipstream.commands import Command, LineParser, ParseError, is_risky


def one(line):
    parser = LineParser()
    commands = parser.feed(line + "\n")
    [cmd] = commands + parser.close() if not commands else commands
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


@pytest.mark.parametrize(
    "line,expected",
    [
        ("move 5 6", Command("move", x=5, y=6)),
        ("key cmd+shift+s", Command("key", text="cmd+shift+s")),
        ("scroll 100 200 -300", Command("scroll", x=100, y=200, dy=-300)),
        ('open "Safari"', Command("open", text="Safari")),
        ("look", Command("look")),
        ('done "Sent it"', Command("done", text="Sent it")),
    ],
)
def test_each_verb(line, expected):
    assert one(line) == expected
    assert str(expected) == line


@pytest.mark.parametrize("line", ["explode 1 2", "click ten 20", "click 10", "key"])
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


@pytest.mark.parametrize(
    "cmd,request_text",
    [
        (Command("key", text="delete"), "delete this email"),
        (Command("key", text="backspace"), "delete this email"),
        (Command("key", text="command+delete"), "tidy up"),
        (Command("click", x=1, y=1, label="paper plane icon"), "send the message"),
        (Command("click", x=1, y=1, label="OK"), "delete the file"),
        (Command("key", text="return"), "tell John I am late"),
        (Command("key", text="cmd+enter"), "answer that I agree"),
        (Command("type", text="hi\r"), "say hi to Sam"),
        (Command("key", text="return"), "search for John and tell him I am late"),
    ],
)
def test_ordinary_ways_to_send_or_delete_need_confirmation(cmd, request_text):
    assert is_risky(cmd, request_text)


@pytest.mark.parametrize(
    "cmd,request_text",
    [
        (Command("key", text="return"), "google the weather"),
        (Command("key", text="return"), "go to example dot com"),
        (Command("key", text="delete"), "fix the typo"),
        (Command("click", x=1, y=1, label="Reply"), "no wait click Reply instead"),
        (Command("click", x=1, y=1, label="report.pdf"), "delete report.pdf"),
        (Command("click", x=1, y=1, label="Message field"), "tell John I am late"),
        (Command("type", text="I am late"), "tell John I am late"),
    ],
)
def test_harmless_steps_do_not_nag(cmd, request_text):
    assert not is_risky(cmd, request_text)


def test_real_newline_inside_a_string_is_text():
    p = LineParser()
    assert p.feed('type "a\nb"\nkey tab\n') == [Command("type", text="a\nb"), Command("key", text="tab")]


def test_escaped_quote_does_not_end_the_string():
    assert LineParser().feed('type "a \\" b\nc"\n') == [Command("type", text='a " b\nc')]


def test_never_closed_string_is_an_error_not_silence():
    p = LineParser()
    assert p.feed('type "half\nkey return\n') == []
    with pytest.raises(ParseError):
        p.close()


@pytest.mark.parametrize(
    "request_text",
    [
        "find my chat with John and write hello",
        "open Slack and type hello team",
        "look up Sam and leave a note",
    ],
)
def test_return_after_writing_needs_confirmation(request_text):
    assert is_risky(Command("key", text="return"), request_text)
    assert is_risky(Command("type", text="hello\n"), request_text)


def test_return_the_user_asked_for_is_fine():
    assert not is_risky(Command("key", text="return"), "type hello and press return")
    assert not is_risky(Command("key", text="return"), "hit enter")


def test_out_of_range_model_coordinates_are_not_pulled_onto_the_screen():
    from slipstream.commands import to_pixels

    assert to_pixels(Command("click", x=1000, y=1000), 1280, 800) == Command("click", x=1279, y=799)
    assert to_pixels(Command("click", x=1500, y=10), 1280, 800).x >= 1280
