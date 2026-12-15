"""The headless CLI: change selection, exit codes, reports. No device."""

import json
import subprocess
import sys
import xml.etree.ElementTree as ET

import pytest
from mcp.types import TextContent

from android_automation import cli, config, device, tools
from android_automation.flows import engine, parser
from android_automation.flows.library import flow_warnings
from android_automation.flows.selection import glob_regex


def _write(root, name, body):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def _flow(name, covers=(), steps='  - log: {message: "hi"}\n', extra=""):
    listed = f"covers: {json.dumps(list(covers))}\n" if covers else ""
    return f"name: {name}\n{listed}{extra}steps:\n{steps}"


def _use(*names):
    return "".join(f"  - use: {{flow: {n}.yaml}}\n" for n in names)


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "FLOWS_DIR", "")
    flows = tmp_path / "flows"
    _write(flows, "login.yaml", _flow("login", ["app/login/**"]))
    _write(flows, "cart.yaml", _flow("cart", ["app/cart/**"]))
    _write(flows, "smoke.yaml", _flow("smoke", steps=_use("login")))
    _write(flows, "about.yaml", _flow("about"))
    return tmp_path


@pytest.fixture
def fake_device(monkeypatch):
    calls = []
    monkeypatch.setattr(config, "DEVICE_SERIAL", "")
    monkeypatch.setattr(config, "PINNED_SERIAL", "")
    monkeypatch.setattr(device, "auto_detect_serial", lambda: "fake-1")
    monkeypatch.setattr(device, "get_device",
                        lambda *a: calls.append(("device", device.route_serial())))
    monkeypatch.setattr(device, "set_route_serial", lambda s: calls.append(("route", s)))
    monkeypatch.setattr(device, "ensure_screen_awake", lambda: None)
    return calls


def _listed(capsys, *args):
    assert cli.main(["run", "--list", *args]) == 0
    rows = {}
    for line in capsys.readouterr().out.splitlines()[1:]:
        verb, name, _, reason = line.split(None, 3)
        rows[name] = (verb, reason)
    return rows


def _running(rows):
    return {name for name, (verb, _) in rows.items() if verb == "run"}


@pytest.mark.parametrize("pattern,path,match", [
    ("app/**", "app/a/b.kt", True),
    ("app/*", "app/a/b.kt", False),
    ("**/*.gradle.kts", "build.gradle.kts", True),
    ("**/*.gradle.kts", "app/build.gradle.kts", True),
    ("*.gradle.kts", "app/build.gradle.kts", False),
    ("app/**/Cart?.kt", "app/Cart1.kt", True),
    ("app/[!a]*.kt", "app/a.kt", False),
    ("app/x.kt", "app/x.kts", False),
])
def test_globs(pattern, path, match):
    assert bool(glob_regex(pattern).match(path)) is match


def test_covers_is_accepted_without_warnings_and_must_be_a_list():
    flow = parser.parse_flow(_flow("a", ["app/**"]))
    assert flow.covers == ["app/**"] and flow_warnings(flow) == []
    with pytest.raises(ValueError, match="covers"):
        parser.parse_flow('name: a\ncovers: "app/**"\nsteps: []\n')


def test_source_change_selects_covering_flow_and_its_users(project, capsys):
    rows = _listed(capsys, "--changed-file", "app/login/Screen.kt")
    # smoke uses login, so it runs it: login is not run a second time.
    assert _running(rows) == {"smoke"}
    assert "runs as part of 'smoke'" in rows["login"][1]
    assert "covers 'app/login/**'" in rows["smoke"][1]


def test_flow_file_change_selects_users_transitively(project, capsys):
    _write(project / "flows", "nightly.yaml", _flow("nightly", steps=_use("smoke")))
    rows = _listed(capsys, "--changed-file", "flows/login.yaml")
    assert _running(rows) == {"nightly"}


def test_named_flows_are_filtered_and_pieces_count(project, capsys):
    rows = _listed(capsys, "smoke", "--changed-file", "app/login/A.kt", "cart")
    assert _running(rows) == {"smoke"}


def test_optional_piece_of_a_suite_still_runs_alone(project, capsys):
    _write(project / "flows", "smoke.yaml", _flow(
        "smoke", steps="  - use: {flow: login.yaml}\n    optional: true\n"))
    assert _running(_listed(capsys, "--changed-file", "app/login/A.kt")) == {"login", "smoke"}


def test_piece_that_cannot_start_alone_runs_through_its_user(project, capsys):
    flows = project / "flows"
    _write(flows, "pay.yaml", _flow("pay", ["app/pay/**"], extra='starts_on: {element: "Cart"}\n'))
    _write(flows, "checkout.yaml", _flow(
        "checkout", steps='  - use: {flow: pay.yaml}\n  - log: {message: "done"}\n'))
    assert _running(_listed(capsys, "--changed-file", "app/pay/A.kt")) == {"checkout"}


def test_broken_use_target_is_selected(project, capsys):
    (project / "flows" / "login.yaml").unlink()
    rows = _listed(capsys, "--changed-file", "flows/login.yaml")
    assert _running(rows) == {"smoke"}


def test_run_all_on_and_no_filter(project, capsys):
    everything = {"about", "cart", "smoke"}
    rows = _listed(capsys, "--changed-file", "gradle/libs.toml", "--run-all-on", "gradle/**")
    assert _running(rows) == everything
    assert _running(_listed(capsys)) == everything
    # Without a change filter every given flow runs, pieces included.
    assert _running(_listed(capsys, "smoke", "login")) == {"smoke", "login"}


def test_nothing_selected_exits_0_without_a_device(project, capsys):
    assert cli.main(["run", "--changed-file", "README.md", "--junit", "out/r.xml"]) == 0
    assert "nothing to run" in capsys.readouterr().out
    assert ET.parse(project / "out" / "r.xml").getroot().get("tests") == "0"


def test_changed_since_uses_the_merge_base_and_new_files(project, capsys, monkeypatch):
    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
                        "-c", "commit.gpgsign=false", *args], check=True, capture_output=True)

    git("init", "-b", "main")
    git("add", ".")
    git("commit", "-m", "base")
    git("checkout", "-b", "work")
    _write(project, "app/cart/A.kt", "x")
    git("add", ".")
    git("commit", "-m", "cart")
    git("checkout", "main")
    _write(project, "app/login/OnMain.kt", "x")
    git("add", ".")
    git("commit", "-m", "main moved")
    git("checkout", "work")
    assert _running(_listed(capsys, "--changed-since", "main")) == {"cart"}
    _write(project, "app/login/New.kt", "x")   # not committed
    assert _running(_listed(capsys, "--changed-since", "main")) == {"cart", "smoke"}
    # Paths are relative to the repo root wherever the command runs.
    monkeypatch.chdir(project / "app")
    rows = _listed(capsys, "--changed-since", "main", "--flows-dir", "../flows")
    assert _running(rows) == {"cart", "smoke"}
    assert cli.main(["run", "--changed-since", "nope", "--list",
                     "--flows-dir", "../flows"]) == 2


def test_pass_and_fail_exit_codes_junit_and_artifacts(project, fake_device, capsys):
    _write(project / "flows", "bad.yaml", _flow(
        "bad", steps='  - assert: {equals: {value: "a", match: "x"}}\n'))
    assert cli.main(["run", "about"]) == 0
    assert cli.main(["run", "about", "bad", "--junit", "r.xml",
                     "--artifacts", "art"]) == 1
    out = capsys.readouterr().out
    assert "PASS  about" in out and "FAIL  bad" in out and "1 passed, 1 failed" in out
    root = ET.parse(project / "r.xml").getroot()
    assert (root.get("tests"), root.get("failures")) == ("2", "1")
    assert root.find("testcase[@name='bad']/failure") is not None
    assert ("route", "fake-1") in fake_device


def test_serial_option_beats_the_default(project, fake_device, monkeypatch):
    monkeypatch.setattr(config, "DEVICE_SERIAL", "from-env")
    assert cli.main(["run", "about", "--serial", "picked"]) == 0
    assert cli.main(["run", "about"]) == 0
    assert [s for kind, s in fake_device if kind == "route"] == ["picked", "from-env"]


def test_input_values_are_never_printed(project, fake_device, capsys, monkeypatch):
    _write(project / "flows", "secret.yaml", _flow(
        "secret", extra="inputs: {user: string, password: string}\n",
        steps='  - assert: {equals: {value: "${password} ${user}", match: "nope"}}\n'))
    monkeypatch.setenv("APP_PASSWORD", "s3cret value")
    assert cli.main(["run", "secret", "--input", "user=someone",
                     "--input-env", "password=APP_PASSWORD", "--junit", "r.xml"]) == 1
    text = "".join(capsys.readouterr()) + (project / "r.xml").read_text()
    assert "s3cret" not in text and "someone" not in text
    assert "***" in text


@pytest.mark.parametrize("args", [
    ["missing_flow"],
    ["about", "--input", "novalue"],
    ["about", "--input-env", "password=hunter2-not-set"],
    ["about", "--apk", "none.apk"],
    ["--flows-dir", "nowhere"],
])
def test_setup_errors_exit_2_without_echoing_values(project, fake_device, capsys, args):
    assert cli.main(["run", *args]) == 2
    captured = capsys.readouterr()
    assert "error:" in captured.err and "hunter2" not in captured.err + captured.out
    assert fake_device == []


def test_missing_required_input_and_no_device_exit_2(project, fake_device, capsys, monkeypatch):
    _write(project / "flows", "need.yaml", _flow("need", extra="inputs: {code: string}\n"))
    assert cli.main(["run", "need"]) == 2

    def none():
        raise RuntimeError("No online Android devices found.")

    monkeypatch.setattr(device, "auto_detect_serial", none)
    assert cli.main(["run", "about"]) == 2
    assert "No online Android devices" in capsys.readouterr().err


@pytest.mark.parametrize("ok,code", [(True, 0), (False, 2)])
def test_apk_uses_the_install_tool_and_keeps_data(project, fake_device, monkeypatch, ok, code):
    seen = []

    def install(args):
        seen.append(args)
        return [TextContent(type="text", text=json.dumps({"installed_ok": ok, "error": "boom"}))]

    monkeypatch.setattr(tools, "handle_install_apk", install)
    ran = []
    monkeypatch.setattr(engine, "_dispatch_bounded",
                        lambda *a: ran.append(1) or ("", {}, []))
    _write(project, "app.apk", "x")
    assert cli.main(["run", "about", "--apk", "app.apk"]) == code
    assert seen == [{"apk_path": "app.apk", "launch": False, "force_reinstall": False}]
    assert bool(ran) is ok


def test_no_arguments_starts_the_server(monkeypatch):
    started = []
    monkeypatch.setattr(cli, "serve", lambda: started.append(True))
    assert cli.main([]) == 0 and started == [True]


def test_module_entry_point_runs_the_cli(project):
    proc = subprocess.run(
        [sys.executable, "-m", "android_automation", "run", "--list", "about"],
        capture_output=True, text=True, timeout=60,
        env={"PYTHONPATH": str(cli.Path(cli.__file__).parents[1]), "PATH": "/usr/bin:/bin",
             "HOME": str(project), "SCREENSHOT_DIR": str(project / "shots")})
    assert proc.returncode == 0, proc.stderr
    assert "run   about" in proc.stdout


def test_link_query_is_masked_in_output_and_junit(project, fake_device, capsys, monkeypatch):
    class Dev:
        def shell(self, cmd, timeout=None):
            return "Error: Activity not started, unable to resolve Intent { }\n"

    monkeypatch.setattr("android_automation.flows.actions._device", Dev)
    _write(project / "flows", "link.yaml", _flow(
        "link", steps='  - open_link: "myapp://a?token=s3cretvalue#s3cret2"\n'))
    assert cli.main(["run", "link", "--junit", "r.xml"]) == 1
    shown = capsys.readouterr().out + (project / "r.xml").read_text(encoding="utf-8")
    assert "open_link 'myapp://a?***#***'" in shown.replace("&apos;", "'")
    assert "s3cret" not in shown
