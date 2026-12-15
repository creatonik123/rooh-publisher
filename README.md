# rooh-publisher

Auto-posts scheduled Reels to Instagram @rooh.reflects using the Instagram Graph API.

- `media/` holds the videos and covers. GitHub Pages serves them so Instagram can fetch them.
- `schedule.json` lists what to post and when.
- `post.py` posts every item whose `publish_at` time has passed and is not yet in `posted.json`, with the AI info label (`is_ai_generated=true`) when `ai_label` is true.
- `.github/workflows/post.yml` is set to run every 15 minutes (GitHub skips many of these, so a run waits for any item due within 5 hours) and commits `posted.json` after a post.

The token lives only in the repo secret `IG_TOKEN`.

## Add a new item

1. Put the video (H.264 + AAC, 9:16, under 100 MB) in `media/` as `rN.mp4` and the cover as `rN.jpg`.
2. Add an entry to `schedule.json`:

```json
{
  "id": "rN",
  "video": "media/rN.mp4",
  "cover": "media/rN.jpg",
  "caption": "caption text",
  "publish_at": "2026-12-31T19:30:00+05:30",
  "ai_label": true
}
```

3. Commit and push. Wait for Pages to update before the publish time.

## Test the token

Actions tab, workflow "post", Run workflow, mode `check`. It prints the username and posts nothing.
