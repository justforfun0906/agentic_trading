"""Discord bot that relays messages to a raw Qwen model.

Talk to it by @mentioning it in a channel, in a DM, or with `!ask <question>`.
Commands: `!reset` clears this channel's history, `!model` shows the model in use.
"""
from __future__ import annotations

import logging
import os
from collections import defaultdict, deque
from pathlib import Path

import discord
from dotenv import load_dotenv

from qwen_client import QwenClient, QwenConfig

load_dotenv(Path(__file__).with_name(".env"))
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("qwen-bot")

DISCORD_LIMIT = 2000
HISTORY_TURNS = int(os.environ.get("BOT_HISTORY_TURNS", "10"))
# Comma-separated Discord user IDs allowed to use the bot; empty = everyone (burns your API credit).
ALLOWED_USERS = {int(x) for x in os.environ.get("ALLOWED_USER_IDS", "").split(",") if x.strip()}

intents = discord.Intents.default()
intents.message_content = True  # also enable "Message Content Intent" in the Developer Portal
client = discord.Client(intents=intents)
qwen = QwenClient(QwenConfig.from_env())
history: dict[int, deque] = defaultdict(lambda: deque(maxlen=HISTORY_TURNS * 2))


def split_message(text: str, limit: int = DISCORD_LIMIT) -> list[str]:
    """Split on line breaks where possible so each chunk fits Discord's 2000-char limit."""
    chunks, current = [], ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        if len(current) + len(line) > limit:
            chunks.append(current)
            current = ""
        current += line
    if current.strip():
        chunks.append(current)
    return chunks or ["（空白回覆）"]


@client.event
async def on_ready():
    log.info("Logged in as %s (id=%s), model=%s", client.user, client.user.id, qwen.cfg.model)


@client.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return

    content = message.content.strip()
    is_dm = isinstance(message.channel, discord.DMChannel)
    mentioned = client.user in message.mentions

    if content == "!reset":
        history.pop(message.channel.id, None)
        await message.reply("已清除本頻道的對話紀錄。")
        return
    if content == "!model":
        await message.reply(f"model: `{qwen.cfg.model}` @ `{qwen.cfg.base_url}`")
        return

    if content.startswith("!ask "):
        prompt = content[len("!ask "):]
    elif is_dm or mentioned:
        prompt = content.replace(client.user.mention, "").replace(f"<@!{client.user.id}>", "")
    else:
        return

    prompt = prompt.strip()
    if not prompt:
        return
    if ALLOWED_USERS and message.author.id not in ALLOWED_USERS:
        await message.reply("你沒有使用此機器人的權限。")
        return

    turns = history[message.channel.id]
    turns.append({"role": "user", "content": prompt})
    try:
        async with message.channel.typing():
            reply = await qwen.chat(list(turns))
    except Exception as e:  # surface API errors in Discord instead of failing silently
        turns.pop()
        log.exception("Qwen call failed")
        await message.reply(f"⚠️ Qwen 呼叫失敗：`{type(e).__name__}: {str(e)[:300]}`")
        return

    turns.append({"role": "assistant", "content": reply.text})
    log.info("user=%s in=%d out=%d", message.author.id, reply.input_tokens, reply.output_tokens)
    for i, chunk in enumerate(split_message(reply.text)):
        if i == 0:
            await message.reply(chunk)
        else:
            await message.channel.send(chunk)


def main():
    token = os.environ.get("DISCORD_TOKEN", "").strip()
    if not token:
        raise SystemExit("DISCORD_TOKEN is not set (see discord_bot/.env.example)")
    client.run(token, log_handler=None)


if __name__ == "__main__":
    main()
