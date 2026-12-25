from datetime import datetime, timedelta, timezone

from src.db.repository import Repository
from src.telegram import TelegramError, TelegramNotifier


def _notifier(sent, down):
    notifier = TelegramNotifier()
    notifier._configured = True

    def send(text):
        if down:
            raise TelegramError("down")
        sent.append(text)

    notifier._send = send
    return notifier


def test_delivered_after_a_long_outage(tmp_path):
    repo = Repository(str(tmp_path / "s.db"))
    repo.record_notification_failure("order:x:1", "one", "down")
    repo.record_notification_failure("order:x:2", "two", "down")
    sent = []
    for _ in range(30):
        _notifier(sent, down=True).retry_pending_notifications(repo)
    _notifier(sent, down=False).retry_pending_notifications(repo)
    assert sorted(sent) == ["one", "two"]
    assert repo.get_pending_notification_failures() == []


def test_older_than_a_day_is_not_retried(tmp_path):
    repo = Repository(str(tmp_path / "s.db"))
    repo.record_notification_failure("order:x:1", "one", "down")
    old = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
    with repo._connect() as conn:
        conn.execute("UPDATE notification_failures SET created_at = ?", (old,))
    assert repo.get_pending_notification_failures() == []


def test_existing_database_is_migrated(tmp_path):
    import sqlite3

    path = str(tmp_path / "s.db")
    now = datetime.now(timezone.utc).isoformat()
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE notification_failures (ref_id TEXT NOT NULL PRIMARY KEY, "
        "message_text TEXT NOT NULL, error_message TEXT, "
        "attempt_count INTEGER NOT NULL DEFAULT 1, last_attempt_at TEXT NOT NULL)"
    )
    conn.execute("INSERT INTO notification_failures VALUES ('new', 'm', 'e', 5, ?)", (now,))
    conn.execute("INSERT INTO notification_failures VALUES ('old', 'm', 'e', 5, '2026-09-01T00:00:00+00:00')")
    conn.commit()
    conn.close()
    assert [f.ref_id for f in Repository(path).get_pending_notification_failures()] == ["new"]
