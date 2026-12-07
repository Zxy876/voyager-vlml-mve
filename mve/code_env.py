#!/usr/bin/env python3
"""code_env —— 代码仓库场景的「环境」（DEV 一类）。

范式同构（2026-11-24 用户口径：「看看 gta 的 phase2，代码是怎么在环境里跑并且
拿到反馈的，这个 dev 同理，只是环境变成了编译器」）：

    GTA / VLML  学生写的程序 → ns 里的动作 → bridge/数据源真执行 → 回执
    DEV         学生写的程序 → ns 里的编译原语 → 靶场仓库真编译真跑 → 回执

三段与 GTA 完全对齐，不新造学习侧任何东西：

  ① `ns_fns()` 把真执行的函数注入执行命名空间（local_agent._ns_base）；
     学生代码调 `run_cmd(...)` 就是在对「环境」做动作。
  ② 每次调用返回**结构化回执**（ok/cmd/cwd/stdout/stderr/code/elapsed）——
     这就是用户说的「可读的执行产物」，面板与判词读的是同一份。
  ③ `gate()` / `verify_code_ref.verify_run(cmd=…)` 只认回执：退出码 0 且
     stdout 含声称片段才算闭合，**不过 LLM**（与 S 场景 file:line 同构）。

边界：只做「在仓库里执行并回执」，不含任何判据口径以外的东西；仓库根由
`scenes.data_source` 声明（场景契约），不由调用方猜。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from contextvars import ContextVar
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

MAX_OUT = 200_000
MAX_READ = 2 * 1024 * 1024
MAX_WRITE = 8 * 1024 * 1024
TIMEOUT_DEFAULT = 120
TIMEOUT_MAX = 300
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist",
             "build", ".pytest_cache", ".mypy_cache", ".ruff_cache", "target",
             ".idea", ".vscode", ".next", "coverage", "htmlcov", ".tox"}
VENV_PY = Path("/root/mve/.venv/bin/python")

# 首词白名单：解释器 / 编译器 / 构建 / 只读查看。刻意不含 curl/wget/nc/ssh/scp。
RUN_ALLOW = {
    "python", "python3", "pytest", "node", "npm", "npx", "pnpm", "yarn",
    "gcc", "g++", "clang", "cc", "make", "cmake", "ninja", "ld",
    "bash", "sh", "git", "ls", "cat", "head", "tail", "wc", "grep", "find",
    "sort", "uniq", "diff", "tree", "file", "which", "echo", "env",
    "ruff", "mypy", "tsc", "go", "cargo", "rustc", "java", "javac",
    "mvn", "gradle", "dotnet", "deno", "bun", "jq", "awk", "sed", "sqlite3",
}
RUN_BAN = re.compile(
    r"(rm\s+-rf?\s+/(?!\S*\b(?:tmp|range)\b)|mkfs|dd\s+if=|:\(\)\s*\{|"
    r"/etc/(?!hostname|resolv)|/proc/|/sys/|/root/(?!mve/\.venv)|"
    r"/home/|\.\./\.\.|/etc/shadow|chmod\s+777\s+/|>\s*/dev/sd|"
    r"shutdown|reboot|\bcurl\b|\bwget\b|\bnc\b|\bssh\b|\bscp\b)",
    re.I,
)

NS_NAMES = ("run_cmd", "run_tests", "check_file", "write_file",
            "read_text", "list_dir")


# --------------------------------------------------------------------------
# 仓库根：场景声明优先
# --------------------------------------------------------------------------
def repo_of(scene_id: str = "") -> Path | None:
    """场景声明了「代码仓库」（data_source 指向一个目录）→ 返回它。

    只认目录：data_source 指向 .duckdb 的场景仍然走 SQL 那条路，零影响。
    """
    try:
        import scenes
        ds = str((scenes.get_scene(str(scene_id or "")) or {})
                 .get("data_source") or "").strip()
    except Exception:
        return None
    if not ds:
        return None
    p = Path(ds)
    try:
        return p.resolve() if p.is_dir() else None
    except Exception:
        return None


def _under(repo: Path, rel: str) -> Path:
    rel = str(rel or "").strip().lstrip("/")
    p = (repo / rel).resolve() if rel else repo
    try:
        p.relative_to(repo)
    except ValueError:
        raise ValueError(f"路径越界：{rel}")
    return p


def _rel(repo: Path, p: Path) -> str:
    try:
        return str(p.resolve().relative_to(repo))
    except Exception:
        return ""


# --------------------------------------------------------------------------
# 执行
# --------------------------------------------------------------------------
def _clean_env() -> dict[str, str]:
    env = {}
    for k, v in os.environ.items():
        ku = k.upper()
        if any(t in ku for t in ("KEY", "TOKEN", "SECRET", "PASSWORD", "COOKIE")):
            continue
        env[k] = v
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.setdefault("HOME", "/tmp")
    env.setdefault("TERM", "dumb")
    return env


def _pre_exec(timeout: int):
    def _f() -> None:
        try:
            import resource
            cap = 1536 * 1024 * 1024
            resource.setrlimit(resource.RLIMIT_AS, (cap, cap))
            resource.setrlimit(resource.RLIMIT_CPU, (timeout + 5, timeout + 5))
            resource.setrlimit(resource.RLIMIT_FSIZE,
                               (64 * 1024 * 1024, 64 * 1024 * 1024))
            resource.setrlimit(resource.RLIMIT_NOFILE, (1024, 1024))
        except Exception:
            pass
    return _f


def check_cmd(cmd: str) -> tuple[bool, str]:
    cmd = str(cmd or "").strip()
    if not cmd:
        return False, "命令是空的"
    if RUN_BAN.search(cmd):
        return False, "命令里含有不允许的片段（外发/越界/破坏类），已拒绝"
    first = os.path.basename(re.split(r"[\s|;&]+", cmd)[0])
    if first not in RUN_ALLOW:
        return False, (f"首词 `{first}` 不在白名单（编译器/解释器/构建/查看类）")
    return True, ""


def _cmd_use(cmd: str) -> str:
    """'python x.py' 换成 venv 解释器（依赖都在那份里）；其余原样。"""
    m = re.match(r"^(python|python3)(\s|$)", str(cmd or ""))
    if m and VENV_PY.exists():
        return str(VENV_PY) + str(cmd)[m.end(1):]
    return str(cmd or "")


def run(cmd: str, *, repo: Path | str | None = None, cwd: str = "",
        timeout: int = TIMEOUT_DEFAULT, stdin: str = "") -> dict[str, Any]:
    """在仓库里真跑一条命令，返回回执。这是「环境」的唯一执行入口。"""
    ok, why = check_cmd(cmd)
    if not ok:
        return {"ok": False, "why": why, "cmd": cmd, "cwd": cwd,
                "stdout": "", "stderr": why, "code": -1, "elapsed": 0}
    base = Path(repo).resolve() if repo else None
    if base is None or not base.is_dir():
        return {"ok": False, "why": "没有仓库根（场景 data_source 未指向目录）",
                "cmd": cmd, "cwd": cwd, "stdout": "", "stderr": "", "code": -1,
                "elapsed": 0}
    try:
        work = _under(base, cwd)
    except ValueError as e:
        return {"ok": False, "why": str(e), "cmd": cmd, "cwd": cwd,
                "stdout": "", "stderr": str(e), "code": -1, "elapsed": 0}
    if not work.is_dir():
        return {"ok": False, "why": "工作目录不存在", "cmd": cmd, "cwd": cwd,
                "stdout": "", "stderr": "", "code": -1, "elapsed": 0}
    try:
        timeout = max(1, min(int(timeout or TIMEOUT_DEFAULT), TIMEOUT_MAX))
    except Exception:
        timeout = TIMEOUT_DEFAULT

    # 'python x.py' 用 venv 解释器（依赖都在那份里）；其余原样
    cmd_use = _cmd_use(cmd)

    t0 = time.time()
    try:
        cp = subprocess.run(cmd_use, shell=True, cwd=str(work),
                            capture_output=True, text=True, timeout=timeout,
                            env=_clean_env(), preexec_fn=_pre_exec(timeout),
                            input=(stdin or None))
        out, err, code = cp.stdout or "", cp.stderr or "", cp.returncode
        timed_out = False
    except subprocess.TimeoutExpired as e:
        out = e.stdout if isinstance(e.stdout, str) else ""
        err = e.stderr if isinstance(e.stderr, str) else ""
        out, err = out or "", err or ""
        code, timed_out = -1, True
        err += f"\n[超时] 超过 {timeout}s 被终止"
    except Exception as e:
        out, err, code, timed_out = "", f"{type(e).__name__}: {e}", -1, False
    return {"ok": code == 0 and not timed_out, "cmd": cmd,
            "cwd": _rel(base, work), "stdout": out[:MAX_OUT],
            "stderr": err[:MAX_OUT], "code": code, "timeout": timed_out,
            "elapsed": round(time.time() - t0, 2),
            "truncated": len(out) > MAX_OUT or len(err) > MAX_OUT,
            "at": time.strftime("%H:%M:%S")}


def check(path: str, *, repo: Path | str | None = None,
          timeout: int = 60) -> dict[str, Any]:
    """语法级检查（不改产物）：与面板「检查」同一个执行器。"""
    base = Path(repo).resolve() if repo else None
    if base is None:
        return {"ok": False, "why": "没有仓库根"}
    try:
        p = _under(base, path)
    except ValueError as e:
        return {"ok": False, "why": str(e)}
    if not p.exists() or p.is_dir():
        return {"ok": False, "why": "文件不存在"}
    rel = _rel(base, p)
    ext = p.suffix.lower()
    if ext == ".py":
        return run(f'python -m py_compile "{rel}"', repo=base, timeout=timeout)
    if ext in (".js", ".mjs", ".cjs"):
        return run(f'node --check "{rel}"', repo=base, timeout=timeout)
    if ext == ".json":
        try:
            json.loads(p.read_text(encoding="utf-8"))
            return {"ok": True, "cmd": "json.loads", "stdout": "JSON 合法",
                    "stderr": "", "code": 0, "elapsed": 0, "cwd": ""}
        except Exception as e:
            return {"ok": False, "cmd": "json.loads", "stdout": "",
                    "stderr": f"{type(e).__name__}: {e}", "code": 1,
                    "elapsed": 0, "cwd": ""}
    if ext == ".c":
        return run(f'gcc -fsyntax-only -Wall "{rel}"', repo=base, timeout=timeout)
    if ext in (".cpp", ".cc"):
        return run(f'g++ -fsyntax-only -Wall "{rel}"', repo=base, timeout=timeout)
    if ext == ".sh":
        return run(f'bash -n "{rel}"', repo=base, timeout=timeout)
    return {"ok": True, "cmd": "", "stdout": f"{ext or '无扩展名'} 无内置检查器",
            "stderr": "", "code": 0, "elapsed": 0, "cwd": ""}


def run_tests(pattern: str = "", *, repo: Path | str | None = None,
              cwd: str = "", timeout: int = 180) -> dict[str, Any]:
    """跑测试：默认 python -m pytest；pattern 透传（如 tests/test_x.py）。"""
    base = Path(repo).resolve() if repo else None
    if base is None:
        return {"ok": False, "why": "没有仓库根"}
    cmd = "python -m pytest -q"
    if pattern:
        cmd += f" {pattern}"
    return run(cmd, repo=base, cwd=cwd, timeout=timeout)


# --------------------------------------------------------------------------
# 读 / 写 / 列（学生程序里的环境原语）
# --------------------------------------------------------------------------
def read_text(path: str, *, repo: Path | str | None = None,
              max_bytes: int = MAX_READ) -> dict[str, Any]:
    base = Path(repo).resolve() if repo else None
    if base is None:
        return {"ok": False, "why": "没有仓库根"}
    try:
        p = _under(base, path)
    except ValueError as e:
        return {"ok": False, "why": str(e)}
    if not p.exists() or p.is_dir():
        return {"ok": False, "why": "文件不存在"}
    raw = p.read_bytes()[:max_bytes + 1]
    return {"ok": True, "path": _rel(base, p),
            "content": raw[:max_bytes].decode("utf-8", "replace"),
            "truncated": len(raw) > max_bytes, "size": p.stat().st_size}


def write_file(path: str, content: str, *,
               repo: Path | str | None = None) -> dict[str, Any]:
    base = Path(repo).resolve() if repo else None
    if base is None:
        return {"ok": False, "why": "没有仓库根"}
    try:
        p = _under(base, path)
    except ValueError as e:
        return {"ok": False, "why": str(e)}
    data = str(content or "")
    if len(data.encode("utf-8")) > MAX_WRITE:
        return {"ok": False, "why": "内容太大（>8MB）"}
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".cetmp")
    tmp.write_text(data, encoding="utf-8")
    os.replace(tmp, p)
    return {"ok": True, "path": _rel(base, p),
            "bytes": len(data.encode("utf-8"))}


def list_dir(path: str = "", *, repo: Path | str | None = None,
             depth: int = 2) -> dict[str, Any]:
    base = Path(repo).resolve() if repo else None
    if base is None:
        return {"ok": False, "why": "没有仓库根"}
    try:
        root = _under(base, path)
    except ValueError as e:
        return {"ok": False, "why": str(e)}
    if not root.is_dir():
        return {"ok": False, "why": "目录不存在"}

    def walk(d: Path, lv: int) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        try:
            ents = sorted(d.iterdir(), key=lambda x: (x.is_file(), x.name))
        except Exception:
            return out
        for e in ents:
            if e.name.startswith(".") or e.name in SKIP_DIRS:
                continue
            if e.is_dir():
                node = {"name": e.name, "path": _rel(base, e), "type": "dir"}
                if lv < depth:
                    node["children"] = walk(e, lv + 1)
                out.append(node)
            else:
                out.append({"name": e.name, "path": _rel(base, e),
                            "type": "file", "size": e.stat().st_size})
        return out

    return {"ok": True, "root": _rel(base, root) or ".", "items": walk(root, 0)}


def ns_fns(scene_id: str) -> dict[str, Any]:
    """给 local_agent._ns_base 注入的原语（repo 已绑定，学生不用传路径根）。"""
    base = repo_of(scene_id)
    if base is None:
        return {}
    # 会话 id 在这里**取值并钉进闭包**：ns 是建的时候建的，exec 时可能已经
    # 换到 to_thread（contextvar 不跟过去），调用时再读就会读到空。
    _sess = current_session()
    return {
        "run_cmd": lambda cmd, cwd="", timeout=TIMEOUT_DEFAULT: run(
            cmd, repo=base, cwd=cwd, timeout=timeout),
        "run_tests": lambda pattern="", cwd="", timeout=180: run_tests(
            pattern, repo=base, cwd=cwd, timeout=timeout),
        "check_file": lambda path: check(path, repo=base),
        "write_file": lambda path, content: write_file(path, content, repo=base),
        "read_text": lambda path, max_bytes=MAX_READ: read_text(
            path, repo=base, max_bytes=max_bytes),
        "list_dir": lambda path="", depth=2: list_dir(path, repo=base, depth=depth),
        # 常驻服务 + 本机探测：与 opencode 的 shell `background` 同构 ——
        # 起服务不阻塞（拿回 port/sid），验证靠 http_get 拿 status/body，
        # 日志靠 serve_log 读尾巴，不用把 stdout 攒在内存里等它结束。
        "serve_start": lambda cmd, cwd="", port=None: serve_start(
            cmd, repo=base, cwd=cwd, port=port, scene_id=scene_id,
            session=_sess),
        "serve_list": lambda: serve_list(scene_id=scene_id,
                                         session=_sess if _sess else None),
        "serve_log": lambda sid, lines=80: serve_log(
            sid, lines=lines, scene_id=scene_id),
        "serve_stop": lambda sid: serve_stop(
            sid, scene_id=scene_id, session=_sess),
        "http_get": lambda url, method="GET", data="", headers=None, timeout=HTTP_TIMEOUT: http_get(
            url, method=method, data=data, headers=headers,
            timeout=timeout, scene_id=scene_id),
        # 调研 + 拉仓库（2026-11-25 用户拍板）：fetch 只出公网（GitHub API /
        # 文档页 / raw 文件），repo_clone 只到 git 托管站白名单（--depth 1）。
        # 都不经 shell、都过公网 IP 检查；gate 不认它们（判据冻结）。
        "fetch": lambda url, method="GET", headers=None, data="", timeout=FETCH_TIMEOUT: fetch(
            url, method=method, headers=headers, data=data, timeout=timeout),
        "repo_clone": lambda url, dest="", timeout=180: repo_clone(
            url, repo=base, dest=dest, timeout=timeout),
    }


def gate(scene_id: str, claim: dict[str, Any]) -> tuple[bool, str]:
    """机检：claim["run"] 里给了 cmd 就真跑（与 ns 同一个执行器）。

    没给 cmd 时返回 (True, "") 交给 verify_code_ref 的 refs 判定 —— 本函数
    只补「编译器环境」这一类证据，不改既有口径。

    判据口径在 Phase1 就冻结（2026-11-25 用户：「判据一行不加改，判据这是
    phase1 就冻结的事情和承诺」）—— serve/http_get 只是学生手上的工具，
    不是新证据类型，这里不认 http。
    """
    run_spec = (claim or {}).get("run") if isinstance(claim, dict) else None
    cmd = str((run_spec or {}).get("cmd") or "").strip() if isinstance(
        run_spec, dict) else ""
    if not cmd:
        return True, ""
    base = repo_of(scene_id)
    if base is None:
        return False, "场景没有声明代码仓库（data_source 指向目录），无法真跑"
    res = run(cmd, repo=base,
              cwd=str((run_spec or {}).get("cwd") or ""),
              timeout=int((run_spec or {}).get("timeout") or 120))
    if not res.get("ok"):
        return False, (f"真跑未过：exit {res.get('code')}｜"
                       f"{(res.get('stderr') or res.get('why') or '')[-200:]}")
    expect = str((run_spec or {}).get("expect") or "").strip()
    if expect:
        flat = re.sub(r"\s+", "", expect)
        if flat not in re.sub(r"\s+", "", str(res.get("stdout") or "")):
            return False, f"输出不含期望片段：{flat[:80]}"
    return True, ""


# --------------------------------------------------------------------------
# 给骨架生成器的环境观察面（与 G 场景的 gta_env.env_block 同构）
# --------------------------------------------------------------------------
_CODE_SUFFIX = (".py", ".pyi", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx",
                ".go", ".rs", ".c", ".h", ".cpp", ".hpp", ".java", ".kt",
                ".json", ".toml", ".yaml", ".yml", ".md", ".txt", ".cfg",
                ".ini", ".cs", ".rb", ".php", ".sh")


def _tree_lines(root: Path, limit: int = 140, depth: int = 3) -> list[str]:
    """文件树（剪掉 .git/node_modules 这类），只列路径。"""
    out: list[str] = []

    def walk(d: Path, lv: int) -> None:
        if lv > depth or len(out) >= limit:
            return
        try:
            entries = sorted(d.iterdir(), key=lambda p: (p.is_file(), p.name))
        except Exception:
            return
        for e in entries:
            if len(out) >= limit:
                return
            if e.name.startswith("."):
                continue
            if e.is_dir():
                if e.name in SKIP_DIRS:
                    continue
                out.append(_rel(root, e) + "/")
                walk(e, lv + 1)
            else:
                out.append(_rel(root, e))

    walk(root, 0)
    if len(out) >= limit:
        out = out[:limit] + ["…（还有更多，未全列）"]
    return out


def _named_files(question: str, root: Path, limit: int = 3) -> list[Path]:
    """题面点名的文件（真实存在才返回）。"""
    seen: list[Path] = []
    for m in re.findall(r"[A-Za-z0-9_][\w./-]*\.[A-Za-z0-9]{1,6}", str(question or "")):
        rel = m.strip("./")
        if not rel or ".." in Path(rel).parts:
            continue
        if not rel.lower().endswith(_CODE_SUFFIX):
            continue
        p = root / rel
        try:
            if p.is_file() and p.resolve().relative_to(root) and p not in seen:
                seen.append(p)
        except Exception:
            continue
        if len(seen) >= limit:
            break
    return seen


TOOL_DOC = """【这一轮你手上有什么工具（Phase2 才会真正执行；Phase1 只交承诺）】
  read_text(path)                 读仓库内任意文本文件
  list_dir(path="", depth=2)      列目录
  write_file(path, content)       写/改文件
  run_cmd(cmd, cwd="")            在仓库内跑命令（python / pytest / node / npm /
                                  go / make / git / 各语言编译器…）
  run_tests(pattern="", cwd="")   跑 pytest
  check_file(path)                语法与静态检查
  serve_start(cmd, cwd="", port=None)
                                  后台起一个常驻服务（web/后端）。不用写 `&`；
                                  返回 id/port/是否已在监听，命令里写 {port} 会
                                  替换成分到的端口。**必须只绑 127.0.0.1**，
                                  绑 0.0.0.0 会被立刻停掉
  serve_list()                    本场景在跑的服务
  serve_log(sid, lines=80)        看服务日志末尾（起不来先看这里）
  serve_stop(sid)                 停服务（不收会一直占端口）
  http_get(url, method="GET", data="", headers=None)
                                  请求本机服务，返回 status/headers/body ——
                                  你用它看服务到底通没通；只能访问
                                  127.0.0.1:8900-8999（不支持 curl/wget 外发）
  fetch(url, method="GET", headers=None)
                                  抓一次**公网** http(s) 资源（调研：GitHub
                                  API / 文档页 / raw 文件）。返回
                                  status/headers/body（正文最多 256KB）；
                                  内网/回环地址会被拒绝，不支持 curl/wget
  repo_clone(url, dest="")
                                  git clone --depth 1，只到
                                  github.com / gitlab.com / gitee.com 这类
                                  git 托管站；落到仓库根内的新目录，返回
                                  files 数。仓库太大（单文件>256MB）会失败
⚠️ 这些工具在 Phase1 **不执行**：你不需要（也不能）现在就去读或跑，只需在承诺里
写清「用哪个工具、对哪个路径、跑什么、看到什么输出才算过」。"""


def env_block(scene_id: str = "", question: str = "",
              with_content: bool = True) -> str:
    """把「这个场景里有什么」摆给 Prompt 的某一侧。

    两种口径（2026-11-25 用户定：**材料的作用只是让学生清楚有什么工具**）：
      · with_content=True  —— 给**骨架生成器**（出题者）：文件树 + 题面点名文件
        的原文。出题者看不见环境就会拆出不存在的落点（同 Voyager
        render_observation 的教训），也会问出「第几行」这种答不了的问题。
      · with_content=False —— 给**Phase1 学生**（答题者）：文件树 + 工具清单。
        学生不该白拿答案，只需要知道「有哪些文件可操作、手上有哪些工具」，
        于是承诺自然写成「用 read_text 读 X 定位，改 Y，run_tests 看 2 passed」。

    为什么必须有它（2026-11-25 实测）：DEV 不喂时骨架拆出
    `add_function_location`（add 在第几行）/ `current_add_logic`（当前实现是什么）
    这类**只能读盘才知道**的维度；而 Phase1 按原版契约不执行、不取数，学生只能
    交承诺 → 判官逐条核结论 → 连 3 轮 0/4，永远进不到 Phase2。
    """
    root = repo_of(scene_id)
    if root is None or not root.is_dir():
        return ""
    lines = [f"代码仓库根：{root}",
             "仓库里的文件（实查；下面没列到的不等于不存在，但**列出来的就是真有的**）："]
    lines += ["  " + x for x in _tree_lines(root)]
    if with_content:
        for p in _named_files(question, root):
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
            except Exception:
                continue
            if len(text) > 1800:
                text = text[:1800] + "\n…（截断）"
            lines.append(f"\n【题面点名的文件：{_rel(root, p)}（原文）】\n{text}")
        lines.append(
            "\n⚠️ 本场景是**代码仓库**，Phase1 只交承诺：不执行、不读盘、不跑测试。"
            "所以维度必须是「承诺可答」的 —— 问「你打算改哪里、改成什么、按什么标准"
            "验证」，**不要**问「当前第几行写的是什么」「现有实现具体是什么」这类"
            "只有真去读文件/真跑一次才知道的事实（那样学生只能答「我打算去看」，"
            "判官逐条核结论时一条都过不了）。")
    else:
        lines.append("\n" + TOOL_DOC)
    return "\n".join(lines)


# --------------------------------------------------------------------------
# 后台服务（serve）：常驻进程 + 存活探测 + 停止 + 反代入口
# --------------------------------------------------------------------------
# 为什么需要它（2026-11-25 用户「加上吧」）：run() 是同步等待，`http.server`
# 这类常驻进程只能等到超时被杀 —— 后端代码能写能测，但「起来点一下」做不到。
# serve 与 run 共用同一套白名单 / 仓库锁 / 剔除密钥，只是把子进程放后台并
# 单独记账（registry.json）：正常重启由 systemd 连坐收掉整个 cgroup（不留孤儿），
# 面板被 kill -9 而子进程逃出去时，还能按 pid+启动时刻认回来停掉。
# 学习会话（2026-11-25 用户：「它随着启动/停止学习循环存活」）：服务既不跟
# 面板 unit 绑，也不跨会话漂 —— 一轮学习开始时 set，结束时 stop_session 收光。
# 用 ContextVar 而不是全局：同一进程里可能并行跑几个会话（一个仓库绑几个会话），
# 全局会串。`ns_fns()` 在**建命名空间那一刻**取值、由闭包带进学生代码，所以
# 即使 exec 被挪到 to_thread 也不丢。
_SESSION: ContextVar[str] = ContextVar("mve_code_session", default="")


def set_session(sid: str):
    """学习循环开始时登记本轮会话 id（返回 token，结束按它 reset）。"""
    return _SESSION.set(str(sid or ""))


def reset_session(token: Any) -> None:
    try:
        _SESSION.reset(token)
    except Exception:
        pass


def current_session() -> str:
    return str(_SESSION.get() or "")


SERVE_DIR = Path(os.environ.get("MVE_WB_SERVE_DIR")
                 or (str(os.environ.get("MVE_WB_ROOT") or "/tmp") + "/.wb_serve"))
SERVE_MAX = 4                       # 同时最多 4 个（VPS 只有 3G 内存）
SERVE_PORTS = (8900, 8999)          # 自动分配区间
SERVE_WAIT = 20                     # 起服务后最多等多久看它监听
_SERVE_LOCK = threading.Lock()


def _sdir() -> Path:
    """服务日志目录（面板会把它指到工作区的 .wb_serve，这里兼容 str）。"""
    return Path(SERVE_DIR)


def _serve_reg_path() -> Path:
    d = _sdir()
    d.mkdir(parents=True, exist_ok=True)
    return d / "registry.json"


def _serve_reg() -> dict[str, dict]:
    try:
        d = json.loads(_serve_reg_path().read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _serve_reg_save(reg: dict[str, dict]) -> None:
    try:
        p = _serve_reg_path()
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(reg, ensure_ascii=False, indent=1), "utf-8")
        os.replace(tmp, p)
    except Exception:
        pass


def _port_open(port: int) -> bool:
    if not port:
        return False
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=0.35):
            return True
    except Exception:
        return False


def _pid_ticks(pid: int) -> int:
    """进程启动时刻（/proc/<pid>/stat 第 22 字段），用来防 pid 复用误认。"""
    try:
        raw = Path(f"/proc/{int(pid)}/stat").read_text(encoding="utf-8")
        return int(raw.rsplit(")", 1)[1].split()[19])
    except Exception:
        return 0


def _pid_alive(pid: int, ticks: int = 0) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except Exception:
        return False
    # 僵尸进程 kill(pid,0) 照样成功（我们是父进程，没 wait 之前它一直在），
    # 不排除的话 SIGTERM 之后永远判「还活着」，就会白等 3 秒再 SIGKILL。
    try:
        raw = Path(f"/proc/{int(pid)}/stat").read_text(encoding="utf-8")
        fields = raw.rsplit(")", 1)[1].split()
        if fields and fields[0] in ("Z", "X", "x"):
            return False
        if ticks and int(fields[19]) != int(ticks):
            return False
    except Exception:
        pass
    return True


def _group_pids(pgid: int) -> list[int]:
    """同进程组里的所有 pid（npm run dev 这类是 sh 起 node，监听在子进程上）。"""
    out: list[int] = []
    try:
        names = os.listdir("/proc")
    except Exception:
        return out
    for d in names:
        if not d.isdigit():
            continue
        try:
            fields = Path(f"/proc/{d}/stat").read_text(
                encoding="utf-8").rsplit(")", 1)[1].split()
            if int(fields[2]) == int(pgid):
                out.append(int(d))
        except Exception:
            continue
    return out


def _listening_addrs(pids: list[int]) -> list[tuple[str, int]]:
    """这些进程正在监听的 (地址, 端口)。用来判断有没有绑到公网网卡上。"""
    inodes: set[str] = set()
    for pid in pids:
        try:
            fds = os.listdir(f"/proc/{int(pid)}/fd")
        except Exception:
            continue
        for fd in fds:
            try:
                target = os.readlink(f"/proc/{int(pid)}/fd/{fd}")
            except Exception:
                continue
            m = re.match(r"socket:\[(\d+)\]", target)
            if m:
                inodes.add(m.group(1))
    if not inodes:
        return []
    out: list[tuple[str, int]] = []
    for fn in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            lines = Path(fn).read_text(encoding="utf-8").splitlines()[1:]
        except Exception:
            continue
        for ln in lines:
            f = ln.split()
            if len(f) < 10 or f[3] != "0A" or f[9] not in inodes:
                continue
            hex_addr, hex_port = f[1].split(":")
            try:
                ip = _hex_ip(hex_addr)
            except Exception:
                continue
            out.append((ip, int(hex_port, 16)))
    return out


def _hex_ip(hexs: str) -> str:
    raw = bytes.fromhex(hexs)
    if len(raw) == 4:
        return ".".join(str(b) for b in raw[::-1])
    groups = b"".join(raw[i:i + 4][::-1] for i in range(0, 16, 4))
    return socket.inet_ntop(socket.AF_INET6, groups)


def _is_loopback(ip: str) -> bool:
    return (ip.startswith("127.") or ip in ("::1", "::ffff:127.0.0.1")
            or ip.startswith("::ffff:127."))


def _pre_exec_serve():
    """常驻进程的 rlimit：不限 CPU 时间（那是服务不是脚本），只压内存与文件。"""
    def _f() -> None:
        try:
            import resource
            cap = 1280 * 1024 * 1024
            resource.setrlimit(resource.RLIMIT_AS, (cap, cap))
            resource.setrlimit(resource.RLIMIT_FSIZE,
                               (64 * 1024 * 1024, 64 * 1024 * 1024))
            resource.setrlimit(resource.RLIMIT_NOFILE, (4096, 4096))
        except Exception:
            pass
    return _f


def _kill_group(pid: int) -> str:
    try:
        pgid = os.getpgid(pid)
    except Exception:
        pgid = pid
    for sig, wait in ((signal.SIGTERM, 3.0), (signal.SIGKILL, 2.0)):
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            return "gone"
        except Exception:
            try:
                os.kill(pid, sig)
            except Exception:
                return "gone"
        t0 = time.time()
        while time.time() - t0 < wait:
            if not _pid_alive(pid):
                return "term" if sig == signal.SIGTERM else "kill"
            time.sleep(0.15)
    return "kill"


def _serve_tail(log: Path, lines: int = 40) -> str:
    try:
        raw = log.read_bytes()[-120_000:]
        text = raw.decode("utf-8", "replace")
        return "\n".join(text.splitlines()[-max(1, int(lines)):])
    except Exception:
        return ""


def serve_list(scene_id: str = "", session: str | None = None) -> list[dict[str, Any]]:
    """在跑的服务（顺带清掉已死的记录，避免面板一直显示幽灵服务）。

    scene_id 非空时只回**本场景**起的服务：学生侧不该看见、也不该停别人的
    服务（同机多场景共存时 registry 是共用的）。session 同理：给 None 不过滤
    （面板按会话分组用），给 "" 只看没有会话归属的（人手起的）。
    """
    with _SERVE_LOCK:
        reg = _serve_reg()
        dirty = False
        out: list[dict[str, Any]] = []
        for sid, rec in list(reg.items()):
            pid = int(rec.get("pid") or 0)
            if not _pid_alive(pid, int(rec.get("ticks") or 0)):
                reg.pop(sid, None)
                dirty = True
                continue
            if scene_id and str(rec.get("scene") or "") != str(scene_id):
                continue
            if session is not None and str(rec.get("session") or "") != str(session):
                continue
            r = dict(rec)
            r["id"] = sid
            r["alive"] = True
            addrs = _listening_addrs(_group_pids(pid) or [pid])
            r["addrs"] = sorted({f"{a}:{p}" for a, p in addrs})
            r["public"] = sorted({a for a, _p in addrs if not _is_loopback(a)})
            r["port_open"] = _port_open(int(rec.get("port") or 0))
            r["uptime"] = int(time.time() - float(rec.get("started") or time.time()))
            out.append(r)
        if dirty:
            _serve_reg_save(reg)
    return sorted(out, key=lambda x: int(x.get("port") or 0))


def serve_start(cmd: str, *, repo: Path | str | None = None, cwd: str = "",
                port: int | None = None, scene_id: str = "",
                session: str = "", wait: int = SERVE_WAIT) -> dict[str, Any]:
    """在仓库里后台起一个服务，返回回执（与 run 同一套白名单与仓库锁）。"""
    ok, why = check_cmd(cmd)
    if not ok:
        return {"ok": False, "why": why, "cmd": cmd}
    base = Path(repo).resolve() if repo else None
    if base is None or not base.is_dir():
        return {"ok": False, "why": "没有仓库根（场景 data_source 未指向目录）"}
    try:
        work = _under(base, cwd)
    except ValueError as e:
        return {"ok": False, "why": str(e)}
    if not work.is_dir():
        return {"ok": False, "why": "工作目录不存在"}

    with _SERVE_LOCK:
        reg = {k: v for k, v in _serve_reg().items()
               if _pid_alive(int(v.get("pid") or 0), int(v.get("ticks") or 0))}
        if len(reg) >= SERVE_MAX:
            return {"ok": False, "why": f"同时在跑的服务最多 {SERVE_MAX} 个，先停一个"}

        want = int(port or 0)
        if not want:
            m = (re.search(r"--port[= ](\d{2,5})\b", cmd)
                 or re.search(r":(\d{4,5})\b", cmd)
                 or re.search(r"(\d{4,5})\s*$", cmd.strip()))
            want = int(m.group(1)) if m else 0
        if want and _port_open(want):
            return {"ok": False, "why": f"端口 {want} 已被占用"}
        if not want:
            for p in range(SERVE_PORTS[0], SERVE_PORTS[1] + 1):
                if not _port_open(p):
                    want = p
                    break
            if not want:
                return {"ok": False, "why": "8900-8999 没有空闲端口"}

        # 命令里写 {port} 就用分到的端口（推荐：python serve.py {port}）
        cmd = str(cmd).replace("{port}", str(want))

        sid = f"svc-{want}"
        log = _sdir() / f"{sid}.log"
        cmd_use = _cmd_use(cmd)
        try:
            _sdir().mkdir(parents=True, exist_ok=True)
            fh = open(log, "ab", buffering=0)
            fh.write((f"\n=== {time.strftime('%F %T')} :: {cmd} "
                      f"(cwd={_rel(base, work) or '.'}) ===\n").encode())
            proc = subprocess.Popen(
                cmd_use, shell=True, cwd=str(work),
                stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                env=_clean_env(), start_new_session=True,
                preexec_fn=_pre_exec_serve(), close_fds=True)
            fh.close()
        except Exception as e:
            return {"ok": False, "why": f"起不来：{type(e).__name__}: {e}"}

        t0 = time.time()
        listening = False
        while time.time() - t0 < max(2, int(wait)):
            if proc.poll() is not None:
                break
            if _port_open(want):
                listening = True
                break
            time.sleep(0.25)
        code = proc.poll()
        if code is not None:
            return {"ok": False, "why": f"进程立刻退出（exit {code}）",
                    "log": _serve_tail(log, 40), "cmd": cmd, "port": want}

        # 只允许绑本机：这台 VPS 没有防火墙，`python -m http.server` 默认
        # 0.0.0.0:8000 就是公网可读的目录列表。面板有口令、它没有。
        pids = _group_pids(proc.pid) or [proc.pid]
        addrs = _listening_addrs(pids)
        public = sorted({a for a, _p in addrs if not _is_loopback(a)})
        if public:
            _kill_group(proc.pid)
            return {"ok": False,
                    "why": (f"服务监听在 {', '.join(public)}（公网可达），已停掉。"
                            f"请改成只绑本机，例如 "
                            f"`python -m http.server {want} --bind 127.0.0.1`"),
                    "log": _serve_tail(log, 20), "cmd": cmd, "port": want}

        rec = {"id": sid, "pid": proc.pid, "ticks": _pid_ticks(proc.pid),
               "cmd": cmd, "cmd_use": cmd_use, "cwd": _rel(base, work),
               "port": want, "started": round(t0), "log": str(log),
               "scene": str(scene_id or ""), "repo_root": str(base),
               "session": str(session or ""),
               "listening": listening}
        reg[sid] = rec
        _serve_reg_save(reg)

    note = ""
    if not listening:
        note = (f"进程在跑，但 {want} 端口上没有监听 —— 如果它该在别的端口，"
                f"把端口写进命令（如 --port {want}）或手动填端口")
    return {"ok": True, "id": sid, "pid": proc.pid, "port": want,
            "cwd": _rel(base, work), "listening": listening,
            "note": note, "url": f"/api/wb/proxy/{want}/",
            "elapsed": round(time.time() - t0, 2)}


def serve_stop(sid: str, scene_id: str = "", session: str = "") -> dict[str, Any]:
    with _SERVE_LOCK:
        reg = _serve_reg()
        rec = reg.get(str(sid or ""))
        if not rec:
            return {"ok": False, "why": "没有这个服务（可能已经停了）"}
        if scene_id and str(rec.get("scene") or "") != str(scene_id):
            return {"ok": False, "why": "这个服务不属于当前场景"}
        if session and str(rec.get("session") or "") != str(session):
            return {"ok": False, "why": "这个服务不属于当前学习会话"}
        pid = int(rec.get("pid") or 0)
        if not _pid_alive(pid, int(rec.get("ticks") or 0)):
            reg.pop(str(sid), None)
            _serve_reg_save(reg)
            return {"ok": True, "id": sid, "note": "进程早已退出，已清掉记录"}
        how = _kill_group(pid)
        reg.pop(str(sid), None)
        _serve_reg_save(reg)
    return {"ok": True, "id": sid, "how": how, "port": rec.get("port")}


def serve_stop_session(session: str) -> dict[str, Any]:
    """收掉某个学习会话起的**全部**服务（学习循环结束时调）。

    这是「服务随着启动/停止学习循环存活」的落点：正常跑完、异常退出、被人
    中途停，都走同一个 finally —— 不把常驻进程留在下一轮（下一轮的 8900
    会被上一轮的旧服务占着，学生一上手就「端口被占用」）。
    """
    sid = str(session or "")
    stopped: list[str] = []
    with _SERVE_LOCK:
        reg = _serve_reg()
        for k, rec in list(reg.items()):
            if str(rec.get("session") or "") != sid:
                continue
            pid = int(rec.get("pid") or 0)
            if _pid_alive(pid, int(rec.get("ticks") or 0)):
                _kill_group(pid)
                stopped.append(k)
            reg.pop(k, None)
        _serve_reg_save(reg)
    return {"ok": True, "session": sid, "stopped": stopped}


def serve_log(sid: str, lines: int = 80, scene_id: str = "") -> dict[str, Any]:
    rec = _serve_reg().get(str(sid or ""))
    if not rec:
        return {"ok": False, "why": "没有这个服务"}
    if scene_id and str(rec.get("scene") or "") != str(scene_id):
        return {"ok": False, "why": "这个服务不属于当前场景"}
    return {"ok": True, "id": sid, "log": _serve_tail(Path(rec["log"]), lines)}


# --------------------------------------------------------------------------
# 本机 HTTP 探测（http_get）：学生「自己起服务 → 自己点一下」的那只手
# --------------------------------------------------------------------------
# 为什么不直接放开 curl（2026-11-25 对照 opencode 后定）：opencode 的 shell
# 工具没有白名单，模型就在自己机器上 curl localhost；MVE 这台 VPS 是多场景、
# 公网可达、面板靠 basic_auth 挡着，放开 curl 等于同时放开 `-o /etc/...`、
# `file://`、`-x 代理外发` 三个面。所以只给一个**语义等价**的窄口子：
# 能对**本机已登记的服务**发一次请求，拿到 status/headers/body ——
# 「点一下看到 200 和 HTML」这个证据就够了，外发能力一点不给。
HTTP_MAX_BODY = 8000
HTTP_TIMEOUT = 10


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """不跟随跳转：3xx 原样回给调用方。

    跟随就有一条 SSRF 绕道（本机服务回 302 到外网 → 我们的客户端替它去取），
    而验证根本不需要跟随 —— 学生要看的是「它回了什么」。
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


_HTTP_OPENER = urllib.request.build_opener(_NoRedirect)


def _serve_ports() -> set[int]:
    return {int(r.get("port") or 0) for r in _serve_reg().values()}


def http_get(url: str, method: str = "GET", data: str | bytes | None = None,
             headers: dict[str, str] | None = None,
             timeout: int = HTTP_TIMEOUT, scene_id: str = "") -> dict[str, Any]:
    """请求**本机**服务（127.0.0.1:8900-8999 或 registry 里登记过的端口）。

    返回 {"ok", "status", "headers", "body", "url", "elapsed"}；连不上时
    ok=False + why —— 那本身就是「服务没起来」的机检证据。
    """
    raw = str(url or "").strip()
    try:
        u = urlsplit(raw)
    except Exception as e:
        return {"ok": False, "why": f"URL 解析失败：{e}", "url": raw}
    if u.scheme != "http":
        return {"ok": False, "why": "只支持 http://（本机服务）", "url": raw}
    host = (u.hostname or "").lower()
    if host not in ("127.0.0.1", "localhost", "::1", "[::1]"):
        return {"ok": False, "why": "只能访问本机：host 必须是 127.0.0.1 / localhost",
                "url": raw}
    try:
        port = int(u.port or 80)
    except Exception:
        return {"ok": False, "why": "端口不合法", "url": raw}
    lo, hi = SERVE_PORTS
    if not (lo <= port <= hi or port in _serve_ports()):
        return {"ok": False,
                "why": f"端口 {port} 不在 {lo}-{hi}（用 serve_start 拿端口，它会写进回执）",
                "url": raw}
    if scene_id:
        for rec in _serve_reg().values():
            if int(rec.get("port") or 0) == port and str(rec.get("scene") or "") not in ("", str(scene_id)):
                return {"ok": False, "why": f"端口 {port} 上是别的场景的服务", "url": raw}
    m = str(method or "GET").upper()
    if m not in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"):
        return {"ok": False, "why": f"不支持的方法 {m}", "url": raw}
    body = data
    if isinstance(body, str):
        body = body.encode("utf-8")
    hdrs = {str(k): str(v) for k, v in (headers or {}).items()}
    try:
        req = urllib.request.Request(raw, data=body, headers=hdrs, method=m)
    except Exception as e:
        return {"ok": False, "why": f"请求构造失败：{e}", "url": raw}
    t0 = time.time()
    try:
        with _HTTP_OPENER.open(req, timeout=max(1, int(timeout))) as resp:
            chunk = resp.read(HTTP_MAX_BODY * 4)
            text = chunk[:HTTP_MAX_BODY].decode("utf-8", "replace")
            return {"ok": True, "status": int(resp.status),
                    "headers": dict(resp.headers.items()), "body": text,
                    "body_truncated": len(chunk) > HTTP_MAX_BODY,
                    "url": raw, "method": m,
                    "elapsed": round(time.time() - t0, 3)}
    except urllib.error.HTTPError as e:
        # 4xx/5xx 也是服务真的回了话：把状态与正文交回去，别当成「连不上」。
        try:
            chunk = e.read(HTTP_MAX_BODY * 4)
        except Exception:
            chunk = b""
        return {"ok": True, "status": int(e.code),
                "headers": dict(e.headers.items()) if e.headers else {},
                "body": chunk[:HTTP_MAX_BODY].decode("utf-8", "replace"),
                "body_truncated": len(chunk) > HTTP_MAX_BODY,
                "url": raw, "method": m,
                "elapsed": round(time.time() - t0, 3)}
    except Exception as e:
        return {"ok": False,
                "why": f"连不上：{type(e).__name__}: {e}（服务没起来 / 端口不对 / 已退出）",
                "url": raw, "method": m, "elapsed": round(time.time() - t0, 3)}


# ---------------------------------------------------------------- 外发（窄口）
# 2026-11-25 用户：「现在跑不起来吗？那加吧」—— DEV 要接「调研 + 拉仓库」类
# 题（如生命游戏：查资料 → 看 GitHub → clone → 跑出动画），而 RUN_BAN 挡了
# curl/wget（ufw inactive，放开它们等于同时放开 -o /etc、file://、-x 代理三个
# 面）。这里给两个**窄口子**：fetch 只到公网 http(s)，repo_clone 只到
# git 托管站白名单，两者都不经 shell，都不碰判据（gate 仍只认 run）。
FETCH_MAX_BODY = 256 * 1024
FETCH_TIMEOUT = 20
CLONE_HOSTS = ("github.com", "codeload.github.com", "raw.githubusercontent.com",
               "objects.githubusercontent.com", "gitlab.com", "gitee.com")


def _host_public(host: str) -> tuple[bool, str]:
    """host 必须全部解析成公网地址（is_global 排除回环/私网/链路本地）。

    内网面板（172.18.0.1:8781）、metadata（169.254.169.254）、localhost 都会被
    这一道挡住 —— 这是 fetch 与 http_get 的分界：http_get 只进本机，fetch 只出公网。
    """
    import ipaddress as _ip
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception as e:
        return False, f"域名解析失败：{host}（{e}）"
    for info in infos:
        try:
            ip = _ip.ip_address(info[4][0])
        except ValueError:
            continue
        if not ip.is_global:
            return False, (f"{host} 解析到非公网地址 {ip}"
                           "（内网/回环地址禁止外发）")
    return True, ""


class _CheckedRedirect(urllib.request.HTTPRedirectHandler):
    """跟随跳转，但每一跳都重新过公网检查（防 302 绕进内网）。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        u = urlsplit(str(newurl))
        if u.scheme not in ("http", "https"):
            raise urllib.error.URLError(f"跳转到了不允许的协议 {u.scheme}")
        ok, why = _host_public(u.hostname or "")
        if not ok:
            raise urllib.error.URLError(why)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_FETCH_OPENER = urllib.request.build_opener(_CheckedRedirect)


def fetch(url: str, method: str = "GET", data: str | bytes | None = None,
          headers: dict[str, str] | None = None,
          timeout: int = FETCH_TIMEOUT) -> dict[str, Any]:
    """抓一次**公网** http(s) 资源（调研用：GitHub API / 文档页 / raw 文件）。

    与 http_get 相向：http_get 只进本机（127.0.0.1:8900-8999），fetch 只出公网。
    返回 {"ok","status","headers","body","binary","truncated","url","final_url",
    "elapsed"}；4xx/5xx 也算 ok=True（对方真的回了话），连不上才算失败。
    """
    raw = str(url or "").strip()
    try:
        u = urlsplit(raw)
    except Exception as e:
        return {"ok": False, "why": f"URL 解析失败：{e}", "url": raw}
    if u.scheme not in ("http", "https"):
        return {"ok": False, "why": f"只支持 http/https（收到 {u.scheme or '无'}）",
                "url": raw}
    host = (u.hostname or "").lower()
    if not host:
        return {"ok": False, "why": "URL 里没有主机名", "url": raw}
    ok, why = _host_public(host)
    if not ok:
        return {"ok": False, "why": why, "url": raw}
    m = str(method or "GET").upper()
    if m not in ("GET", "HEAD", "POST"):
        return {"ok": False, "why": f"不支持的方法 {m}（调研只读）", "url": raw}
    body = data
    if isinstance(body, str):
        body = body.encode("utf-8")
    hdrs = {"User-Agent": "mve-dev-fetch/1.0", **{str(k): str(v) for k, v in (headers or {}).items()}}
    try:
        req = urllib.request.Request(raw, data=body, headers=hdrs, method=m)
    except Exception as e:
        return {"ok": False, "why": f"请求构造失败：{e}", "url": raw}
    t0 = time.time()
    try:
        with _FETCH_OPENER.open(req, timeout=max(1, int(timeout))) as resp:
            chunk = resp.read(FETCH_MAX_BODY + 1)
            final = str(resp.geturl() or raw)
            ctype = str(resp.headers.get("Content-Type") or "")
            textish = any(t in ctype.lower() for t in
                          ("text", "json", "xml", "javascript", "html"))
            return {"ok": True, "status": int(resp.status),
                    "headers": {k.lower(): v for k, v in resp.headers.items()},
                    "body": chunk[:FETCH_MAX_BODY].decode("utf-8", "replace")
                            if textish else "",
                    "binary": not textish,
                    "truncated": len(chunk) > FETCH_MAX_BODY,
                    "url": raw, "final_url": final, "elapsed": round(time.time() - t0, 3)}
    except urllib.error.HTTPError as e:
        try:
            chunk = e.read(FETCH_MAX_BODY + 1)
        except Exception:
            chunk = b""
        return {"ok": True, "status": int(e.code),
                "headers": {k.lower(): v for k, v in (e.headers or {}).items()},
                "body": chunk[:FETCH_MAX_BODY].decode("utf-8", "replace"),
                "binary": False, "truncated": len(chunk) > FETCH_MAX_BODY,
                "url": raw, "final_url": raw,
                "elapsed": round(time.time() - t0, 3)}
    except Exception as e:
        return {"ok": False,
                "why": f"请求失败：{type(e).__name__}: {e}",
                "url": raw, "elapsed": round(time.time() - t0, 3)}


def _pre_exec_clone():
    """clone 的资源线：FSIZE 放宽到 256MB（--depth 1 的 pack 是单个文件），
    其余与 _pre_exec 同款。"""
    def _f() -> None:
        try:
            import resource
            cap = 1536 * 1024 * 1024
            resource.setrlimit(resource.RLIMIT_AS, (cap, cap))
            resource.setrlimit(resource.RLIMIT_FSIZE,
                               (256 * 1024 * 1024, 256 * 1024 * 1024))
            resource.setrlimit(resource.RLIMIT_NOFILE, (1024, 1024))
        except Exception:
            pass
    return _f


def repo_clone(url: str, *, repo: Path | str | None = None, dest: str = "",
               timeout: int = 180) -> dict[str, Any]:
    """git clone --depth 1，只到 git 托管站白名单，目标必须落在仓库根内。

    不走 run_cmd：git 命令行本身没有外发面（https 拉取），但 clone 写盘体量
    超出 run 的 64MB FSIZE，且不应被学生命令拼接。返回 {ok,dest,stderr,...}。
    """
    raw = str(url or "").strip()
    try:
        u = urlsplit(raw)
    except Exception as e:
        return {"ok": False, "why": f"URL 解析失败：{e}"}
    if u.scheme != "https":
        return {"ok": False, "why": f"只支持 https://（收到 {u.scheme or '无'}）"}
    host = (u.hostname or "").lower()
    if host not in CLONE_HOSTS:
        return {"ok": False, "why": (f"只许 clone 这些站：{', '.join(CLONE_HOSTS)}"
                                     f"（收到 {host}）")}
    base = Path(repo) if repo is not None else None
    if base is None:
        return {"ok": False, "why": "没有仓库根（data_source 未指向目录）"}
    base = base.resolve()
    name = (u.path or "").rstrip("/").rsplit("/", 1)[-1]
    if name.endswith(".git"):
        name = name[:-4]
    dest_rel = str(dest or "").strip() or name
    if not dest_rel or dest_rel.strip("/") in ("", "."):
        return {"ok": False, "why": "目标目录名不合法（不能是仓库根本身）"}
    target = (base / dest_rel.strip("/")).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        return {"ok": False, "why": f"目标 {dest_rel} 越出仓库根"}
    if target.exists() and any(target.iterdir()):
        return {"ok": False, "why": f"目标目录 {dest_rel} 已存在且非空（换个 dest 或先删）"}
    argv = ["git", "clone", "--depth", "1", "--single-branch", raw, str(target)]
    t0 = time.time()
    try:
        cp = subprocess.run(argv, cwd=str(base), env=_clean_env(),
                            preexec_fn=_pre_exec_clone(),
                            capture_output=True, text=True,
                            timeout=max(10, int(timeout)))
    except subprocess.TimeoutExpired:
        return {"ok": False, "why": f"clone 超时（>{timeout}s，试试更小的仓库）",
                "url": raw, "dest": dest_rel}
    except Exception as e:
        return {"ok": False, "why": f"clone 失败：{type(e).__name__}: {e}", "url": raw}
    if cp.returncode != 0:
        return {"ok": False, "code": cp.returncode, "url": raw, "dest": dest_rel,
                "why": (cp.stderr or cp.stdout or "git 退出非零")[-400:]}
    n_files = sum(1 for _ in target.rglob("*") if _.is_file())
    return {"ok": True, "dest": dest_rel, "files": n_files, "url": raw,
            "elapsed": round(time.time() - t0, 3),
            "stderr": (cp.stderr or "")[-300:]}
