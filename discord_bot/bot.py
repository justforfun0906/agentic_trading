"""Discord front end of the harness: the Concierge agent plus DataPack in / D-Plan out.

Run from the repo root with the harness venv:  .venv-linux/bin/python discord_bot/bot.py

- `@bot <question>`, a DM or `!ask <question>`: the Concierge answers from the blackboard (read-only).
- Attach a DataPack JSON (any message): validated, saved to data/datapacks/, summarised.
- `!provide <id[,id...]> [public]` + files or text: returns Bloomberg's answer to agents' data requests (each
  request is an English prompt for Bloomberg's built-in AI agent; stored as data in the doc store).
- `!upload [public] [tickers...] [note]` + files (or files in a DM / with @bot): broker reports, transcripts,
  estimate sheets. Classified locally (type, broker, date, tickers, rating, target price, estimates) and filed.
- `!docs [code|type]`, `!retag <doc_id> ...`: browse the archive and correct a classification.
- `!status`, `!summary [run_id]`, `!requests`, `!dplan [date]`, `!strategy`, `!datapack`, `!here`, `!reset`, `!help`.
- Background: posts new Bloomberg prompts, finished day0/daily summaries and new D-Plan files to the `!here` channel.

Humans supply data only. Nothing said to the bot reaches the decision agents as an opinion.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import sys
from collections import defaultdict, deque
from pathlib import Path

import discord

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from harness import bloomberg, concierge, dashboard, datapack, ops  # noqa: E402  (loads .env and discord_bot/.env)
from harness.agent import Harness  # noqa: E402
from harness.data import docs  # noqa: E402
from harness.config import universe  # noqa: E402
from harness.data.classify import TYPES  # noqa: E402
from harness.data.ingest import ingest_file  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("concierge-bot")

DISCORD_LIMIT = 2000
HISTORY_TURNS = int(os.environ.get("BOT_HISTORY_TURNS", "5"))
POLL_S = int(os.environ.get("BOT_POLL_SECONDS", "60"))
# Comma-separated Discord user IDs. Empty = anyone may ask questions, but nobody may upload data.
ALLOWED_USERS = {int(x) for x in re.findall(r"\d+", os.environ.get("ALLOWED_USER_IDS", ""))}  # comma or space separated
STATE_FILE = ROOT / "data" / "discord_state.json"
UPLOAD_DIR = ROOT / "data" / "uploads"
REPORT_SUFFIXES = {".pdf", ".docx", ".pptx", ".html", ".htm"}
DOC_SUFFIXES = REPORT_SUFFIXES | {".xlsx", ".xlsm", ".csv", ".txt", ".md"}
RATING_ZH = {"buy": "買進", "outperform": "優於大盤", "neutral": "中立", "underperform": "劣於大盤", "sell": "賣出"}

HELP = """**Agent 基金經理人 · 管家**
- `@我 <問題>`、私訊或 `!ask <問題>`：查詢團隊今天的工作（唯讀，不提供投資意見）
- 直接附上 **DataPack JSON**（也可搭配 `!provide` / `!upload`）：驗證並存檔
- `!requests`：把待補資料整理成要貼給 **Bloomberg 內建 AI Agent** 的英文 prompt
- `!provide <編號[,編號...]> [public]` + Bloomberg 的回答（貼文字或附檔）：回覆一個或多個請求　`!dismiss <編號> [原因]` 拿不到就關閉
- `!upload [public] [代號...] [備註]` + 附檔：主動提供券商報告、逐字稿、預估 Excel（私訊或 @我 附檔也可以）
  自動判斷類型、券商、日期、標的、評等、目標價、預估數字並歸檔
  （預設 restricted：全文不送進 LLM，Agent 只看到上述欄位；確認授權後才加 `public`）
- `!docs [代號|report|transcript|estimates]` 查看已歸檔資料　`!retag <doc編號> [類型] [代號...] [public|restricted]` 修正分類
- `!ops` 排程狀態（下一個交易日、繳交時段、Run A/B 結果）　`!run a|b|director|fetch` 立即執行
- `!status` 系統狀態　`!summary [run]` 流程摘要
- `!dashboard` 投資組合儀表板（持股權重、部位配置、淨值 vs 加權指數、規則檢查）
- `!dplan [日期]` 取得 D-Plan　`!strategy` 策略說明文件 PDF　`!datapack` 最新 DataPack　`!bloomberg` / `!cmoney` 資料範本　`!here` 設為通知頻道　`!reset` 清除對話"""


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state: dict):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2))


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


async def send(target, text: str, reply_to: discord.Message | None = None, file: discord.File | None = None):
    chunks = split_message(text)
    for i, chunk in enumerate(chunks):
        kw = {"file": file} if file and i == len(chunks) - 1 else {}
        if i == 0 and reply_to is not None:
            await reply_to.reply(chunk, **kw)
        else:
            await target.send(chunk, **kw)


PRELIM_START = "2026-10-26"   # first contest trade date; earlier D-Plans are dry runs


def dplan_note(name: str) -> str:
    m = re.search(r"_(\d{4}-\d{2}-\d{2})\.json$", name)
    if m and m.group(1) < PRELIM_START:
        return (f"（交易日 {m.group(1)} 在初賽首日 {PRELIM_START} 之前：後台測試期，不計成績；"
                "可上傳練習，流程與正式相同）")
    return "（請在 T-1 19:30 ~ T 08:55 上傳後台並按「送出」）"


def prompt_messages(reqs: list[dict]) -> list[tuple[str, str]]:
    """Requests → [(label, prompt)]: as few English prompts for Bloomberg's AI agent as the requests allow."""
    out = []
    for p in bloomberg.agent_prompts(reqs):
        ids = ",".join(map(str, p["ids"]))
        out.append((f"請求 {ids}：貼給 Bloomberg AI Agent，回覆用 `!provide {ids} public` 貼上它的回答", p["text"]))
    return out


async def send_prompts(target, reqs: list[dict], head: str, reply_to: discord.Message | None = None):
    """One message per prompt, in a code block so it copies cleanly; very long prompts go as a .txt file."""
    import io
    await send(target, head, reply_to)
    for label, text in prompt_messages(reqs):
        if len(text) + len(label) + 10 <= DISCORD_LIMIT:
            await target.send(f"{label}\n```\n{text}\n```")
        else:
            await target.send(label, file=discord.File(io.BytesIO(text.encode()), filename="bloomberg_prompt.txt"))


class ConciergeBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True  # also enable "Message Content Intent" in the Developer Portal
        super().__init__(intents=intents)
        self.h = Harness()
        self.state = load_state()
        self.history: dict[int, deque] = defaultdict(lambda: deque(maxlen=HISTORY_TURNS))
        self.busy = asyncio.Lock()   # one LLM-backed request at a time keeps API use predictable
        if "last_run_id" not in self.state:   # first start: don't announce old runs
            r = concierge.latest_workflow_run(self.h)
            self.state["last_run_id"] = r["id"] if r else 0
            self.state["dplans"] = [p.name for p in concierge.dplan_files()]
        self.state.setdefault("strategy_pdfs", [])
        if "last_notice_id" not in self.state:
            r = self.h.bb._all("SELECT COALESCE(MAX(id), 0) AS m FROM artifacts WHERE kind='notice'")
            self.state["last_notice_id"] = r[0]["m"]
        self.state.setdefault("dplan_sha", {})
        save_state(self.state)

    async def setup_hook(self):
        self.loop.create_task(self.watch())

    async def on_ready(self):
        log.info("Logged in as %s (id=%s); notify channel=%s; allowed users=%s", self.user, self.user.id,
                 self.state.get("channel_id"), sorted(ALLOWED_USERS) or "anyone (uploads disabled)")

    # --- background notifications ---------------------------------------------------------------------
    async def watch(self):
        await self.wait_until_ready()
        while not self.is_closed():
            try:
                await self.notify_once()
            except Exception:
                log.exception("notification pass failed")
            await asyncio.sleep(POLL_S)

    async def notify_once(self):
        ch_id = self.state.get("channel_id")
        ch = self.get_channel(ch_id) if ch_id else None
        if ch is None:
            return
        new = [r for r in concierge.pending_requests(self.h) if r["status"] == "open"]
        if new:
            # one message per pass: a Bull/Bear fan-out can raise several at once
            tags = " ".join(f"<@{u}>" for u in sorted(ALLOWED_USERS))
            head = (f"{tags}\n📥 **Agent 需要 Bloomberg 資料（{len(new)} 件）**：把下面的 prompt 貼給 Bloomberg 內建 AI "
                    "Agent，再用 `!provide <編號> public` 把它的回答貼回來。")
            await send_prompts(ch, new, head)
            for r in new:
                self.h.bb.set_human_request(r["id"], "notified")
        done = self.h.bb._all("SELECT id FROM runs WHERE kind IN ('day0','daily') AND status NOT IN ('running', 'cancelled') AND id > ? "
                              "ORDER BY id", (self.state["last_run_id"],))
        for r in done:
            async with self.busy:
                text = await concierge.summarize_run(self.h, r["id"])
            await send(ch, f"📊 **流程 #{r['id']} 完成**\n{text}")
            self.state["last_run_id"] = r["id"]
            save_state(self.state)
        for r in self.h.bb._all("SELECT id, content FROM artifacts WHERE kind='notice' AND id > ? ORDER BY id",
                                (self.state["last_notice_id"],)):
            n = json.loads(r["content"])
            tags = " ".join(f"<@{u}>" for u in sorted(ALLOWED_USERS)) if n.get("mention") else ""
            await send(ch, (tags + "\n" if tags else "") + n["text"])
            self.state["last_notice_id"] = r["id"]
            save_state(self.state)
        for p in concierge.dplan_files():
            sha = hashlib.sha256(p.read_bytes()).hexdigest()[:12]
            seen = self.state["dplan_sha"].get(p.name)
            if seen is None and p.name in self.state.setdefault("dplans", []):
                self.state["dplan_sha"][p.name] = sha      # announced before versions were tracked
                save_state(self.state)
                continue
            if seen != sha:
                label = "新的 D-Plan" if seen is None else "D-Plan 新版本"
                await send(ch, f"📄 {label}：`{p.name}`{dplan_note(p.name)}", file=discord.File(p))
                self.state["dplan_sha"][p.name] = sha
                self.state["dplans"].append(p.name)
                save_state(self.state)
        for p in concierge.strategy_files():
            if p.name not in self.state["strategy_pdfs"]:
                await send(ch, f"📑 新的 ETF 投資策略說明文件：`{p.name}`（請到後台「文件繳交」上傳）",
                           file=discord.File(p))
                self.state["strategy_pdfs"].append(p.name)
                save_state(self.state)

    # --- messages -------------------------------------------------------------------------------------
    async def on_message(self, message: discord.Message):
        if message.author.bot:
            return
        content = message.content.strip()
        is_dm = isinstance(message.channel, discord.DMChannel)
        mentioned = self.user in message.mentions
        cmd, _, rest = content.partition(" ")
        cmd = cmd.lower()

        json_atts = [a for a in message.attachments if a.filename.lower().endswith(".json")]
        is_datapack = bool(json_atts) and cmd not in ("!provide", "!upload")
        doc_atts = [a for a in message.attachments if Path(a.filename).suffix.lower() in DOC_SUFFIXES]
        bare_upload = bool(doc_atts) and not is_datapack and not cmd.startswith("!") and (is_dm or mentioned)
        if not is_datapack and not cmd.startswith("!") and not (is_dm or mentioned):
            return
        if ALLOWED_USERS and message.author.id not in ALLOWED_USERS:
            await message.reply("你沒有使用此機器人的權限。")
            return

        try:
            if is_datapack:
                if await self.check_uploader(message):
                    for a in json_atts:
                        await self.handle_datapack(message, a)
            elif bare_upload:
                await self.handle_upload(message, re.sub(rf"<@!?{self.user.id}>", "", content))
            elif cmd == "!help":
                await send(message.channel, HELP, message)
            elif cmd == "!reset":
                self.history.pop(message.channel.id, None)
                await message.reply("已清除本頻道的對話紀錄。")
            elif cmd == "!here":
                self.state["channel_id"] = message.channel.id
                save_state(self.state)
                await message.reply("之後的通知（補充資料請求、流程摘要、D-Plan）都會發在這裡。")
            elif cmd == "!status":
                await send(message.channel, concierge.status_text(self.h), message)
            elif cmd == "!requests":
                reqs = concierge.pending_requests(self.h)
                if reqs:
                    await send_prompts(message.channel, reqs, f"📥 待補資料 {len(reqs)} 件，整理成下面的 Bloomberg AI "
                                       "Agent prompt：", message)
                else:
                    await message.reply("目前沒有待補資料。")
            elif cmd == "!summary":
                await self.handle_summary(message, rest.strip())
            elif cmd == "!dplan":
                await self.handle_dplan(message, rest.strip())
            elif cmd == "!dashboard":
                await self.handle_dashboard(message)
            elif cmd == "!strategy":
                files = concierge.strategy_files()
                if files:
                    await message.reply(f"`{files[-1].name}`（請到後台「文件繳交」上傳）", file=discord.File(files[-1]))
                else:
                    await message.reply("還沒有 ETF 投資策略說明文件。")
            elif cmd == "!cmoney":
                from harness import cmoney
                p = await asyncio.to_thread(cmoney.build_template)
                await message.reply("CMoney 法人預估範本：照「說明」工作表整理後，用 `!upload` 傳回（檔名 cmoney_ 開頭）。"
                                    "格式差太多就直接傳原始匯出檔，檔名用 cmoney_raw_ 開頭。", file=discord.File(p))
            elif cmd == "!bloomberg":
                from harness import bloomberg
                p = await asyncio.to_thread(bloomberg.build_template)
                await message.reply("Bloomberg 範本：用裝了 Bloomberg 外掛的 Excel 打開，照「說明」工作表操作，"
                                    "完成後用 `!upload` 傳回來。", file=discord.File(p))
            elif cmd == "!datapack":
                dp = datapack.latest()
                await send(message.channel, concierge.datapack_text(dp, *datapack.validate(dp), "saved") if dp
                           else "尚未上傳 DataPack。", message)
            elif cmd == "!dismiss":
                await self.handle_dismiss(message, rest)
            elif cmd == "!ops":
                await send(message.channel, await asyncio.to_thread(ops.status_text), message)
            elif cmd == "!run":
                await self.handle_run(message, rest.strip().lower())
            elif cmd == "!docs":
                await send(message.channel, docs_text(rest.strip()), message)
            elif cmd == "!retag":
                await self.handle_retag(message, rest)
            elif cmd == "!provide":
                await self.handle_provide(message, rest)
            elif cmd == "!upload":
                await self.handle_upload(message, rest)
            elif cmd == "!ask" or is_dm or mentioned:
                q = rest if cmd == "!ask" else re.sub(rf"<@!?{self.user.id}>", "", content)
                await self.handle_question(message, q.strip())
            else:
                await message.reply("不認得這個指令，`!help` 查看可用指令。")
        except Exception as e:  # surface errors in Discord instead of failing silently
            log.exception("command failed: %s", content[:80])
            await message.reply(f"⚠️ 執行失敗：`{type(e).__name__}: {str(e)[:300]}`")

    async def check_uploader(self, message: discord.Message) -> bool:
        if not ALLOWED_USERS:
            await message.reply("上傳資料前，請先在 discord_bot/.env 設定 `ALLOWED_USER_IDS`（避免他人注入資料）。")
            return False
        if message.author.id not in ALLOWED_USERS:
            await message.reply("你沒有上傳資料的權限。")
            return False
        return True

    async def handle_question(self, message: discord.Message, q: str):
        if not q:
            await send(message.channel, HELP, message)
            return
        turns = self.history[message.channel.id]
        async with self.busy, message.channel.typing():
            answer = await concierge.ask(self.h, q, list(turns))
        turns.append({"user": q, "concierge": answer[:800]})
        await send(message.channel, answer, message)

    async def handle_summary(self, message: discord.Message, arg: str):
        if arg:
            run_id = int(arg.lstrip("#"))
        else:
            r = concierge.latest_workflow_run(self.h)
            if r is None:
                await message.reply("還沒有任何 day0/daily 流程紀錄。")
                return
            run_id = r["id"]
        async with self.busy, message.channel.typing():
            text = await concierge.summarize_run(self.h, run_id)
        await send(message.channel, f"📊 **流程 #{run_id}**\n{text}", message)

    async def handle_dplan(self, message: discord.Message, date: str):
        files = [p for p in concierge.dplan_files() if not date or date in p.name]
        if not files:
            await message.reply("還沒有 D-Plan 檔案" + (f"（{date}）" if date else "") + "。")
            return
        await message.reply(f"`{files[-1].name}`{dplan_note(files[-1].name)}", file=discord.File(files[-1]))

    async def handle_dashboard(self, message: discord.Message):
        async with message.channel.typing():
            try:
                s, png = await asyncio.to_thread(dashboard.build)
            except Exception as e:   # e.g. the market DB is locked by a running fetch
                log.exception("dashboard failed")
                await message.reply(f"❌ 儀表板產生失敗：{e}（若正在抓資料，稍後再試）")
                return
        await message.reply(dashboard.text(s), file=discord.File(png))

    async def handle_datapack(self, message: discord.Message, att: discord.Attachment):
        try:
            dp = json.loads(await att.read())
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            await message.reply(f"❌ `{att.filename}` 不是有效的 JSON：{e}")
            return
        errors, warnings = datapack.validate(dp)
        saved = None
        if not errors:
            p = datapack.save(dp)
            self.h.bb.put_artifact(None, "operator", "datapack", dp["trade_date"],
                                   {"file": str(p), "summary": datapack.summary(dp),
                                    "warnings": warnings})
            saved = p.name
        await send(message.channel, concierge.datapack_text(dp, errors, warnings, saved), message)
        if saved:
            now = ops.now_tpe()
            td = ops.trade_date_for(now)
            if dp["trade_date"] == td and ops.in_window(now, td) and not ops.run_a_open(now, td):
                await message.reply(f"已存檔。交易日 {td} 的 Run A 會在 {ops.run_a_start(td):%H:%M} 自動執行"
                                    "（等融資餘額公布）。")
            elif dp["trade_date"] == td and ops.in_window(now, td):
                ops.spawn("run-a")
                await message.reply(f"▶️ 已啟動交易日 {td} 的 Run A（約 5–20 分鐘），完成後會在通知頻道發 D-Plan。")
            else:
                await message.reply(f"（DataPack 是 {dp['trade_date']} 的；目前的繳交時段是交易日 {td}，"
                                    "不會自動啟動 Run A。）")

    async def _store_files(self, message: discord.Message, folder: str | None, *, title: str, tickers: list[str],
                           restricted: bool, fields: dict, note: str = "") -> list[str]:
        """folder=None: classify each file and file it under uploads/<type>/<YYYY-MM>/."""
        out = []
        for a in message.attachments:
            dest = UPLOAD_DIR / (folder or "inbox")
            dest.mkdir(parents=True, exist_ok=True)
            p = dest / Path(a.filename).name
            await a.save(p)
            if folder is None and await asyncio.to_thread(cmoney_export, p):
                out.append(await self.import_cmoney_path(p))
                continue
            kind = "auto" if folder is None else "report" if p.suffix.lower() in REPORT_SUFFIXES else "data"
            try:
                doc_id, n, meta = await asyncio.to_thread(
                    ingest_file, p, kind=kind, title=f"{title} · {p.name}", publisher="operator upload",
                    tickers=tickers, restricted=restricted, fields=fields, note=note)
            except Exception as e:
                out.append(f"❌ {p.name}：{e}")
                continue
            if folder is None:
                final = UPLOAD_DIR / meta["doc_type"] / (meta.get("published") or message.created_at.date().isoformat())[:7]
                final.mkdir(parents=True, exist_ok=True)
                p.replace(final / p.name)
                if p.with_suffix(".md").exists():
                    p.with_suffix(".md").replace(final / p.with_suffix(".md").name)
            if not doc_id:
                out.append(f"↩️ {p.name}：內容已存在，略過")
            elif meta:
                out.append(f"✅ {p.name} → doc #{doc_id}（{n:,} 字）\n　" + meta_text(meta, restricted))
            else:
                out.append(f"✅ {p.name} → doc #{doc_id}（{n:,} 字）")
        return out

    async def take_datapacks(self, message: discord.Message) -> int:
        """DataPack JSON attached to !provide / !upload: handled as a DataPack, not stored as a document."""
        n, keep = 0, []
        for a in message.attachments:
            if a.filename.lower().endswith(".json"):
                try:
                    is_dp = json.loads(await a.read()).get("doc_type") == "DataPack"
                except (json.JSONDecodeError, UnicodeDecodeError, AttributeError):
                    is_dp = False
                if is_dp:
                    await self.handle_datapack(message, a)
                    n += 1
                    continue
            keep.append(a)
        message.attachments = keep
        return n

    async def handle_provide(self, message: discord.Message, rest: str):
        if not await self.check_uploader(message):
            return
        n_dp = await self.take_datapacks(message)
        m = re.match(r"#?(\d+(?:\s*,\s*#?\d+)*)\s*(public)?\s*(.*)", rest.strip(), re.S)
        if not m:
            await message.reply("用法：`!provide <編號[,編號...]> [public]`，再附上檔案或在後面貼上 Bloomberg 的回答。")
            return
        ids = list(dict.fromkeys(int(x) for x in re.findall(r"\d+", m.group(1))))
        public, text = bool(m.group(2)), m.group(3).strip()
        reqs = [self.h.bb.get_human_request(i) for i in ids]
        if missing := [i for i, r in zip(ids, reqs) if r is None]:
            await message.reply(f"找不到請求 {', '.join(f'#{i}' for i in missing)}。")
            return
        label = ", ".join(f"#{i}" for i in ids)
        if not message.attachments and not text:
            if n_dp:
                for i in ids:
                    self.h.bb.fulfil_human_request(i, "使用者已上傳 DataPack（帳戶與持股已更新，用 latest DataPack 讀取）。")
                await message.reply(f"請求 {label} 標記為完成。")
            else:
                await message.reply("請附上檔案，或在指令後面貼上 Bloomberg 的回答。")
            return
        tickers = list(dict.fromkeys(t for r in reqs for t in json.loads(r["tickers"] or "[]")))
        fields = {"request_id": ids[0], "request_ids": ids, "source_hint": "Bloomberg AI agent"}
        title = ("Bloomberg AI 回覆：" + reqs[0]["what"])[:80] if len(reqs) == 1 else f"Bloomberg AI 回覆（請求 {label}）"
        lines = await self._store_files(message, f"req{ids[0]}", title=title, tickers=tickers,
                                        restricted=not public, fields=fields)
        if text:
            doc_id = docs.add_doc("data", f"{title} · 文字回覆", text, "Bloomberg AI agent (operator paste)",
                                  "human_upload", f"discord:{message.id}", message.created_at.isoformat(), tickers,
                                  fields={**fields, "restricted": not public})
            lines.append(f"✅ 文字 → doc #{doc_id}" if doc_id else "↩️ 文字內容已存在，略過")
        doc_ids = re.findall(r"doc #(\d+)", "\n".join(lines))
        if doc_ids:
            for r in reqs:
                self.h.bb.fulfil_human_request(r["id"], f"Bloomberg AI Agent 的回答：doc {', '.join(doc_ids)}（用 read_doc 讀取"
                                               + ("" if public else "；restricted，只能看到 metadata") + "）。")
            lines.append(f"已通知 {', '.join(sorted({r['agent'] for r in reqs}))}，請求 {label} 標記為完成。")
            if not public:
                lines.append("⚠️ 沒有加 `public`：Agent 只看得到標題與欄位，讀不到回答內容。")
        await send(message.channel, "\n".join(lines), message)

    async def handle_upload(self, message: discord.Message, rest: str):
        if not await self.check_uploader(message):
            return
        if await self.take_datapacks(message) and not message.attachments:
            return
        if not message.attachments:
            await message.reply("用法：`!upload [public] [代號...]` 並附上檔案。")
            return
        words = rest.split()
        public = "public" in words
        tickers = [w for w in words if re.fullmatch(r"\d{4}", w)]
        note = " ".join(w for w in words if w != "public" and w not in tickers)
        low = lambda a: a.filename.lower()
        bbg = [a for a in message.attachments if low(a).startswith("bloomberg_") and low(a).endswith(".xlsx")]
        cm = [a for a in message.attachments if low(a).startswith("cmoney_") and low(a).endswith((".xlsx", ".csv"))]
        lines = []
        for a in bbg:
            lines.append(await self.handle_bloomberg(a))
        for a in cm:
            lines.append(await self.handle_cmoney(a))
        message.attachments = [a for a in message.attachments if a not in bbg and a not in cm]
        if message.attachments:
            lines += await self._store_files(message, None, title="使用者上傳", tickers=tickers,
                                             restricted=not public, fields={}, note=note)
            lines.append("分類有誤可用 `!retag <doc編號> [report|transcript|estimates|data] [代號...]` 修正。")
        await send(message.channel, "\n".join(lines), message)

    async def handle_dismiss(self, message: discord.Message, rest: str):
        """Close a request the team can't or won't fill; the agent is told so it stops waiting for it."""
        if not await self.check_uploader(message):
            return
        m = re.match(r"#?(\d+)\s*(.*)", rest.strip(), re.S)
        req = self.h.bb.get_human_request(int(m.group(1))) if m else None
        if req is None:
            await message.reply("用法：`!dismiss <編號> [原因]`")
            return
        reason = m.group(2).strip() or "團隊無法取得"
        self.h.bb.set_human_request(req["id"], "dismissed")
        self.h.bb._exec("UPDATE human_requests SET note=? WHERE id=?", (f"未提供：{reason}", req["id"]))
        await message.reply(f"已關閉請求 #{req['id']}（{reason}）。")

    async def handle_run(self, message: discord.Message, what: str):
        """Start a scheduled job now. Starting a run is operations, not a decision: the agents still decide."""
        if not await self.check_uploader(message):
            return
        jobs = {"a": ("run-a", "--force"), "b": ("run-b",), "director": ("director",), "fetch": ("fetch",)}
        if what not in jobs:
            await message.reply("用法：`!run a`（重跑 Run A）、`!run b`、`!run director`、`!run fetch`")
            return
        if await asyncio.to_thread(ops._locked, ops.ROOT / "data" / "ops.lock"):
            await message.reply("已經有流程在跑，這個工作會排在它後面。")
        ops.spawn(*jobs[what])
        await message.reply(f"▶️ 已啟動 `{' '.join(jobs[what])}`，進度與結果會發在通知頻道（`!ops` 查看狀態）。")

    async def handle_retag(self, message: discord.Message, rest: str):
        if not await self.check_uploader(message):
            return
        words = rest.split()
        if not words or not words[0].lstrip("#").isdigit():
            await message.reply("用法：`!retag <doc編號> [report|transcript|estimates|data] [代號...] [public|restricted]`")
            return
        doc_id = int(words[0].lstrip("#"))
        d = docs.read(doc_id)
        if d is None or d["authority"] != "human_upload":
            await message.reply(f"找不到上傳的文件 #{doc_id}。")
            return
        kind = next((w for w in words[1:] if w in TYPES), None)
        codes = [w for w in words[1:] if re.fullmatch(r"\d{4}", w)]
        fields = {}
        if kind:
            fields |= {"doc_type": kind, "type_label": TYPES[kind]}
        if codes:
            fields["tickers"] = codes
        if "public" in words or "restricted" in words:
            fields["restricted"] = "public" not in words
        docs.update(doc_id, kind=kind, tickers=codes or None, fields=fields)
        f = json.loads(docs.read(doc_id)["fields"])
        await message.reply(f"已更新 doc #{doc_id}：" + meta_text(f, f.get("restricted", True)))

    async def import_cmoney_path(self, src: Path) -> str:
        """A raw CMoney add-in export (月機構預估盈餘與EPS), recognised by its content whatever its name."""
        from harness import cmoney
        dest = UPLOAD_DIR / "cmoney" / src.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        src.replace(dest)
        try:
            rep = await asyncio.to_thread(cmoney.import_addin_export, dest)
        except Exception as e:
            return f"❌ {src.name}（CMoney 增益集匯出）匯入失敗：{type(e).__name__}: {str(e)[:200]}"
        out = (f"✅ {src.name}：CMoney 月機構預估 {rep['month']}，寫入 {rep['rows_written']} 筆，{rep['stocks']} 檔"
               + (f"\n⚠️ {rep['n_problems']} 列略過：" + "；".join(rep["problems"][:3]) if rep["n_problems"] else ""))
        return out + "\n（授權確認前，這些數字只存不給 Agent 使用；每個月各傳一份，就能追蹤上修/下修）"

    async def handle_cmoney(self, att: discord.Attachment) -> str:
        from harness import cmoney
        dest = UPLOAD_DIR / "cmoney" / Path(att.filename).name
        dest.parent.mkdir(parents=True, exist_ok=True)
        await att.save(dest)
        if await asyncio.to_thread(cmoney.is_addin_export, dest):
            return await self.import_cmoney_path(dest)
        if att.filename.lower().startswith("cmoney_raw_"):
            return (f"📦 {att.filename} 已存檔（原始匯出，尚未匯入）。我需要依它的格式寫轉換程式，"
                    f"請告訴開發者檔案已上傳：{dest.relative_to(ROOT)}")
        try:
            rep = await asyncio.to_thread(cmoney.import_file, dest)
        except Exception as e:
            return f"❌ {att.filename} 匯入失敗：{type(e).__name__}: {str(e)[:200]}"
        out = (f"✅ {att.filename}：寫入 {rep['rows_written']} 筆，{rep['stocks']} 檔，預估日期 {rep['first']} → "
               f"{rep['last']}")
        if rep["n_problems"]:
            out += f"\n⚠️ {rep['n_problems']} 列看不懂，例如：" + "；".join(rep["problems"][:3])
        return out + "\n（授權確認前，這些數字只存不給 Agent 使用）"

    async def handle_bloomberg(self, att: discord.Attachment) -> str:
        from harness import bloomberg
        dest = UPLOAD_DIR / "bloomberg" / Path(att.filename).name
        dest.parent.mkdir(parents=True, exist_ok=True)
        await att.save(dest)
        try:
            rep = await asyncio.to_thread(bloomberg.import_workbook, dest)
        except Exception as e:
            return f"❌ {att.filename} 匯入失敗：{type(e).__name__}: {str(e)[:200]}（資料庫忙碌時請稍後再傳一次）"
        out = (f"✅ {att.filename}：寫入 {rep['rows_written']} 筆（TW {rep['sheets'].get('TW', 0)}、US "
               f"{rep['sheets'].get('US', 0)}）；供應鏈工作表 {sum(1 for v in rep['splc_cells'].values() if v > 1)} 張有資料")
        out += "".join(f"\n⚠️ {p}" for p in rep["problems"])
        return out + "\n（授權確認前，這些數字只存不給 Agent 使用）"


def cmoney_export(p: Path) -> bool:
    from harness import cmoney
    try:
        return cmoney.is_addin_export(p)
    except Exception:   # not a readable workbook: let the normal path report it
        return False


def meta_text(m: dict, restricted: bool) -> str:
    names = {u["code"]: u["name"] for u in universe()}
    parts = [m.get("type_label") or TYPES.get(m.get("doc_type"), "?"), m.get("broker") or "券商未知",
             m.get("published") or "日期未知"]
    tks = m.get("tickers") or []
    parts.append("、".join(f"{c} {names.get(c, '')}".strip() for c in tks[:6]) + (f" 等 {len(tks)} 檔" if len(tks) > 6 else "")
                 if tks else "未偵測到標的")
    if m.get("rating"):
        parts.append(f"評等 {RATING_ZH.get(m['rating'], m['rating'])}")
    if m.get("target_price"):
        parts.append(f"目標價 {m['target_price']:,g}")
    est = m.get("estimates") or []
    if est:
        items = sorted({e["item"] for e in est})
        parts.append(f"預估 {len(est)} 筆（{'/'.join(items)}）")
    parts.append("restricted" if restricted else "public")
    return " · ".join(parts)


def docs_text(arg: str) -> str:
    code = arg if re.fullmatch(r"\d{4}", arg) else None
    kind = arg if arg in TYPES else None
    hits = [h for h in docs.search(None, code, kind, None, 100) if h["authority"] == "human_upload"][:15]
    if not hits:
        return "還沒有歸檔的上傳資料。" if not arg else f"沒有符合「{arg}」的上傳資料。"
    lines = []
    for h in hits:
        f = json.loads(h["fields"] or "{}")
        lines.append(f"`#{h['id']}` {h['title'][:40]}\n　" + meta_text(f, f.get("restricted", True)))
    return "\n".join(lines)


def main():
    token = os.environ.get("DISCORD_TOKEN", "").strip()
    if not token:
        raise SystemExit("DISCORD_TOKEN is not set (see discord_bot/.env.example)")
    if not ALLOWED_USERS:
        log.warning("ALLOWED_USER_IDS is empty: anyone can ask questions and uploads are disabled")
    ConciergeBot().run(token, log_handler=None)


if __name__ == "__main__":
    main()
