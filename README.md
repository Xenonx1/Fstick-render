# FSticker – private animated sticker bot

Turns GIFs and videos into animated Telegram stickers, with 18 shapes (fill or transparent)
and a manual crop-area picker. Single-owner bot.

## Deploy on Render

1. Push this folder to a GitHub repository (or use *New + > Blueprint* with the repo).
2. In Render choose **New + > Blueprint**, select the repo. `render.yaml` creates a Docker web service.
3. Fill in the three secret variables when asked:
   - `BOT_TOKEN` – token from @BotFather
   - `OWNER_ID` – your numeric Telegram user ID (from @userinfobot)
   - `DATABASE_URL` – a PostgreSQL URL. On Render use your database's **Internal Database URL**
     (same region as the service). Anywhere else, use a normal `postgresql://user:pass@host:5432/db?sslmode=require`.
4. Deploy. Render sets `RENDER_EXTERNAL_URL` itself, so the bot switches to webhook mode on its own.
   The logs should show `webhook configured` and `Bot profile synced`.

Notes
- Free web services sleep after ~15 minutes without traffic; the first message after a sleep can take
  up to a minute while the service wakes.
- Only run one copy of the bot per token. Stop the local Docker copy before deploying (or use a second bot).
- After the first successful deploy you can add `SYNC_PROFILE=0` to skip re-checking the bot name,
  description and command list on every start.

## Optional environment variables

| Variable | Default | Purpose |
|---|---|---|
| `BOT_NAME` | FSticker | Bot display name |
| `BOT_DESCRIPTION` / `BOT_SHORT_DESCRIPTION` | built in | Texts shown on the bot's profile |
| `BOT_MENU` | 1 (render.yaml sets 0) | 0 removes the command list and Menu button |
| `SYNC_PROFILE` | 1 | 0 = never touch name/description/commands |

## Run locally with Docker

Copy `.env.example` to `.env`, fill in `BOT_TOKEN` and `OWNER_ID`, then `docker compose up -d --build`.
Without `RENDER_EXTERNAL_URL` the bot uses long-polling, so no public address is needed.

## Crop captions

Send a GIF/video with a caption: `crop`, `crop heart`, `crop hexagon fit`, `crop heart now`,
`crop circle right top zoom2`. See `/help` in the bot.
