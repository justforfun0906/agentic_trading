# discord_bot — the Concierge on Discord

Front end of the harness (see HARNESS.md §7). Questions go to the read-only Concierge agent. DataPacks and data
uploads go into the harness as **data**, and D-Plans and notifications come back. Nothing typed here reaches the
decision agents as an opinion.

## Setup

The bot uses the harness venv (`discord.py` is in the root `requirements.txt`):

```bash
uv pip install --python .venv-linux/bin/python -r requirements.txt
cp discord_bot/.env.example discord_bot/.env    # then fill in DISCORD_TOKEN, QWEN_API_KEY, ALLOWED_USER_IDS
```

Discord Developer Portal (https://discord.com/developers/applications):
1. New Application → **Bot** → Reset Token, and copy it into `DISCORD_TOKEN`.
2. On the same page, turn on **Message Content Intent**. Without it the bot sees empty messages.
3. OAuth2 → URL Generator: scope `bot`, with the permissions Send Messages, Read Message History, View Channels
   and Attach Files. Open the URL to invite the bot.
4. Put your own user ID in `ALLOWED_USER_IDS` (Settings → Advanced → Developer Mode, then right-click yourself →
   Copy User ID). **Uploads are refused while it is empty.**

## Run

```bash
.venv-linux/bin/python discord_bot/bot.py      # from the repo root
```

Then type `!here` in the channel where notifications should go.

| In Discord | What happens |
|---|---|
| `@bot <question>`, a DM, `!ask <question>` | The Concierge answers from the blackboard (runs, reports, theses, requests) |
| attach a DataPack `.json` | Validated (spec v4.3), saved to `data/datapacks/`, summarised |
| `!provide <id> [public]` + files or text | Answers an agent's data request; the agent is told the doc ids |
| `!upload [public] [2330 ...]` + files | Adds reports or data (PDF, DOCX, HTML, CSV, TXT, MD, JSON) to the doc store |
| `!status` / `!summary [run]` / `!requests` | System status / summary of a run / pending data requests |
| `!dplan [date]` / `!datapack` | Latest D-Plan file / latest DataPack summary |
| `!here` / `!reset` / `!help` | Set the notification channel / clear chat memory / help |

Uploads are **restricted** unless you add `public`. Agents then see the title and metadata, never the text, and the
text is not sent to the LLM API. Add `public` only when the material's terms allow it.

Every 60 s the bot posts to the `!here` channel:
- new data requests;
- a summary of each finished day0/daily run;
- new `out/dplan/D-Plan_*.json` files.

`test_qwen.py` + `qwen_client.py` remain as a raw API check: `.venv-linux/bin/python discord_bot/test_qwen.py "hi"`.
