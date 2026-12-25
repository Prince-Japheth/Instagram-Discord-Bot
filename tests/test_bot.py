"""Offline tests: feeds and Discord are faked, nothing leaves the machine.
Run with: python -m pytest tests"""
import asyncio
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import instagram
import main
import tracking

URL = "https://discord.com/api/webhooks/1/SECRET"
T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)
USER = "westerosies_"


def post(n, username=USER):
    return {
        "username": username, "shortcode": f"code{n}", "post_url": f"https://www.instagram.com/p/code{n}/",
        "caption": f"caption {n}", "display_url": None, "images": [], "is_carousel": False,
        "timestamp": T0 + timedelta(hours=n), "acc_url": "https://www.instagram.com/x/",
    }


class FakeDiscord:
    def __init__(self, marks):
        self.ledger = tracking.Ledger.render(marks)
        self.sent = []
        self.fail = {}  # method -> status

    def request(self, method, url, **kwargs):
        status = self.fail.get(method, 200)
        body = {}
        if status == 200:
            if method == "GET":
                body = {"content": self.ledger}
            elif method == "PATCH":
                self.ledger = kwargs["json"]["content"]
            else:
                self.sent.append(kwargs["json"]["embeds"][0]["url"].split("/")[-2])
        resp = requests.Response()
        resp.status_code, resp._content = status, json.dumps(body).encode()
        return resp


@pytest.fixture
def world(monkeypatch):
    discord = FakeDiscord({USER: int(T0.timestamp())})
    feed = {USER: []}

    async def no_sleep(_):
        pass

    monkeypatch.setattr(tracking, "HEALTH", tracking.Health())
    monkeypatch.setattr(main, "HEALTH", tracking.HEALTH)
    monkeypatch.setattr(instagram, "HEALTH", tracking.HEALTH)
    monkeypatch.setattr(requests, "request", discord.request)
    monkeypatch.setattr(tracking.time, "sleep", lambda _: None)
    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    monkeypatch.setattr(main, "WEBHOOK_URL", URL)
    monkeypatch.setattr(instagram, "TARGET_USERS", [USER])
    monkeypatch.setattr(instagram, "fetch_recent_posts_sync", lambda u, s="": feed[u])
    return SimpleNamespace(discord=discord, feed=feed)


def boot():
    return tracking.Ledger(URL, "99")


def check(ledger):
    return asyncio.run(main.check_feeds(ledger))


def test_restart_catches_up_oldest_first_without_duplicates(world):
    world.feed[USER] = [post(1)]
    check(boot())
    # Pinned old post first, then three made while down.
    world.feed[USER] = [post(-50), post(4), post(3), post(2), post(1)]
    check(boot())
    check(boot())
    assert world.discord.sent == ["code1", "code2", "code3", "code4"]


def test_cap_sends_the_rest_at_the_next_check(world):
    world.feed[USER] = [post(n) for n in range(8, 0, -1)]
    ledger = boot()
    check(ledger)
    assert len(world.discord.sent) == 5
    check(ledger)
    assert world.discord.sent == [f"code{n}" for n in range(1, 9)]


@pytest.mark.parametrize("message_id", ["99", ""])
def test_failed_first_fetch_never_posts_old_posts(world, message_id):
    world.discord.ledger = tracking.Ledger.render({})
    ledger = tracking.Ledger(URL, message_id)
    check(ledger)
    new = {**post(9), "timestamp": datetime.now(timezone.utc) + timedelta(minutes=1)}
    world.feed[USER] = [new, post(2), post(1)]
    check(ledger)
    assert world.discord.sent == ["code9"]


def test_failed_delivery_is_retried(world):
    world.feed[USER] = [post(1)]
    ledger = boot()
    world.discord.fail = {"POST": 500}
    check(ledger)
    world.discord.fail = {}
    check(ledger)
    assert world.discord.sent == ["code1"]


@pytest.mark.parametrize("method,expected", [("GET", []), ("PATCH", ["code1"])])
def test_ledger_outage_pauses_sending(world, method, expected):
    world.feed[USER] = [post(2), post(1)]
    ledger = boot()
    world.discord.fail = {method: 500}
    assert check(ledger) is False
    assert world.discord.sent == expected
    world.discord.fail = {}
    check(ledger)
    assert world.discord.sent == ["code1", "code2"]


def test_errors_never_contain_the_webhook_address(monkeypatch):
    def boom(method, url, **kwargs):
        raise requests.ConnectionError(f"Max retries exceeded with url: {url}")

    monkeypatch.setattr(requests, "request", boom)
    with pytest.raises(tracking.DiscordError) as error:
        tracking.discord_request("POST", URL)
    assert "SECRET" not in str(error.value)


def test_feed_error_items_and_reels():
    assert instagram._parse_bridge_item("x", {"title": "Bridge returned error 500!", "url": "https://github.com/x"}) is None
    reel = instagram._parse_bridge_item("x", {"url": "https://www.instagram.com/reel/DhBWUEIo2iM/"})
    assert reel["shortcode"] == "DhBWUEIo2iM"
    assert reel["timestamp"].strftime("%Y-%m-%d %H:%M") == "2026-12-16 19:24"


def test_health():
    health = tracking.Health()
    assert health.report(["a", "b"], 3600)[0]
    health.started = time.time() - 7200
    assert not health.report(["a", "b"], 3600)[0]
    health.fetch_ok("a")
    healthy, text = health.report(["a", "b"], 3600)
    assert healthy and "@b: last successful fetch never" in text


def test_bot_mode_catches_up_from_channel_history(world, monkeypatch):
    me = SimpleNamespace(id=7)

    class Channel:
        messages = []

        async def history(self, limit):
            for message in reversed(self.messages[-limit:]):
                yield message

        async def send(self, embed=None, embeds=None, **_):
            self.messages.append(SimpleNamespace(author=me, embeds=embeds or [embed]))

    channel = Channel()
    monkeypatch.setattr(instagram.discord.utils, "get", lambda *a, **k: channel)
    monkeypatch.setattr(instagram, "_download_image_bytes", lambda url: b"img")

    def restart():
        cog = instagram.Instagram.__new__(instagram.Instagram)
        cog.bot = SimpleNamespace(user=me, get_all_channels=lambda: [])
        cog.started, cog.marks = time.time(), {}
        asyncio.run(cog._check_all())

    def sent():
        return [m.embeds[0].url.split("/")[-2] for m in channel.messages]

    world.feed[USER] = [post(1)]
    restart()
    assert sent() == []  # nothing sent before, so the old post is not news
    asyncio.run(channel.send(embed=instagram.Instagram._plain_embed(post(1))))
    carousel = {**post(3), "images": ["a", "b"], "is_carousel": True}
    world.feed[USER] = [carousel, post(2), post(1)]
    restart()
    restart()
    assert sent() == ["code1", "code2", "code3"]
