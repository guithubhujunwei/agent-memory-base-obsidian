"""
记忆巩固（consolidation）：周期性读近期同类记忆，聚类找重复主题，
把多条 feedback 抽成更高层 principle，输出提案到 .memory/proposals/ 等你审。
批准后才成为承重记忆——防幻觉的闸门。

用法：
  python consolidate.py                  # 处理近 30 天的 feedback/project
  python consolidate.py --days 60        # 自定义窗口
  python consolidate.py --type feedback  # 只处理某类型

建议触发：项目完成时 / cron 每周 / agent 空闲时（事件驱动优先于盲跑）。
"""
from __future__ import annotations

import os
import sys
import re
import pathlib
from datetime import date, timedelta
from collections import defaultdict

sys.path.insert(0, str(pathlib.Path(__file__).parent))
from memory_mcp import VAULT, get_db  # noqa: E402

PROPOSALS = VAULT / ".memory" / "proposals"


def consolidate(mtype: str = "feedback", days: int = 30) -> None:
    conn = get_db()
    since = (date.today() - timedelta(days=days)).isoformat()
    rows = conn.execute(
        """SELECT slug, path, title, description, body, updated, last_verified
           FROM notes WHERE type = ? AND sensitive = 0
           AND (last_verified >= ? OR updated >= ?)
           ORDER BY updated DESC""",
        (mtype, since, since),
    ).fetchall()
    conn.close()

    if len(rows) < 3:
        print(f"近 {days} 天仅 {len(rows)} 条 {mtype}，不足 3 条，无需巩固。")
        return

    # 极简聚类：按描述里的关键词共现分组（无依赖近似聚类）
    groups: dict[str, list[sqlite3.Row]] = defaultdict(list)  # type: ignore
    for r in rows:
        # 取描述中的名词性词作为分组键
        keywords = re.findall(r"[一-龥]{2,}|[a-z]{3,}", (r["description"] or r["title"]).lower())
        for kw in keywords[:3]:
            groups[kw].append(r)

    # 只保留 ≥2 条的组，合成提案
    PROPOSALS.mkdir(parents=True, exist_ok=True)
    today = date.today().isoformat()
    proposed = 0
    seen_paths: set[str] = set()
    for kw, members in groups.items():
        if len(members) < 2:
            continue
        unique = {(m["slug"], m["path"]) for m in members}
        key = frozenset(p for _, p in unique)
        if key in seen_paths:
            continue
        seen_paths.add(key)

        members_paths = "\n".join(f"- [[{m['slug']}]] — {m['description']}" for m in members)
        proposal = f"""---
name: proposal-{kw}-{today}
description: 巩固提案：检测到 {len(members)} 条 {mtype} 围绕「{kw}」，建议合成一条高层规律
metadata:
  type: proposal
  created: {today}
  source_agent: consolidator
  members: {[m['slug'] for m in members]}
  status: pending
---

# 巩固提案：{kw}

**检测到 {len(members)} 条 {mtype} 围绕主题「{kw}」，可能可合成更高层规律。**

## 来源记忆
{members_paths}

## 建议合成的 principle
<!-- 审阅后在此写出抽出的共性规律；批准后由 write_note 转为正式 feedback 记忆 -->

## 操作
- 认可 → 填写上方 principle，运行 `write_note` 落地为 feedback 记忆
- 不认可 → 删除本提案文件
"""
        fname = f"proposal-{kw}-{today}.md"
        (PROPOSALS / fname).write_text(proposal, encoding="utf-8")
        proposed += 1
        print(f"提案：{fname}（{len(members)} 条来源）")

    print(f"\n共生成 {proposed} 个巩固提案，位于 {PROPOSALS}")
    print("请在 Obsidian 中审阅 proposals/ 目录，认可的转为正式记忆，不认可的删除。")


if __name__ == "__main__":
    mtype = "feedback"
    days = 30
    for i, a in enumerate(sys.argv[1:]):
        if a == "--days" and i + 2 <= len(sys.argv) - 1:
            days = int(sys.argv[i + 2])
        elif a == "--type" and i + 2 <= len(sys.argv) - 1:
            mtype = sys.argv[i + 2]
    consolidate(mtype, days)
