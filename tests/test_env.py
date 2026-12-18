import pytest

from agents._common import MIGRATE_URL_VARS, database_url, load_env_files

NAMES = ("DATABASE_URL", "DATABASE_URL_UNPOOLED", "MIGRATE_DATABASE_URL", "PFAS_T1", "PFAS_T2")


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for n in NAMES:
        monkeypatch.delenv(n, raising=False)


def test_load_env_files_never_overrides(tmp_path, monkeypatch):
    (tmp_path / ".env.local").write_text(
        "# pulled by neon\nPFAS_T1=\"from-local\"\nexport PFAS_T2='quoted'\nDATABASE_URL=x\n"
    )
    (tmp_path / ".env").write_text("PFAS_T1=from-dotenv\n")
    monkeypatch.setenv("DATABASE_URL", "from-secret")
    loaded = load_env_files(tmp_path)
    import os

    assert sorted(loaded) == ["PFAS_T1", "PFAS_T2"]
    assert os.environ["PFAS_T1"] == "from-local"  # .env.local wins over .env
    assert os.environ["PFAS_T2"] == "quoted"
    assert os.environ["DATABASE_URL"] == "from-secret"  # existing env always wins


def test_missing_files_are_fine(tmp_path):
    assert load_env_files(tmp_path) == []


def test_database_url_prefers_direct(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://u@ep-x-pooler.neon.tech/db")
    assert database_url().endswith("-pooler.neon.tech/db")
    monkeypatch.setenv("DATABASE_URL_UNPOOLED", "postgresql://u@ep-x.neon.tech/db")
    assert database_url() == "postgresql://u@ep-x.neon.tech/db"
    monkeypatch.setenv("MIGRATE_DATABASE_URL", "postgresql://owner@ep-x.neon.tech/db")
    assert database_url(MIGRATE_URL_VARS).startswith("postgresql://owner@")


def test_database_url_missing():
    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        database_url()
