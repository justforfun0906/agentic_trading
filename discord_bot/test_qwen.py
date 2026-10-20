"""Smoke test: call Qwen once from the command line, without Discord.

    python test_qwen.py "台積電是做什麼的？"
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from dotenv import load_dotenv

from qwen_client import QwenClient, QwenConfig


async def main(prompt: str):
    load_dotenv(Path(__file__).with_name(".env"))
    qwen = QwenClient(QwenConfig.from_env())
    print(f"model={qwen.cfg.model} base_url={qwen.cfg.base_url}")
    reply = await qwen.chat([{"role": "user", "content": prompt}])
    print(reply.text)
    print(f"\n[tokens] in={reply.input_tokens} out={reply.output_tokens}")


if __name__ == "__main__":
    asyncio.run(main(" ".join(sys.argv[1:]) or "用一句話介紹你自己。"))
