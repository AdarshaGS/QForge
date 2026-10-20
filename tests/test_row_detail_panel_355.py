"""Issue #355: the row-detail sidebar pretty-prints JSON for display but
only writes a cell back when the value actually changed."""
from ui.row_detail_panel import pretty_json, value_to_write


def test_json_display_and_write_back():
    original = '{"a": 1, "b": [1, 2]}'
    shown = pretty_json(original)
    assert shown is not None and "\n" in shown

    # Opening and leaving the field (re-indented only) is not an edit.
    assert value_to_write(original, shown) is None
    # A real JSON change is written back compactly on one line.
    assert value_to_write(original, shown.replace("1,", "5,", 1)) == '{"a": 5, "b": [1, 2]}'
    # Plain text is written as typed; unchanged text is not an edit.
    assert value_to_write("hello", "hello") is None
    assert value_to_write("hello", "hello world") == "hello world"
    assert pretty_json("not json") is None
