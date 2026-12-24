from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from src import bale_outbox
from src.db.repository import Repository
from src.main import build_engine
from src.sources import configured_source_names
from src.telegram import TelegramNotifier


def _rows(repo):
    return repo.get_due_bale_messages(datetime.now(timezone.utc) + timedelta(seconds=1))


def _item():
    return SimpleNamespace(
        source="digikala_warehouse", source_shipment_id="7", product_title="x",
        unit_price=10, quantity=1, order_id=None, created_at=None,
    )


def test_off_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("BALE_OUTBOX_ENABLED", raising=False)
    repo = Repository(str(tmp_path / "s.db"))
    TelegramNotifier().notify_new_warehouse_shipment(_item(), "d1", repo)
    assert _rows(repo) == []


def test_queued_once_even_when_telegram_is_not_set_up(tmp_path, monkeypatch):
    monkeypatch.setenv("BALE_OUTBOX_ENABLED", "true")
    repo = Repository(str(tmp_path / "s.db"))
    for _ in range(2):
        TelegramNotifier().notify_new_warehouse_shipment(_item(), "d1", repo)
    assert [r[1] for r in _rows(repo)] == ["warehouse:digikala_warehouse:7"]


def test_alert_with_new_duration_is_queued_once(tmp_path, monkeypatch):
    monkeypatch.setenv("BALE_OUTBOX_ENABLED", "true")
    repo = Repository(str(tmp_path / "s.db"))
    telegram = TelegramNotifier()
    telegram.outbox_repository = repo
    assert telegram.send_alert("down\n\u23f1 30") is False
    telegram.send_alert("down\n\u23f1 32")
    assert len(_rows(repo)) == 1


def test_queue_error_never_raises(monkeypatch):
    monkeypatch.setenv("BALE_OUTBOX_ENABLED", "true")
    bale_outbox.mirror(object(), "r", lambda: "t")


def test_database_is_wal_and_two_repositories_share_it(tmp_path):
    a, b = Repository(str(tmp_path / "s.db")), Repository(str(tmp_path / "s.db"))
    a.enqueue_bale_message("r", "t")
    assert [r[1] for r in _rows(b)] == ["r"]
    with b._connect() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_source_names_match_the_engine():
    engine, _ = build_engine()
    assert configured_source_names() == engine.adapter_names
