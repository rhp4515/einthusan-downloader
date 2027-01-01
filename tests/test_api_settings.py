import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from api.settings import load_settings


def test_raises_when_api_key_missing(monkeypatch):
    monkeypatch.delenv("EINTHUSAN_API_KEY", raising=False)

    with pytest.raises(RuntimeError, match="EINTHUSAN_API_KEY"):
        load_settings(core_config={})


def test_bad_download_workers_fails_at_startup_not_at_first_download(monkeypatch):
    monkeypatch.setenv("EINTHUSAN_API_KEY", "secret123")
    monkeypatch.setenv("DOWNLOAD_WORKERS", "9")

    with pytest.raises(RuntimeError, match="DOWNLOAD_WORKERS"):
        load_settings(core_config={})


def test_uses_injected_core_config(monkeypatch):
    monkeypatch.setenv("EINTHUSAN_API_KEY", "secret123")
    fake_cfg = {"radarr": {"url": "http://localhost:7878"}}

    settings = load_settings(core_config=fake_cfg)

    assert settings.api_key == "secret123"
    assert settings.core_config is fake_cfg


def test_loads_core_config_from_env_when_not_injected(monkeypatch, tmp_path):
    monkeypatch.setenv("EINTHUSAN_API_KEY", "secret123")
    import api.settings as settings_mod
    monkeypatch.setattr(settings_mod, "load_config", lambda: {"radarr": {"url": "http://real"}})

    settings = load_settings()

    assert settings.core_config == {"radarr": {"url": "http://real"}}


class TestDownloadWorkersFromEnv:
    def test_defaults_to_one_when_unset_or_blank(self):
        from api.settings import download_workers_from_env
        assert download_workers_from_env({}) == 1
        assert download_workers_from_env({"DOWNLOAD_WORKERS": ""}) == 1
        assert download_workers_from_env({"DOWNLOAD_WORKERS": "  "}) == 1

    def test_reads_a_valid_count(self):
        from api.settings import download_workers_from_env
        assert download_workers_from_env({"DOWNLOAD_WORKERS": "3"}) == 3
        assert download_workers_from_env({"DOWNLOAD_WORKERS": " 2 "}) == 2

    @pytest.mark.parametrize("raw", ["0", "-1", "abc", "1.5", "5", "100"])
    def test_rejects_invalid_counts_with_a_clear_message(self, raw):
        from api.settings import download_workers_from_env
        with pytest.raises(RuntimeError, match="DOWNLOAD_WORKERS"):
            download_workers_from_env({"DOWNLOAD_WORKERS": raw})
