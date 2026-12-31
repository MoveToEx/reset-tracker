import json
from dataclasses import replace
from datetime import timedelta

import httpx
import pytest
from conftest import Clock, FakeProvider

from reset_tracker.models import parse_timestamp
from reset_tracker.service import Tracker
from reset_tracker.storage import Store
from reset_tracker.templates import WebhookConfig

URL = "https://discord.com/api/webhooks/99/secret?thread_id=22"
MESSAGE = {"id": "11", "channel_id": "22", "guild_id": "33"}


@pytest.fixture
def settings(make_settings):
    return make_settings(webhooks=(WebhookConfig("first", URL, preset="discord"),))


@pytest.fixture
def forecast(make_event):
    return make_event(
        expected_at=parse_timestamp("2026-12-31T07:59:59.999Z"), window_label="end of Wednesday"
    )


@pytest.fixture
def revised(forecast):
    return replace(
        forecast,
        expected_at=forecast.expected_at + timedelta(days=1),
        window_label="end of Thursday",
    )


class Scenario:
    def __init__(self, settings):
        self.settings = settings
        self.requests = []
        self.clock = Clock()
        self.responses = []

    def handle(self, request):
        self.requests.append(request)
        return self.responses.pop(0) if self.responses else httpx.Response(200, json=MESSAGE)

    def run(self, event, *responses):
        self.responses.extend(responses)
        with (
            Store(self.settings.database_path) as store,
            httpx.Client(transport=httpx.MockTransport(self.handle)) as client,
        ):
            provider = FakeProvider("test", [event])
            provider.cache_namespace = "forecast"
            tracker = Tracker(self.settings, store, client, providers=[provider], clock=self.clock)
            return tracker.once()

    @property
    def methods(self):
        return [r.method for r in self.requests]


def test_window_correction_across_restarts(settings, forecast, revised):
    s = Scenario(settings)
    assert s.run(forecast)
    assert s.run(revised)
    assert s.run(revised)
    assert s.methods == ["POST", "PATCH", "POST"]
    original, edit, notice = s.requests
    assert edit.url.path == original.url.path + "/messages/11"
    assert edit.url.params["thread_id"] == "22"
    assert notice.url == original.url
    assert notice.url.params["wait"] == "true"
    assert (
        json.loads(edit.content)["embeds"][0]["fields"][-1]["value"]
        == f"<t:{int(revised.expected_at.timestamp())}:f>"
    )
    body = json.loads(notice.content)
    assert body["allowed_mentions"] == {"parse": []}
    assert "https://discord.com/channels/33/22/11" in body["content"]
    for event in (forecast, revised):
        assert event.window_label in body["content"]
        assert f"<t:{int(event.expected_at.timestamp())}:f>" in body["content"]


def test_quiet_edits_and_separate_confirmation(settings, forecast):
    s = Scenario(settings)
    assert s.run(forecast)
    assert s.run(replace(forecast, probability_24h=0, probability_48h=0))
    updated = replace(forecast, probability=97)
    assert s.run(updated)
    assert s.run(replace(updated, summary="Revised"))
    assert s.methods == ["POST", "PATCH", "PATCH"]
    assert b"97%" in s.requests[1].content
    assert json.loads(s.requests[2].content)["embeds"][0]["description"] == "Revised"
    with (
        Store(settings.database_path) as store,
        httpx.Client(transport=httpx.MockTransport(s.handle)) as client,
    ):
        tracker = Tracker(settings, store, client, clock=s.clock)
        assert (
            store.record_snapshot(
                [replace(forecast, kind="confirmed")],
                ["first"],
                s.clock(),
                cache_namespace="confirmed",
            )
            == 1
        )
        assert tracker.dispatcher.drain()
    assert s.methods[-1] == "POST"
    assert b"confirmed" in s.requests[-1].content


@pytest.mark.parametrize("changes", [{"window_label": None}, {"expected_at": None}])
def test_single_change_resolves_link_and_respects_cooldown(settings, forecast, changes):
    s = Scenario(settings)
    receipt = {"id": "11", "channel_id": "22"}
    assert s.run(forecast, httpx.Response(200, json=receipt))
    new = replace(forecast, **changes)
    assert not s.run(new, httpx.Response(200, json=receipt, headers={"Retry-After": "35"}))
    assert s.methods == ["POST", "PATCH"]
    s.clock.advance(35)
    assert s.run(new, httpx.Response(200, json={"guild_id": "33", "token": "secret"}))
    assert s.methods == ["POST", "PATCH", "GET", "POST"]
    assert not s.requests[2].url.query
    assert b"Unspecified" in s.requests[3].content
    assert b"secret" not in s.requests[3].content
    assert b"channels/33/22/11" in s.requests[3].content


def test_reminder_retry_does_not_repeat_edit(settings, forecast, revised):
    s = Scenario(settings)
    assert s.run(forecast)
    assert not s.run(
        revised, httpx.Response(200, json=MESSAGE), httpx.Response(429, json={"retry_after": 50})
    )
    newer = replace(revised, probability=99)
    assert not s.run(newer)
    s.clock.advance(50)
    assert s.run(newer)
    assert s.methods == ["POST", "PATCH", "POST", "POST", "PATCH"]
    assert s.requests[2].content == s.requests[3].content
    assert b"99%" in s.requests[4].content


def test_retry_edit_uses_latest_and_original(settings, forecast, revised):
    s = Scenario(settings)
    assert s.run(forecast)
    assert not s.run(revised, httpx.Response(503))
    newer = replace(revised, window_label="Friday")
    assert not s.run(newer)
    s.clock.advance(30)
    assert s.run(newer)
    assert s.methods == ["POST", "PATCH", "PATCH", "POST"]
    assert b"Friday" in s.requests[-1].content
    assert b"Wednesday" in s.requests[-1].content
    assert b"Thursday" not in s.requests[-1].content


def test_deleted_message_replaced_and_new_id_used(settings, forecast, revised):
    s = Scenario(settings)
    assert s.run(forecast)
    assert s.run(
        revised,
        httpx.Response(404, json={"code": 10008}),
        httpx.Response(200, json=dict(MESSAGE, id="77")),
    )
    assert s.run(replace(revised, summary="new"))
    assert s.methods == ["POST", "PATCH", "POST", "PATCH"]
    assert "embeds" in json.loads(s.requests[2].content)
    assert s.requests[3].url.path.endswith("/messages/77")
    assert not s.run(forecast, httpx.Response(404, json={"code": 10015}))
    assert not s.run(forecast)
    assert s.methods[-2:] == ["PATCH", "PATCH"]


def test_legacy_window_change_replaces_once(settings, forecast, revised):
    with Store(settings.database_path) as store:
        store.record_snapshot([forecast], ["first"], 1000, cache_namespace="forecast")
        store.delivered(store.heads(["first"])[0].id, "first")
        store.connection.execute("DROP TABLE forecast_messages")
        store.connection.execute("PRAGMA user_version=2")
    s = Scenario(settings)
    assert s.run(replace(forecast, probability=80))
    assert not s.requests
    assert s.run(revised)
    assert s.run(revised)
    assert s.run(replace(revised, summary="different"))
    assert s.methods == ["POST", "PATCH"]


def test_generic_and_new_destinations_do_not_replay(settings, forecast, revised):
    generic = WebhookConfig("generic", "https://example.com/hook")
    s = Scenario(replace(settings, webhooks=(*settings.webhooks, generic)))
    assert s.run(forecast)
    added = WebhookConfig("new", URL, preset="discord")
    s.settings = replace(s.settings, webhooks=(*s.settings.webhooks, added))
    assert s.run(revised)
    assert s.methods == ["POST", "POST", "PATCH", "POST"]
    assert sum(r.url.host == "example.com" for r in s.requests) == 1
