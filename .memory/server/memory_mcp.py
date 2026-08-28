"""
Obsidian Memory MCP Server
个人语义记忆系统 —— 跨 agent 共享的私有记忆图谱

三层记忆模型：
  - 常驻层 (MEMORY.md)：全局核心，agent 默认加载
  - 自动召回层：进入场景时按相关度召回
  - 按需深加载层：任务中碰到相关话题再拉取

三路召回融合：
  - 关键词 (FTS5)
  - 向量 (sqlite-vec + fastembed，可插拔开关)
  - 图遍历 (wikilink backlink)
用 reciprocal rank fusion 合并。

启动：python memory_mcp.py
"""

from __future__ import annotations

import sqlite3
import re
import os
import hashlib
import pathlib
from datetime import date
from typing import Any

from mcp.server.mcpserver import MCPServer

# ── 配置 ──────────────────────────────────────────────────────────────
# VAULT 自动检测：环境变量 > 从本文件位置往上找到含 .memory 的目录
# 别人 clone 后零配置即可用，无需改路径
def _detect_vault() -> pathlib.Path:
    if env := os.environ.get("OBSIDIAN_VAULT"):
        return pathlib.Path(env)
    # 本文件在 <vault>/.memory/server/memory_mcp.py，往上三级是 vault 根
    here = pathlib.Path(__file__).resolve()
    for parent in [here.parent.parent.parent, here.parent.parent, here.parent]:
        if (parent / ".memory").is_dir():
            return parent
    return here.parent.parent  # 兜底

VAULT = _detect_vault()
DB_PATH = VAULT / ".memory" / "index.db"
MEMORY_INDEX = VAULT / "MEMORY.md"

# 敏感路径：不索引、不嵌入、search 不返回（源文件仍在，只是检索看不到）
SENSITIVE_PATTERNS = [
    "**/*token*",
    "**/.env",
    "**/*secret*",
    "**/*credential*",
]

# 非记忆文件：模板、README、配置样例等不纳入检索
EXCLUDE_PATTERNS = [
    ".memory/templates/",
    ".memory/README.md",
    ".memory/config-samples/",
    "MEMORY.md",
    "README.md",
]

# 向量开关：设环境变量 OBSIDIAN_VECTOR=1 启用（需要 fastembed）
VECTOR_ENABLED = os.environ.get("OBSIDIAN_VECTOR", "0") == "1"
EMBED_MODEL = "BAAI/bge-small-zh-v1.5"  # 中文语义，~95MB，CPU 可跑
VECTOR_DIM = 512

# 召回卡片的 token 预算（每条卡片的 description/标题截断长度）
CARD_DESC_LIMIT = 200

mcp = MCPServer("obsidian-memory")

# ── 数据库 ────────────────────────────────────────────────────────────
SCHEMA = """
CREATE TABLE IF NOT EXISTS notes(
    rowid_pk INTEGER PRIMARY KEY,
    path        TEXT UNIQUE,
    slug        TEXT,
    type        TEXT,
    title       TEXT,
    description TEXT,
    body        TEXT,
    created     TEXT,
    updated     TEXT,
    last_verified TEXT,
    source_agent TEXT,
    trust_weight TEXT,
    sensitive   INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS links(src TEXT, dst TEXT);
CREATE INDEX IF NOT EXISTS idx_notes_type ON notes(type);
CREATE INDEX IF NOT EXISTS idx_links_dst ON links(dst);
"""


def get_db() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    if VECTOR_ENABLED:
        try:
            conn.enable_load_extension(True)
            # sqlite-vec 加载方式因平台而异，失败则向量降级
            try:
                import sqlite_vec  # type: ignore
                conn.load_extension(sqlite_vec.loadable_path())
            except Exception:
                pass
            conn.execute(
                f"CREATE VIRTUAL TABLE IF NOT EXISTS vec USING vec0(embedding float[{VECTOR_DIM}])"
            )
        except Exception:
            # 向量扩展不可用 → 静默降级到纯 FTS + 图
            pass
    return conn


# ── frontmatter 解析（零依赖，避免 python-frontmatter 的 YAML 依赖问题）──
FM_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n(.*)$", re.DOTALL)


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """极简 YAML 子集解析：只支持本系统用到的嵌套结构。"""
    m = FM_RE.match(text)
    if not m:
        return {}, text
    raw, body = m.group(1), m.group(2)
    meta: dict[str, Any] = {}
    current_key = None
    for line in raw.splitlines():
        if not line.strip() or line.strip().startswith("#"):
            continue
        if line.startswith(" ") or line.startswith("\t"):
            # 嵌套值（metadata 子键 或 列表项）
            stripped = line.strip()
            if stripped.startswith("- "):
                if isinstance(meta.get(current_key), list):
                    meta[current_key].append(stripped[2:].strip())
            elif ":" in stripped:
                k, _, v = stripped.partition(":")
                cur = meta.get(current_key)
                # 空列表占位符升级为映射（metadata: 下跟 type: x 的情况）
                if isinstance(cur, list) and not cur:
                    meta[current_key] = {}
                    cur = meta[current_key]
                if isinstance(cur, dict):
                    cur[k.strip()] = v.strip().strip('"').strip("'")
            continue
        key, _, val = line.partition(":")
        key, val = key.strip(), val.strip().strip('"').strip("'")
        if val == "":
            # 可能是下一行开始的列表或映射
            current_key = key
            meta[key] = []
        else:
            meta[key] = val
            current_key = key
    body = body.strip()
    title = ""
    for bl in body.splitlines():
        s = bl.strip()
        if s.startswith("# "):
            title = s[2:].strip()
            break
    meta.setdefault("_title", title)
    meta["_body"] = body
    return meta, body


def is_sensitive(path: str) -> bool:
    p = pathlib.PurePath(path)
    for pat in SENSITIVE_PATTERNS:
        if p.match(pat) or p.match(pat.replace("**/", "")):
            return True
    return False


def is_excluded(path: str) -> bool:
    """非记忆文件（模板/README/索引本身）不纳入检索。"""
    norm = path.replace("\\", "/")
    for pat in EXCLUDE_PATTERNS:
        # 去掉 ** 后做前缀或后缀匹配
        prefix = pat.replace("/**", "").replace("**/", "")
        if norm.startswith(prefix) or norm == prefix:
            return True
    return False


def slug_from_path(path: str) -> str:
    return pathlib.Path(path).stem


def extract_wikilinks(body: str) -> list[str]:
    return re.findall(r"\[\[([^\]|#]+)", body)


# ── 召回卡片（压缩，省上下文）─────────────────────────────────────────
def to_card(row: sqlite3.Row, score: float = 0.0, why: str = "") -> dict:
    desc = (row["description"] or "")[:CARD_DESC_LIMIT]
    return {
        "path": row["path"],
        "slug": row["slug"],
        "type": row["type"],
        "title": row["title"],
        "description": desc,
        "updated": row["updated"],
        "last_verified": row["last_verified"],
        "score": round(score, 4),
        "why": why,  # 命中哪一路：fts / vec / graph
    }


# ── Reciprocal Rank Fusion ────────────────────────────────────────────
def rrf_merge(ranked_lists: list[list[str]], k: int = 60) -> dict[str, float]:
    """多路召回结果按 rank 融合，返回 slug -> score。"""
    scores: dict[str, float] = {}
    for ranked in ranked_lists:
        for rank, slug in enumerate(ranked):
            scores[slug] = scores.get(slug, 0.0) + 1.0 / (k + rank + 1)
    return scores


def freshness_bonus(row: sqlite3.Row) -> float:
    """last_verified 越近得分越高，陈旧记忆降权。"""
    lv = row["last_verified"] or row["updated"] or ""
    if not lv:
        return -0.05
    try:
        days = (date.today() - date.fromisoformat(lv[:10])).days
        return max(-0.1, min(0.1, (30 - days) / 300))  # ±0.1
    except ValueError:
        return -0.05


def trust_bonus(row: sqlite3.Row) -> float:
    """来源可靠度加权：手写 > 仔细任务 > 匆忙。"""
    tw = (row["trust_weight"] or "").lower()
    if tw == "high":
        return 0.05
    if tw == "low":
        return -0.03
    if (row["source_agent"] or "").lower() == "human":
        return 0.05
    return 0.0


# ── MCP 工具 ──────────────────────────────────────────────────────────
@mcp.tool()
def search(
    query: str,
    type: str | None = None,
    limit: int = 8,
    include_body: bool = False,
) -> list[dict] | str:
    """检索记忆库，返回压缩卡片。默认只返回标题/描述/元数据（省上下文）；
    include_body=True 时附带正文（深加载场景）。

    Args:
        query: 检索词或问题
        type: 可选，按记忆类型过滤（user/feedback/project/reference/tool）
        limit: 返回条数上限
        include_body: 是否返回正文
    """
    if not query.strip():
        return "query 不能为空"
    conn = get_db()
    type_filter = "AND type = ?" if type else ""
    params: list[Any] = []

    # 路1：FTS 关键词（LIKE 子串匹配，中文友好——拆词后各自匹配，命中任一即召回）
    fts_slugs: list[str] = []
    try:
        # 拆成检索词：英文按 \w+，中文按单字（中文无空格分词，单字最稳）
        words = re.findall(r"[a-zA-Z]\w*", query)
        cjk_chars = re.findall(r"[一-龥]", query)
        terms = [w.lower() for w in words if len(w) > 1] + cjk_chars
        if not terms:
            terms = [query.strip()]
        # 每个词 OR 匹配，命中任一即召回；按命中词数排序
        or_clauses = " OR ".join(
            "(LOWER(title) LIKE ? OR LOWER(description) LIKE ? OR body LIKE ?)" for _ in terms
        )
        like_params = []
        for t in terms:
            like_params += [f"%{t}%", f"%{t}%", f"%{t}%"]
        rows = conn.execute(
            f"""SELECT slug, (
                    {' + '.join(
                        '(CASE WHEN LOWER(title) LIKE ? OR LOWER(description) LIKE ? OR body LIKE ? THEN 1 ELSE 0 END)'
                        for _ in terms
                    )}
                ) AS hit_count
                FROM notes
                WHERE sensitive=0 {type_filter} AND ({or_clauses})
                ORDER BY hit_count DESC""",
            (*([type] if type else []), *like_params, *like_params),
        ).fetchall()
        fts_slugs = [r["slug"] for r in rows]
    except Exception:
        pass

    # 路2：向量语义（若启用）
    vec_slugs: list[str] = []
    if VECTOR_ENABLED:
        try:
            vec_slugs = _vector_search(conn, query, type)
        except Exception:
            pass

    # 路3：图遍历 —— 取 FTS 命中节点的 1 跳邻居
    graph_slugs: list[str] = []
    if fts_slugs:
        placeholders = ",".join("?" * len(fts_slugs))
        graph_slugs = [
            r["dst"] for r in conn.execute(
                f"SELECT DISTINCT dst FROM links WHERE src IN ({placeholders})",
                fts_slugs,
            )
        ]

    # 融合
    fused = rrf_merge([fts_slugs, vec_slugs, graph_slugs])
    if not fused:
        return f"未找到与 '{query}' 相关的记忆。可尝试更换关键词或用 write_note 新建。"

    # 拉取完整行并叠加新鲜度/信任加权
    placeholders = ",".join("?" * len(fused))
    rows = {
        r["slug"]: r
        for r in conn.execute(
            f"""SELECT * FROM notes WHERE slug IN ({placeholders})
                AND sensitive=0 {type_filter}""",
            (*fused.keys(), *([type] if type else [])),
        ).fetchall()
    }
    scored = []
    for slug, base in fused.items():
        row = rows.get(slug)
        if not row:
            continue
        score = base + freshness_bonus(row) + trust_bonus(row)
        why = []
        if slug in fts_slugs:
            why.append("fts")
        if slug in vec_slugs:
            why.append("vec")
        if slug in graph_slugs:
            why.append("graph")
        scored.append((score, row, why))
    scored.sort(key=lambda x: x[0], reverse=True)

    cards = [to_card(row, score, "/".join(why)) for score, row, why in scored[:limit]]
    if include_body:
        for c in cards:
            c["body"] = rows[c["slug"]]["body"]
    conn.close()
    return cards


def _vector_search(conn: sqlite3.Connection, query: str, type: str | None) -> list[str]:
    """向量召回。依赖 fastembed + sqlite-vec，不可用时返回空。"""
    from fastembed import TextEmbedding  # type: ignore

    embedder = TextEmbedding(model_name=EMBED_MODEL)
    qvec = list(embedder.embed([query]))[0].tolist()
    rows = conn.execute(
        "SELECT slug FROM vec WHERE embedding MATCH ? AND k=10 ORDER BY distance",
        (qvec,),
    ).fetchall()
    return [r["slug"] for r in rows]


@mcp.tool()
def read_note(path: str) -> str:
    """读取单篇记忆笔记全文（深加载场景：search 先看卡片，需要再读全文）。"""
    full = VAULT / path
    if not full.exists():
        return f"笔记不存在: {path}"
    try:
        return full.read_text(encoding="utf-8")
    except Exception as e:
        return f"读取失败: {e}"


@mcp.tool()
def write_note(
    path: str,
    content: str,
    mtype: str,
    slug: str | None = None,
    description: str | None = None,
    source_agent: str = "claude-code",
    tags: list[str] | None = None,
) -> str:
    """写入记忆笔记：自动维护 frontmatter 时间戳，刷新 FTS 与 links 索引，
    并在 MEMORY.md 追加索引行。保证 文件/索引/MEMORY.md 三者不漂移。

    Args:
        path: vault 内相对路径，如 个人知识库/AI知识库/xxx.md
        content: 正文（不含 frontmatter，函数自动加）
        mtype: 记忆类型 user/feedback/project/reference/tool
        slug: 可选 slug，默认从文件名推导
        description: 一句话描述（召回相关性判断用，建议必填）
        source_agent: 写入来源 agent
        tags: 标签列表
    """
    if mtype not in ("user", "feedback", "project", "reference", "tool"):
        return f"无效类型 {mtype}，应为 user/feedback/project/reference/tool"
    slug = slug or pathlib.Path(path).stem
    today = date.today().isoformat()
    sensitive = "true" if is_sensitive(path) else "false"
    tags = tags or []
    tags_yaml = "\n".join(f"    - {t}" for t in tags)

    fm = f"""---
name: {slug}
description: {description or ''}
metadata:
  type: {mtype}
  created: {today}
  updated: {today}
  last_verified: {today}
  source_agent: {source_agent}
  sensitive: {sensitive}
  tags:
{tags_yaml if tags else '    []'}
---

"""
    full = VAULT / path
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_text(fm + content.lstrip(), encoding="utf-8")

    # 刷新索引
    _index_note(conn=None, path=path, content=fm + content)
    # 刷 MEMORY.md 索引行
    _touch_memory_index(slug, path, description or slug, mtype)
    return f"已写入 {path}（type={mtype}, slug={slug}）"


@mcp.tool()
def backlinks(slug: str) -> list[str] | str:
    """查询哪些笔记通过 [[slug]] 链接到本笔记（裸文件读不出的关系）。"""
    conn = get_db()
    rows = conn.execute(
        "SELECT src FROM links WHERE dst = ?", (slug,)
    ).fetchall()
    conn.close()
    if not rows:
        return f"无 backlink 指向 {slug}"
    return [r["src"] for r in rows]


@mcp.tool()
def graph(slug: str, depth: int = 1) -> dict | str:
    """以 slug 为中心的邻接子图（节点+边），供 agent 理解关联结构。
    depth=1 取直接邻居，2 取两跳。
    """
    conn = get_db()
    nodes: set[str] = {slug}
    edges: list[list[str]] = []
    frontier = [slug]
    for _ in range(depth):
        next_frontier = []
        placeholders = ",".join("?" * len(frontier))
        for r in conn.execute(
            f"SELECT src, dst FROM links WHERE src IN ({placeholders}) OR dst IN ({placeholders})",
            (*frontier, *frontier),
        ).fetchall():
            edges.append([r["src"], r["dst"]])
            other = r["dst"] if r["src"] in frontier else r["src"]
            if other not in nodes:
                nodes.add(other)
                next_frontier.append(other)
        frontier = next_frontier
    conn.close()
    if len(edges) == 0 and slug not in {n for e in edges for n in e}:
        return f"{slug} 无链接关系或不存在"
    return {"nodes": sorted(nodes), "edges": edges}


# ── 索引维护 ──────────────────────────────────────────────────────────
def _index_note(conn: sqlite3.Connection | None, path: str, content: str) -> None:
    own = conn is None
    if own:
        conn = get_db()
    try:
        meta, body = parse_frontmatter(content)
        m = meta.get("metadata", {}) if isinstance(meta.get("metadata"), dict) else {}
        slug = meta.get("name") or slug_from_path(path)
        conn.execute(
            """INSERT INTO notes(path,slug,type,title,description,body,created,
               updated,last_verified,source_agent,trust_weight,sensitive)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(path) DO UPDATE SET
                 slug=excluded.slug, type=excluded.type, title=excluded.title,
                 description=excluded.description, body=excluded.body,
                 updated=excluded.updated, last_verified=excluded.last_verified,
                 source_agent=excluded.source_agent, sensitive=excluded.sensitive""",
            (
                path, slug, meta.get("type") or m.get("type") or "tool",
                meta.get("_title") or slug, meta.get("description") or "",
                body,
                meta.get("created") or m.get("created") or "",
                meta.get("updated") or m.get("updated") or "",
                meta.get("last_verified") or m.get("last_verified") or "",
                meta.get("source_agent") or m.get("source_agent") or "",
                meta.get("trust_weight") or m.get("trust_weight") or "",
                1 if is_sensitive(path) else 0,
            ),
        )
        # links
        conn.execute("DELETE FROM links WHERE src = ?", (slug,))
        for dst in extract_wikilinks(body):
            conn.execute("INSERT INTO links(src,dst) VALUES(?,?)", (slug, dst.strip()))
        conn.commit()
    finally:
        if own:
            conn.close()


def _touch_memory_index(slug: str, path: str, desc: str, mtype: str) -> None:
    """在 MEMORY.md 对应类型的章节追加一行（已存在则更新）。"""
    if not MEMORY_INDEX.exists():
        return
    lines = MEMORY_INDEX.read_text(encoding="utf-8").splitlines()
    section = f"## {mtype}"
    new_line = f"- [{slug}]({path}) — {desc[:140]}"
    out, in_section, found, i = [], False, False, 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("## "):
            in_section = line.startswith(section)
        if in_section and line.startswith(f"- [{slug}]"):
            out.append(new_line)
            found = True
            i += 1
            continue
        # 章节末尾插入（遇到下一个 ## 或文件尾）
        if in_section and not found and i + 1 < len(lines) and lines[i + 1].startswith("## "):
            out.append(line)
            out.append(new_line)
            found = True
            i += 1
            continue
        out.append(line)
        i += 1
    if not found:
        out.append(new_line)
    MEMORY_INDEX.write_text("\n".join(out) + "\n", encoding="utf-8")


# ── 进入口 ────────────────────────────────────────────────────────────
if __name__ == "__main__":
    mcp.run()
