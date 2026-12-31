"""Exact text entry (#48): path selection, readback mismatch rule, no silent alteration."""
from __future__ import annotations

import pytest

from android_automation import resolver, text_entry as te
from android_automation.flows import actions
from android_automation.flows.errors import StepFailed


class FakeDevice:
    """Records shell calls; models ime state and broadcast result."""

    def __init__(self, ime_list="", switch_ok=True,
                 broadcast="Broadcast completed: result=0",
                 enabled=None, prev="com.google.latin/.IME", raise_on_broadcast=False):
        self.cmds = []
        self.ime_list = ime_list
        self.enabled = ime_list if enabled is None else enabled
        self.switch_ok = switch_ok
        self.broadcast = broadcast
        self.cur = prev
        self.raise_on_broadcast = raise_on_broadcast

    def shell(self, cmd, timeout=None):
        self.cmds.append(cmd)
        if cmd.startswith("ime list -a"):
            return self.ime_list
        if cmd.startswith("ime list"):
            return self.enabled
        if cmd.startswith("settings get"):
            return self.cur
        if cmd.startswith("ime set") and self.switch_ok:
            self.cur = cmd.split()[-1]
        if cmd.startswith("am broadcast"):
            if self.raise_on_broadcast:
                raise RuntimeError("adb died")
            return self.broadcast
        return ""


def test_ascii_uses_input_text_without_probing_ime():
    d = FakeDevice()
    assert te.select_path("hello world", d) == te.PATH_INPUT_TEXT
    assert d.cmds == []


def test_non_ascii_without_helper_raises_naming_chars():
    with pytest.raises(te.UnicodeEntryUnavailable) as e:
        te.select_path("Peña ú", FakeDevice())
    assert e.value.chars == ["ñ", "ú"]
    assert "ñ" in str(e.value)


def test_non_ascii_with_adbkeyboard_selected_and_typed_exactly():
    d = FakeDevice(ime_list=te.ADBKEYBOARD_IME + "\n")
    assert te.type_text(d, "Bogotá") == te.PATH_ADBKEYBOARD
    bc = [c for c in d.cmds if "ADB_INPUT_B64" in c]
    import base64
    assert base64.b64decode(bc[0].split()[-1]).decode() == "Bogotá"
    assert "ime set com.google.latin/.IME" in d.cmds  # IME restored
    assert d.cmds[-1].startswith("ime disable") is False  # was enabled before
    assert not any(c.startswith("input text") for c in d.cmds)


def test_ascii_type_text_escapes_spaces():
    d = FakeDevice()
    te.type_text(d, "a b")
    assert d.cmds == ["input text a%sb"]


@pytest.mark.parametrize("expected,actual,ok", [
    ("Peña", "Peña", True),
    ("Peña", "Pena", False),
    ("Peña", "Pea", False),
    ("12345", "$12.345", True),
    ("12345", "COP 12345", True),
    ("pedro", "Pedro", True),
    ("Pedro", "pedro", True),
    ("😀", "", False),
    ("Hola 😀", "Hola", False),
    ("Hola", "Hola 😀", True),
    ("abc", "", False),
    ("abcdef", "abc", False),
    ("", "anything", True),
    ("Pen\u0303a", "Pe\u00f1a", True),  # NFC
])
def test_field_matches(expected, actual, ok):
    assert te.field_matches(expected, actual) is ok


def _xml(text, password="false", focused="true"):
    return (f"<hierarchy><node class='android.widget.EditText' focused='{focused}' "
            f"password='{password}' text='{text}'/></hierarchy>")


def test_verify_field_states():
    assert te.verify_field("Peña", _xml("Peña"))["verified"] is True
    r = te.verify_field("Peña", _xml("Pena"))
    assert r["verified"] is False and r["actual"] == "Pena"
    assert te.verify_field("x", _xml("•", password="true"))["verified"] is None
    assert te.verify_field("x", "<hierarchy/>")["verified"] is None


@pytest.fixture
def setup(monkeypatch):
    dev = FakeDevice()
    field = type("R", (), dict(found=True, ambiguous=False, unreadable=False,
                               x=1, y=1, bounds="b", tiebreak=""))()
    monkeypatch.setattr(resolver, "resolve_text_field", lambda *a, **k: field)
    monkeypatch.setattr(actions, "_device", lambda: dev)
    monkeypatch.setattr(actions.dev, "clear_focused_edittext", lambda d, **kw: None)
    monkeypatch.setattr(actions.dev, "hide_keyboard", lambda d: {"method": "back"})
    monkeypatch.setattr(actions.time, "sleep", lambda s: None)
    monkeypatch.setattr(te.time, "sleep", lambda s: None)
    return dev


def test_set_text_non_ascii_without_helper_fails_not_normalizes(setup):
    with pytest.raises(StepFailed) as e:
        actions._set_text("Name", "Peña")
    assert "ñ" in str(e.value)
    assert not any(c.startswith("input text") for c in setup.cmds)


def test_set_text_mismatch_fails(setup, monkeypatch):
    monkeypatch.setattr(te, "read_field", lambda x=None, t=None, **kw: ("Pe", False))
    with pytest.raises(StepFailed) as e:
        actions._set_text("Name", "Pedro")
    assert "mismatch" in str(e.value)


def test_set_text_ok_with_formatting_field(setup, monkeypatch):
    monkeypatch.setattr(te, "read_field", lambda x=None, t=None, **kw: ("$12.345", False))
    out = actions._set_text("Amount", "12345")
    assert out["verified"] is True and out["value"] == "12345"


ADB = te.ADBKEYBOARD_IME


def test_ime_switch_silently_failing_fails_and_never_broadcasts():
    d = FakeDevice(ime_list=ADB, switch_ok=False)
    with pytest.raises(te.TextEntryError):
        te.type_text(d, "ñ")
    assert not any(c.startswith("am broadcast") for c in d.cmds)


REAL_SUCCESS_OUTPUT = (
    "Broadcasting: Intent { act=ADB_INPUT_B64 flg=0x400000 (has extras) }\n"
    "Broadcast completed: result=0\n")


def test_broadcast_without_completed_line_fails():
    d = FakeDevice(ime_list=ADB, broadcast="")
    with pytest.raises(te.TextEntryError):
        te.type_text(d, "ñ")


def test_real_broadcast_success_output_with_matching_readback_passes(monkeypatch):
    d = FakeDevice(ime_list=ADB, broadcast=REAL_SUCCESS_OUTPUT)
    monkeypatch.setattr(te, "read_field", lambda x=None, t=None, **kw: ("Bogotá", False))
    monkeypatch.setattr(te.time, "sleep", lambda s: None)
    r = te.enter_text(d, "Bogotá")
    assert r["path"] == te.PATH_ADBKEYBOARD and r["verified"] is True


def test_real_broadcast_success_output_with_none_readback_fails(monkeypatch):
    d = FakeDevice(ime_list=ADB, broadcast=REAL_SUCCESS_OUTPUT)
    monkeypatch.setattr(te, "read_field", lambda x=None, t=None, **kw: (None, False))
    monkeypatch.setattr(te.time, "sleep", lambda s: None)
    with pytest.raises(te.TextEntryError):
        te.enter_text(d, "Bogotá")


def test_finally_restores_when_broadcast_raises():
    d = FakeDevice(ime_list=ADB, raise_on_broadcast=True)
    with pytest.raises(RuntimeError):
        te.type_text(d, "ñ")
    assert "ime set com.google.latin/.IME" in d.cmds


def test_helper_disabled_if_it_was_not_enabled_before():
    d = FakeDevice(ime_list=ADB, enabled="")
    te.type_text(d, "ñ")
    assert f"ime disable {ADB}" in d.cmds


def test_verified_none_on_adbkeyboard_path_fails(monkeypatch):
    d = FakeDevice(ime_list=ADB)
    monkeypatch.setattr(te, "read_field", lambda x=None, t=None, **kw: (None, False))
    monkeypatch.setattr(te.time, "sleep", lambda s: None)
    with pytest.raises(te.TextEntryError):
        te.enter_text(d, "ñ")


def test_verified_none_password_on_adbkeyboard_passes_with_note(monkeypatch):
    d = FakeDevice(ime_list=ADB)
    monkeypatch.setattr(te, "read_field", lambda x=None, t=None, **kw: ("***", True))
    monkeypatch.setattr(te.time, "sleep", lambda s: None)
    r = te.enter_text(d, "ñ")
    assert r["verified"] is None and "password" in r["note"]


def test_ascii_unreadable_does_not_fail(monkeypatch):
    monkeypatch.setattr(te, "read_field", lambda x=None, t=None, **kw: (None, False))
    monkeypatch.setattr(te.time, "sleep", lambda s: None)
    assert te.enter_text(FakeDevice(), "abc")["verified"] is None


def test_mismatch_reread_once_then_passes(monkeypatch):
    seq = iter([("Pe", False), ("Pedro", False)])
    monkeypatch.setattr(te, "read_field", lambda x=None, t=None, **kw: next(seq))
    monkeypatch.setattr(te.time, "sleep", lambda s: None)
    assert te.enter_text(FakeDevice(), "Pedro")["verified"] is True


def test_read_field_prefers_target_bounds_over_focused():
    xml = ("<hierarchy>"
           "<node class='android.widget.EditText' focused='true' bounds='[0,0][10,10]' text='other'/>"
           "<node class='android.widget.EditText' focused='false' bounds='[0,20][10,30]' text='mine'/>"
           "</hierarchy>")
    tgt = type("T", (), dict(bounds="[0,20][10,30]", rid=""))()
    assert te.read_field(xml, tgt) == ("mine", False)
    assert te.read_field(xml, None) == ("other", False)


@pytest.mark.parametrize("payload", ["x'; echo pwned; '", "$HOME `id` $(id)", "a\"b\\c"])
def test_ascii_text_is_typed_literally(payload):
    import shlex
    d = FakeDevice()
    te.type_text(d, payload)
    cmd = d.cmds[0]
    parts = shlex.split(cmd)  # what the device shell would see
    assert parts[:2] == ["input", "text"] and len(parts) == 3
    assert parts[2] == payload.replace(" ", "%s")


def _recovery(monkeypatch, d):
    from android_automation import recovery, device as devmod
    field = type("R", (), dict(found=True, unreadable=False, x=1, y=1, bounds="b", rid=""))()
    monkeypatch.setattr(resolver, "resolve_text_field", lambda *a, **k: field)
    monkeypatch.setattr(devmod, "get_device", lambda: d)
    monkeypatch.setattr(devmod, "clear_focused_edittext", lambda x, **kw: None)
    monkeypatch.setattr(te.time, "sleep", lambda s: None)
    return recovery


def test_recovery_set_text_non_ascii_without_helper_fails(monkeypatch):
    d = FakeDevice()
    rec = _recovery(monkeypatch, d)
    out = rec.apply_recovery_action(rec.RecoveryAction("set_text", {"label": "N", "value": "Peña"}))
    assert out["ok"] is False and "ñ" in out["error"]
    assert not any(c.startswith("input text") for c in d.cmds)


def test_recovery_set_text_mismatch_fails_and_ok_on_match(monkeypatch):
    d = FakeDevice()
    rec = _recovery(monkeypatch, d)
    monkeypatch.setattr(te, "read_field", lambda x=None, t=None, **kw: ("Pe", False))
    act = rec.RecoveryAction("set_text", {"label": "N", "value": "Pedro"})
    assert rec.apply_recovery_action(act)["ok"] is False
    monkeypatch.setattr(te, "read_field", lambda x=None, t=None, **kw: ("Pedro", False))
    assert rec.apply_recovery_action(act)["ok"] is True


# handle_set_text (MCP tool)
def _tool(monkeypatch, d):
    from android_automation import tools
    monkeypatch.setattr(tools.dev, "get_device", lambda: d)
    monkeypatch.setattr(tools.dev, "clear_focused_edittext", lambda x, **kw: None)
    monkeypatch.setattr(tools.dev, "hide_keyboard", lambda x: {"hidden": True, "method": "back"})
    monkeypatch.setattr(te.time, "sleep", lambda s: None)
    monkeypatch.setattr(tools.time, "sleep", lambda s: None)
    monkeypatch.setattr(tools, "_maybe_ui_diff", lambda args, act: act())
    return tools


def _call(tools, text):
    import json
    out = tools.handle_set_text({"text": text})[0].text
    try:
        return json.loads(out)
    except ValueError:
        return {"raw": out}


def test_tool_set_text_path_selection_error(monkeypatch):
    d = FakeDevice()
    r = _call(_tool(monkeypatch, d), "Peña")
    assert r["status"] == "error" and r["unsupported"] == ["ñ"]
    assert not any(c.startswith("input text") for c in d.cmds)


def test_tool_set_text_mismatch_error(monkeypatch):
    tools = _tool(monkeypatch, FakeDevice())
    monkeypatch.setattr(te, "read_field", lambda x=None, t=None, **kw: ("Pe", False))
    r = _call(tools, "Pedro")
    assert r["status"] == "error" and "mismatch" in r["message"]


def test_tool_set_text_success(monkeypatch):
    tools = _tool(monkeypatch, FakeDevice())
    monkeypatch.setattr(te, "read_field", lambda x=None, t=None, **kw: ("Pedro", False))
    r = _call(tools, "Pedro")
    assert "status" not in r or r["status"] != "error"
