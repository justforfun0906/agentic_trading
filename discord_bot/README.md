# discord_bot — raw Qwen ↔ Discord

A standalone prototype: Discord messages go to Qwen and the replies come back. It doesn't use the trading pipeline
yet. Later it will carry DataPack in / D-Plan out (this replaces the Telegram bot in PLAN.md §5b).

## Setup

```bash
cd discord_bot
uv venv .venv && uv pip install --python .venv/bin/python -r requirements.txt
cp .env.example .env    # then fill in DISCORD_TOKEN and QWEN_API_KEY
```

Discord Developer Portal (https://discord.com/developers/applications):
1. New Application → **Bot** → Reset Token, and copy it into `DISCORD_TOKEN`.
2. On the same page, turn on **Message Content Intent**. Without it the bot sees empty messages.
3. OAuth2 → URL Generator: scope `bot`, with the permissions Send Messages, Read Message History and View
   Channels. Open the URL to invite the bot to your server.
4. Optional: put your own user ID in `ALLOWED_USER_IDS` (Settings → Advanced → Developer Mode, then right-click
   yourself → Copy User ID).

## Run

```bash
.venv/bin/python test_qwen.py "台積電是做什麼的？"   # check Qwen alone first
.venv/bin/python bot.py                               # then start the bot
```

In Discord:
- `@bot <question>`, a DM, or `!ask <question>` asks Qwen.
- `!reset` clears this channel's history.
- `!model` shows the model and endpoint in use.
