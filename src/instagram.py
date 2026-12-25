import asyncio
import io
import json
import os
import re
import ssl
import time
import urllib.request
from datetime import datetime, timezone
from itertools import islice
import yaml
import requests
import discord
from discord.ext import commands
from discord.ext.tasks import loop

from tracking import HEALTH, SHORTCODE_RE, DiscordError, discord_request, new_posts, shortcode_time

# Load configuration with fallback to environment variables
config = {}
if os.path.exists("config.yaml"):
    with open("config.yaml", "r", encoding="utf-8") as f:
        config = yaml.full_load(f) or {}

DISCORD_CFG = config.get("DISCORD", {})
INSTA_CFG = config.get("INSTAGRAM", {})

GUILD_NAME = os.getenv("DISCORD_GUILD_NAME", DISCORD_CFG.get("GUILD_NAME", ""))
CHANNEL_NAME = os.getenv("INSTAGRAM_CHANNEL", INSTA_CFG.get("CHANNEL", ""))
CHECK_HOURS = float(os.getenv("INSTAGRAM_HOURS", INSTA_CFG.get("HOURS", 1)))
SESSION_ID = os.getenv("INSTAGRAM_SESSION_ID", INSTA_CFG.get("SESSION_ID", ""))
USE_WEBHOOK_PROFILE = os.getenv(
    "DISCORD_USE_WEBHOOK_PROFILE",
    str(DISCORD_CFG.get("USE_WEBHOOK_PROFILE", "true")),
).lower() in ("true", "1", "yes")

# Support both list USERNAMES and legacy single USERNAME
RAW_USERS = INSTA_CFG.get("USERNAMES") or INSTA_CFG.get("USERNAME") or [
    "gameofthrones",
    "houseofthedragonhbo",
    "aknightofthe7kingdomshbo",
    "westerosies_",
]
if isinstance(RAW_USERS, str):
    parsed_users = [u.strip() for u in RAW_USERS.split(",") if u.strip()]
else:
    parsed_users = list(RAW_USERS)

# Normalize common username aliases or typos
ACCOUNT_ALIASES = {"westerosies": "westerosies_"}
TARGET_USERS = [ACCOUNT_ALIASES.get(u.lower(), u) for u in parsed_users]

# Most posts sent per account in one check. Anything beyond this goes out at the next check.
MAX_POSTS_PER_CHECK = 5

# High-availability RSS-Bridge instances for anonymous public Instagram access
BRIDGE_HOSTS = [
    "https://rss-bridge.sans-nuage.fr",
    "https://wtf.roflcopter.fr/rss-bridge",
]

SSL_CTX = ssl._create_unverified_context()
REQ_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
}


def _parse_bridge_item(username: str, item: dict):
    """Turns one feed item into a post, or returns None if it is not an Instagram post."""
    post_url = item.get("url") or item.get("id") or ""
    match = SHORTCODE_RE.search(post_url)
    if not match:
        # RSS-Bridge reports its own failures as a feed item, which must not reach Discord.
        print(f"[Fetch] @{username}: ignored a feed item that is not a post: {str(item.get('title'))[:120]!r}")
        return None
    shortcode = match.group(1)

    try:
        dt = datetime.fromisoformat(item["date_modified"].replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt = dt.astimezone(timezone.utc)
    except (KeyError, AttributeError, ValueError):
        dt = shortcode_time(shortcode)

    # Extract all image attachments for carousel support
    image_urls = []
    for att in item.get("attachments") or []:
        u = att.get("url")
        if u and u not in image_urls:
            image_urls.append(u)
    if not image_urls:
        image_urls.append(f"{post_url.rstrip('/')}/media/?size=l")

    return {
        "username": username,
        "shortcode": shortcode,
        "post_url": post_url,
        "caption": item.get("title") or "",
        "display_url": image_urls[0],
        "images": image_urls,
        "is_carousel": len(image_urls) > 1,
        "timestamp": dt,
        "acc_url": f"https://www.instagram.com/{username}/",
    }


def _fetch_from_bridge_sync(username: str):
    """Fetch recent posts from public bridge instances without login, supporting carousels."""
    for host in BRIDGE_HOSTS:
        url = f"{host}/?action=display&bridge=Instagram&context=Username&u={username}&format=Json"
        try:
            req = urllib.request.Request(url, headers=REQ_HEADERS)
            with urllib.request.urlopen(req, context=SSL_CTX, timeout=20) as resp:
                items = json.loads(resp.read().decode()).get("items") or []
            posts = [p for p in (_parse_bridge_item(username, i) for i in items) if p]
        except Exception as e:
            print(f"[Fetch] @{username}: {host} failed: {type(e).__name__}: {e}")
            continue
        if posts:
            return posts
        print(f"[Fetch] @{username}: {host} returned no posts")
    return []


def _fetch_with_instaloader_sync(username: str, session_id: str):
    """Fetches recent posts using Instaloader when a sessionid is provided."""
    import instaloader

    loader = instaloader.Instaloader(
        download_pictures=False,
        download_videos=False,
        download_video_thumbnails=False,
        download_geotags=False,
        download_comments=False,
        save_metadata=False,
        compress_json=False,
        quiet=True,
    )

    loader.context._session.cookies.set(
        "sessionid", session_id, domain=".instagram.com"
    )

    profile = instaloader.Profile.from_username(loader.context, username)
    # Pinned posts come first and can be old, so take a full page and let callers sort by date.
    return [
        {
            "username": username,
            "shortcode": post.shortcode,
            "post_url": f"https://www.instagram.com/p/{post.shortcode}/",
            "caption": post.caption or "",
            "display_url": post.url,
            "images": [post.url],
            "is_carousel": False,
            "timestamp": post.date_utc.replace(tzinfo=timezone.utc),
            "acc_url": f"https://www.instagram.com/{username}/",
        }
        for post in islice(profile.get_posts(), 12)
    ]


def fetch_recent_posts_sync(username: str, session_id: str = ""):
    """Recent posts, using authenticated instaloader with anonymous bridge fallbacks.
    Returns an empty list if every source failed; the reasons are logged."""
    posts = []
    if session_id:
        try:
            posts = _fetch_with_instaloader_sync(username, session_id)
        except Exception as e:
            print(f"[Fetch] @{username}: Instaloader session fetch failed: {e}. Trying bridge...")
    posts = posts or _fetch_from_bridge_sync(username)
    if posts:
        HEALTH.fetch_ok(username)
    return posts


def fetch_latest_post_sync(username: str, session_id: str = ""):
    """The most recently published post, or None."""
    posts = fetch_recent_posts_sync(username, session_id)
    return max(posts, key=lambda p: p["timestamp"], default=None)


def _download_image_bytes(url: str):
    """Safely downloads image data as bytes with timeout and fallback."""
    try:
        req = urllib.request.Request(url, headers=REQ_HEADERS)
        with urllib.request.urlopen(req, context=SSL_CTX, timeout=15) as resp:
            return resp.read()
    except Exception:
        pass

    try:
        r = requests.get(url, headers=REQ_HEADERS, timeout=15)
        if r.status_code == 200 and r.content:
            return r.content
    except Exception:
        pass

    return None


class Instagram(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.started = time.time()
        self.marks = {}
        self.check_posts.change_interval(hours=CHECK_HOURS)
        self.check_posts.start()

    def cog_unload(self):
        self.check_posts.cancel()

    @staticmethod
    def _plain_embed(post):
        """Text and link only, for when the images cannot be attached."""
        embed = discord.Embed(
            title=f"New Instagram post ({post['timestamp']:%Y-%m-%d %H:%M} UTC)",
            description=post["caption"][:1000] or "*(No caption)*",
            url=post["post_url"],
            color=0xDD2A7B,
        )
        embed.set_author(name=f"@{post['username']}", url=post["acc_url"])
        return embed

    async def _read_history(self, channel):
        """What this bot already posted. Channel history survives restarts, so it is the
        bot-token mode's memory. Returns (shortcodes, {username: time of newest post})."""
        seen, marks = set(), {}
        async for message in channel.history(limit=300):
            if message.author.id != self.bot.user.id:
                continue
            for embed in message.embeds:
                match = SHORTCODE_RE.search(str(embed.url or ""))
                if not match:
                    continue
                seen.add(match.group(1))
                when = re.search(r"\((\d{4}-\d\d-\d\d \d\d:\d\d) UTC\)", str(embed.title or ""))
                if when and embed.author and embed.author.name:
                    username = embed.author.name.lstrip("@").lower()
                    mark = datetime.strptime(when.group(1), "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
                    # Titles have no seconds; `seen` covers posts within that minute.
                    marks[username] = max(mark.timestamp() - 1, marks.get(username, 0))
        return seen, marks

    @loop(hours=1)
    async def check_posts(self):
        """Periodically checks if new Instagram posts have been uploaded."""
        try:
            await self._check_all()
        except Exception as e:
            # An uncaught error would stop the loop for good.
            print(f"[Instagram Cog] Check failed: {type(e).__name__}: {e}")

    async def _check_all(self):
        channel = discord.utils.get(
            self.bot.get_all_channels(),
            guild__name=GUILD_NAME,
            name=CHANNEL_NAME,
        )

        if not channel:
            print(
                f"[Instagram Cog] Could not find channel '{CHANNEL_NAME}' in guild '{GUILD_NAME}'."
            )
            return

        seen, history_marks = await self._read_history(channel)
        loop_obj = asyncio.get_running_loop()

        for username in TARGET_USERS:
            # Never posted here before: only send what is published from now on.
            mark = max(self.marks.get(username, 0), history_marks.get(username.lower(), 0)) or self.started
            try:
                posts = await loop_obj.run_in_executor(
                    None, fetch_recent_posts_sync, username, SESSION_ID
                )
                for post in new_posts(posts, mark, seen)[:MAX_POSTS_PER_CHECK]:
                    try:
                        await self._send_post(channel, post)
                    except Exception:
                        HEALTH.delivery(False)
                        raise
                    HEALTH.delivery(True)
                    self.marks[username] = post["timestamp"].timestamp()
                    print(f"[Instagram Cog] Posted update for @{username} ({post['shortcode']})")
                    await asyncio.sleep(4)
            except Exception as e:
                print(f"[Instagram Cog] Error processing @{username}: {e}")

    async def _send_post(self, channel, post):
        try:
            await self._send_with_images(channel, post)
        except discord.HTTPException as e:
            if e.status not in (400, 413):
                raise
            # Refused, usually because the images are too big. Send the link instead.
            print(f"[Instagram Cog] Images refused for {post['shortcode']} ({e.status}); sending link only")
            await channel.send(embed=self._plain_embed(post))

    async def _send_with_images(self, channel, post):
        post_url = post["post_url"]
        # Prepare post details
        formatted_time = post["timestamp"].strftime("%Y-%m-%d %H:%M UTC")
        caption = post["caption"]
        if len(caption) > 1000:
            caption = caption[:997] + "..."

        images = post.get("images", [])
        total_slides = len(images)
        sent = False
        loop_obj = asyncio.get_running_loop()

        # Case 1: Carousel post (multiple images)
        if total_slides > 1:
            # Discord allows at most 10 embeds/files per individual message.
            # We chunk into batches of 10 so carousels of 10+ slides (up to Instagram's 20 limit) are completely sent.
            CHUNK_SIZE = 10
            for chunk_idx, i in enumerate(range(0, total_slides, CHUNK_SIZE)):
                chunk_images = images[i:i + CHUNK_SIZE]
                download_tasks = [
                    loop_obj.run_in_executor(None, _download_image_bytes, url)
                    for url in chunk_images
                ]
                downloaded_bytes = await asyncio.gather(*download_tasks)

                embeds = []
                files = []
                for sub_idx, img_data in enumerate(downloaded_bytes):
                    if not img_data:
                        continue
                    slide_num = i + sub_idx + 1
                    filename = f"slide_{slide_num}.jpg"
                    files.append(discord.File(io.BytesIO(img_data), filename=filename))

                    # Multiple embeds sharing the same URL form a Discord Gallery Grid
                    e = discord.Embed(url=post_url, color=0xDD2A7B)
                    e.set_image(url=f"attachment://{filename}")

                    # Main embed details on first slide of first chunk
                    if not embeds and not sent:
                        e.title = f"New Instagram post ({formatted_time})"
                        desc = caption if caption else "*(No caption)*"
                        e.description = f"{desc}\n\n[View all {total_slides} slides on Instagram ↗]({post_url})"
                        e.set_author(name=f"@{post['username']}", url=post["acc_url"])
                        e.set_footer(text=f"All {total_slides} slides attached • Click any image to view all slides")
                    elif not embeds:
                        e.title = f"Post continuation (Slides {i+1}–{min(i+CHUNK_SIZE, total_slides)})"
                        e.set_footer(text=f"Slides {i+1} to {min(i+CHUNK_SIZE, total_slides)} of {total_slides}")

                    embeds.append(e)

                if embeds:
                    await channel.send(embeds=embeds, files=files)
                    sent = True
                await asyncio.sleep(1)
            if not sent:
                await channel.send(embed=self._plain_embed(post))

        # Case 2: Single-image post
        else:
            embed = discord.Embed(
                title=f"New Instagram post ({formatted_time})",
                description=caption if caption else "*(No caption)*",
                url=post_url,
                color=0xDD2A7B,
            )
            embed.set_author(name=f"@{post['username']}", url=post["acc_url"])

            file_attachment = None
            if post.get("display_url"):
                img_data = await loop_obj.run_in_executor(
                    None, _download_image_bytes, post["display_url"]
                )
                if img_data:
                    file_attachment = discord.File(io.BytesIO(img_data), filename="post.jpg")
                    embed.set_image(url="attachment://post.jpg")
                else:
                    embed.set_image(url=post["display_url"])

            if file_attachment:
                await channel.send(embed=embed, file=file_attachment)
            else:
                await channel.send(embed=embed)

    @check_posts.before_loop
    async def before_check_posts(self):
        """Wait until the bot is completely logged in and connected."""
        await self.bot.wait_until_ready()


def send_post_via_webhook(webhook_url: str, post: dict):
    """Sends a single Instagram post as an embed (or gallery if carousel) to Discord via Webhook.
    Handles carousels of any size by chunking into batches of 10 if necessary (Discord's per-message limit).
    Raises DiscordError if nothing was delivered.
    """
    username = post["username"]
    post_url = post["post_url"]
    caption = post["caption"]
    formatted_time = post["timestamp"].strftime("%Y-%m-%d %H:%M UTC")

    images = post.get("images", [])
    if not images and post.get("display_url"):
        images = [post["display_url"]]

    total_slides = len(images)
    CHUNK_SIZE = 10

    display_names = {
        "gameofthrones": "Game of Thrones",
        "houseofthedragonhbo": "House of the Dragon",
        "aknightofthe7kingdomshbo": "A Knight of the Seven Kingdoms",
        "westerosies": "Westerosies",
        "westerosies_": "Westerosies",
    }
    display_name = display_names.get(username.lower(), f"@{username}")

    print(f"[Webhook] Packaging {total_slides} slide(s) for @{username}...")

    # Chunk slides into batches of 10 for Discord
    for chunk_idx, i in enumerate(range(0, max(1, total_slides), CHUNK_SIZE)):
        chunk_images = images[i:i + CHUNK_SIZE] if images else []
        files_payload = {}
        embeds_payload = []

        for sub_idx, img_url in enumerate(chunk_images):
            img_data = _download_image_bytes(img_url)
            if not img_data:
                print(f"  [Warning] Failed to download slide {i + sub_idx + 1}")
                continue

            slide_num = i + sub_idx + 1
            filename = f"slide_{slide_num}.jpg"
            files_payload[f"files[{sub_idx}]"] = (filename, img_data, "image/jpeg")

            embed = {
                "url": post_url,
                "image": {"url": f"attachment://{filename}"}
            }

            if not embeds_payload and chunk_idx == 0:
                embed["title"] = f"New Instagram post ({formatted_time})"
                caption_text = caption[:900] if caption else "*(No caption)*"
                if total_slides > 1:
                    embed["description"] = f"{caption_text}\n\n[View all {total_slides} slides on Instagram ↗]({post_url})"
                    embed["footer"] = {
                        "text": f"All {total_slides} slides attached • Click any image to view all slides"
                    }
                else:
                    embed["description"] = f"{caption_text}\n\n[View on Instagram ↗]({post_url})"

                embed["color"] = 14494331
                embed["author"] = {
                    "name": f"@{username}",
                    "url": post["acc_url"],
                }
            elif not embeds_payload:
                embed["title"] = f"Post continuation (Slides {i+1}–{min(i+CHUNK_SIZE, total_slides)})"
                embed["footer"] = {
                    "text": f"Slides {i+1} to {min(i+CHUNK_SIZE, total_slides)} of {total_slides}"
                }
                embed["color"] = 14494331

            embeds_payload.append(embed)

        plain_embed = {
            "title": f"New Instagram post ({formatted_time})",
            "url": post_url,
            "description": f"{caption[:900]}\n\n[View on Instagram ↗]({post_url})",
            "color": 14494331,
            "author": {"name": f"@{username}", "url": post["acc_url"]}
        }
        if chunk_idx > 0 and not embeds_payload:
            continue
        payload = {"embeds": embeds_payload or [plain_embed]}

        # If USE_WEBHOOK_PROFILE is disabled, override the sender name with the feed name.
        # avatar_url is never sent so Discord always displays the webhook custom profile picture.
        if not USE_WEBHOOK_PROFILE:
            payload["username"] = display_name

        try:
            if files_payload:
                files_payload["payload_json"] = (None, json.dumps(payload), "application/json")
                try:
                    discord_request("POST", webhook_url, files=files_payload)
                except DiscordError as e:
                    if chunk_idx > 0 or e.status not in (400, 413):
                        raise
                    # Refused, usually because the images are too big. Send the link instead.
                    print(f"[Webhook] Images refused for {post['shortcode']} ({e.status}); sending link only")
                    discord_request("POST", webhook_url, json={**payload, "embeds": [plain_embed]})
                    return
            else:
                discord_request("POST", webhook_url, json=payload)
        except DiscordError as e:
            if chunk_idx == 0:
                raise
            # The post is already in the channel; retrying it would duplicate the first slides.
            print(f"[Error] Later slides of {post['shortcode']} not delivered: {e}")
            return
        print(f"[Success] Delivered chunk {chunk_idx + 1} for @{username} to Discord webhook.")


def setup(bot):
    bot.add_cog(Instagram(bot))
