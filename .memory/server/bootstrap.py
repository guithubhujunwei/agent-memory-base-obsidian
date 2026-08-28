"""
新机器一键 bootstrap：装依赖 + 重建索引 + 可选建立 skill 符号链接。
换电脑流程：同步 vault → python bootstrap.py → 完成。

用法：
  python bootstrap.py                # 默认：装依赖 + 重建索引
  python bootstrap.py --no-deps      # 跳过装依赖（已装过）
  python bootstrap.py --link-skills  # 额外建立跨 agent skill 符号链接
"""
from __future__ import annotations

import os
import sys
import subprocess
import pathlib

VAULT = pathlib.Path(os.environ.get("OBSIDIAN_VAULT", r"C:\obsidian_repo"))
SERVER = VAULT / ".memory" / "server"


def run(cmd: list[str], cwd: pathlib.Path | None = None) -> bool:
    print(f"$ {' '.join(cmd)}")
    try:
        subprocess.run(cmd, cwd=cwd, check=True)
        return True
    except subprocess.CalledProcessError as e:
        print(f"失败：{e}")
        return False


def install_deps() -> None:
    print("\n=== 安装依赖 ===")
    py = sys.executable
    run([py, "-m", "pip", "install", "-r", str(SERVER / "requirements.txt")])


def rebuild() -> None:
    print("\n=== 重建索引 ===")
    run([sys.executable, str(SERVER / "rebuild_index.py")])


def link_skills() -> None:
    """把 vault/.memory/skills 链接到各 agent 要求的路径，一份物理文件三家共享。"""
    print("\n=== 建立 skill 符号链接 ===")
    src = VAULT / ".memory" / "skills"
    src.mkdir(parents=True, exist_ok=True)
    home = pathlib.Path.home()
    # 各 agent 的全局 skills 目录
    targets = [
        home / ".claude" / "skills",
        home / ".hermes" / "skills",
        home / ".config" / "opencode" / "skills",
        home / ".agents" / "skills",
    ]
    if sys.platform == "win32":
        # Windows 用目录 junction（不需管理员权限）
        for t in targets:
            t.parent.mkdir(parents=True, exist_ok=True)
            if t.exists():
                print(f"  跳过（已存在）：{t}")
                continue
            ok = run(["cmd", "/c", "mklink", "/J", str(t), str(src)])
            if ok:
                print(f"  已链接：{t} -> {src}")
    else:
        for t in targets:
            t.parent.mkdir(parents=True, exist_ok=True)
            if t.exists() or t.is_symlink():
                print(f"  跳过（已存在）：{t}")
                continue
            ok = run(["ln", "-s", str(src), str(t)])
            if ok:
                print(f"  已链接：{t} -> {src}")


def main() -> None:
    print(f"Vault: {VAULT}")
    no_deps = "--no-deps" in sys.argv
    link = "--link-skills" in sys.argv
    if not no_deps:
        install_deps()
    rebuild()
    if link:
        link_skills()
    print("\n✅ bootstrap 完成。")
    print("下一步：在各 agent 的 MCP 配置里加入 obsidian-memory server。")
    print("  Claude Code → .mcp.json")
    print("  OpenCode    → opencode.jsonc 的 mcp key")
    print("  Hermes      → ~/.hermes/config.yaml 的 mcp_servers")


if __name__ == "__main__":
    main()
