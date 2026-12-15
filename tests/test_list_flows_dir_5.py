"""list_flows `dir` argument (#5): index one folder, validate it, keep the default."""

from __future__ import annotations

import asyncio
import json

from android_automation import config, server, tools


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _call(args):
    return json.loads(tools.handle_list_flows(args)[0].text)


def test_dir_indexes_that_folder_recursively_with_paths_relative_to_it(monkeypatch, tmp_path):
    other = tmp_path / "other"
    _write(other / "nav" / "open_settings.yaml", "name: open_settings\nsteps:\n  - log: {message: x}\n")
    _write(other / "top.yaml", "name: top\nsteps:\n  - use: {flow: open_settings}\n")
    proj = tmp_path / "project"
    _write(proj / "examples" / "flows" / "bundled.yaml", "name: bundled\nsteps:\n  - log: {message: y}\n")
    monkeypatch.setattr(config, "FLOWS_DIR", str(proj / "flows"))  # a different folder is configured
    out = _call({"dir": str(other)})
    assert out["status"] == "ok"
    by = {f["name"]: f for f in out["flows"]}
    assert set(by) == {"open_settings", "top"}
    assert by["open_settings"]["path"] == "nav/open_settings.yaml"
    assert by["top"]["suite"] is True and by["top"]["uses"] == ["open_settings"]


def test_dir_only_indexes_that_folder_not_the_search_dirs(monkeypatch, tmp_path):
    lib = tmp_path / "lib"
    _write(lib / "in_search.yaml", "name: in_search\nsteps:\n  - log: {message: x}\n")
    other = tmp_path / "other"
    _write(other / "elsewhere.yaml", "name: elsewhere\nsteps:\n  - log: {message: y}\n")
    monkeypatch.setattr(config, "FLOWS_DIR", str(lib))
    out = _call({"dir": str(other)})
    assert [f["name"] for f in out["flows"]] == ["elsewhere"]


def test_dir_reports_duplicates_within_that_folder(monkeypatch, tmp_path):
    other = tmp_path / "other"
    _write(other / "a" / "x.yaml", "name: x\nsteps:\n  - log: {message: 1}\n")
    _write(other / "b" / "x.yaml", "name: x\nsteps:\n  - log: {message: 2}\n")
    monkeypatch.setattr(config, "FLOWS_DIR", None)
    out = _call({"dir": str(other)})
    assert out["total"] == 1
    assert out["duplicates"][0]["name"] == "x" and len(out["duplicates"][0]["paths"]) == 2


def test_dir_that_does_not_exist_is_an_error(tmp_path):
    out = _call({"dir": str(tmp_path / "missing")})
    assert out["status"] == "error" and out["ok"] is False
    assert "does not exist" in out["message"]
    assert "flows" not in out


def test_dir_that_is_a_file_is_an_error(tmp_path):
    f = _write(tmp_path / "flow.yaml", "name: f\nsteps: []\n")
    out = _call({"dir": str(f)})
    assert out["status"] == "error" and out["ok"] is False
    assert "not a directory" in out["message"]


def test_empty_dir_argument_keeps_default_behavior(monkeypatch, tmp_path):
    lib = tmp_path / "lib"
    _write(lib / "x.yaml", "name: x\nsteps:\n  - log: {message: x}\n")
    monkeypatch.setattr(config, "FLOWS_DIR", str(lib))
    out = _call({"dir": ""})
    assert out["status"] == "ok" and [f["name"] for f in out["flows"]] == ["x"]


def test_list_flows_schema_offers_dir_as_optional_string():
    defs = {d.name: d for d in asyncio.run(server.list_tools())}
    schema = defs["list_flows"].inputSchema
    assert schema["properties"]["dir"]["type"] == "string"
    assert schema.get("required", []) == []
