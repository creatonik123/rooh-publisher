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
    cover_url = PAGES_BASE + item["cover"]

    for u, want in ((video_url, "video/mp4"), (cover_url, "image/jpeg")):
        status, ctype = head_ok(u)
        if status != 200 or want not in ctype:
            raise Fail(f"[{item_id}] media not reachable as {want}: {u} (status {status}, type {ctype})")

    params = {
        "media_type": "REELS",
        "video_url": video_url,
        "cover_url": cover_url,
        "caption": item["caption"],
        "share_to_feed": "true",
    }
    if item.get("ai_label"):
        # AI info label, self-disclosed at publish time (Instagram Platform changelog, June 22, 2026).
        params["is_ai_generated"] = "true"

    log(f"[{item_id}] creating container (is_ai_generated={params.get('is_ai_generated', 'not sent')})")
    try:
        created = graph("POST", f"{IG_USER_ID}/media", params)
    except Fail as e:
        if "is_ai_generated" in str(e):
            raise Fail(f"[{item_id}] API rejected the AI label parameter. NOT posting unlabeled. {e}") from None
        raise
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


def wait_for_next(schedule, done, now):
    """If nothing is due yet but an item is due within WAIT_MAX_S, sleep until it is due."""
    times = [datetime.fromisoformat(i["publish_at"]) for i in schedule if i["id"] not in done]
    if not times:
        return
    wait = (min(times) - now).total_seconds()
    if 0 < wait <= WAIT_MAX_S:
        log(f"Next item is due in {int(wait)}s; waiting.")
        time.sleep(wait + 1)


def insights():
    """Read-only: print basic numbers and insights for recent media. Posts nothing."""
    res = graph("GET", f"{IG_USER_ID}/media",
                {"fields": "id,permalink,timestamp,like_count,comments_count,caption", "limit": "50"})
    metrics = "reach,views,saved,shares,likes,comments,total_interactions,ig_reels_avg_watch_time,ig_reels_video_view_total_time"
    for m in res.get("data", []):
        row = {"id": m.get("id"), "time": m.get("timestamp"), "permalink": m.get("permalink"),
               "likes": m.get("like_count"), "comments": m.get("comments_count"),
               "caption": (m.get("caption") or "")[:60]}
        try:
            ins = graph("GET", f"{m['id']}/insights", {"metric": metrics})
            for d in ins.get("data", []):
                vals = d.get("values") or [{}]
                row[d.get("name")] = vals[0].get("value")
        except Fail as e:
            row["insights_error"] = str(e)[:300]
        log("INSIGHT " + json.dumps(row, ensure_ascii=False))


def post():
    schedule = load_json(SCHEDULE_FILE, [])
    posted = load_json(POSTED_FILE, [])
    done = {p["id"] for p in posted}
    wait_for_next(schedule, done, datetime.now(timezone.utc))
    now = datetime.now(timezone.utc)

    due = [i for i in schedule if i["id"] not in done and datetime.fromisoformat(i["publish_at"]) <= now]
    if not due:
        log(f"Nothing due at {now.isoformat()} ({len(done)} already posted, {len(schedule)} scheduled).")
        return 0

    errors = 0
    for item in sorted(due, key=lambda i: i["publish_at"]):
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
            posted.append({"id": item["id"], "media_id": media_id, "permalink": permalink,
                           "time": datetime.now(timezone.utc).isoformat()})
            save_posted(posted)
            if item.get("ai_label") and ai_flag is not True:
                log(f"ERROR [{item['id']}] posted but is_ai_generated reads back as {ai_flag!r}. "
                    f"Add the AI label by hand in the Instagram app: {permalink}")
                errors += 1
        except Fail as e:
            log(f"ERROR {e}")
            errors += 1
            break  # stop on first failure; next scheduled run retries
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
