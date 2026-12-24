import json

from slipstream.metrics import Trace


def test_marks_are_written_as_json_lines(tmp_path):
    t = Trace(tmp_path / "t.jsonl")
    t.mark("talk_end", version=3)
    [line] = (tmp_path / "t.jsonl").read_text().splitlines()
    event = json.loads(line)
    assert event["name"] == "talk_end" and event["version"] == 3 and event["t_ns"] > 0
    assert t.events == [event]


def test_trace_folder_is_created(tmp_path):
    Trace(tmp_path / "new" / "t.jsonl").mark("x")
    assert (tmp_path / "new" / "t.jsonl").exists()
