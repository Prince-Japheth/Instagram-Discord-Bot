"""Remembers what was already sent, and tracks whether the bot is actually working."""
import json
import re
import time
from datetime import datetime, timezone

import requests

SHORTCODE_RE = re.compile(r"/(?:p|reel|tv)/([A-Za-z0-9_-]+)")
_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"


class DiscordError(Exception):
    """A failed Discord call. The message never contains the webhook address, which is a secret."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def discord_request(method, url, retry_errors=False, **kwargs):
    """Calls Discord, waiting out rate limits. Raises DiscordError on failure.

    retry_errors also retries timeouts and 5xx. Leave it off when creating messages:
    a timed-out send may still have been delivered, so a retry could post it twice.
    """
    error = None
    for attempt in range(4):
        try:
            resp = requests.request(method, url, timeout=60, **kwargs)
        except requests.RequestException as e:
            # str(e) contains the full webhook address, so only report the type.
            error = DiscordError(f"Discord unreachable ({type(e).__name__})")
            if not retry_errors:
                break
            time.sleep(2 ** attempt)
            continue
        if resp.ok:
            return resp
        error = DiscordError(f"Discord answered {resp.status_code}: {resp.text[:200]}", resp.status_code)
        if resp.status_code == 429:
            try:
                delay = float(resp.json()["retry_after"])
            except (ValueError, KeyError, TypeError):
                delay = 5.0
            time.sleep(min(delay, 60) + 0.5)
        elif resp.status_code >= 500 and retry_errors:
            time.sleep(2 ** attempt)
        else:
            break
    raise error from None


def shortcode_time(shortcode):
    """Instagram ids contain their creation time. Used only when a feed gives no date."""
    number = 0
    for char in shortcode[:11]:
        number = number * 64 + _ALPHABET.index(char)
    return datetime.fromtimestamp(((number >> 23) + 1314220021721) / 1000, timezone.utc)


def new_posts(posts, mark, seen=()):
    """Posts published after `mark` (unix seconds) and not in `seen`, oldest first."""
    fresh = [
        p for p in posts
        if p["timestamp"].timestamp() > mark and p["shortcode"] not in seen
    ]
    return sorted(fresh, key=lambda p: p["timestamp"])


class Ledger:
    """Publish time of the last sent post per account.

    Stored in one Discord message that the webhook edits, because Render's free disk is
    wiped on every restart. Without a message id it only lives in memory.
    """

    def __init__(self, webhook_url, message_id):
        base, _, query = webhook_url.partition("?")
        self._base = base.rstrip("/")
        self._query = f"?{query}" if query else ""
        self._message_id = str(message_id or "").strip()
        self.persistent = bool(self._message_id)
        self.loaded = not self.persistent
        self.dirty = False
        self.marks = {}

    @property
    def _url(self):
        return f"{self._base}/messages/{self._message_id}{self._query}"

    @staticmethod
    def render(marks):
        return (
            "**Raven ledger.** The bot keeps its place here. Do not delete.\n"
            f"```json\n{json.dumps(marks, indent=1)}\n```"
        )

    def load(self):
        if not self.persistent:
            return
        content = discord_request("GET", self._url, retry_errors=True).json().get("content", "")
        match = re.search(r"\{.*\}", content, re.DOTALL)
        try:
            stored = {str(k): int(v) for k, v in json.loads(match.group(0)).items()}
        except (AttributeError, ValueError, TypeError):
            raise DiscordError("ledger message is unreadable") from None
        # Memory can be ahead of Discord if an earlier save failed.
        for username, mark in stored.items():
            self.marks[username] = max(mark, self.marks.get(username, 0))
        self.loaded = True

    def advance(self, username, mark):
        self.marks[username] = max(int(mark), self.marks.get(username, 0))
        self.dirty = True

    def save(self):
        if self.persistent and self.dirty:
            discord_request("PATCH", self._url, retry_errors=True, json={"content": self.render(self.marks)})
        self.dirty = False


class Health:
    """What /health reports. Staleness counts from boot, so a restart always gets a full
    grace period and an unhealthy answer can never cause a quick restart loop."""

    def __init__(self):
        self.started = time.time()
        self.fetched = {}
        self.ledger_note = ""
        self._delivery_failing_since = None

    def fetch_ok(self, username):
        self.fetched[username] = time.time()

    def delivery(self, ok):
        if ok:
            self._delivery_failing_since = None
        elif self._delivery_failing_since is None:
            self._delivery_failing_since = time.time()

    def report(self, usernames, stale_seconds):
        """Returns (healthy, text)."""
        now = time.time()
        last_ok = max([self.started, *self.fetched.values()])
        problems = []
        if now - last_ok > stale_seconds:
            problems.append(f"no account fetched for {(now - last_ok) / 3600:.1f} hours")
        failing = self._delivery_failing_since
        if failing and now - failing > stale_seconds:
            problems.append(f"Discord delivery failing for {(now - failing) / 3600:.1f} hours")

        lines = ["UNHEALTHY: " + "; ".join(problems) if problems
                 else "Instagram Discord Bot is running healthy!"]
        for username in usernames:
            when = self.fetched.get(username)
            text = (datetime.fromtimestamp(when, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
                    if when else "never since start")
            lines.append(f"@{username}: last successful fetch {text}")
        if self.ledger_note:
            lines.append(f"Ledger: {self.ledger_note}")
        return not problems, "\n".join(lines) + "\n"


HEALTH = Health()
