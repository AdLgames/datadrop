import pytest

from agents._common import Scope, load_config


def test_pilot_scope_from_config():
    s = Scope.from_env("pilot")
    assert len(s.lad_codes) == 27
    assert "E08000038" in s.lad_codes  # Barnsley (post-2019 code)
    assert "E08000016" not in s.lad_codes  # retired Barnsley code
    assert s.includes("E06000014") and not s.includes("E09000001")
    assert s.buffer_m == 5000


def test_default_and_env(monkeypatch):
    assert Scope.from_env().name == "pilot"
    monkeypatch.setenv("RUN_SCOPE", "national")
    s = Scope.from_env()
    assert s.includes("E09000001") and not s.includes("W06000001")
    with pytest.raises(ValueError):
        Scope.from_env("mars")


def test_arcgis_where():
    s = Scope(name="t", lad_codes=["E06000014", "E06000010"])
    assert s.arcgis_where("LAD26CD") == "LAD26CD IN ('E06000014', 'E06000010')"
    assert Scope(name="n", lad_code_prefixes=["E"]).arcgis_where("X") == "X LIKE 'E%'"
    with pytest.raises(ValueError):
        Scope(name="bad", lad_codes=["E0'; drop"]).arcgis_where("X")


def test_sources_declared_for_config():
    sources = load_config("sources")["sources"]
    assert load_config("scope")["boundaries"]["source_id"] in sources
    for sid, s in sources.items():
        assert s.get("name") and s.get("licence"), sid
