"""Keep test log writes out of the real diagnostic log.

`device.log()` appends to SCREENSHOT_DIR/android_automation.log — the
durable triage file the production server also writes. Redirect it to a
per-test tmp path so test runs stay hermetic.

No `monkeypatch` here on purpose: requesting it from a conftest autouse
fixture instantiates `monkeypatch` before module autouse fixtures and
changes their teardown ordering (an existing teardown calls
`tools._find_build_tool.cache_clear()` and expects the real lru_cache
function to be back in place by then).
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from android_automation import device, session_scope


@pytest.fixture(autouse=True)
def _hermetic_log(tmp_path):
    original = device.LOG_FILE
    device.LOG_FILE = tmp_path / "test_android_automation.log"
    # Per-session device state (#31) is process-global on purpose (it models
    # clients sharing one server process), so every test must start clean or a
    # selection from one test would steer the next.
    session_scope.reset()
    yield
    session_scope.reset()
    device.LOG_FILE = original
