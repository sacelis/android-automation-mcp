"""Example flows carry their screen conditions, and a piece that starts with a
`launch` (directly or through a `use` chain) gets no starts_on warning (#6)."""

from __future__ import annotations

from pathlib import Path

from android_automation.flows import library

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples" / "flows"


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_example_suite_and_every_example_validate_without_warnings():
    for path in sorted(EXAMPLES.glob("*.yaml")):
        res = library.validate_flow_file(str(path))
        assert res["ok"] is True, (path.name, res)
        assert "warnings" not in res, (path.name, res.get("warnings"))


def test_piece_starting_with_launch_gets_no_starts_on_warning(tmp_path):
    lib = tmp_path / "lib"
    _write(lib / "app.yaml",
           "name: app\nends_on: {element: Home}\n"
           "steps:\n  - launch: {package: com.example}\n")
    main = _write(lib / "main.yaml",
                  "name: main\nsteps:\n  - use: {flow: app.yaml}\n")
    assert "warnings" not in library.validate_flow_file(str(main))


def test_piece_starting_with_a_use_of_a_launch_piece_gets_no_starts_on_warning(tmp_path):
    lib = tmp_path / "lib"
    _write(lib / "app.yaml",
           "name: app\nends_on: {element: Home}\n"
           "steps:\n  - launch: {package: com.example}\n")
    _write(lib / "mid.yaml",
           "name: mid\nends_on: {element: Home}\n"
           "steps:\n  - use: {flow: app.yaml}\n")
    main = _write(lib / "main.yaml",
                  "name: main\nsteps:\n  - use: {flow: mid.yaml}\n")
    res = library.validate_flow_file(str(main))
    assert "warnings" not in res


def test_piece_starting_with_a_plain_step_still_warns_without_starts_on(tmp_path):
    lib = tmp_path / "lib"
    _write(lib / "bare.yaml",
           "name: bare\nends_on: {element: Home}\n"
           "steps:\n  - tap: {label: Go}\n")
    main = _write(lib / "main.yaml",
                  "name: main\nsteps:\n  - use: {flow: bare.yaml}\n")
    res = library.validate_flow_file(str(main))
    assert any("used flow 'bare' has no starts_on" in w for w in res["warnings"])
    assert not any("ends_on" in w for w in res["warnings"])
