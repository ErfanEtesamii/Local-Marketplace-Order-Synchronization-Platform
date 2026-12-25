from src.db.repository import Repository
from src.telegram import TelegramError, TelegramNotifier


def _notifier(sent, down):
    notifier = TelegramNotifier()
    notifier._configured = True
    notifier._client = object()
    notifier._chat_ids = [1, 2, 3]

    def post(chat_id, text):
        if chat_id in down:
            raise TelegramError("down")
        sent.append((chat_id, text))

    notifier._post_message = post
    return notifier


def _queued(repo):
    return sorted(f.ref_id for f in repo.get_pending_notification_failures())


def test_only_the_recipients_that_missed_it_get_it_again(tmp_path):
    repo = Repository(str(tmp_path / "s.db"))
    sent = []
    _notifier(sent, down={1, 2})._deliver("order:x:1", "m", repo, "d")
    assert _queued(repo) == ["order:x:1|chat:1", "order:x:1|chat:2"]
    sent.clear()
    _notifier(sent, down=set()).retry_pending_notifications(repo)
    assert sorted(sent) == [(1, "m"), (2, "m")]
    assert _queued(repo) == []


def test_one_blocked_recipient_does_not_delay_the_others(tmp_path):
    repo = Repository(str(tmp_path / "s.db"))
    for n in (1, 2):
        _notifier([], down={1, 2})._deliver(f"order:x:{n}", f"m{n}", repo, "d")
    sent = []
    _notifier(sent, down={1}).retry_pending_notifications(repo)
    assert sorted(sent) == [(2, "m1"), (2, "m2")]
    assert _queued(repo) == ["order:x:1|chat:1", "order:x:2|chat:1"]


def test_total_outage_then_partial_recovery(tmp_path):
    repo = Repository(str(tmp_path / "s.db"))
    _notifier([], down={1, 2, 3})._deliver("order:x:1", "m", repo, "d")
    assert _queued(repo) == ["order:x:1"]
    sent = []
    _notifier(sent, down={3}).retry_pending_notifications(repo)
    assert _queued(repo) == ["order:x:1|chat:3"]
    _notifier(sent, down=set()).retry_pending_notifications(repo)
    assert sorted(sent) == [(1, "m"), (2, "m"), (3, "m")]
    assert _queued(repo) == []


def test_removed_recipient_is_dropped(tmp_path):
    repo = Repository(str(tmp_path / "s.db"))
    repo.record_notification_failure("order:x:1|chat:99", "m", "down")
    sent = []
    _notifier(sent, down=set()).retry_pending_notifications(repo)
    assert sent == [] and _queued(repo) == []
