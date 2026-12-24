import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest

from src import bale_main
from src.bale import BaleNotifier
from src.db.repository import Repository
from src.log_redaction import redact_secrets
from src.telegram import TelegramError


class FakeBale:
    def __init__(self, fail=False):
        self.fail, self.sent = fail, []

    def is_configured(self):
        return True

    def _send(self, text):
        if self.fail:
            raise TelegramError("down")
        self.sent.append(text)


def _later(**kw):
    return datetime.now(timezone.utc) + timedelta(seconds=1, **kw)


def test_sends_in_order_and_only_once(tmp_path):
    repo = Repository(str(tmp_path / "s.db"))
    repo.enqueue_bale_message("a", "1")
    repo.enqueue_bale_message("b", "2")
    bale = FakeBale()
    bale_main.drain_outbox(bale, repo, _later())
    bale_main.drain_outbox(bale, repo, _later())
    assert bale.sent == ["1", "2"]


def test_failure_backs_off_then_retries(tmp_path):
    repo = Repository(str(tmp_path / "s.db"))
    repo.enqueue_bale_message("a", "1")
    bale_main.drain_outbox(FakeBale(fail=True), repo, _later())
    bale = FakeBale()
    bale_main.drain_outbox(bale, repo, _later())
    assert bale.sent == []
    bale_main.drain_outbox(bale, repo, _later(minutes=1))
    assert bale.sent == ["1"]


def test_old_messages_are_dropped(tmp_path):
    repo = Repository(str(tmp_path / "s.db"))
    repo.enqueue_bale_message("a", "1")
    bale = FakeBale()
    bale_main.drain_outbox(bale, repo, _later(hours=25))
    assert bale.sent == []


def test_missing_database_stops_the_service(tmp_path, monkeypatch):
    path = tmp_path / "nope.db"
    monkeypatch.setattr(bale_main, "settings", type("S", (), {"db_path": str(path)})())
    with pytest.raises(SystemExit):
        bale_main.open_shared_repository()
    assert not path.exists()


def test_bale_process_never_loads_the_sync_side():
    code = (
        "import sys, src.bale_main; "
        "bad=[m for m in sys.modules if m.startswith(('src.sync_engine','src.marketplaces.digikala',"
        "'src.modir_payamak','src.customer_sms','src.didar.service'))]; "
        "print(bad); sys.exit(1 if bad else 0)"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_bale_has_no_default_owner_and_no_sms_button(monkeypatch):
    monkeypatch.delenv("BALE_OWNER_CHAT_IDS", raising=False)
    assert BaleNotifier._owner_chat_ids() == set()
    assert BaleNotifier().sms_batch is None


def test_bale_token_is_redacted_from_logs():
    url = "https://tapi.bale.ai/bot123456789:abcdIuZmK5qNEm2A1BhUaAg7MPJv1O9KC/getMe"
    assert "abcdIuZm" not in redact_secrets(url)
