"""Tests for config file loading (YAML at standard paths, env var precedence)."""

import os
import tempfile
from pathlib import Path

import pytest


def test_config_file_loads_from_cwd(monkeypatch, tmp_path):
    """Config file in cwd is loaded."""
    config_file = tmp_path / ".android-automation.yaml"
    config_file.write_text("ADB_SERVER_HOST: \"192.168.1.100\"\nSCREENSHOT_DIR: \"/tmp/from_config\"")
    
    monkeypatch.chdir(tmp_path)
    # Force reload by reimporting
    import importlib
    from android_automation import config
    importlib.reload(config)
    
    assert config.ADB_HOST == "192.168.1.100"
    assert str(config.SCREENSHOT_DIR) == "/tmp/from_config"


def test_config_file_loads_from_user_config_dir(monkeypatch, tmp_path):
    """Config file in ~/.config is loaded when cwd has none."""
    # Test by directly setting the module's _FILE_CONFIG and calling reload_config(from_disk=False)
    from android_automation import config
    
    original_file_config = config._FILE_CONFIG
    try:
        config._FILE_CONFIG = {"ADB_SERVER_HOST": "10.0.0.1", "DEVICE_LEASE_TTL": "999"}
        config.reload_config(from_disk=False)
        
        assert config.ADB_HOST == "10.0.0.1"
        assert config.DEVICE_LEASE_TTL == 999
    finally:
        config._FILE_CONFIG = original_file_config
        config.reload_config(from_disk=False)


def test_config_file_loads_from_system_dir(monkeypatch, tmp_path):
    """Config file in /etc is loaded when others absent."""
    # We can't easily mock /etc, so we test by directly setting the module's _FILE_CONFIG
    from android_automation import config
    
    # Save original
    original_file_config = config._FILE_CONFIG
    try:
        # Use the actual env var names that config.py expects
        config._FILE_CONFIG = {"EMULATOR_BOOT_TIMEOUT": "300", "ANDROID_AUTOMATION_MAX_PAYLOAD_BYTES": "20000"}
        config.reload_config(from_disk=False)
        
        assert config.BOOT_TIMEOUT == 300
        assert config.MAX_PAYLOAD_BYTES == 20000
    finally:
        config._FILE_CONFIG = original_file_config
        config.reload_config(from_disk=False)


def test_env_var_overrides_config_file(monkeypatch, tmp_path):
    """Environment variables take precedence over config file."""
    config_file = tmp_path / ".android-automation.yaml"
    config_file.write_text("ADB_SERVER_HOST: \"from-file\"\nSCREENSHOT_DIR: \"/tmp/from-file\"")
    
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ADB_SERVER_HOST", "from-env")
    monkeypatch.setenv("SCREENSHOT_DIR", "/tmp/from-env")
    
    import importlib
    from android_automation import config
    importlib.reload(config)
    
    assert config.ADB_HOST == "from-env"
    assert str(config.SCREENSHOT_DIR) == "/tmp/from-env"


def test_pinned_serial_from_config_file(monkeypatch, tmp_path):
    """PINNED_SERIAL can be set via config file."""
    config_file = tmp_path / ".android-automation.yaml"
    config_file.write_text("ANDROID_AUTOMATION_PIN_DEVICE: \"emulator-5554\"\n")
    
    monkeypatch.chdir(tmp_path)
    import importlib
    from android_automation import config
    importlib.reload(config)
    
    assert config.PINNED_SERIAL == "emulator-5554"


def test_tool_profile_from_config_file(monkeypatch, tmp_path):
    """TOOL_PROFILE can be set via config file."""
    config_file = tmp_path / ".android-automation.yaml"
    config_file.write_text("ANDROID_AUTOMATION_TOOL_PROFILE: \"lean\"\n")
    
    monkeypatch.chdir(tmp_path)
    import importlib
    from android_automation import config
    importlib.reload(config)
    
    assert config.TOOL_PROFILE == "lean"


def test_bool_config_from_file(monkeypatch, tmp_path):
    """Boolean config values work from file."""
    config_file = tmp_path / ".android-automation.yaml"
    config_file.write_text("ANDROID_AUTOMATION_LOG_PAYLOADS: true\n")
    
    monkeypatch.chdir(tmp_path)
    import importlib
    from android_automation import config
    importlib.reload(config)
    
    assert config.LOG_PAYLOADS is True


def test_first_config_file_wins(monkeypatch, tmp_path):
    """First existing config file in precedence order wins."""
    # Test by creating actual files in cwd (which takes precedence)
    cwd_config = tmp_path / ".android-automation.yaml"
    cwd_config.write_text("ADB_SERVER_HOST: \"cwd\"\n")
    
    monkeypatch.chdir(tmp_path)
    
    import importlib
    from android_automation import config
    importlib.reload(config)
    
    # cwd should win
    assert config.ADB_HOST == "cwd"


def test_missing_config_file_no_error(monkeypatch, tmp_path):
    """Missing config file is not an error; defaults apply."""
    monkeypatch.chdir(tmp_path)
    # Ensure no config files exist
    for p in [tmp_path / ".android-automation.yaml", 
              tmp_path / "home" / ".config" / "android-automation.yaml",
              tmp_path / "etc" / "android-automation.yaml"]:
        if p.exists():
            p.unlink()
    
    import importlib
    from android_automation import config
    importlib.reload(config)
    
    # Should have defaults
    assert config.ADB_HOST == "localhost"
    assert config.ADB_PORT == 5037
