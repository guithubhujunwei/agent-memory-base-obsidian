"""
全量重建索引：扫描 vault 所有 .md，建 notes 表 + links 表 + 可选向量表。
新机器同步完 vault 后跑这个，派生索引就地重建，几秒到几分钟。

用法：
  python rebuild_index.py            # 仅 FTS + 图
  OBSIDIAN_VECTOR=1 python rebuild_index.py   # 含向量嵌入（需 fastembed）
"""
from __future__ import annotations

import os
import sys
import time
import pathlib

sys.path.insert(0, str(pathlib.Path(__file__).parent))
from memory_mcp import (  # noqa: E402
    VAULT, DB_PATH, get_db, parse_frontmatter, is_sensitive, is_excluded,
    slug_from_path, extract_wikilinks, VECTOR_ENABLED, EMBED_MODEL, VECTOR_DIM,
)


def collect_md() -> list[pathlib.Path]:
    """收集所有 markdown，排除 .obsidian 配置与 .memory 派生目录。"""
    skip = {".obsidian", ".git", "node_modules"}
    out = []
    for p in VAULT.rglob("*.md"):
        if any(part in skip for part in p.parts):
            continue
        out.append(p)
    return out


def rebuild() -> None:
    start = time.time()
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    if DB_PATH.exists():
        DB_PATH.unlink()  # 彻底重建，避免脏数据
    conn = get_db()

    files = collect_md()
    print(f"扫描到 {len(files)} 个 markdown")

    indexed, skipped_sensitive = 0, 0
    embedder = None
    if VECTOR_ENABLED:
        try:
            from fastembed import TextEmbedding  # type: ignore
            embedder = TextEmbedding(model_name=EMBED_MODEL)
            print(f"向量已启用，模型 {EMBED_MODEL}")
        except Exception as e:
            print(f"向量依赖不可用，降级到纯 FTS + 图：{e}")

    for p in files:
        rel = str(p.relative_to(VAULT)).replace("\\", "/")
        if is_sensitive(rel):
            skipped_sensitive += 1
            continue
        if is_excluded(rel):
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except Exception:
            continue
        meta, body = parse_frontmatter(text)
        m = meta.get("metadata", {}) if isinstance(meta.get("metadata"), dict) else {}
        slug = meta.get("name") or slug_from_path(rel)
        sensitive = 1 if is_sensitive(rel) else 0
        conn.execute(
            """INSERT INTO notes(path,slug,type,title,description,body,created,
               updated,last_verified,source_agent,trust_weight,sensitive)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                rel, slug, meta.get("type") or m.get("type") or "tool",
                meta.get("_title") or slug, meta.get("description") or "", body,
                meta.get("created") or m.get("created") or "",
                meta.get("updated") or m.get("updated") or "",
                meta.get("last_verified") or m.get("last_verified") or "",
                meta.get("source_agent") or m.get("source_agent") or "",
                meta.get("trust_weight") or m.get("trust_weight") or "",
                sensitive,
            ),
        )
        for dst in extract_wikilinks(body):
            conn.execute("INSERT INTO links(src,dst) VALUES(?,?)", (slug, dst.strip()))
        indexed += 1

    conn.commit()

    # 向量嵌入（批量，比逐条快）
    if embedder:
        rows = conn.execute(
            "SELECT rowid_pk, title, description, body, slug FROM notes WHERE sensitive=0"
        ).fetchall()
        print(f"嵌入 {len(rows)} 条记忆...")
        texts = [f"{r['title']} {r['description']} {r['body'][:500]}" for r in rows]
        try:
            vecs = list(embedder.embed(texts))
            conn.executemany(
                "INSERT INTO vec(rowid, embedding) VALUES (?, ?)",
                [(r["rowid_pk"], v.tolist()) for r, v in zip(rows, vecs)],
            )
            conn.commit()
            print(f"向量索引完成，{len(vecs)} 条")
        except Exception as e:
            print(f"向量写入失败（可能缺 sqlite-vec 扩展）：{e}")

    conn.close()
    elapsed = time.time() - start
    print(f"\n重建完成：{indexed} 条已索引，{skipped_sensitive} 条敏感已跳过，耗时 {elapsed:.1f}s")
    print(f"索引位置：{DB_PATH}")


if __name__ == "__main__":
    rebuild()
