# iOS Shortcut: "Send Reel to Claude"

One-time setup, ~3 minutes. The Shortcut takes a reel from Instagram's share sheet and
POSTs its URL to your reel-relay server through the Cloudflare tunnel.

You'll need two values from your Mac (from `reel-relay/.env`):

- your public hostname, e.g. `reels.example.com` (the tunnel hostname from the main README)
- your `INGEST_SECRET`

## Build the Shortcut

1. Open **Shortcuts** on iPhone → **+** to create a new shortcut.
2. Tap the name at the top → rename to **Send Reel to Claude**.
3. Tap the **ⓘ** (info) button → enable **Show in Share Sheet**.
4. Tap **Receive Any input** (under "Share Sheet") and limit it to **URLs** and **Text**.
5. Add action **Get URLs from Input**, with input = **Shortcut Input**.
   (Instagram shares the reel as text containing the link; this pulls the URL out.)
6. Add action **Get Contents of URL** and configure it (tap the ▸ arrow):
   - **URL**: `https://reels.example.com/ingest`  ← your hostname
   - **Method**: `POST`
   - **Headers**: add one - Key `X-Ingest-Secret`, Value `<your INGEST_SECRET>`
   - **Request Body**: `JSON`, add one field - Key `url`, Type `Text`,
     Value = the **URLs** variable from step 5.
7. Add action **Get Dictionary Value**: Get **Value** for key `id` in **Contents of URL**.
8. Add action **Ask for Input**: type **Text**, prompt `Note for Claude? (optional)`.
   The reel is already sent at this point, so **Cancel** loses nothing.
9. Add a second **Get Contents of URL**:
   - **URL**: `https://reels.example.com/reels/` + the **Dictionary Value** variable + `/note`
   - **Method**: `POST`, same `X-Ingest-Secret` header as step 6
   - **Request Body**: `JSON`, one field - Key `note`, Type `Text`, Value = **Provided Input**.
   A blank note changes nothing, so this step needs no If.
10. Add action **Show Notification**: Title `Reel sent to Claude`.

### Optional: add a note later

A second Shortcut, **Note for Claude**, adds a line to the item you shared last.
Run it from the Action Button, a widget, or Siri.

1. **Ask for Input**: type **Text**, prompt `Note for your last share`.
2. **Get Contents of URL**: `https://reels.example.com/reels/latest/note`, `POST`, the
   `X-Ingest-Secret` header, JSON body `note` = **Provided Input**.
3. **Show Notification**: `Note saved`.

Notes stack: each one is added as a new line. Claude sees them at the top of the reel and
`search_saved` matches them. In Telegram, text you type next to the link becomes the note.

## Use it

1. In Instagram, open a reel → tap the **share arrow** → **Share to...** (or the ⋯ row)
   → **Send Reel to Claude**. (First time: scroll the share sheet and tap **Edit Actions...**
   / **More** to enable the shortcut.)
2. Wait ~15-60 seconds for download + transcription.
3. In any Claude app with the connector enabled, say: *"Check out the reel I just shared."*

## Fallback: clipboard variant

If some app won't hand the URL to the share sheet: **Copy Link** on the reel, then run a
variant of the shortcut where step 5's input is **Clipboard** instead of Shortcut Input
(add it to your Home Screen or an Action Button for one-tap use).

## Troubleshooting

- **Notification shows `{"detail":"missing or invalid X-Ingest-Secret header"}`** - the
  header name/value in step 6 doesn't match `INGEST_SECRET` in `.env`.
- **No response / timeout** - tunnel or server down on the Mac. Check
  `launchctl list | grep reelrelay` and `data/logs/`.
- **Reel stays `pending` then `failed`** - check `data/logs/server.err.log`; some reels
  require Instagram login (see `YTDLP_COOKIES_FROM_BROWSER` in the main README).

## Thoughts with no link

A **Thought for Claude** Shortcut saves an idea on its own, with no reel attached.
Put it on the Action Button for one press.

1. **Ask for Input**: type **Text**, prompt `Thought for Claude`. Dictation works here.
2. **Get Contents of URL**: `https://reels.example.com/thoughts`, `POST`, the
   `X-Ingest-Secret` header, JSON body `text` = **Provided Input**.
3. **Show Notification**: `Thought saved`.

In Claude, `list_recent_reels(kind="thought")` lists them and `search_saved` finds them.
In Telegram, any message with no link is saved as a thought.
