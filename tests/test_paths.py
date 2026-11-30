from pspurp.core import paths


def test_default_dirs(monkeypatch, tmp_path):
    monkeypatch.delenv("PSPURP_HOME", raising=False)
    monkeypatch.setattr(paths.sys, "platform", "linux")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "d"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "c"))
    assert paths.app_data_dir() == tmp_path / "d" / "pspurp" and paths.app_cache_dir() == tmp_path / "c" / "pspurp"


def test_home_env(monkeypatch, tmp_path):
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path / "h"))
    assert paths.app_data_dir() == tmp_path / "h" and paths.app_cache_dir() == tmp_path / "h" / "cache"
