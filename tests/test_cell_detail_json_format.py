"""The cell-value popup shows JSON objects/arrays indented, without ever
changing the stored value unless the user actually edits it."""
import json
import os

import pandas as pd
import pytest

from utils.json_pretty import (
    NestedMappingError, format_for_display, minify_json, nested_names, pretty_json,
    restore_from_display)

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

COMPACT = ('{"officeId":1,"name":"Fake Holder","rate":1.10,"tags":[],"meta":{},'
           '"mobileNo":"{\\"isEncrypted\\":false,\\"value\\":\\"9000000001\\"}",'
           '"city":"caf\\u00e9","list":[1,{"a":null}],"ok":true}')


# ── helper ────────────────────────────────────────────────────────────────

def test_pretty_indents_and_is_lossless():
    pretty = pretty_json(COMPACT)
    assert pretty.startswith('{\n  "officeId": 1,\n')
    assert '"tags": []' in pretty and '"meta": {}' in pretty
    assert '"rate": 1.10' in pretty            # number text kept verbatim
    assert 'caf\\u00e9' in pretty               # escape kept verbatim
    assert json.loads(pretty) == json.loads(COMPACT)
    assert minify_json(pretty) == COMPACT       # exact round trip


@pytest.mark.parametrize("text", [
    "", "plain text", "NULL", "123", '"just a string"', "true",
    "{not json", "[1, 2", "SELECT '{}'",
])
def test_non_containers_are_left_alone(text):
    assert pretty_json(text) is None
    assert minify_json(text) is None


def test_strings_containing_structural_chars_untouched():
    text = '{"k":"a, b: {c} [d] \\" e"}'
    assert minify_json(pretty_json(text)) == text


def test_top_level_array_and_surrounding_whitespace():
    assert pretty_json('  [1,2]  ') == "[\n  1,\n  2\n]"


# ── nested JSON stored as strings ─────────────────────────────────────────

NESTED = ('{"officeId":1,"firstname":"Testone","rate":1.10,'
          '"mobileNo":"{\\"isEncrypted\\":false,\\"value\\":\\"9000000001\\"}",'
          '"email":"{\\"isEncrypted\\":false,\\"value\\":\\"test.one@example.invalid\\"}",'
          '"note":"{not json","externalId":"PIITEST-001"}')


def test_nested_strings_are_expanded_for_display():
    shown, paths = format_for_display(NESTED)
    assert '"mobileNo": {\n    "isEncrypted": false,\n    "value": "9000000001"\n  }' in shown
    assert '"rate": 1.10' in shown
    assert '"note": "{not json"' in shown       # invalid JSON string untouched
    assert sorted(nested_names(paths)) == ["email", "mobileNo"]


def test_unedited_nested_display_restores_exactly():
    shown, paths = format_for_display(NESTED)
    assert restore_from_display(shown, NESTED, paths) == NESTED


def test_edit_inside_nested_value_is_reencoded_as_string():
    shown, paths = format_for_display(NESTED)
    out = restore_from_display(shown.replace("9000000001", "9000000009"), NESTED, paths)
    assert out == NESTED.replace("9000000001", "9000000009")
    assert isinstance(json.loads(out)["mobileNo"], str)


def test_reordered_or_deleted_keys_dont_misplace_reencoding():
    shown, paths = format_for_display('{"a":{"x":1},"b":"{\\"y\\":2}"}')
    # user swaps the order of a and b, and edits b's inner value
    edited = '{"b": {"y": 3}, "a": {"x": 1}}'
    out = json.loads(restore_from_display(edited, '{"a":{"x":1},"b":"{\\"y\\":2}"}', paths))
    assert out == {"b": '{"y":3}', "a": {"x": 1}}   # a stays a real object
    # user deletes b entirely: can't be mapped back with certainty -> refused
    with pytest.raises(NestedMappingError):
        restore_from_display('{"a": {"x": 1}}', '{"a":{"x":1},"b":"{}"}',
                             format_for_display('{"a":{"x":1},"b":"{}"}')[1])


def test_doubly_nested_strings_round_trip():
    inner = json.dumps({"deep": json.dumps({"z": 1}, separators=(",", ":"))}, separators=(",", ":"))
    text = json.dumps({"outer": inner}, separators=(",", ":"))
    shown, paths = format_for_display(text)
    assert '"z": 1' in shown
    assert restore_from_display(shown, text, paths) == text
    out = restore_from_display(shown.replace('"z": 1', '"z": 2'), text, paths)
    assert json.loads(json.loads(json.loads(out)["outer"])["deep"]) == {"z": 2}


def test_nested_edit_made_invalid_is_saved_as_typed():
    shown, paths = format_for_display(NESTED)
    assert restore_from_display(shown + "x", NESTED, paths) == shown + "x"


# ── review findings: never guess, never rewrite untouched text ────────────

def _edit_roundtrip(original, edit):
    shown, nested = format_for_display(original)
    return restore_from_display(edit(shown), original, nested)


def test_duplicate_keys_are_never_expanded_or_swapped():
    text = '{"a":{"x":1},"a":"{\\"y\\":2}","n":1}'
    shown, nested = format_for_display(text)
    assert nested == []                              # ambiguous: not expanded
    out = restore_from_display(shown.replace('"n": 1', '"n": 2'), text, nested)
    assert out == text.replace('"n":1', '"n":2')


def test_array_resize_on_path_is_refused():
    text = '{"a":["{\\"x\\":1}",{"y":2}]}'
    with pytest.raises(NestedMappingError):
        _edit_roundtrip(text, lambda t: t.replace('"a": [', '"a": [{"z": 0}, ', 1))


def test_renamed_nested_key_is_refused():
    text = '{"m":"{\\"a\\":1}"}'
    with pytest.raises(NestedMappingError):
        _edit_roundtrip(text, lambda t: t.replace('"m"', '"n"'))


def test_nested_value_turned_into_scalar_is_refused():
    text = '{"m":"{\\"a\\":1}"}'
    shown, nested = format_for_display(text)
    with pytest.raises(NestedMappingError):
        restore_from_display('{"m": 5}', text, nested)


def test_untouched_strings_keep_their_escapes_when_nested_present():
    text = '{"k":"\\u00e9\\/","m":"{\\"a\\":1.10}","n":1}'
    assert _edit_roundtrip(text, lambda t: t.replace('"n": 1', '"n": 2')) == \
        text.replace('"n":1', '"n":2')


def test_untouched_inner_string_with_odd_spacing_kept_verbatim():
    text = '{"m":" { \\"a\\": 1 } ","n":1}'
    assert _edit_roundtrip(text, lambda t: t.replace('"n": 1', '"n": 2')) == \
        text.replace('"n":1', '"n":2')


def test_lone_surrogate_string_not_expanded():
    text = '{"m":"{\\"a\\":\\"\\ud800\\"}","n":1}'   # inner holds an escaped surrogate: fine
    shown, nested = format_for_display(text)
    assert restore_from_display(shown, text, nested) == text
    raw = '{"m":"{\\"a\\":1}\ud800"}'               # string with a real lone surrogate
    assert format_for_display(raw) is None or format_for_display(raw)[1] == []


def test_compact_value_with_trailing_newline_stays_compact():
    assert _edit_roundtrip('{"a":1}\n', lambda t: t.replace("1", "2")) == '{"a":2}\n'
    assert _edit_roundtrip('{"m":"{\\"a\\":1}"}\n', lambda t: t.replace("1", "2")) == \
        '{"m":"{\\"a\\":2}"}\n'


def test_non_json_whitespace_is_not_stripped():
    assert pretty_json('\xa0{"a":1}') is None


# ── dialog ────────────────────────────────────────────────────────────────

pytest.importorskip("PySide6")
from PySide6.QtWidgets import (  # noqa: E402
    QApplication, QDialog, QDialogButtonBox, QPlainTextEdit)

from ui.editable_table import EditableTableWidget  # noqa: E402

_app = QApplication.instance() or QApplication([])


def _table(value):
    table = EditableTableWidget()
    table.load_data(pd.DataFrame({"id": [1], "doc": [value]}), table_name="t")
    table.set_primary_key_columns(["id"])
    return table


def _run(monkeypatch, table, edit=None):
    seen = {}

    def fake_exec(self):
        te = self.findChild(QPlainTextEdit)
        seen["shown"] = te.toPlainText()
        if edit:
            te.setPlainText(edit(te.toPlainText()))
        self.findChild(QDialogButtonBox).accepted.emit()
        return QDialog.Accepted

    monkeypatch.setattr(QDialog, "exec", fake_exec)
    table._open_cell_detail(table.item(0, 1))
    return seen["shown"]


def test_json_is_shown_formatted_and_unedited_save_is_no_change(monkeypatch):
    table = _table(COMPACT)
    shown = _run(monkeypatch, table)
    assert shown == format_for_display(COMPACT)[0]
    assert table.item(0, 1).text() == COMPACT
    assert not table.has_changes()


def test_edited_compact_json_is_saved_compact(monkeypatch):
    table = _table(COMPACT)
    _run(monkeypatch, table, edit=lambda t: t.replace('"Fake Holder"', '"Real Holder"'))
    saved = table.item(0, 1).text()
    # Byte-exact apart from the edit: compact, numbers and escapes verbatim,
    # nested mobileNo still a string.
    assert saved == COMPACT.replace("Fake Holder", "Real Holder")
    assert table.has_changes()


def test_edited_into_invalid_json_is_saved_as_typed(monkeypatch):
    table = _table(COMPACT)
    _run(monkeypatch, table, edit=lambda t: t + "\noops")
    assert table.item(0, 1).text() == format_for_display(COMPACT)[0] + "\noops"


def test_already_spaced_json_keeps_user_text(monkeypatch):
    spaced = '{"a": 1, "b": 2}'
    table = _table(spaced)
    _run(monkeypatch, table, edit=lambda t: t.replace("1", "5"))
    # stored value wasn't compact, so we don't impose a style: save as typed
    assert table.item(0, 1).text() == pretty_json(spaced).replace("1", "5")


def test_plain_text_unchanged_behaviour(monkeypatch):
    table = _table("SELECT 1")
    assert _run(monkeypatch, table) == "SELECT 1"
    assert not table.has_changes()


def test_nested_json_shown_expanded_and_unedited_save_is_no_change(monkeypatch):
    table = _table(NESTED)
    shown = _run(monkeypatch, table)
    assert '"mobileNo": {' in shown
    assert table.item(0, 1).text() == NESTED
    assert not table.has_changes()


def test_nested_json_edit_saves_compact_with_strings_restored(monkeypatch):
    table = _table(NESTED)
    _run(monkeypatch, table, edit=lambda t: t.replace("9000000001", "9000000009"))
    assert table.item(0, 1).text() == NESTED.replace("9000000001", "9000000009")


def test_unmappable_nested_edit_is_refused_and_nothing_saved(monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    warned = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: warned.append(a))
    table = _table(NESTED)
    _run(monkeypatch, table, edit=lambda t: t.replace('"mobileNo"', '"phone"'))
    assert warned
    assert table.item(0, 1).text() == NESTED
    assert not table.has_changes()


def test_unticking_expand_shows_stored_strings(monkeypatch):
    from PySide6.QtWidgets import QCheckBox
    seen = {}

    def fake_exec(self):
        self.findChild(QCheckBox).setChecked(False)
        seen["shown"] = self.findChild(QPlainTextEdit).toPlainText()
        self.findChild(QDialogButtonBox).accepted.emit()
        return QDialog.Accepted

    monkeypatch.setattr(QDialog, "exec", fake_exec)
    table = _table(NESTED)
    table._open_cell_detail(table.item(0, 1))
    assert seen["shown"] == pretty_json(NESTED)
    assert not table.has_changes()
