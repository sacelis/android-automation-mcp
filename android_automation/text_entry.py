"""Exact text entry (#48): pick a typing path, type, and verify the field.

Text must reach the field exactly as written. ``adb shell input text`` can only
type ASCII, so:

- ASCII text           -> ``input text`` (fast path, no helper needed).
- non-ASCII text       -> the ADBKeyBoard IME (``com.android.adbkeyboard``)
                          via its ``ADB_INPUT_B64`` broadcast, when installed.
- non-ASCII, no helper -> :class:`UnicodeEntryUnavailable`; callers must FAIL
                          the step naming the characters. Text is never
                          normalized (``ñ`` -> ``n``) or dropped silently.
"""

from __future__ import annotations

import base64
import re
import unicodedata
import shlex
import time
import xml.etree.ElementTree as ET

from . import config

ADBKEYBOARD_IME = "com.android.adbkeyboard/.AdbIME"
PATH_INPUT_TEXT = "input_text"
PATH_ADBKEYBOARD = "adbkeyboard"


class UnicodeEntryUnavailable(Exception):
    """Non-ASCII text cannot be typed on this device."""

    def __init__(self, chars: list[str]):
        self.chars = chars
        super().__init__(
            f"cannot type non-ASCII character(s) {chars!r} exactly: `input text` "
            f"is ASCII-only and the ADBKeyBoard IME ({ADBKEYBOARD_IME}) is not "
            f"installed on the device. Install it (adb install ADBKeyboard.apk) "
            f"or use ASCII text. The text was NOT typed.")


def non_ascii_chars(text: str) -> list[str]:
    seen: list[str] = []
    for ch in text or "":
        if ord(ch) >= 128 and ch not in seen:
            seen.append(ch)
    return seen


class TextEntryError(Exception):
    """Typing did not provably deliver the text (IME switch, broadcast, mismatch)."""


def adbkeyboard_installed(device) -> bool:
    try:
        out = device.shell("ime list -a -s", timeout=config.SHELL_TIMEOUT_FAST)
    except Exception:
        return False
    return ADBKEYBOARD_IME in (out or "")


def _adbkeyboard_enabled(device) -> bool:
    try:
        out = device.shell("ime list -s", timeout=config.SHELL_TIMEOUT_FAST)
    except Exception:
        return False
    return ADBKEYBOARD_IME in (out or "")


def select_path(text: str, device) -> str:
    """Return the typing path for ``text`` or raise UnicodeEntryUnavailable."""
    bad = non_ascii_chars(text)
    if not bad:
        return PATH_INPUT_TEXT
    if adbkeyboard_installed(device):
        return PATH_ADBKEYBOARD
    raise UnicodeEntryUnavailable(bad)


def _current_ime(device) -> str:
    return (device.shell("settings get secure default_input_method",
                         timeout=config.SHELL_TIMEOUT_FAST) or "").strip()


def _type_adbkeyboard(device, text: str) -> None:
    prev = ""
    was_enabled = False
    try:
        prev = _current_ime(device)
        was_enabled = _adbkeyboard_enabled(device)
        device.shell(f"ime enable {ADBKEYBOARD_IME}", timeout=config.SHELL_TIMEOUT_FAST)
        device.shell(f"ime set {ADBKEYBOARD_IME}", timeout=config.SHELL_TIMEOUT_FAST)
        now = _current_ime(device)
        if now != ADBKEYBOARD_IME:
            raise TextEntryError(
                f"could not switch to the ADBKeyBoard IME (active IME is {now!r}); "
                f"text was NOT typed")
        b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
        out = device.shell(f"am broadcast -a ADB_INPUT_B64 --es msg {b64}",
                           timeout=config.SHELL_TIMEOUT_NORMAL) or ""
        # Verified on API 34: the output is always "Broadcasting: ..." then
        # "Broadcast completed: result=0", whether or not ADBKeyBoard is the
        # active IME. The receiver never sets a result code, so result=0 does
        # NOT mean "not delivered". Only a missing "Broadcast completed" line
        # (adb error, exception, empty output) is a failure here. Delivery is
        # proven by the mandatory read-back in enter_text().
        if "Broadcast completed" not in out:
            raise TextEntryError(
                f"ADBKeyBoard did not receive the text broadcast ({out.strip()!r})")
        time.sleep(0.3)
    finally:
        _restore_ime(device, prev, was_enabled)


def _restore_ime(device, prev: str, was_enabled: bool) -> None:
    """Leave the device as it was: previous IME back, helper disabled if we enabled it."""
    try:
        if prev and prev != "null" and prev != ADBKEYBOARD_IME:
            device.shell(f"ime set {prev}", timeout=config.SHELL_TIMEOUT_FAST)
        if not was_enabled or not prev or prev == "null":
            device.shell(f"ime disable {ADBKEYBOARD_IME}", timeout=config.SHELL_TIMEOUT_FAST)
    except Exception:
        pass


def type_text(device, text: str, path: str | None = None) -> str:
    """Type ``text`` into the focused field exactly; returns the path used."""
    path = path or select_path(text, device)
    if path == PATH_ADBKEYBOARD:
        _type_adbkeyboard(device, text)
    else:
        # shlex.quote: text can never break out of the device shell; `input text`
        # itself needs spaces as %s.
        arg = shlex.quote(text.replace(" ", "%s"))
        device.shell(f"input text {arg}", timeout=config.SHELL_TIMEOUT_NORMAL)
        time.sleep(0.3)
    return path


def _bounds_str(target) -> str:
    return getattr(target, "bounds", "") or ""


class _Field(tuple):
    """read_field's (text, is_password). ``stranded``: the target field holds
    the typed characters among others, and the focus has moved elsewhere."""

    stranded = False


def read_field(xml_str: str | None = None, target=None, expected: str | None = None,
               strict: bool = False) -> tuple[str | None, bool]:
    """Return (text, is_password) of the field set_text targeted.

    Prefers the EditText at the target's bounds (then its resource-id); falls
    back to the focused EditText. (None, False) when nothing can be read.

    The keyboard can move the form, putting another field on those bounds, and
    a field can pass the focus on. So with ``expected``, when the preferred
    field does not hold it (``strict``: nothing but it), the focused one is
    checked too, from the same tree. If neither does, the focused field is
    returned: key events go there.
    """
    try:
        if xml_str is None:
            from .view_tree import get_view_xml
            xml_str = get_view_xml()
        root = ET.fromstring(xml_str)
    except Exception:
        return None, False
    edits = [e for e in root.iter() if (e.get("class", "") or "").endswith("EditText")]
    matched = None
    if target is not None:
        b = _bounds_str(target).replace(" ", "")
        rid = getattr(target, "rid", "") or ""
        matched = next((e for e in edits
                        if b and e.get("bounds", "").replace(" ", "") == b), None)
        if matched is None and rid:
            hits = [e for e in edits if (e.get("resource-id") or "").split("/")[-1] == rid]
            if len(hits) == 1:
                matched = hits[0]
    focused = next((e for e in edits if e.get("focused", "") == "true"), None)

    def _read(node) -> _Field:
        return _Field((node.get("text", ""), node.get("password", "") == "true"))

    def _holds(node) -> bool:
        text, is_password = _read(node)
        return (not is_password and field_matches(expected, text)
                and (not strict or holds_only(expected, text)))

    if matched is None:
        return _read(focused) if focused is not None else (None, False)
    if (expected is None or focused is None or focused is matched
            or matched.get("password", "") == "true" or _holds(matched)):
        return _read(matched)
    result = _read(focused)
    if strict and not _holds(focused):
        # Typed characters are in the matched field only: retyping would go
        # into the focused one.
        text = matched.get("text", "")
        if field_matches(expected, text) and not field_matches(expected, result[0]):
            result = _read(matched)
            result.stranded = True
    return result


read_focused_field = read_field  # backwards-compatible name


def field_matches(expected: str, actual: str) -> bool:
    """True if the field holds the intended text, tolerating formatting.

    NFC-normalize and casefold both; remove whitespace from ``expected`` only;
    the result must be an ordered subsequence of the casefolded ``actual``.
    ``12345`` matches ``$12.345`` / ``COP 12345``; ``Peña`` does not match
    ``Pena``; typed characters must all be present in order, extra formatting
    in ``actual`` is allowed.
    """
    exp = "".join(unicodedata.normalize("NFC", expected).casefold().split())
    act = unicodedata.normalize("NFC", actual).casefold()
    if not exp:
        return True
    it = iter(act)
    return all(ch in it for ch in exp)


def _without_formatting(value: str) -> str:
    """``value`` without the formatting apps add to numbers: a leading currency
    symbol and separators between digits."""
    s = unicodedata.normalize("NFC", value).casefold()
    while s and (s[0].isspace() or unicodedata.category(s[0]) == "Sc"):
        s = s[1:]
    return re.sub(r"(?<=\d)[^\w]+(?=\d)", "", s)


def holds_only(expected: str, actual: str) -> bool:
    """True if the field holds the typed text and nothing left from before.

    Stricter than ``field_matches``, which lets extra characters through: here
    only case and number formatting may differ.
    """
    return _without_formatting(expected) == _without_formatting(actual)


def verify_field(expected: str, xml_str: str | None = None, target=None,
                 strict: bool = False) -> dict:
    """Read the field back. Returns {verified, actual, password, stranded}.

    ``strict`` only steers which field is read (see read_field).

    verified is True/False, or None when it cannot be read or is a password
    field. Empty ``expected`` (field clear) is not verified (hint text).
    """
    if expected == "":
        return {"verified": True, "actual": None, "password": False, "stranded": False}
    if target is None:
        field = read_field(xml_str, target)
    else:
        field = read_field(xml_str, target, expected=expected, strict=strict)
    actual, is_pw = field
    stranded = getattr(field, "stranded", False)
    if actual is None or is_pw:
        return {"verified": None, "actual": None, "password": is_pw, "stranded": False}
    return {"verified": field_matches(expected, actual), "actual": actual,
            "password": False, "stranded": stranded}


def enter_text(device, text: str, target=None,
               cleared_unverified: bool = False) -> dict:
    """Type exactly and verify. Raises UnicodeEntryUnavailable / TextEntryError.

    ``cleared_unverified``: old text was deleted without being re-read, so the
    read-back also has to rule out leftovers. If it cannot, the field is
    cleared again (with the re-read) and typed once more.
    """
    path = type_text(device, text) if text else PATH_INPUT_TEXT
    check = verify_field(text, target=target, strict=cleared_unverified)
    if check["verified"] is False:
        time.sleep(0.5)
        check = verify_field(text, target=target, strict=cleared_unverified)
    if (cleared_unverified and check["actual"] is not None
            and not (check["verified"] and holds_only(text, check["actual"]))):
        if check["stranded"]:
            raise TextEntryError(
                f"the field holds {check['actual']!r}, which may include old text, "
                f"and the focus has moved on, so {text!r} was not typed again")
        from . import device as dev
        dev.clear_focused_edittext(device, current=check["actual"])
        return enter_text(device, text, target=target)
    if check["verified"] is False:
        raise TextEntryError(
            f"text mismatch after typing: expected {text!r} but the field holds "
            f"{check['actual']!r}")
    note = None
    if check["verified"] is None:
        if path == PATH_ADBKEYBOARD and not check["password"]:
            raise TextEntryError(
                "could not confirm the text arrived (field not readable after "
                "typing via ADBKeyBoard)")
        if check["password"]:
            note = "password field: content not verified"
    return {"path": path, "verified": check["verified"], "actual": check["actual"],
            "note": note}
