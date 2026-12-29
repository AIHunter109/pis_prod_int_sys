"""Contract tests for the ERPNext-side PIS linker (pure logic only)."""

import importlib.util
from pathlib import Path

import pytest

LINKER = (Path(__file__).resolve().parents[2] / "mes" / "tools"
          / "pis_site_link.py")

pytestmark = pytest.mark.skipif(
    not LINKER.is_file(), reason="nested mes linker not present"
)


@pytest.fixture(scope="module")
def link():
    spec = importlib.util.spec_from_file_location("pis_site_link", LINKER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_ensure_apps_txt_is_idempotent(link):
    text, changed = link.ensure_apps_txt("frappe\npis_bridge\n")
    assert changed is False
    text, changed = link.ensure_apps_txt("frappe\n")
    assert changed is True
    assert text == "frappe\npis_bridge\n"
    # a near-miss line must not count as present
    _, changed = link.ensure_apps_txt("pis_bridge_extra\n")
    assert changed is True


def test_config_updates_only_reports_diffs(link):
    current = {"pis_api_base_url": "http://pis:8001", "pis_api_token": "t",
               "pis_api_timeout": "10"}
    assert link.config_updates(current, url="http://pis:8001",
                               token="t") == {}
    updates = link.config_updates(current, url="http://other:8001", token="t")
    assert updates == {"pis_api_base_url": "http://other:8001"}
    assert link.config_updates(None, url="u", token="t") == {
        "pis_api_base_url": "u", "pis_api_token": "t", "pis_api_timeout": "10"}


def test_parse_generate_keys_output(link):
    assert link.parse_generate_keys_output(
        "{'api_key': 'k', 'api_secret': 's'}") == {
        "api_key": "k", "api_secret": "s"}
    assert link.parse_generate_keys_output(
        'noise {"api_key": "k2", "api_secret": "s2"} tail') == {
        "api_key": "k2", "api_secret": "s2"}
    with pytest.raises(link.LinkError):
        link.parse_generate_keys_output("no keys here")


def test_parse_args_defaults_and_normalisation(link, monkeypatch):
    monkeypatch.delenv("PIS_API_TOKEN", raising=False)
    args = link.parse_args(["--pis-url", "http://192.168.1.20:8001/",
                            "--pis-token", "tok"])
    assert args.pis_url == "http://192.168.1.20:8001"
    assert args.bench_container == "comp_demo-bench-1"
    assert args.bench_path is None
    assert args.site == "frontend"
    assert args.pis_bridge_src.endswith("mes/repos/pis_bridge")


def test_parse_args_token_from_env(link, monkeypatch):
    monkeypatch.setenv("PIS_API_TOKEN", "from-env")
    args = link.parse_args(["--pis-url", "http://pis:8001"])
    assert args.pis_token == "from-env"


def test_parse_args_rejects_schemeless_url(link, monkeypatch):
    monkeypatch.delenv("PIS_API_TOKEN", raising=False)
    with pytest.raises(SystemExit):
        link.parse_args(["--pis-url", "192.168.1.20:8001",
                         "--pis-token", "t"])
