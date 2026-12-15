"""Fresh UI dump per attempt and `use` resolution from the including flow (#70).

Fakes only: no device, no emulator. The dump fake models the device file, so a
failed `uiautomator dump` leaves the previous screen's file in place unless the
single shell call removes it first.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from android_automation import view_tree
from android_automation.flows import engine, library
from android_automation.flows.context import FlowContext


OLD_XML = '<?xml version="1.0"?><hierarchy><node text="OLD"/></hierarchy>'
NEW_XML = '<?xml version="1.0"?><hierarchy><node text="NEW"/></hierarchy>'
DUMP_ERROR = "ERROR: could not get idle state."


class DumpFakeDevice:
    """Interprets the compound `rm -f; uiautomator dump; cat` command.

    `dump_results` is consumed one entry per dump: a string is written to the
    fake file, None means the dump fails and writes nothing.
    """

    def __init__(self, file_content=None, dump_results=()):
        self.file = file_content
        self.dump_results = list(dump_results)
        self.commands = []

    def shell(self, cmd, timeout=None):
        self.commands.append(cmd)
        out = []
        for part in cmd.split(";"):
            part = part.strip()
            if part.startswith("rm -f"):
                self.file = None
            elif part.startswith("uiautomator dump"):
                written = self.dump_results.pop(0) if self.dump_results else None
                if written is None:
                    out.append(DUMP_ERROR)
                else:
                    self.file = written
                    out.append("UI hierchary dumped to: /data/local/tmp/ui.xml")
            elif part.startswith("cat"):
                out.append(self.file if self.file is not None
                           else "cat: /data/local/tmp/ui.xml: No such file or directory")
        return "\n".join(out)


@pytest.fixture
def no_sleep(monkeypatch):
    monkeypatch.setattr(view_tree.time, "sleep", lambda s: None)


def test_failed_dump_never_returns_previous_screen(monkeypatch, no_sleep):
    # The file from an earlier dump is still on the device. Every new dump fails.
    dev = DumpFakeDevice(file_content=OLD_XML, dump_results=[None, None, None])
    monkeypatch.setattr(view_tree, "get_device", lambda: dev)
    with pytest.raises(RuntimeError) as info:
        view_tree.get_view_xml()
    assert "OLD" not in str(info.value)
    assert DUMP_ERROR in str(info.value)
    assert len(dev.commands) == 3


def test_retry_after_failed_dump_returns_the_new_screen(monkeypatch, no_sleep):
    dev = DumpFakeDevice(file_content=OLD_XML, dump_results=[None, NEW_XML])
    monkeypatch.setattr(view_tree, "get_device", lambda: dev)
    assert view_tree.get_view_xml() == NEW_XML
    assert len(dev.commands) == 2


def test_one_shell_call_per_attempt_and_prefix_is_stripped(monkeypatch, no_sleep):
    dev = DumpFakeDevice(dump_results=[NEW_XML])
    monkeypatch.setattr(view_tree, "get_device", lambda: dev)
    assert view_tree.get_view_xml() == NEW_XML
    assert len(dev.commands) == 1
    cmd = dev.commands[0]
    assert cmd.index("rm -f") < cmd.index("uiautomator dump") < cmd.index("cat ")


def test_text_before_xml_declaration_is_dropped(monkeypatch, no_sleep):
    class Chatty:
        def shell(self, cmd, timeout=None):
            return "UI hierchary dumped to: /data/local/tmp/ui.xml\n" + NEW_XML + "\n"

    monkeypatch.setattr(view_tree, "get_device", lambda: Chatty())
    assert view_tree.get_view_xml() == NEW_XML + "\n"


# ---- `use` resolution ------------------------------------------------------


@pytest.fixture
def capture_sub_run(monkeypatch):
    """Replace run_flow so `use` records the sub-flow it resolved."""
    seen = {}

    def fake_run_flow(sub_flow, inputs=None, artifacts_dir=None, _depth=0, **kw):
        seen["flow"] = sub_flow
        return SimpleNamespace(ok=True, steps=[], status="passed", last_tree=None, final_vars={})

    monkeypatch.setattr(engine, "run_flow", fake_run_flow)
    return seen


def _write_flow(path, name):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"name: {name}\nsteps:\n  - log:\n      message: hi\n", encoding="utf-8")
    return path


def _use(ctx_source, target, tmp_path):
    ctx = FlowContext({}, source_path=str(ctx_source))
    return engine._do_use({"flow": target}, ctx, tmp_path / "run", 0)


def test_use_resolves_relative_to_including_flow(tmp_path, monkeypatch, capture_sub_run):
    flows = tmp_path / "flows"
    _write_flow(flows / "open_settings.yaml", "sibling")
    cwd = tmp_path / "elsewhere"
    _write_flow(cwd / "open_settings.yaml", "cwd_copy")
    monkeypatch.chdir(cwd)

    _use(flows / "main.yaml", "open_settings.yaml", tmp_path)

    assert capture_sub_run["flow"].name == "sibling"


def test_use_falls_back_to_cwd_path(tmp_path, monkeypatch, capture_sub_run):
    flows = tmp_path / "flows"
    flows.mkdir()
    cwd = tmp_path / "repo"
    _write_flow(cwd / "examples" / "sub.yaml", "from_cwd")
    monkeypatch.chdir(cwd)

    _use(flows / "main.yaml", "examples/sub.yaml", tmp_path)

    assert capture_sub_run["flow"].name == "from_cwd"


def test_use_falls_back_to_name_lookup(tmp_path, monkeypatch, capture_sub_run):
    flows = tmp_path / "flows"
    flows.mkdir()
    search = tmp_path / "search"
    _write_flow(search / "named_sub.yaml", "by_name")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(library, "flow_search_dirs", lambda: [search])

    _use(flows / "main.yaml", "named_sub", tmp_path)

    assert capture_sub_run["flow"].name == "by_name"


def test_inline_flow_without_source_path_uses_lookup(tmp_path, monkeypatch, capture_sub_run):
    cwd = tmp_path / "repo"
    _write_flow(cwd / "sub.yaml", "from_cwd")
    monkeypatch.chdir(cwd)

    _use("", "sub.yaml", tmp_path)

    assert capture_sub_run["flow"].name == "from_cwd"


def test_nested_use_resolves_from_the_sub_flow_file(tmp_path, monkeypatch):
    # A sub-flow's own `use` is relative to the sub-flow, not to the top flow.
    top = tmp_path / "top"
    lib = top / "lib"
    _write_flow(lib / "leaf.yaml", "leaf")
    _write_flow(lib / "mid.yaml", "mid")
    (lib / "mid.yaml").write_text(
        "name: mid\nsteps:\n  - use:\n      flow: leaf.yaml\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    seen = []

    def fake_run_flow(sub_flow, inputs=None, artifacts_dir=None, _depth=0, **kw):
        seen.append(sub_flow.name)
        if sub_flow.name == "mid":
            step = sub_flow.steps[0]["use"]["flow"]
            ctx = FlowContext({}, source_path=sub_flow.source_path)
            engine._do_use({"flow": step}, ctx, tmp_path / "run", _depth)
        return SimpleNamespace(ok=True, steps=[], status="passed", last_tree=None, final_vars={})

    monkeypatch.setattr(engine, "run_flow", fake_run_flow)
    _use(top / "main.yaml", "lib/mid.yaml", tmp_path)
    assert seen == ["mid", "leaf"]
