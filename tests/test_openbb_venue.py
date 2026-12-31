import sys
from datetime import UTC, date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import yaml

from shadowdesk.config import load_config
from shadowdesk.data.local import LocalBars
from shadowdesk.data.openbb import OpenBBMarketData
from shadowdesk.models import Bar
from shadowdesk.runtime import build_feed
from shadowdesk.sim import run_sim
from shadowdesk.venues import load_venues
from shadowdesk.verify import verify_run


def stub_obb(*rows):
    calls = []

    def historical(**params):
        calls.append(params)
        return SimpleNamespace(results=rows)

    return SimpleNamespace(
        equity=SimpleNamespace(price=SimpleNamespace(historical=historical))
    ), calls


def test_openbb_normalizes_bars_and_returns_the_latest_close():
    eastern = timezone(timedelta(hours=-5))
    obb, calls = stub_obb(
        SimpleNamespace(
            date=datetime(2026, 2, 3, 9, 30, tzinfo=eastern),
            open=2,
            high=4,
            low=1,
            close=3,
            volume=20,
        ),
        SimpleNamespace(date=date(2026, 2, 2), open=1, high=3, low=1, close=2, volume=None),
    )
    venue = OpenBBMarketData("custom-equity-provider", obb=obb)
    expected = [
        Bar(datetime(2026, 2, 2, tzinfo=UTC), "EXAMPLE", 1, 3, 1, 2, 0, "openbb"),
        Bar(datetime(2026, 2, 3, 14, 30, tzinfo=UTC), "EXAMPLE", 2, 4, 1, 3, 20, "openbb"),
    ]
    assert venue.get_bars("EXAMPLE", "5m") == expected
    assert calls == [{"symbol": "EXAMPLE", "provider": "custom-equity-provider", "interval": "5m"}]
    assert venue.get_bars("EXAMPLE", limit=1) == expected[-1:]
    assert venue.get_last_price("EXAMPLE") == 3
    assert venue.get_holdings() is None


def test_openbb_empty_history():
    obb, calls = stub_obb()
    venue = OpenBBMarketData(obb=obb)
    assert venue.get_bars("EXAMPLE", limit=0) == []
    assert calls == []
    assert venue.get_bars("EXAMPLE") == []
    assert calls == [{"symbol": "EXAMPLE"}]
    with pytest.raises(KeyError, match="no bars for EXAMPLE"):
        venue.get_last_price("EXAMPLE")


def test_openbb_discovery_works_without_the_extra(monkeypatch):
    monkeypatch.setitem(sys.modules, "openbb", None)
    assert load_venues()["openbb"] is OpenBBMarketData
    with pytest.raises(RuntimeError, match="openbb extra: uv sync --extra openbb"):
        OpenBBMarketData()


def test_openbb_requires_the_equity_router():
    with pytest.raises(RuntimeError, match="openbb-equity router"):
        OpenBBMarketData(obb=SimpleNamespace())


@pytest.fixture
def saved_openbb_run(desk, tmp_path, monkeypatch):
    raw = yaml.safe_load(desk.read_text(encoding="utf-8"))
    data = {"source": "openbb", "provider": "local-stub"}
    raw["strategies"]["equity-trend"]["data"] = data
    desk.write_text(yaml.safe_dump(raw), encoding="utf-8")
    cfg = load_config(desk, "equity-trend")
    obb, calls = stub_obb(
        SimpleNamespace(date=date(2026, 2, 2), open=1, high=3, low=1, close=2, volume=100),
    )
    monkeypatch.setitem(sys.modules, "openbb", SimpleNamespace(obb=obb))
    assert isinstance(build_feed(cfg), OpenBBMarketData)

    run_dir = tmp_path / "run"
    run_sim(cfg, run_dir)
    assert calls == [{"symbol": symbol, "provider": "local-stub"} for symbol in sorted(cfg.symbols)]
    snapshot_path = run_dir / "openbb-bars.csv"
    assert LocalBars(snapshot_path).symbols() == sorted(cfg.symbols)
    assert verify_run(run_dir)["ok"]

    data["offline_path"] = str(snapshot_path)
    desk.write_text(yaml.safe_dump(raw), encoding="utf-8")
    monkeypatch.setitem(sys.modules, "openbb", None)
    return load_config(desk, "equity-trend"), run_dir


def test_openbb_sim_uses_saved_input_offline(saved_openbb_run, tmp_path):
    cfg, _ = saved_openbb_run
    run_sim(cfg, tmp_path / "rerun")


def test_openbb_offline_replace_preserves_existing_run(saved_openbb_run):
    cfg, run_dir = saved_openbb_run
    snapshot = run_dir / "openbb-bars.csv"
    journal = run_dir / "journal.jsonl"
    original_snapshot = snapshot.read_bytes()
    original_journal = journal.read_bytes()

    with pytest.raises(ValueError, match="--out"):
        run_sim(cfg, run_dir, replace=True)

    assert snapshot.read_bytes() == original_snapshot
    assert journal.read_bytes() == original_journal
    assert not list(run_dir.parent.glob("run.superseded-*"))
