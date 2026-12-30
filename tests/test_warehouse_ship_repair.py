"""Download retry, the pending-repair queue and the "already has a photo" guard."""
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx

import src.didar.warehouse_service as ws
from src.db.repository import Repository
from src.didar.activity_client import DidarActivityClient, activity_has_attachment
from tests.test_didar_warehouse import _ACTIVITY_CFG, _ITEM

_URL = "https://img.example/a.jpg"
_LATER = datetime.now(timezone.utc) + timedelta(days=1)


class Activities:
    def __init__(self, existing):
        self.existing, self.created, self.attached = existing, [], []

    def find_ship_activities(self, deal_id):
        return self.existing

    def create_ship_only_activity(self, deal_id, due_date, ship_attachments=None):
        self.created.append(deal_id)
        return "new-act", True

    def attach_photos_to_activity(self, activity_id, attachments, deal_id=""):
        self.attached.append(activity_id)
        return True


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(ws, "_sleep", lambda s: None)


def _row():
    return {"source": "digikala_warehouse", "source_shipment_id": "1", "didar_deal_id": "d1",
            "image_url": _URL, "due_date": _LATER.isoformat()}


def _service(activities, repo=None):
    return ws.DidarWarehouseSyncService(deal_client=object(), activity_client=activities, repository=repo)


@respx.mock
def test_download_retries_then_succeeds():
    route = respx.get(_URL).mock(side_effect=[httpx.ConnectError("x"), httpx.ConnectError("x"),
                                              httpx.Response(200, content=b"img")])
    assert ws._download_image(_URL, "1")[0][0] == b"img"
    assert route.call_count == 3


@pytest.mark.parametrize("existing,expected,created,attached", [
    ([{"Id": "a", "Attachments": [{"Key": "k"}]}], "has_photo", [], []),
    ([{"Id": "a", "Attachments": []}], "repaired", [], ["a"]),
    ([{"Id": "a"}], "unverified", [], []),
    (None, "unverified", [], []),
    ([], "repaired", ["d1"], []),
])
@respx.mock
def test_repair_never_touches_an_activity_that_may_have_a_photo(existing, expected, created, attached):
    respx.get(_URL).mock(return_value=httpx.Response(200, content=b"img"))
    fake = Activities(existing)
    assert _service(fake).repair(_row(), apply=True) == expected
    assert (fake.created, fake.attached) == (created, attached)


def test_report_mode_writes_nothing():
    fake = Activities([])
    assert _service(fake).repair(_row(), apply=False) == "needs_activity"
    assert fake.created == []


@respx.mock
def test_failed_photo_stays_queued_and_is_repaired_later(tmp_path, monkeypatch):
    repo = Repository(str(tmp_path / "t.db"))
    fake = Activities([{"Id": "new-act", "Attachments": []}])

    class Deals:
        def find_existing_warehouse_deal_id(self, item):
            return None

        def create_warehouse_shipment_deal(self, item):
            return "d1"

    service = ws.DidarWarehouseSyncService(Deals(), fake, repo)
    monkeypatch.setattr(ws, "settings", replace(ws.settings, dry_run=False,
                                                digikala_warehouse_repair_enabled=True))
    route = respx.get(_URL).mock(side_effect=httpx.ConnectError("down"))
    service.sync_shipment(replace(_ITEM, product_image_url=_URL))
    assert len(repo.get_due_ship_repairs(_LATER, 10)) == 1

    route.mock(side_effect=None, return_value=httpx.Response(200, content=b"img"))
    monkeypatch.setattr(ws, "_REPAIR_BATCH", 10)
    with repo._connect() as conn:
        conn.execute("UPDATE warehouse_ship_repairs SET next_attempt_at = '2000-01-01'")
    service.process_pending_repairs()
    assert fake.attached == ["new-act"]
    assert repo.get_due_ship_repairs(_LATER, 10) == []


@respx.mock
def test_search_rejects_an_ignored_deal_filter():
    respx.post("https://app.didar.me/api/activity/search").mock(return_value=httpx.Response(
        200, json={"Response": {"List": [{"Id": "a", "DealId": "other", "Title": "ارسال محصول"}]}}))
    assert DidarActivityClient(config=_ACTIVITY_CFG).find_ship_activities("d1") is None


def test_attachment_verdicts():
    assert activity_has_attachment({"Attachments": [1]}) is True
    assert activity_has_attachment({"Attachments": []}) is False
    assert activity_has_attachment({"Attachments": None}) is None


@respx.mock
def test_search_sends_deal_id_at_the_top_level():
    route = respx.post("https://app.didar.me/api/activity/search").mock(return_value=httpx.Response(
        200, json={"Response": {"List": [
            {"Id": "a", "DealId": "d1", "Title": "ارسال محصول", "Attachments": []}]}}))
    rows = DidarActivityClient(config=_ACTIVITY_CFG).find_ship_activities("d1")
    assert [r["Id"] for r in rows] == ["a"]
    sent = json.loads(route.calls.last.request.content)
    assert sent["DealId"] == "d1" and "DealId" not in sent["Criteria"]
