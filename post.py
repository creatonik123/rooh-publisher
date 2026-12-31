#!/usr/bin/env python3
"""Publish scheduled Instagram Reels for @rooh.reflects via the Instagram Graph API.

Usage:
  python post.py --check   # token test only: prints the account username, posts nothing
  python post.py --post    # publish every item in schedule.json that is due and not yet in posted.json

Standard library only. The access token is read from env IG_TOKEN and is never printed.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

IG_USER_ID = "17841441167093697"
GRAPH = "https://graph.facebook.com/v23.0"
DEFAULT_PAGES_BASE = "https://creatonik123.github.io/rooh-publisher/"

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEDULE_FILE = os.path.join(HERE, "schedule.json")
POSTED_FILE = os.path.join(HERE, "posted.json")

POLL_INTERVAL_S = 15
POLL_MAX_S = 600  # about 10 minutes
WAIT_MAX_S = 5 * 3600  # GitHub drops many cron runs, so an early run waits for an item due this soon
RUN_BUDGET_S = 5 * 3600 + 20 * 60  # one run keeps posting/waiting this long (job timeout is 350 min)
MIN_GAP_S = 75 * 60  # late items are spread out, never posted back to back

TOKEN = os.environ.get("IG_TOKEN", "").strip()
PAGES_BASE = os.environ.get("PAGES_BASE", "").strip() or DEFAULT_PAGES_BASE
if not PAGES_BASE.endswith("/"):
    PAGES_BASE += "/"


class Fail(Exception):
    pass


def redact(text):
    text = str(text)
    if TOKEN:
        text = text.replace(TOKEN, "***")
        text = text.replace(urllib.parse.quote(TOKEN, safe=""), "***")
    return text


def log(msg):
    print(redact(msg), flush=True)


def graph(method, path, params=None):
    """Call the Graph API. Returns parsed JSON. Raises Fail with a redacted message on error."""
    params = dict(params or {})
    params["access_token"] = TOKEN
    data = urllib.parse.urlencode(params).encode()
    url = f"{GRAPH}/{path}"
    if method == "GET":
        req = urllib.request.Request(url + "?" + data.decode(), method="GET")
    else:
        req = urllib.request.Request(url, data=data, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        raise Fail(f"{method} /{path} -> HTTP {e.code}: {redact(body)}") from None
    except urllib.error.URLError as e:
        raise Fail(f"{method} /{path} -> network error: {redact(e.reason)}") from None
    try:
        return json.loads(body)
    except ValueError:
        raise Fail(f"{method} /{path} -> non-JSON response: {redact(body[:500])}") from None


def head_ok(url):
    req = urllib.request.Request(url, method="HEAD")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except urllib.error.URLError as e:
        return None, str(e.reason)


def load_json(path, default):
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_posted(posted):
    with open(POSTED_FILE, "w", encoding="utf-8") as f:
        json.dump(posted, f, indent=2, ensure_ascii=False)
        f.write("\n")


def check():
    info = graph("GET", IG_USER_ID, {"fields": "username"})
    log(f"Token OK. Account username: {info.get('username')}")


def already_on_instagram(caption):
    """Guard against double posting (e.g. if a previous run published but could not record it)."""
    res = graph("GET", f"{IG_USER_ID}/media", {"fields": "id,caption,permalink,timestamp", "limit": "25"})
    for m in res.get("data", []):
        if (m.get("caption") or "").strip() == caption.strip():
            return m
    return None


def publish(item):
    item_id = item["id"]
    video_url = PAGES_BASE + item["video"]
    cover_url = PAGES_BASE + item["cover"] if item.get("cover") else None

    checks = [(video_url, "video/mp4")] + ([(cover_url, "image/jpeg")] if cover_url else [])
    for u, want in checks:
        status, ctype = head_ok(u)
        if status != 200 or want not in ctype:
            raise Fail(f"[{item_id}] media not reachable as {want}: {u} (status {status}, type {ctype})")

    params = {
        "media_type": "REELS",
        "video_url": video_url,
        "caption": item["caption"],
        "share_to_feed": "true",
    }
    if cover_url:
        params["cover_url"] = cover_url
    elif item.get("thumb_offset"):
        params["thumb_offset"] = str(item["thumb_offset"])  # cover = this moment (ms): the finished page
    if item.get("ai_label"):
        # AI info label, self-disclosed at publish time (Instagram Platform changelog, June 22, 2026).
        params["is_ai_generated"] = "true"

    log(f"[{item_id}] creating container (is_ai_generated={params.get('is_ai_generated', 'not sent')})")
    try:
        created = graph("POST", f"{IG_USER_ID}/media", params)
    except Fail as e:
        if "is_ai_generated" in str(e):
            raise Fail(f"[{item_id}] API rejected the AI label parameter. NOT posting unlabeled. {e}") from None
        if "thumb_offset" not in params:
            raise
        log(f"[{item_id}] retrying without thumb_offset: {e}")
        params.pop("thumb_offset")
        created = graph("POST", f"{IG_USER_ID}/media", params)
    log(f"[{item_id}] container response: {json.dumps(created)}")
    container = created.get("id")
    if not container:
        raise Fail(f"[{item_id}] no container id returned")

    waited = 0
    while True:
        st = graph("GET", container, {"fields": "status_code,status"})
        code = st.get("status_code")
        log(f"[{item_id}] container status: {code}")
        if code == "FINISHED":
            break
        if code in ("ERROR", "EXPIRED"):
            raise Fail(f"[{item_id}] container failed: {json.dumps(st)}")
        if waited >= POLL_MAX_S:
            raise Fail(f"[{item_id}] container not ready after {POLL_MAX_S}s (last: {code})")
        time.sleep(POLL_INTERVAL_S)
        waited += POLL_INTERVAL_S

    pub = graph("POST", f"{IG_USER_ID}/media_publish", {"creation_id": container})
    log(f"[{item_id}] publish response: {json.dumps(pub)}")
    media_id = pub.get("id")
    if not media_id:
        raise Fail(f"[{item_id}] publish returned no media id")

    info = graph("GET", media_id, {"fields": "permalink,is_ai_generated"})
    log(f"[{item_id}] published: {json.dumps(info)}")
    return media_id, info.get("permalink"), info.get("is_ai_generated")


def publish_story(item):
    """Story that goes with a post. Never raises: a story problem must not affect the post."""
    try:
        url = PAGES_BASE + item["story"]
        status, ctype = head_ok(url)
        if status != 200 or "video/mp4" not in ctype:
            raise Fail(f"story media not reachable (status {status})")
        cid = graph("POST", f"{IG_USER_ID}/media", {"media_type": "STORIES", "video_url": url})["id"]
        for _ in range(20):
            code = graph("GET", cid, {"fields": "status_code"}).get("status_code")
            if code == "FINISHED":
                break
            if code in ("ERROR", "EXPIRED"):
                raise Fail(f"story container {code}")
            time.sleep(POLL_INTERVAL_S)
        else:
            raise Fail("story container not ready in time")
        sid = graph("POST", f"{IG_USER_ID}/media_publish", {"creation_id": cid}).get("id")
        log(f"[{item['id']}] story published: {sid}")
        return sid
    except Exception as e:
        log(f"STORY PROBLEM [{item['id']}] (post is fine): {type(e).__name__}: {e}")
        return None


def post():
    """Post due items one at a time. Late items are spaced MIN_GAP_S apart.
    The run keeps going (sleeping) for up to RUN_BUDGET_S so skipped cron runs do not delay posts."""
    schedule = load_json(SCHEDULE_FILE, [])
    posted = load_json(POSTED_FILE, [])
    started = time.time()
    last_post = None
    errors = 0
    while True:
        done = {p["id"] for p in posted}
        pending = sorted((i for i in schedule if i["id"] not in done), key=lambda i: i["publish_at"])
        if not pending:
            log(f"Nothing left to post ({len(done)} posted, {len(schedule)} scheduled).")
            break
        item = pending[0]
        due = datetime.fromisoformat(item["publish_at"]).timestamp()
        go = max(due, (last_post + MIN_GAP_S) if last_post else 0)
        wait = go - time.time()
        if wait > 0:
            left = RUN_BUDGET_S - (time.time() - started)
            if wait > min(WAIT_MAX_S, left):
                log(f"Next item {item['id']} at {item['publish_at']}; not waiting {int(wait)}s in this run.")
                break
            log(f"Waiting {int(wait)}s for {item['id']} ({item['publish_at']}).")
            time.sleep(wait + 1)
        try:
            existing = already_on_instagram(item["caption"])
            if existing:
                log(f"[{item['id']}] already on Instagram ({existing.get('permalink')}); recording, not reposting.")
                posted.append({"id": item["id"], "media_id": existing.get("id"),
                               "permalink": existing.get("permalink"),
                               "time": datetime.now(timezone.utc).isoformat(), "note": "found existing"})
                save_posted(posted)
                continue
            media_id, permalink, ai_flag = publish(item)
            last_post = time.time()
            posted.append({"id": item["id"], "media_id": media_id, "permalink": permalink,
                           "time": datetime.now(timezone.utc).isoformat()})
            save_posted(posted)
            if item.get("story"):
                posted[-1]["story_id"] = publish_story(item)
                save_posted(posted)
            if item.get("ai_label") and ai_flag is not True:
                log(f"ERROR [{item['id']}] posted but is_ai_generated reads back as {ai_flag!r}. "
                    f"Add the AI label by hand in the Instagram app: {permalink}")
                errors += 1
        except Fail as e:
            log(f"ERROR {e}")
            errors += 1
            break  # stop on first failure; next run retries
    return 1 if errors else 0


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "--post"
    if mode not in ("--check", "--post", "--insights"):
        log("usage: python post.py [--check|--post|--insights]")
        return 2
    if not TOKEN:
        log("ERROR: env IG_TOKEN is not set.")
        return 2
    try:
        if mode == "--check":
            check()
            return 0
        if mode == "--insights":
            insights()
            return 0
        return post()
    except Fail as e:
        log(f"ERROR {e}")
        return 1
    except Exception as e:  # never leak the token in a traceback
        log(f"ERROR unexpected {type(e).__name__}: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
