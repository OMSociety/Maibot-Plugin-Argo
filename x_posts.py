"""只在整批 X 引用都缺内容时，限时读取公开原帖。"""

import asyncio
import re
from typing import Any

_POST = re.compile(r"https://x\.com/([A-Za-z0-9_]{1,15})/status/([1-9][0-9]{0,18})")
_READ_BUDGET = 3.0


def _body(row: dict) -> str:
    for field in ("text", "snippet"):
        value = row.get(field)
        if isinstance(value, str) and (text := value.strip()):
            if not text.startswith("Grok 检索线索"):
                return text
    return ""


def _verified_post(reply: dict, post_id: str) -> dict | None:
    if reply.get("error") or reply.get("errors"):
        return None
    for row in reply.get("results") or []:
        if not isinstance(row, dict) or row.get("source") not in (
            "twitter_syndication",
            "twitter_syndication/fxtwitter",
        ):
            continue
        match = _POST.fullmatch(str(row.get("url")))
        if not match or match[2] != post_id or match[1].lower() == "i":
            continue
        if body := _body(row):
            return {
                "source": "grok_x",
                "content_source": row["source"],
                "url": match[0],
                "author": match[1],
                "snippet": body,
            }
    return None


async def readable_posts(worker: Any, rows: list[dict]) -> list[dict]:
    posts = []
    leads = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("source") != "grok_x":
            continue
        match = _POST.fullmatch(str(row.get("url")))
        if not match:
            continue
        if _body(row):
            posts.append(row)
        else:
            leads.setdefault(match[2], row)
    if posts:
        return posts

    # Worker 串行处理；锁等待和两次读取共用同一个截止时间。
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _READ_BUDGET
    for post_id, lead in list(leads.items())[:2]:
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        args = {
            "query": post_id,
            "engine": "twitter_syndication",
            "include_local": False,
            "mode": "fast",
            "max_results": 1,
            "summary": False,
            "pretty": True,
            "timeout": max(1, int(remaining)),
        }
        try:
            reply = await asyncio.wait_for(
                worker.call_tool("argo_search", args, timeout=remaining), remaining
            )
        except asyncio.TimeoutError:
            break
        if post := _verified_post(reply, post_id):
            if lead.get("published_at"):
                post["published_at"] = lead["published_at"]
            posts.append(post)
    return posts
