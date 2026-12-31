"""Fewer device calls per tool call (#35, part B).

Fakes only: an in-memory device with one text field; dumps and adb commands are
counted.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from adbutils.errors import AdbError

from android_automation import (analysis, config, device as dev, server, text_entry as te,
                                tools, ui_diff, view_tree, window)
from android_automation.device_errors import DeviceUnreachable
from android_automation.flows import actions

SERIAL = "emulator-5554"
BOUNDS = "[100,400][900,500]"


class Phone:
    """One EditText. Records commands; `stuck` characters survive deleting."""

    def __init__(self, text="", stuck="", password=False, fmt=None, size=(1080, 1920)):
        self.serial = SERIAL
        self.text, self.stuck, self.password = text, stuck, password
        self.fmt = fmt or (lambda s: s)
        self.size = size
        self.typed = ""
        self.commands: list[str] = []
        self.dumps = 0
        self.gone = False

    def shell(self, cmd, timeout=None):
        if self.gone:
            raise AdbError(f"device '{SERIAL}' not found")
        self.commands.append(cmd)
        if cmd == "echo alive":
            return "alive"
        if cmd.startswith("input keyevent 67"):
            for _ in range(cmd.split().count("67")):
                if self.typed:
                    self.typed = self.typed[:-1]
                    self.text = self.fmt(self.typed) if self.typed else self.stuck
                elif len(self.text) > len(self.stuck):
                    self.text = self.text[:-1]
        elif cmd.startswith("input text "):
            self.typed = cmd[len("input text "):].strip("'").replace("%s", " ")
            # Typed at the start, so anything stuck stays behind the new text.
            self.text = self.fmt(self.typed) + self.text
        elif cmd == "dumpsys window displays":
            w, h = self.size
            return f"init={w}x{h} cur={w}x{h}\n mAppBounds=Rect(0, 100 - {w}, {h - 100})"
        return ""

    def dump(self):
        if self.gone:
            raise DeviceUnreachable("device unreachable")
        self.dumps += 1
        password = "true" if self.password else "false"
        text = "" if self.password else self.text
        return ('<hierarchy rotation="0"><node class="android.widget.FrameLayout" '
                'bounds="[0,0][1080,1920]">'
                f'<node class="android.widget.EditText" text="{text}" content-desc="Qty" '
                f'focused="true" password="{password}" clickable="true" bounds="{BOUNDS}"/>'
                "</node></hierarchy>")

    def count(self, prefix):
        return sum(1 for c in self.commands if c.startswith(prefix))


@pytest.fixture
def phone(monkeypatch):
    p = Phone()
    for mod in (view_tree, actions, analysis):
        monkeypatch.setattr(mod, "get_view_xml", lambda: p.dump())
    for mod in (dev, window, analysis):
        monkeypatch.setattr(mod, "get_device", lambda *a, **k: p)
    monkeypatch.setattr(dev, "hide_keyboard", lambda *a: {"hidden": True, "method": "back"})
    monkeypatch.setattr(dev.time, "sleep", lambda s: None)  # the shared time module
    ui_diff.invalidate()
    yield p
    ui_diff.invalidate()


def _set_text(value, **extra):
    args = {"label": "Qty", "text": value, "diff": False, **extra}
    return tools.handle_set_text(args)[0].text


# ── set_text ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("run", [
    lambda v: _set_text(v), lambda v: actions._set_text("Qty", v),
], ids=["tool", "flow"])
def test_set_text_dumps_once_for_lookup_and_once_after_typing(phone, run):
    phone.text = "129"
    run("25")
    assert phone.text == "25"
    assert phone.dumps == 2
    assert phone.count("input keyevent 67") == 1
    assert "input keyevent 67 67 67 67" in phone.commands


def test_set_text_in_reuses_its_lookup_tree(phone):
    phone.text = "129"
    tools.handle_set_text_in({"label": "Qty", "value": "25", "diff": False})
    assert phone.text == "25"
    # Lookup, verify, and the two dumps of the inner call's own UI diff.
    assert phone.dumps == 4


def test_long_field_is_deleted_in_chunks_with_one_extra(phone):
    phone.text = "x" * 120
    dev.clear_focused_edittext(phone, verify=False)
    sizes = [c.split().count("67") for c in phone.commands if c.startswith("input keyevent 67")]
    assert sizes == [50, 50, 21]
    assert phone.commands[0] == "input keyevent 123"


@pytest.mark.parametrize("old,stuck,new", [
    ("129", "129", "25"),     # 25129
    ("129", "9", "25"),       # 259
    ("-5", "-", "25"),        # 25-
    ("abc.", ".", "25"),
])
def test_leftovers_are_detected_and_cleared_again(phone, old, stuck, new):
    phone.text, phone.stuck = old, stuck
    real = phone.shell

    def shell(cmd, timeout=None):
        out = real(cmd, timeout)
        if cmd.startswith("input text "):
            phone.stuck = ""  # deletable on the second attempt
        return out

    phone.shell = shell
    out = actions._set_text("Qty", new)
    assert out["verified"] is True
    assert phone.text == new
    assert phone.count("input text") == 2


def test_leftover_that_matches_tolerantly_is_not_accepted(phone):
    assert te.field_matches("25", "12925")
    assert not te.holds_only("25", "12925")


@pytest.mark.parametrize("expected,actual,ok", [
    ("12345", "$12.345", True), ("12345", "$ 12,345", True), ("pedro", "Pedro", True),
    ("a@b.co", "a@b.co", True), ("25", "25-", False), ("25", "-25", False),
    ("25", "25.", False), ("25", "25 ", False), ("abc", "abc ", False),
])
def test_holds_only(expected, actual, ok):
    assert te.holds_only(expected, actual) is ok


def test_app_formatting_needs_no_second_attempt(phone):
    phone.text = "$9.000"
    phone.fmt = lambda s: f"${int(s):,}".replace(",", ".")
    out = actions._set_text("Qty", "12345")
    assert out["verified"] is True and phone.text == "$12.345"
    assert phone.dumps == 2 and phone.count("input text") == 1


def test_empty_value_is_verified_after_clearing(phone):
    phone.text = "abc"
    actions._set_text("Qty", "")
    assert phone.text == ""
    assert phone.dumps == 2  # lookup, then the residue check


def test_password_field_keeps_the_residue_check(phone):
    phone.password = True
    calls = []
    real_dump = phone.dump
    phone.dump = lambda: (calls.append(phone.count("input text")), real_dump())[1]
    phone.text = "secret"
    # Reading the field itself shows it is a password field.
    masked = real_dump().replace('text=""', 'text="••••••"')
    dev.clear_focused_edittext(phone, verify=False, xml=masked, bounds=BOUNDS)
    assert calls == [0]  # re-read before anything is typed


def test_clear_text_false_keeps_the_field(phone):
    phone.text = "ab"
    _set_text("cd", clear_text=False)
    assert phone.count("input keyevent 67") == 0
    assert phone.text == "cdab"


# ── the keyboard moves the form, or the focus moves on ─────────────────


class Form(Phone):
    """The typed field, plus `other`. After typing, either the form has moved
    (`other` sits on the old bounds) or the focus has passed to `other`."""

    OTHER_BOUNDS = "[100,700][900,800]"

    def __init__(self, mode, other="Ana", password=False, **kw):
        super().__init__(**kw)
        self.mode, self.other, self.secret = mode, other, password
        self.dumps_after_typing = 0

    def dump(self):
        self.dumps += 1
        after = self.count("input text") > 0
        self.dumps_after_typing += after
        moved = after and self.mode == "moved"
        advanced = after and self.mode == "advance"
        node = ('<node class="android.widget.EditText" text="{}" content-desc="{}" '
                'focused="{}" password="{}" clickable="true" bounds="{}"/>')
        flag = {True: "true", False: "false"}
        typed = node.format("" if self.secret else self.text, "Qty", flag[not advanced],
                            flag[self.secret], self.OTHER_BOUNDS if moved else BOUNDS)
        other = node.format(self.other, "Name", flag[advanced], "false",
                            BOUNDS if moved else self.OTHER_BOUNDS)
        return ('<hierarchy><node class="android.widget.FrameLayout" '
                f'bounds="[0,0][1080,1920]">{typed}{other}</node></hierarchy>')


def _form(phone, monkeypatch, mode, **kw):
    form = Form(mode, **kw)
    for mod in (view_tree, actions, analysis):
        monkeypatch.setattr(mod, "get_view_xml", lambda: form.dump())
    for mod in (dev, window, analysis):
        monkeypatch.setattr(mod, "get_device", lambda *a, **k: form)
    return form


RUNS = [lambda v: _set_text(v),
        lambda v: actions._set_text("Qty", v)]


@pytest.mark.parametrize("run", RUNS, ids=["tool", "flow"])
@pytest.mark.parametrize("mode", ["moved", "advance"])
def test_set_text_finds_the_typed_field(phone, monkeypatch, mode, run):
    form = _form(phone, monkeypatch, mode, text="129")
    out = run("25")
    assert "mismatch" not in str(out)
    assert form.text == "25" and form.other == "Ana"
    assert form.count("input keyevent 67") == 1
    assert "input keyevent 67 67 67 67" in form.commands
    assert form.count("input text") == 1
    assert form.dumps_after_typing == 1


@pytest.mark.parametrize("mode", ["moved", "advance"])
def test_mismatch_in_both_fields_still_errors(phone, monkeypatch, mode):
    form = _form(phone, monkeypatch, mode, text="", fmt=lambda s: "??")
    with pytest.raises(actions.StepFailed, match="mismatch"):
        actions._set_text("Qty", "25")
    assert form.count("input text") == 1


def test_leftovers_in_the_moved_field_are_cleared_from_that_field(phone, monkeypatch):
    form = _form(phone, monkeypatch, "moved", text="129", stuck="129",
                 other="a much longer name")
    real = form.shell

    def shell(cmd, timeout=None):
        out = real(cmd, timeout)
        if cmd.startswith("input text "):
            form.stuck = ""
        return out

    form.shell = shell
    out = actions._set_text("Qty", "25")
    assert out["verified"] is True and form.text == "25"
    assert form.count("input text") == 2
    deletes = [c.split().count("67") for c in form.commands
               if c.startswith("input keyevent 67")]
    # First clear of "129", then of "25129": sized by the typed field, not by
    # the longer text now on the old bounds.
    assert deletes == [4, 6]


def test_leftovers_behind_a_moved_focus_fail_without_retyping(phone, monkeypatch):
    form = _form(phone, monkeypatch, "advance", text="129", stuck="129")
    with pytest.raises(actions.StepFailed, match="focus has moved"):
        actions._set_text("Qty", "25")
    assert form.count("input text") == 1 and form.other == "Ana"
    assert form.count("input keyevent 67") == 1


def test_moved_password_field_is_not_reported_as_verified(phone, monkeypatch):
    _form(phone, monkeypatch, "moved", text="", password=True)
    out = actions._set_text("Qty", "25")
    assert out["verified"] is None and "password" in out["note"]


def test_password_candidate_never_verifies():
    xml = ('<hierarchy><node class="android.widget.EditText" text="x" bounds="[0,0][1,1]"/>'
           '<node class="android.widget.EditText" text="25" focused="true" '
           'password="true" bounds="[0,2][1,3]"/></hierarchy>')
    target = type("T", (), {"bounds": "[0,0][1,1]", "rid": ""})()
    assert te.verify_field("25", xml, target)["verified"] is None


def test_residue_reread_uses_the_focused_field(phone, monkeypatch):
    form = _form(phone, monkeypatch, "moved", text="129", other="a much longer name")
    before = form.dump()
    form.commands.append("input text x")  # the form has moved
    dev.clear_focused_edittext(form, xml=before, bounds=BOUNDS)
    assert form.count("input keyevent 67") == 1  # no deletes for the other field's text


# ── liveness and viewport ──────────────────────────────────────────────


@pytest.fixture
def cached(monkeypatch, tmp_path):
    """A Phone reached through the real get_device/ensure_device."""
    p = Phone()
    monkeypatch.setattr(config, "DEVICE_LEASES_DIR", tmp_path / "leases")
    monkeypatch.setattr(config, "PINNED_SERIAL", "")
    monkeypatch.setattr(config, "DEVICE_SERIAL", SERIAL)
    monkeypatch.setattr(dev, "_device_cache", {SERIAL: p})
    monkeypatch.setattr(dev, "_activity_cache", {})
    monkeypatch.setattr(server, "_session_initialized", True)
    monkeypatch.setattr(view_tree, "get_view_xml", lambda: p.dump())
    ui_diff.invalidate()
    token = dev.set_route_serial(SERIAL)
    yield p
    dev.reset_route_serial(token)
    dev.release_lease(SERIAL, unconditionally=True)
    ui_diff.invalidate()


def test_warm_diff_tap_checks_liveness_once(cached):
    def call():
        asyncio.run(server.call_tool("tap", {"x": 1, "y": 2, "serial": SERIAL}))

    call()
    cached.commands.clear()
    cached.dumps = 0
    call()
    assert cached.count("echo alive") == 1
    assert cached.dumps == 1
    # echo alive, screen state, the tap, then the windows and activity of the diff.
    assert len(cached.commands) <= 9, cached.commands


def test_device_lost_after_the_liveness_check_is_reported(cached):
    real = cached.shell

    def shell(cmd, timeout=None):
        if cmd.startswith("input tap"):
            cached.gone = True
        return real(cmd, timeout)

    cached.shell = shell
    out = asyncio.run(server.call_tool("tap", {"x": 1, "y": 2, "serial": SERIAL,
                                               "diff": False}))
    assert json.loads(out[0]["text"] if isinstance(out[0], dict) else out[0].text)[
        "code"] == "DEVICE_OFFLINE"


def test_shell_failure_makes_the_next_lookup_check_again(cached, monkeypatch):
    client = type("C", (), {"device_list": lambda self: [], "connect": lambda *a: None})()
    monkeypatch.setattr(dev, "get_client", lambda: client)
    monkeypatch.setattr(dev, "RECONNECT_GRACE_SECONDS", 0)
    with dev.call_scope():
        handle = dev.get_device()
        dev.get_device()
        assert cached.count("echo alive") == 1
        cached.gone = True
        with pytest.raises(AdbError):
            handle.shell("input tap 1 2")
        with pytest.raises(DeviceUnreachable):
            dev.get_device()


def test_long_call_checks_liveness_again(cached, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(dev.time, "monotonic", lambda: now[0])
    with dev.call_scope():
        dev.get_device()
        now[0] += dev.LIVENESS_RECHECK_S + 1
        dev.get_device()
    assert cached.count("echo alive") == 2


def test_nothing_is_remembered_between_calls_or_outside_one(cached):
    for _ in range(2):
        dev.get_device()
    for _ in range(2):
        with dev.call_scope():
            dev.get_device()
    assert cached.count("echo alive") == 4


def test_viewport_is_read_once_per_call(cached):
    with dev.call_scope():
        assert window.get_viewport() == window.get_viewport()
    assert cached.count("dumpsys window displays") == 1


@pytest.mark.parametrize("command", ["input tap 1 2", "wm size 2000x1000",
                                     "settings put system user_rotation 1",
                                     "dumpsys window; input keyevent 3"])
def test_our_commands_drop_the_viewport(cached, command):
    with dev.call_scope():
        assert window.get_viewport()["w"] == 1080
        cached.size = (1920, 1080)  # rotated
        dev.get_device().shell(command)
        assert window.get_viewport()["w"] == 1920


def test_rotation_between_calls_or_after_the_window_is_seen(cached, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(dev.time, "monotonic", lambda: now[0])
    with dev.call_scope():
        assert window.get_viewport()["w"] == 1080
        cached.size = (1920, 1080)  # the app rotated by itself
        now[0] += window.VIEWPORT_MAX_AGE_S
        assert window.get_viewport()["w"] == 1920
    cached.size = (1080, 1920)
    with dev.call_scope():
        assert window.get_viewport()["w"] == 1080


# ── scroll clamp ───────────────────────────────────────────────────────


@pytest.mark.parametrize("size,direction,container,target", [
    ((1080, 2160), "up", None, (1080 // 2, 2159)),
    ((2160, 1080), "left", None, (2159, 1080 // 2)),
    ((1080, 2160), "up", "[0,1500][1080,2100]", (540, 2159)),
    ((1080, 2160), "up", "[0,200][1080,1000]", (540, 1280)),   # inside: untouched
    ((1080, 2160), "down", None, (540, 0)),
])
def test_scroll_clamps_to_the_real_screen(phone, monkeypatch, size, direction,
                                          container, target):
    phone.size = size
    monkeypatch.setattr(analysis.time, "sleep", lambda s: None)
    out = analysis.perform_scroll(direction=direction, container_bounds=container)
    assert out["to"] == target
