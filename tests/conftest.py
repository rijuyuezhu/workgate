import atexit
import itertools
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

from workgate_core.config.settings import clear_settings_cache, get_settings
from workgate_core.persistence import FileStateStore, use_state_store

_SYSTEM_TMP_ROOT = Path(tempfile.mkdtemp(prefix="workgate-tests-"))
_SYSTEM_TMP_SEQUENCE = itertools.count()
atexit.register(shutil.rmtree, _SYSTEM_TMP_ROOT, ignore_errors=True)


@pytest.fixture(autouse=True)
def isolated_runtime_paths(monkeypatch, tmp_path):
    state_dir = tmp_path / ".workgate"
    runtime_dir = tmp_path / ".xdg-runtime"
    system_tmp = _SYSTEM_TMP_ROOT / str(next(_SYSTEM_TMP_SEQUENCE))
    runtime_dir.mkdir()
    system_tmp.mkdir()
    monkeypatch.setenv("WORKGATE_DEFAULT_WORKDIR", str(tmp_path / "workspace"))
    monkeypatch.setenv("WORKGATE_STATE_DIR", str(state_dir))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime_dir))
    if sys.platform == "darwin":
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(tempfile, "tempdir", str(system_tmp))
    clear_settings_cache()

    state_store = FileStateStore(lambda: get_settings().state_dir)
    try:
        with use_state_store(state_store):
            yield
    finally:
        clear_settings_cache()
