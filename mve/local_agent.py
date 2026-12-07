#!/usr/bin/env python3
"""本机执行层：普通用户的「数据源就是本机」。

用户 2026-10-19：「对于普通用户而言，数据源就是本机不是吗，这个你要好好学习猫娘计划了」。

对照猫娘（N.E.K.O）：它的工具层里没有"数据库"这一档 —— app_launcher（启动本机
应用）、lifekit、music、web_search、wechat 全是**本机/外部能力**，用户不需要先
配一个库；插件即能力，能力即本机。

所以 MVE 的场景后端只有两类：
  · Scene A（VLML 数据域）→ VLML 工具集 + rib 库（SQL）
  · 其它场景 → **本机**：场景目录里的文件（csv/json/duckdb）+ 本机只读原语

本模块给非 VLML 场景一个「本机原语 + 写代码执行」的执行层（原版 Voyager 就是
写代码调 control_primitives，不是写 SQL）：

    list_files(path="", pattern="*")     列文件（**只在场景目录内**）
    read_file(path, max_bytes=200_000)   读文本（限定只读、限长）
    read_json(path)                      读 JSON 并解析（别逼模型自己解析）
    query_sql(sql)                        仅当本机场景目录里有 .duckdb 时可用

安全边界（必须守）：
  · 只读：不提供 write/delete/exec；
  · 路径限制在**场景目录**内（2026-10-29 用户拍板：应用工作区不再可读 ——
    学习循环只能读你给它的数据，读不到应用自己的源码）；禁止跳出（.. 与
    绝对路径都做校验）；**不碰操作者的家目录** —— 用户 2026-10-19：「一般
    用户下载下来放本机用啊，不需要我的本机数据的」；
  · 模型写的代码在受限命名空间里跑：禁 `import`、禁 `__builtins__` 逃逸；
  · 单次执行有超时（线程 + join）。

诚实：这里不做"什么都能干"的通用 agent —— 只给这三个原语。取不到就如实报
（`ok=False` + why），绝不编造。
"""

from __future__ import annotations

import asyncio
import datetime
import decimal
import fnmatch
import json
import os
import re
import sys as _sys
from pathlib import Path
from typing import Any

_APP_ROOT = Path(__file__).resolve().parent.parent   # 应用自己的工作区（= 用户下载后放的那份）
_MAX_BYTES = 200_000


# ---------------------------------------------------------------------------
# 原语（只读、路径受限）
# ---------------------------------------------------------------------------
def _is_sensitive(p: Path) -> bool:
    """密钥类文件 → 一律不读、不列（2026-10-29 用户问「它能读到我代码吗」时查出来）。

    实测漏洞：可读根包含应用工作区（/root/mve），于是模型写一句
    `read_file("/root/mve/mve/.env")` 就能把 ZHIPU_API_KEY 读进上下文，
    再经材料账/判官/技能库/面板日志散出去 —— 而它做这件事**不需要任何恶意**，
    只要「想看看配置是怎么写的」就够了。

    挡的是密钥形态，不是业务数据：.env / 私钥 / 证书 / 凭据文件。
    `.env.example` 这种模板也一起挡（拿它判不出真实值，挡了省得解释）。
    """
    n = p.name.lower()
    if n == ".env" or n.startswith(".env."):
        return True
    if n in (".netrc", ".pgpass", ".npmrc", ".pypirc", "id_rsa", "id_dsa",
             "id_ecdsa", "id_ed25519", ".git-credentials"):
        return True
    if p.suffix.lower() in (".key", ".pem", ".p12", ".pfx", ".keystore",
                            ".jks", ".kdbx"):
        return True
    if p.suffix.lower() in (".json", ".yaml", ".yml", ".ini", ".cfg", ".conf",
                           ".toml", ".txt"):
        if any(k in n for k in ("credential", "secret", "apikey", "api_key",
                                "access_key", "token")):
            return True
    return False


# 遍历时直接跳过的目录：不是数据，进去只会把模型带进二进制/依赖树
_SKIP_DIRS = {".git", ".venv", "venv", "__pycache__", "node_modules",
              ".mypy_cache", ".pytest_cache", ".idea"}


def _extra_roots() -> list[Path]:
    """显式授权的额外只读根（env `MVE_READ_ROOTS`，冒号/分号分隔）。

    默认空 —— 想让它读某份代码/文档，就**放进场景目录**，或者在这里点名
    授权一个目录（如 `MVE_READ_ROOTS=/srv/docs`）。默认敞着整个工作区是
    2026-10-29 那个漏洞的根子，所以这里改成"不点名就不给"。
    """
    raw = str(os.environ.get("MVE_READ_ROOTS") or "").strip()
    if not raw:
        return []
    out: list[Path] = []
    for s in raw.replace(";", ":").split(":"):
        s = s.strip()
        if not s:
            continue
        try:
            out.append(Path(s).expanduser().resolve())
        except Exception:
            continue
    return out


def _roots(scene_dir: str) -> list[Path]:
    """允许的根 = **场景目录**（+ env 显式授权的额外根）。

    ⚠️ 刻意不含 `Path.home()`（用户 2026-10-19 纠正：一般用户是把应用下载下来
    放本机用，**不需要**让程序去翻操作者的私人文件）。「数据源就是本机」指的是
    「应用就跑在这台机器上，数据在它自己的工作区里」，不是"去读我的家目录"。

    ⚠️ **也不含应用工作区**（2026-10-29 用户拍板 B 方案）：原来可读根含
    `/root/mve`，于是 `read_file("mve/.env")` 读得到密钥。用户选了"只能读我
    给它的数据" —— 学习循环读不到应用自己的源码。想让它读某份代码，
    放进场景目录，或用 MVE_READ_ROOTS 点名授权。
    """
    out: list[Path] = []
    for p in [str(scene_dir or "")] + [str(x) for x in _extra_roots()]:
        if not p:
            continue
        try:
            rp = Path(p).expanduser().resolve()
        except Exception:
            continue
        if rp not in out:
            out.append(rp)
    return out


def _resolve_under(path: str, scene_dir: str) -> Path:
    p = Path(str(path or "")).expanduser()
    if not p.is_absolute():
        p = Path(scene_dir or ".") / p
    p = p.resolve()
    for r in _roots(scene_dir):
        try:
            p.relative_to(r)
            break
        except ValueError:
            continue
    else:
        raise PermissionError(f"路径不在场景目录内：{p}")
    if _is_sensitive(p):
        raise PermissionError(
            f"不读密钥类文件：{p.name}（.env/私钥/凭据不在可读范围 —— "
            "这不是数据源，读了也只会在上下文和日志里散出去）")
    return p


def list_files(scene_dir: str, path: str = "", pattern: str = "*",
               limit: int = 200) -> list[dict[str, Any]]:
    base = _resolve_under(path or ".", scene_dir)
    if not base.exists():
        raise FileNotFoundError(str(base))
    rows = []
    targets = [base] if base.is_file() else sorted(base.iterdir())
    for f in targets:
        if not fnmatch.fnmatch(f.name, str(pattern or "*")):
            continue
        # 密钥类不列（连"存在"都不用告诉它）；.git/.venv 这类不是数据，
        # 列出来只会把模型带进依赖树和二进制对象
        if _is_sensitive(f):
            continue
        if f.is_dir() and f.name in _SKIP_DIRS:
            continue
        try:
            st = f.stat()
        except OSError:
            continue
        rows.append({"path": str(f), "name": f.name,
                     "is_dir": f.is_dir(), "size": int(st.st_size),
                     "mtime": int(st.st_mtime)})
        if len(rows) >= max(1, int(limit)):
            break
    return rows


def read_file(scene_dir: str, path: str, max_bytes: int = _MAX_BYTES) -> dict[str, Any]:
    p = _resolve_under(path, scene_dir)
    if not p.is_file():
        raise FileNotFoundError(str(p))
    n = min(int(max_bytes or _MAX_BYTES), 5_000_000)
    raw = p.read_bytes()[:n]
    text = raw.decode("utf-8", errors="replace")
    return {"path": str(p), "bytes": len(raw), "text": text}


def query_sql(scene_dir: str, sql: str, db_path: str = "") -> dict[str, Any]:
    """查 .duckdb（只读）：优先用场景契约里的 db_path，否则找场景目录里的库。

    `db_path` 是「抄 DeepSeek 原理」的那一半（2026-10-29 用户拍板）：DeepSeek
    只有一个执行工具（code interpreter），SQL 只是代码里的一行 —— 所以场景库
    形态也该能在代码里 query_sql(...) 查自己的库，而不是只有旁边一条 SQL 专用
    通道。场景库的 duckdb 常在 scene_data/<别的目录>/（B 在 P、C 在 C），
    只 glob scene_dir 会认不到。
    """
    _want = str(db_path or "").strip()
    dbs = [Path(_want)] if _want and Path(_want).suffix == ".duckdb" else []
    if not dbs:
        dbs = sorted(Path(scene_dir).glob("*.duckdb")) if scene_dir else []
    if not dbs:
        raise FileNotFoundError(
            f"没有可查的 .duckdb：{scene_dir or '（无场景目录）'}"
            f"（场景里放一个库、或给 query_sql 传 db_path 即可）")
    import duckdb
    con = duckdb.connect(str(dbs[0]), read_only=True)
    try:
        # 关掉外部文件访问（2026-10-29 实测：DuckDB 的 read_text/read_csv 能读
        # 任意路径 —— 一句 `SELECT * FROM read_text('/root/mve/mve/.env')` 就绕过
        # 了 read_file 的密钥守卫。read_only 不防这个，必须关 external access；
        # 库内表照常查（SET 后 COUNT(*) 实测正常）。
        try:
            con.execute("SET enable_external_access=false")
        except Exception:
            pass
        cur = con.execute(sql)
        cols = [d[0] for d in (cur.description or [])]
        return {"columns": cols, "rows": cur.fetchall(),
                "db": str(dbs[0])}
    finally:
        try:
            con.close()
        except Exception:
            pass


def read_json(scene_dir: str, path: str) -> Any:
    """读 JSON 文件并解析（普通用户的数据大多是 .json，不该逼模型自己解析）。"""
    import json as _json
    raw = read_file(scene_dir, path)
    try:
        return _json.loads(raw["text"])
    except Exception as e:
        raise ValueError(f"不是合法 JSON：{Path(path).name}（{type(e).__name__}）") from e


def inventory(scene_dir: str, limit: int = 50, *, preview: int = 300,
              preview_files: int = 3) -> list[dict[str, Any]]:
    """场景目录里**现有**的文件清单 —— 直接写进 prompt，别让它猜文件名。

    2026-10-19 服务器实测：模型不知道目录里有什么，凭想象写了
    `book_pattern = "*.txt"`（真实文件是 plan.json），还用了 `os.path`（受限
    命名空间里没有 import）→ ImportError → 取不到数。和 SQL 侧「执行层凭想象
    join」是同一类错：**不要让它猜，先把清单递给它**。

    同一天第二次实测（Scene B projects.json）：清单只有名字和字节数，模型不知道
    结构是 `{"as_of":..., "projects":[...]}`，直接 `for project in read_json(...)`
    遍历了字典的 key → TypeError → 两轮重写都撞同一个坑。所以小文件顺带给
    前 `preview` 个字符的**结构预览**（最多 `preview_files` 个）——读的是本机
    工作区里用户自己的数据，给模型看不越界。
    """
    try:
        rows = list_files(scene_dir, "", "*", limit)
    except Exception:
        return []
    out = []
    shown = 0
    for r in rows:
        if r.get("is_dir"):
            out.append({"name": r["name"], "kind": "dir"})
            continue
        item = {"name": r["name"], "kind": "file",
                "size": int(r.get("size") or 0)}
        if (preview > 0 and shown < preview_files
                and item["size"] <= 200_000
                and str(r["name"]).lower().endswith(
                    (".json", ".csv", ".txt", ".md", ".tsv", ".yaml", ".yml"))):
            try:
                item["preview"] = read_file(scene_dir, r["name"],
                                            max_bytes=preview)["text"]
                shown += 1
            except Exception:
                pass
        out.append(item)
    return out


# ---------------------------------------------------------------------------
# 执行：模型写一段 Python（只许调上面三个原语），在受限命名空间里跑
# ---------------------------------------------------------------------------
PROMPT_SYSTEM = """你是本机数据助手。你能用的是**这个应用工作区里**的数据（它就跑在
用户自己的电脑上：工作区里的文件、目录、本地 duckdb），加上**联网**（搜索/抓网页）。
你连的不是任何在线数据库。

你只能使用下面这些已注入的函数（不要导入任何模块）：

  list_files(path="", pattern="*")  → 文件列表 [{"path","name","is_dir","size","mtime"}]
  read_file(path, max_bytes=200000) → {"path","bytes","text"}（只读）
  read_json(path)                   → 直接读出解析好的 JSON 对象（.json 用它，别自己解析）
  query_sql(sql)                    → 场景目录里 .duckdb 的只读查询（有库时）
      · 表结构：`DESCRIBE <表名>`（返回列名、类型、是否可空）
      · 主键 / 外键 / 唯一约束：`SELECT * FROM duckdb_constraints()`
      · 索引：`SELECT * FROM duckdb_indexes()`
      · ⚠️ **不要用 `PRAGMA table_info` 推断约束或索引**：duckdb 只返回 6 列
        （cid, name, type, notnull, dflt_value, pk），没有外键/索引信息；按
        sqlite 的习惯去取 row[5]/row[6]/row[7] 会越界，或把 bool 当 1 判错。
  web_search(query, max_results=5)  → 联网搜索，返回 [{"title","url","snippet"}]
  web_fetch(url)                    → 抓一个公网页面的正文文本（只读、限长）

✅ 模块权限（2026-11-18 起）：`os` / `sys` 以**只读门面**注入，可直接用，也可
`import`。可用的是：`os.path`（isabs/join/dirname/basename/normpath/split…）、
`os.name` / `os.sep` / `os.linesep` / `os.getcwd()` / `os.getenv()`；
`sys.platform` / `sys.version` / `sys.version_info` / `sys.maxsize`。
还给：json / re / math / itertools / functools / collections / string / datetime /
statistics / fractions / decimal / hashlib / base64 / textwrap / difflib / random。
**不给**：subprocess / socket / shutil / pathlib / open / os.system / os.remove
（写盘、起进程、读场景外文件都不行）。要文件名用 `list_files` 的 name，要 JSON
用 `read_json`，不要用 os 去绕场景目录。

⚠️ 内置函数只有这些（其余名字一律 NameError，**没有 open / eval / exec /
getattr**；`__import__` 仅放行上面那份模块清单）：
  len list dict str int float bool tuple set sorted sum min max any all range
  enumerate zip reversed isinstance type abs round repr next iter map filter
  divmod slice ord chr format bytes frozenset
  要输出中间结果不要 print —— 把它放进 `RESULT`（那才是能回传给我的地方）。

要求：
1. 只输出一个 ```python 代码块；
2. 把最终答案赋给 `RESULT`（列表或字典）——**先看问句要什么，再决定交什么**：
   · 问「多少 / 几个 / 总数」→ 交数（值原样来自本次调用）；
   · 问「哪些 / 长什么样 / 结构」→ 交清单或结构；
   · 问「按什么口径 / 用什么条件 / 怎么判断 / 哪一列」→ **交那句话本身**
     （例：`{"answer": "按 chapter 字段等于 Functions 筛选"}`）。
     只交筛选后的数字 = 没回答 —— **跑过带 WHERE 的查询 ≠ 说出了口径**。
   ⚠️ 这一条最容易错：把「我执行时这么写了」当成回答，是本项目最常见的答非所问。
   其余形态（判断 / 清单 / 表）都合格，硬要求是**能指认依据**：
   · 值/表 → 值必须来自你**这次调用取回的数据**，原样交，不许改写；
   · 判断/口径/结论 → 写进 `answer`，并用 `basis` 指认它由哪次调用、哪张表哪个
     字段支持：`RESULT = {"answer": "…", "basis": [{"from": "query_sql", "what": "…"}]}`
   · **不许**因为「这不是取回的数据」就改交一个数了事（那是答非所问），
     也**不许**让判断句脱离 `basis`（那才是编造）；
   联网拿到的答案要带来源 URL；
3. 不要 print（中间结果放进 RESULT）；**可以 import 上面对应的模块**（os/sys 只读门面 + json/re/math 等白名单），但不要写文件、不要起进程、不要 import 白名单以外的模块；
4. **先判断这题要不要数据**：
   · 要数据（文件/库/表/统计/排名/多少/最新/热门/推荐…）→ **必须调用至少一个
     数据源函数**（list_files/read_file/read_json/query_sql/web_search/
     web_fetch/mcp_*），不许把训练记忆里的东西写成 `RESULT` 交上来；时效性问题
     一定先 web_search（或 mcp_* 联网工具），再据检索到的真实结果作答；
   · 不要数据（方法/建议/解释类，例如「阿斯伯格孩子怎么养育」）→ 可以**直接
     写答案**（`RESULT = {"answer": "..."}`），但要写清楚依据来自哪里（公认方法/
     权威指南/检索到的来源），不要编具体数字和人名；有网就 web_search 补依据；
5. 本机问题按下面的文件清单直接读，不要猜文件名/扩展名（猜错就取不到数）；
   **read_json 返回的是整个对象**：数据列表通常在某一个键下面（清单里给了
   结构预览，按预览里的真实键名取值，别直接 `for x in read_json(...)` 遍历
   字典的 key——那会拿到字符串然后 TypeError）；
   **清单里的文件和问题无关时，不要拿它凑答案** —— 本机没有就联网查；
   联网也取不到（没网/被限流）才 `RESULT = {"error": "..."}` 如实说。
   拿无关文件的内容当答案是比"没有答案"更糟的错（2026-10-19 服务器实测：
   问世界模型，它把 subjects.json 整份当成答案交了上来）；
6. 取不到就如实说，不要编造。

联网取证的正确链路（同构 maieutic 研究管道：搜索只是种子，正文才是证据）：
· 搜索结果给的是**摘要片段**：有的引擎只给标题（snippet 为空），有的给一小段正文；
· 摘要不足以回答时，挑最相关的 1~2 个 URL 用 `web_fetch(url)` 拿**正文**，
  从正文里提炼答案（带来源 URL）；第一个抓不到就换下一个；
· 只有摘要、又没抓原文，结论就必须写成「据 X 处摘要」并保留来源；snippet 为空
  还硬写答案 = 没证据，不算完成。"""


def _run_restricted(code: str, ns: dict[str, Any], timeout: float = 30.0
                    ) -> dict[str, Any]:
    import threading
    box: dict[str, Any] = {}

    def _target() -> None:
        try:
            exec(compile(code, "<local_skill>", "exec"), ns)  # noqa: S102
            box["ok"] = True
        except ImportError as e:
            box["ok"] = False
            box["error"] = (f"{type(e).__name__}: {e}"
                            " —— 执行域只放行这些模块：os / sys（只读门面）+ "
                            "json / re / math / itertools / functools / collections / "
                            "string / datetime / statistics / fractions / decimal / "
                            "hashlib / base64 / textwrap / difflib / random。"
                            "读场景数据用 list_files / read_file / read_json / query_sql。")
        except NameError as e:
            # ★ 2026-11-12（场景 N 实测）：模型写 `next(...)` → NameError，只说
            # "name 'next' is not defined"，它读到的是「我写错了自己」，于是下一轮
            # **换个变量名照写 next**（两轮逐字相同）。原版同构：mineflayer 的
            # control_primitives_context 把可用函数连源码一起摆在 system 里，模型
            # 不需要猜边界。这里把「本执行域有什么、没有什么」一次性说清。
            box["ok"] = False
            _bi = sorted(k for k in (ns.get("__builtins__") or {})
                         if not str(k).startswith("_"))
            _fn = sorted(k for k in ns
                         if not str(k).startswith("_") and k not in ("ok_text",))
            box["error"] = (
                f"NameError: {e} —— 这个名字**不在本执行域里**（不是你写错了）。\n"
                "本执行域可用的内置函数：" + "、".join(_bi) + "\n"
                "可用的数据源函数：" + "、".join(_fn[:25])
                + "\n没有的是 import / open / print / eval / exec / getattr 及任何"
                "未列出的名字。要用它们写等价代码（循环、索引、上面清单里的函数），"
                "不要原样再写一次同一个名字。")
        except Exception as e:
            box["ok"] = False
            # 只回 "{type}: {msg}" 等于让模型蒙着眼睛改：H 实测 4 步迭代同一个
            # `KeyError: 0`，每步重犯 —— 它连「错在哪一行、那行写了什么」都
            # 看不见。原版 mineflayer 把完整执行报错回灌进 events（
            # action_agent_show_execution_error=True），模型下一步看着栈改。
            # DeepSeek §2.3 同构：只陈述事实（哪一行、那行是什么），不教怎么改
            # —— 改法是模型在事实之上自己推出来的。
            import traceback as _tb
            _frames = [f for f in _tb.extract_tb(e.__traceback__)
                       if f.filename == "<local_skill>"]
            if _frames:
                _f = _frames[-1]
                # exec 的字符串没有文件，linecache 取不到 f.line —— 按行号
                # 从源码本身取（错误行的原文是模型改错的唯一依据）。
                _src = str(code or "").splitlines()
                _line = (_src[_f.lineno - 1].strip()
                         if 0 < (_f.lineno or 0) <= len(_src) else "")
                box["error"] = (
                    f"{type(e).__name__}: {e} —— 错在第 {_f.lineno} 行："
                    f"{_line[:200]}")
            else:
                box["error"] = f"{type(e).__name__}: {e}"

    t = threading.Thread(target=_target, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        # ⚠️ 超时**不会**杀掉这个线程（Python 没法安全地中止线程）：它还在
        # 里面等 MCP 返回。所以调用方必须能**认出**这是超时而不是"代码错了"
        # —— 否则会原地重试，越重试越多僵尸线程在等同一个被限流的接口
        # （2026-10-20 实测：外层 30s 先爆、内层 MCP 上限 60s，4 次重试全部
        # 无效，7 条维度全未闭合 → 整轮颗粒无收）。
        return {"ok": False, "error": f"执行超时（>{int(timeout)}s）",
                "timed_out": True}
    return box


def _jsonable(v: Any) -> Any:
    """把执行层取回的对象转成 JSON 可序列化的形状。

    2026-10-29 生产实测：`query_sql("select fetched_at from web_docs")` 取回的是
    `datetime`，模型把它塞进 RESULT → `TypeError: Object of type datetime is not
    JSON serializable` → 整个维度判「执行层没有产出答案」。SQL 结果里
    datetime/Decimal/bytes 都是常态（时间列、金额列、二进制列），执行层必须在
    交付前统一成字符串，而不是让模型自己记得转（它不会记得）。
    """
    if isinstance(v, dict):
        return {str(k): _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    if isinstance(v, (datetime.datetime, datetime.date, datetime.time)):
        return str(v)
    if isinstance(v, decimal.Decimal):
        return float(v)
    if isinstance(v, (bytes, bytearray)):
        return bytes(v).decode("utf-8", errors="replace")
    return v


def _payload(value: Any) -> tuple[Any, str]:
    """RESULT → (data, error)。

    ⚠️ 真空成功的老毛病必须在这里也挡掉（同 critic.is_vacuous 的口径：
    「取到数」= 至少一个真实值）：模型自报 `RESULT = {"error": "..."}`、
    或把空列表/空字典/空串塞进 RESULT，都**不算取到数**，否则一次失败会被
    记成成功，坏配方固化进技能库，下次复用即答错。
    """
    if value is None:
        return None, "RESULT 为空（模型没把答案放进 RESULT）"
    if isinstance(value, dict) and list(value.keys()) == ["error"]:
        return None, str(value.get("error") or "模型自报取不到（RESULT.error）")
    if isinstance(value, (list, dict, str)) and len(value) == 0:
        return None, "RESULT 是空的（没取到任何内容）"
    if isinstance(value, list):
        return (_jsonable(value), "")
    if isinstance(value, dict):
        return (_jsonable(value), "")
    return ({"value": _jsonable(value)}, "")


def _collect_prose(code: str, result: Any, tracer: list) -> str:
    """原版 maieutic「前端收集」的同构物（用户 2026-11-13：「答完后面补 result=」）。

    原版 Phase1 学生在 textarea 写 spec，前端把 textarea 内容**原样** POST
    给判官（spec/route.ts 只校验 specText 1~10000 字符）——提交物 = 学生
    写下的全部文本，学生不可能「忘交」，因为 UI 就是提交物本身。
    MVE 的学生写的是代码：它的 spec 文本散落在注释/docstring 里，RESULT
    只是恰好可执行的容器。这里把学生**实际写下的文字**收集成提交物——
    不是替它作答（原版前端也不生产内容），只是收集。返回空串表示
    「学生什么文字都没写」，此时不造假提交物，照旧如实报 RESULT 为空。
    """
    import re as _re
    parts: list[str] = []
    # ① docstring（学生的意图陈述，优先）
    for _m in _re.finditer(r'"""(.*?)"""', str(code or ""), _re.S):
        _t = _m.group(1).strip()
        if len(_t) >= 8:
            parts.append(_t[:1200])
    # ② 注释行（口径/计划通常全在这）：过滤分隔线与超短噪音
    _notes: list[str] = []
    for _ln in str(code or "").splitlines():
        _s = _ln.strip()
        if _s.startswith("#"):
            _t = _s.lstrip("#").strip()
            if len(_t) >= 3 and not _re.fullmatch(r"[-=*_~\s\d]*", _t):
                _notes.append(_t)
    if _notes:
        parts.append("\n".join(_notes[:60])[:2000])
    # ③ RESULT 里它写的人话（若有）：字符串值原样带上
    if isinstance(result, dict):
        for _k, _v in list(result.items())[:4]:
            if isinstance(_v, str) and len(_v.strip()) >= 4:
                parts.append(f"{_k}: {_v.strip()[:600]}")
    elif isinstance(result, str) and len(result.strip()) >= 4:
        parts.append(result.strip()[:600])
    # ④ 取证记录（判官要能指认依据来自哪次调用）
    if tracer:
        parts.append("（本轮取证调用："
                     + "、".join(str(t)[:40] for t in tracer[:8]) + "）")
    if not parts:
        return ""
    return ("【学生本轮写下的作答】（原样收集自代码注释/docstring，"
            "未做改写——同构原版 maieutic 前端收集 textarea）\n"
            + "\n".join(parts))[:3000]


def _skill_call_name(raw: str) -> str:
    """技能名 → 可调用的 Python 函数名（原版是 `async function name(bot)`）。

    原版技能本身就是**具名函数**（skill.py:96-101 `generate_skill_description`
    生成 `async function {program_name}(bot){//描述}`），所以新代码能直接写
    `await craftFurnace(bot)`。MVE 的技能是**脚本**形态（`RESULT = {...}`），
    没有名字 → 这里按名字造一个，命名规则确定性（同名技能同一个函数名）。
    """
    import re as _re
    s = _re.sub(r"[^0-9A-Za-z_]+", "_", str(raw or "").strip()).strip("_")
    if not s:
        return ""
    if s[0].isdigit():
        s = "d" + s
    return "skill_" + s


def _make_skill_fn(skill: dict[str, Any], scene_dir: str, scene_id: str,
                   tracer: list[str] | None, timeout: float = 45.0,
                   loop: Any = None,
                   evidence: list[dict[str, Any]] | None = None,
                   question: str = "",
                   siblings: dict[str, Any] | None = None,
                   db_path: str = ""):
    """一条已学技能 → 一个**可调用**的函数（同构原版 `programs`）。

    原版怎么合成（取证）：
      · `skill.py` 的 `programs` 属性 = control_primitives + **全部技能代码**；
      · `env/mineflayer/index.js:253-256`
        `await eval("(async () => {" + programs + "\\n" + code + "})()")`
        —— 技能定义与新写的代码在**同一个作用域**里，所以新代码能直接调用
        已学技能。证据：skill_library/trial1 里 `smeltFiveRawIron` 内部调用了
        `craftFurnace`、`mineTenCobblestone` 内部调用了 `craftWoodenPickaxe`
        （51 条技能共 7 处真实合成）；
      · prompt 明说 "Reuse the above useful programs as much as possible"
        （prompts/action_template.txt:39）。

    MVE 之前只把技能 code **贴进 system 让模型照抄** —— 那是"给个例子"，
    不是合成：执行命名空间里压根没有这个函数，模型想调用也调不了，于是
    命中的题照样现场现做（2026-10-20 截图：两次导入都"用到 0 条技能"）。

    这里把每条技能包成 `skill_<name>()`：在带原语/MCP 的干净命名空间里跑
    那段脚本并返回它的 RESULT。于是新代码可以合成：
        RESULT = {"定义": skill_def(), "起源": skill_origin()}

    `loop`：技能重放要桥回的事件循环，**调用方必须显式传**（solve 在循环线程
    里捕获好）。技能函数是在外层 `_run_restricted` 的 worker 线程里被调用的，
    那个线程 `get_running_loop()` 必抛、`_ns_base` 又把 RuntimeError 吞掉
    → mcp_* 一个都注入不进 → 技能代码里调 `mcp_neko_web_search` 直接
    NameError（2026-10-21 服务器实测：许嵩 4 次导入全部「技能重放失败」）。
    与 run_saved_async 忘传主循环是同一类坑，只是长在嵌套的技能函数路径上。

    ★ `siblings`（2026-11-09 修，照原版 index.js:256 的**同一作用域**）：
      原版 `programs + code` 拼成**一个**作用域 → 已学技能之间互相可见。
      MVE 之前只做到「模型看得见技能函数」，**技能重放时**的 ns 是
      `_ns_base`（只有原语）→ 组合调用直接 NameError：
        实测 `consume_7c45c9b6` 调 `skill_web_docs_2026_activity()`
        → NameError: name 'skill_web_docs_2026_activity' is not defined
      ⇒ 组合型技能（= 会话）一条都跑不起来 → 召回有（hits 高）但 ok 恒 0。
      修法：重放时把**同一批**已学技能的函数也放进 ns（兄弟技能互相可见），
      与原版 programs 拼接同构。siblings 由 _build_skill_fns 传入。

    ★ `db_path`（2026-11-09 补，同批修）：技能重放里的 `query_sql` 必须绑
      **同一个库**。之前这条链没透传 db_path → `_ns_base` 拿空串 → 回退到
      「找场景目录里的库」（query_sql:193-208 的口径）。场景库形态的 duckdb
      常**不在**场景目录（actions.register_local:384 的注释明说这一点）
      → 技能重放查的是另一个库（或没有库）→ 组合型技能必然取不到数。
      组合技能是「会话」，会话的组成就是这些技能 → 这一条不通，会话永远跑不起来。
    """
    code = str(skill.get("code") or "").strip()
    label = str(skill.get("name") or skill.get("topic") or "?")
    fname = _skill_call_name(label)

    def _fn() -> Any:
        if tracer is not None:
            tracer.append(f"skill:{label}")     # 先记后跑：真调用过才有据
        ns: dict[str, Any] = _ns_base(scene_dir, scene_id, tracer=tracer,
                                      loop=loop, evidence=evidence,
                                      question=question, db_path=db_path)
        # 兄弟技能进同一作用域（照原版 programs + code 同作用域 eval）。
        # 不放自己（正在跑，注进去会自我递归）。
        # ⚠️ 兄弟表是**运行时从 __skill_siblings__ 取**的，不是建函数时抓的
        # 参数快照 —— _build_skill_fns 是「先造全部函数、再回填兄弟」两遍，
        # 建函数那一刻兄弟还不存在，抓快照会永远是空。
        _sib = siblings if siblings is not None else (
            getattr(_fn, "__skill_siblings__", None) or {})
        if _sib:
            for _k, _v in _sib.items():
                if _k and _k != fname and _k not in ns:
                    ns[_k] = _v
        box = _run_restricted(code, ns, timeout=timeout)
        if not box.get("ok"):
            raise RuntimeError(
                f"已学技能 {label} 重放失败：{box.get('error') or '未知错误'}")
        val = ns.get("RESULT")
        if val is None:
            raise RuntimeError(f"已学技能 {label} 没产出 RESULT（配方失效）")
        return val

    _fn.__name__ = fname
    _fn.__doc__ = str(skill.get("text") or "")[:220]
    return _fn


def _build_skill_fns(skills: list[dict[str, Any]] | None, scene_dir: str,
                     scene_id: str, tracer: list[str],
                     limit: int = 8, loop: Any = None,
                     evidence: list[dict[str, Any]] | None = None,
                     question: str = "",
                     db_path: str = "",
                     ) -> dict[str, Any]:
    """把检索到的技能编成一组可调用函数（同原版 `programs` 拼进同一作用域）。

    ★ 兄弟技能互见（2026-11-09，照原版 index.js:256）：
      原版 `programs` = **全部**已学技能 code + 原语，拼成**一个**作用域
      → 技能之间互相可见、新代码能调已学技能。
      MVE 之前只做到「模型看得见技能函数」，技能**重放时**的 ns 只有原语
      → 组合调用 NameError（实测 consume_7c45c9b6 调
      `skill_web_docs_2026_activity()` 报 name ... is not defined）。
      修法：先造出全部函数，再把整批函数回填给每个技能 —— 兄弟技能互相可见。
      回填而非前向引用：函数闭包在建好时拿不到还没建的兄弟。

    ★ `db_path`（2026-11-09 补）：透传给每个技能的 ns —— 技能里的
      `query_sql` 必须查**同一个库**（场景库形态的 duckdb 常不在场景目录）。
    """
    picked = list(skills or [])[:limit]
    fns: dict[str, Any] = {}
    # 第一遍：造出全部函数对象（此刻它们的 siblings 还是空的）
    for s in picked:
        if not str((s or {}).get("code") or "").strip():
            continue
        fn = _make_skill_fn(s, scene_dir, scene_id, tracer, loop=loop,
                            evidence=evidence, question=question,
                            db_path=db_path)
        if fn.__name__ and fn.__name__ not in fns:
            fns[fn.__name__] = fn
    # 第二遍：兄弟互见 —— 整批函数回填进每个技能
    for s in picked:
        if not str((s or {}).get("code") or "").strip():
            continue
        fn = fns.get(_skill_call_name(str((s or {}).get("name")
                                          or (s or {}).get("topic") or "")))
        if fn is not None:
            try:
                fn.__skill_siblings__ = fns
            except Exception:
                pass
    return fns


async def solve(question: str, scene_dir: str, *, llm=None,
                max_iters: int = 2, scene_id: str = "", critique: str = "",
                dimensions: list[dict[str, Any]] | None = None,
                avoid: list[str] | None = None,
                require_tools: bool = False,
                skills: list[dict[str, Any]] | None = None,
                require_skills: bool = False,
                timeout: float = 30.0,
                evidence: list[dict[str, Any]] | None = None,
                context: str = "",
                db_path: str = "",
                deliver: str = "",
                allow_reasoning: bool = False,
                submit_fn=None,
                ) -> tuple[list[dict[str, Any]], str]:
    """写代码 → 跑 → 看结果；失败带反馈重写。返回 (观察列表, 最后一段代码)。

    scene_id 给了就按注册表里的**启用条目**注入原语（猫爪总开关生效）。
    critique 是上一轮 **critic 的评语**（原版 voyager.py:262-268 把 critic 的
    critique 拼进下一次 human message —— 迭代提示的来源）。给了就放在首轮
    user 消息里，别让它重犯同一个坑。

    dimensions / avoid 来自 Maieutic 的追问骨架（maieutic_scaffold）：
      · dimensions —— 必须回答的维度（spec gate）。答案要逐条答到，
        执行层就会按维度组织，而不是糊一段话；
      · avoid —— 预判的偏差（drift/bug），直接告诉它别这么答。
    两者都可能为空（骨架没产出来），为空就不出现那两段，不编。

    `require_tools` —— **学习环节**才开的硬要求（用户 2026-10-20："按道理不是
    消费时凭记忆答、学习时用工具吗"）：这一轮必须**真的调用数据源**取回证据，
    凭训练记忆直接写答案判失败 —— 同构原版：rollout 必须调 control primitive，
    `skill.py` 只在成功 rollout 后存 program_code，没调过 primitive 的代码
    压根不算技能。消费侧不开（消费是"用已学到的能力"：有技能就重放，没技能
    才让模型直接答，那是另一条口径）。

    ⚠️ 兜底：场景里**根本没有可取数的手段**（本机能力 + 联网 + MCP 全关）时不
    强制 —— 那是"没工具可用"，不是"有工具不用"。否则学习循环会在这种场景里
    永远判失败，卡死（如实放行，让 critic 去判）。

    `allow_reasoning` —— **Phase1 专用**（用户 2026-11-12 口径）：原版 maieutic
    的 Phase1 学生交的就是**一段推理文字**（spec-examiner.ts 判官输入面只有
    spec 文本 + 追问历史，没有取证通道），推理本身算作答。开了它，「真空成功」
    判定（代码没调任何数据源）不再拦 —— 防编交给后面：Phase2 的 finalCode
    要真跑出承诺的结果（跑不出 = verified=False = 不入库不建点），Phase3 的
    intent-diff 再拿 spec 和 code 对账。Phase1 只出文字、不沉淀任何东西
    （learn_orchestrate.py 整篇路径 `out["skills"]={"added":[]}`），所以
    Phase1 编了也进不了技能库。
    """
    # ⚠️ 延迟 import：传了 `llm` 的调用方（测试/别的编排）不该被迫拉起整条
    # VLML 依赖链 —— 实测 `from voyager_vlml.llm import chat` 在只插了 mve/
    # 的进程里直接 ModuleNotFoundError，把调用方拖死。
    def call(msgs):
        if llm is not None:
            return llm(msgs)
        from voyager_vlml.llm import chat
        # ★ 2026-11-25（P2 交付格式适配·根因）：默认 max_tokens=1200 是
        #   glm-4 时代按「答案不长」定的。glm-5.3 是思考模型，思考段与正文
        #   共用预算 —— 探针实证：输出里其实有 ```python 块，但 1200 装不下
        #   「思考 + 完整程序」，围栏闭合前就被截断 → _extract_code 必 MISS
        #   → 「模型没交 finalCode」3 轮全静默（run 7/8 实录）。
        #   预算提到 8192（可由 MVE_SOLVE_MAX_TOKENS 覆盖），思考怎么开都装得下。
        #   ★ timeout 同理（run 9 实录）：默认 90s 装不下 8192 预算的生成，
        #   ReadTimeout × 3 次重试 = 4.5 分钟白烧后整轮炸 —— 提到 300s。
        # ★ 2026-11-26（实测）：写码与判官分离。glm-5.3 即使 low 档仍产
        #   1165~7153 字符思考，与正文共用 max_tokens → 长程序被截断/三引号
        #   未闭合（P2 第 2/3 轮真实失败）；glm-4.6 关思考后 reasoning=0、
        #   同任务 285~322 行 30~40s，预算全给正文。
        #   默认：glm-4.6 + thinking=disabled + 16384；env 可整组回退到旧行为。
        return chat(msgs, temperature=0.2,
                    max_tokens=int(os.environ.get("MVE_SOLVE_MAX_TOKENS")
                                   or 16384),
                    timeout=float(os.environ.get("MVE_SOLVE_TIMEOUT") or 300),
                    model=str(os.environ.get("MVE_SOLVE_MODEL") or "glm-4.6"),
                    thinking=str(os.environ.get("MVE_SOLVE_THINKING") or "disabled"),
                    # ★ 2026-11-25（实证：glm-5.3 全量思考 3.3 万字把配额吃光，
                    #   content 只剩 1~3 字符；65536 配额下单次调用 >900s 超时）：
                    #   写码也走 effort=low（官方「不深思」迁移路径，实测
                    #   reasoning_tokens=0、content 正常）—— rollout 循环里
                    #   真跑失败会带评语回灌迭代，不靠一次深思。
                    )

    if submit_fn is None and str(scene_id) in _SUBMIT_HANDLERS:
        submit_fn = _SUBMIT_HANDLERS[str(scene_id)]

    # 证据块要求（2026-11-17 统一入口注入）：verify_claim 场景的证据要求
    # 写进 question 本身 —— 实测只放 system prompt 压不过 RESULT 的 JSON
    # 格式指令，学生交付里从不出现 ```mve_verify``` 块（gate-debug 证实）。
    # 判据：题面要求是硬约束；没有证据块的答案判过也不算完成。
    try:
        if str(scene_id):
            import scenes as _sc_ev
            if bool((_sc_ev.get_scene(str(scene_id)) or {}).get("verify_claim")):
                if "【证据要求】" not in str(question or ""):
                    # 证据指令按**能力**分支（2026-11-25 用户拍板，不写死场景 id）：
                    # kind=CODE = 手上有编译/执行环境 → run 优先（真跑过的命令 +
                    # 预期输出就是证据，机检会再跑一遍核对）；refs 降级为
                    # 「位置型结论」才用。其余 verify_claim 场景（read_file 取证）
                    # 保持 refs 口径原文不动。
                    _ev_code = False
                    try:
                        import scene_profile as _sp_ev
                        _ev_code = (_sp_ev.profile(str(scene_id)).get("kind")
                                    == _sp_ev.CODE)
                    except Exception:
                        _ev_code = False
                    if _ev_code:
                        question = (str(question or "") + "\n\n【证据要求】除了 RESULT 的结论，"
                                    "必须把可机检证据放进 RESULT 的 verify 字段。"
                                    "优先用 run（本场景有编译/执行环境）：\n"
                                    'RESULT = {..., "verify": {"run": {"code": "你真跑过的那段", '
                                    '"expect": "输出里应出现的片段"}}}\n'
                                    "—— 机检会**再真跑一遍**核对 expect，跑通本身就是证据；"
                                    "只声明文件结构/依赖这类「位置型」结论才用 refs：\n"
                                    '  "refs": [{"file": "路径", "line": 行号, "expect": "该行片段"}]\n'
                                    "（行号要用代码扫出来再写，凭记忆背写会被机检拒收。）" + '答案以整篇文本交付时 RESULT 装不进文本 —— 把同样的 JSON 放在答案最末尾的 fenced 块里：```mve_verify {"refs": [...]} ```（机检会从答案文本里提取这个块。）' +
                                    "没有 verify 字段 = 判过也不算完成。")
                    else:
                        question = (str(question or "") + "\n\n【证据要求】除了 RESULT 的结论，"
                                    "必须把可机检证据放进 RESULT 的 verify 字段：\n"
                                    'RESULT = {..., "verify": {"refs": [{"file": "模块名.py", '
                                    '"line": 行号, "expect": "该行包含的片段"}]}}\n'
                                    "—— file 相对仓库 mve/ 目录（read_file 路径去掉 repo/mve/ 前缀），"
                                    "line/expect 必须真实；**用代码扫出 def 所在行号再写**，"
                                    "别凭记忆。没有 verify 字段 = 判过也不算完成。" + '答案以整篇文本交付时，在答案最末尾附 fenced 块：```mve_verify {"refs": [...]} ```（机检会从答案文本里提取这个块。）')
    except Exception:
        pass

    def _ns(tracer: list[str]) -> dict[str, Any]:
        # solve 是协程、跑在事件循环线程里 → 这里能拿到主循环。技能函数
        # 稍后在 worker 线程里执行，届时再取循环必抛（_ns_base 吞掉后
        # mcp_* 全部注入失败 → 技能内 NameError），所以**现在**捕获好传下去。
        try:
            _loop = asyncio.get_running_loop()
        except RuntimeError:      # 测试等非协程环境：退回旧行为（如实降级）
            _loop = None
        ns = _ns_base(scene_dir, scene_id, tracer=tracer, loop=_loop,
                      evidence=evidence, db_path=db_path,
                      question=str(question or ""),
                      submit_fn=submit_fn)
        # 已学技能进**执行域**（不是只进 prompt）—— 同构原版
        # index.js:256 的 `programs + code` 同作用域 eval：模型写的
        # `skill_def()` 才真的调得到。
        ns.update(_build_skill_fns(skills, scene_dir, scene_id, tracer,
                                   loop=_loop, evidence=evidence,
                                   question=str(question or ""),
                                   db_path=db_path))
        return ns

    # 场景目录里**现有**什么，直接告诉它（否则它会猜 *.txt 而真实文件是 .json）
    inv = inventory(scene_dir)
    if inv:
        lines = []
        for r in inv:
            if r["kind"] == "dir":
                lines.append(f"- {r['name']}（目录）")
                continue
            lines.append(f"- {r['name']}（{r.get('size', 0)} 字节）")
            if r.get("preview"):
                pv = str(r["preview"]).replace("\n", " ")
                lines.append(f"    开头内容（结构预览）：{pv[:300]}")
        inv_txt = "场景目录里现有的文件：\n" + "\n".join(lines)
    else:
        inv_txt = "场景目录里现在是空的（一个文件都没有）。"

    obs: list[dict[str, Any]] = []
    code = ""
    fb = ""
    # 学习环节的"必须真取数"只在**确实有手段可取**时开（见 docstring 兜底）：
    # 命名空间里一个原语都没有就别硬逼，那是没工具可用。
    _probe: dict[str, Any] = {}
    if require_tools:
        try:
            _probe = _ns_base(scene_dir, scene_id, tracer=None)
        except Exception:
            _probe = {}
    # 已学技能也是**取证手段**（重放配方 = 真调一次数据源），所以只有原语
    # 全关、但有技能时仍然算"有办法取数"—— 别把这种场景误判成没工具可用。
    _skill_names = [_skill_call_name(str((s or {}).get("name") or ""))
                    for s in (skills or [])
                    if str((s or {}).get("code") or "").strip()]
    _skill_names = [n for n in _skill_names if n]
    _can_fetch = bool(_probe) or bool(_skill_names)
    if require_tools:
        # 这个场景到底有没有取证手段、有哪些 —— 必须看得见：
        # 2026-10-20 整轮 8 条维度 7 条"调过：无"，靠这行定位是"没工具可用"
        # 还是"有工具不用"（两者是截然不同的失败，处理也完全不同）。
        print(f"  · 取证手段：{len(_probe)} 个"
              + (f"（{'、'.join(sorted(_probe)[:10])}）" if _probe
                 else "（一个都没有 —— 本机/联网/MCP 全不可用，不强制取证）")
              + (f"｜已学技能 {len(_skill_names)} 条可调用"
                 if _skill_names else ""),
              flush=True)
    # 经 MCP 接入的远端工具（名字/签名）动态拼进 system —— server 连上了才出现，
    # 没连上不误导模型去调一个不存在的函数。
    system = PROMPT_SYSTEM
    mcp_sec = _mcp_prompt_section(scene_id)
    if mcp_sec:
        system = PROMPT_SYSTEM + mcp_sec
    # CODE 场景：工具清单从**执行域实取**并覆盖上面那份通用清单。
    # （2026-11-25：两套清单打架时模型会在代码块里纠结到截断，见
    #   _code_tools_section 的实证说明。）
    try:
        import scene_profile as _sp_ce
        if _sp_ce.profile(str(scene_id or "")).get("kind") == _sp_ce.CODE:
            _ts = _code_tools_section(scene_id)
            if _ts:
                system += _ts
    except Exception:
        pass
    # 场景执行门（2026-11-17 场景 S 接线；2026-11-18 改证据面）：
    # 声明了 verify_claim 的场景必须在交付里带可机检证据 —— 学生交的是
    # python 程序、答案 = json.dumps(RESULT)，没有「答案文本末尾」可写，
    # 所以证据口径改成 RESULT["verify"] 结构化字段（fenced 块仍兼容）。
    # 让模型**首轮就知道**格式，不靠 critic 拒收后的 critique 教（白烧一轮）。
    try:
        import scenes as _sc_vg
        if bool((_sc_vg.get_scene(str(scene_id or "")) or {}).get("verify_claim")):
            # 能力分支（2026-11-25，同【证据要求】：kind=CODE → run 优先）。
            # 机检器 verify_claim 本来就 refs/run 二选一（verify_code_ref.py:202），
            # 编译环境在手时 run 是最自然的证据面 —— refs 只留给「位置型」结论。
            _vg_code = False
            try:
                import scene_profile as _sp_vg
                _vg_code = (_sp_vg.profile(str(scene_id or "")).get("kind")
                            == _sp_vg.CODE)
            except Exception:
                _vg_code = False
            if _vg_code:
                system += (
                    "\n\n⚠️ 本场景带**编译/执行环境**：交付物 = python 程序 + RESULT，"
                    "而 RESULT 里必须带一段**机器可核证据**（写进 verify 字段，"
                    "判官和机检都直接读它）：\n"
                    'RESULT = {"你的结论": "...", "verify": '
                    '{"run": {"code": "你真跑过的那段", "expect": "输出里应出现的片段"}}}\n'
                    "· run（首选）：把你**真跑过**的命令/片段 + 你**预期**的输出片段"
                    "写进去 —— 机检会**再真跑一遍**核对 expect。"
                    "你在作答过程里用 run_cmd / run_tests / http_get 得到的回执就是素材："
                    "抄你刚跑过的，别编一条新的。\n"
                    "· refs（只声明文件结构/依赖这类「位置型」结论才用）："
                    '{"file": "路径", "line": 行号, "expect": "该行片段"} —— '
                    "行号要用代码扫出来再写，凭训练记忆背写会被机检直接拒收。\n"
                    "· expect 是**你的承诺**：写「应出现什么」，不是把实际输出原样贴回去 —— "
                    "机检核对的就是它。\n"
                    "· 没有 verify 字段的答案不算完成（答案末尾附 ```mve_verify"
                    " 文本块也认，但推荐写进 RESULT）。")
            else:
                system += (
                    "\n\n⚠️ 本场景是**代码取证场景**：交付物 = python 程序 + RESULT，"
                    "而 RESULT 里必须带一段**机器可核证据**（写进 verify 字段，"
                    "判官和机检都直接读它）：\n"
                    'RESULT = {"你的结论": "...", "verify": {"refs": [\n'
                    '    {"file": "mcp_gateway.py", "line": 68, '
                    '"expect": "def _is_abs"}],\n'
                    '    "run": {"code": "print(1+1)", "expect": "2"}}}\n'
                    "· refs：你作答依据的源码位置。file 相对仓库 mve/ 目录写"
                    "（read_file 的路径去掉 repo/mve/ 前缀），line 是真实行号，"
                    "expect 是该行包含的片段 —— 行号与片段必须真实。\n"
                    "· **行号要用代码算**：read_file 取回源码后，在程序里扫 `def 函数名`"
                    " 所在行（或逐行匹配片段），把算出的行号写进 refs —— "
                    "凭训练记忆背写行号会被机检直接拒收。\n"
                    "· run（可选）：一段能真跑出 expect 的 python 片段；\n"
                    "· 没有 verify 字段的答案不算完成（答案末尾附 ```mve_verify"
                    " 文本块也认，但代码取证场景推荐写进 RESULT）。")
    except Exception:
        pass
    if _skill_names:
        # 已学会的技能**回注执行层** —— 这是「可达 = 一整个循环」的那一环
        # （用户 2026-10-20 指出）：原版不先判"能不能做到"，而是
        # `retrieve_skills`（voyager.py:195）把技能 code 拼在 control_primitives
        # 后面（action.py:94 `+ skills`）一起喂模型 —— **技能本身就是新的
        # primitive**，所以能力边界随技能库增长而扩张：以前做不到的，学会之后
        # 下次就够得着了。
        #
        # ⚠️ 合成（composition）才是原版的重点，不是"照抄"：
        #   · 执行时技能与 primitives 在**同一个作用域**
        #     （env/mineflayer/index.js:256 `eval(programs + code)`），
        #     所以新代码能直接 `skill_def()`；
        #   · 原版真这么干 —— skill_library/trial1 的 51 条技能里有 7 处
        #     技能调用技能（`smeltFiveRawIron` → `craftFurnace` 等）；
        #   · prompt 的原话是 "Reuse the above useful programs as much as
        #     possible"（prompts/action_template.txt:39）。
        # 只把 code 贴进 system 等于"给个例子"，模型看得见却调不到 →
        # 命中的题照样现场现做（2026-10-20 截图：两次导入都"用到 0 条技能"）。
        _lines: list[str] = []
        _dlines: list[str] = []
        for _s in list(skills)[:8]:
            _nm = _skill_call_name(str((_s or {}).get("name") or ""))
            if not _nm or not str((_s or {}).get("code") or "").strip():
                continue
            _what = str((_s or {}).get("text") or "")[:80].replace("\n", " ")
            # 本题草稿（2026-11-13）：Phase2 交过但没过验证的那份码。它**不是**
            # "已经学会的技能"——回注给同一道题的意义是"在这份上改"，说成"已学
            # 会"模型就会当成答案直接交（实测三轮交同一份）。分开渲染。
            _is_draft = (not bool((_s or {}).get("verified", True))
                         and bool((_s or {}).get("_own")))
            _tag = ("" if bool((_s or {}).get("_own"))
                    else "（别的题的做法，只作方法参考）")
            (_dlines if _is_draft else _lines).append(
                f"- {_nm}()  → {_what}{_tag}")
        if _dlines:
            system += (
                "\n\n【你上一版为这道题写的程序（`verified=False` 草稿，"
                "**没过验证**）】\n" + "\n".join(_dlines) + "\n"
                "这一版留在库里就是为了让你**在这一版上改**，不要从头重写：\n"
                "  1. 先读它的实现，对照这一轮的验收要求/评语，逐条找出没做到的项；\n"
                "  2. 在原函数里补/改（保留已经做对的部分），改完**必须真的调用它一次**，"
                "让它跑出真实结果 —— 只定义不调用 = 没被执行过，不算交付；\n"
                "  3. 只有整份逻辑都不对时才重写，重写也要用同一个函数名覆盖。")
        if _lines:
            # 区分「本题已验证」与「别的题的参考」（2026-11-13）：此前一律叫
            # 「你已经学会的技能」，跨题技能被当成"这题已经会了" —— 场景 N 实测
            # 里唯一那条技能是**另一道简单题**的（查两个 module 的章名），
            # 原题 Phase2 每轮都看到它"可用"，等于把不相干的做法当成本题能力。
            _own_ok = [s for s in skills if s.get("_own") and s.get("verified", True)]
            _refs = [s for s in skills if not s.get("_own")]
            _lead = ("【本题已验证的技能（上次这道题就是这么做的）】"
                     if _own_ok else
                     "【别的题学到的参考技能（不是这道题的答案）】")
            system += (
                "\n\n" + _lead + "\n"
                "（原版 voyager.py:195 先 retrieve，action.py:94 拼进可用函数清单；"
                "执行时它们与原语在**同一个作用域**，可以直接调用）\n"
                + "\n".join(_lines) + "\n"
                "调用规则（原版 prompts/action_template.txt:39 「Reuse the above "
                "useful programs as much as possible」）：\n"
                "  1. 覆盖得了这道题就**直接调用**，不要重写它们做过的事；\n"
                "  2. 可以同时调多条**合成**一个完整答案：\n"
                "     ```python\n"
                "     RESULT = {\"定义\": skill_def(), \"起源\": skill_origin()}\n"
                "     ```\n"
                "  3. 全部用不上时才自己写取数代码（用上面的原语/MCP 工具）。"
                + ("\n  4. ⚠️ 上面这些是**别的题**的做法：只有当它做的事正是本题要做的"
                   "那件事时才调用；它返回的数值/实体是那一道题的，**不能当本题答案**。"
                   if _refs else ""))
    if require_skills and _skill_names:
        # 「命中的题必须用已学技能」（用户 2026-10-20）—— 同构原版：技能就是
        # 新的 primitive（action.py:94），命中意味着能力边界已经覆盖这道题，
        # 再"现场现做"等于技能库白建。不强制的话模型一律走最省事的路线：
        # 凭训练记忆直接写答案（实测：给了 2 条可调用技能，它一个都没调）。
        system += ("\n\n【命中即复用】这道题**已经学过**（图谱命中），而且你上面"
                   "有 " + str(len(_skill_names)) + " 个已学函数可调用。规则：\n"
                   "  1. 你必须**调用**它们（" + "、".join(_skill_names[:6]) +
                   "）来取数/组合答案；\n"
                   "  2. 一条都不调用、直接凭记忆写答案 —— 判**不通过**，"
                   "会带着评语让你重写；\n"
                   "  3. 只有全部调用失败（报错）时，才允许自己写取数代码。")
    if require_tools and _can_fetch:
        # ⚠️ 这里**不许写死工具名单**（原先写的是 list_files/read_file/…/
        # web_search/web_fetch/mcp_*，GitHub 原语接进来后它一句都没提到 →
        # 模型看不见 gh_read，调研类题只能在 web_docs 上磨 SQL）。
        # 名单从真实注入的命名空间里取，注册什么就说什么（见人说人话）。
        # ⚠️ 2026-11-07：这里原来还把名字截到 [:14]（system 里一份、user 消息里
        # 另一份 [:16]，两份本身就不一致）。按**字母序**截断的代价：mcp_* 排在
        # gh_*/list_files 之后，唯一能查账号的 `mcp_sherlock_lookup_username`
        # 落在第 17 位被砍掉 → 模型**根本不知道它存在**，于是去 web_search 搜
        # 「介绍 sherlock 的文章」。两份名单都砍 → 砍掉的能力等于不存在。
        # 现在：system 不再重复列名字（完整清单在 user 消息里，只有一份）。
        system += ("\n\n【这是**学习环节**，不是答题】你交上去的是一段**给人看的"
                   "答复**：读者只读你写的那段话，你的代码和执行结果**不会**随附"
                   "给他看。所以不能「代码里有就算说了」—— 口径、条件、判断，"
                   "都得在那段话里写成完整的一句。"
                   "\n要求：答案必须**有取证**（真调过下面「可用函数」里的数据源，"
                   "并能指认依据来自哪次调用）。直接凭记忆写「正确」答案 = 没有取证 "
                   "= 这轮判不通过，也不会被记成能力。"
                   "\n⚠️ 取证 ≠ 把取回的数据原样搬上来：问「多少」交数、问「长什么样」"
                   "交结构、问「按什么口径筛 / 怎么判断」就**直接写出那句口径**，再用 "
                   "basis 指认它由哪次调用、哪张表哪个字段支持 —— 数据只是依据，"
                   "不是答案本身。把结果行原样贴上来不算回答口径类问题。")
    if deliver == "prose":
        # 整篇作答（原版 Phase1 交的就是一段 spec 文字）：这一轮交的是
        # **一整篇说明**，不是一句答案。上面「问多少交数」的形态规则在这一轮
        # 让位 —— 数要写进句子里，不能只交数（实测只交 175 时，判官无从核
        # 口径与结构，整篇等于没交）。
        system += ("\n\n【这一轮交的是**一整篇**，不是一句答案】"
                   "用 3～6 条写完整，每条一句完整的话：\n"
                   "  · 要查什么（哪张表、什么范围）；\n"
                   "  · 按什么条件筛（用哪一列、什么值）；\n"
                   "  · 结果长什么样（有哪些列、各列是什么类型）；\n"
                   "  · 你**实际取到**的数是多少。\n"
                   "**即使问的是「多少个」，也不能只交那个数** —— 把它写进句子"
                   "（例：按 chapter 字段等于 'Functions' 筛，共 175 条）。"
                   "整篇放进 `RESULT = {\"answer\": \"<整篇文字>\"}`。")
    if submit_fn is not None:
        system += ("\n\n【判词怎么来】轮末判官会自动看到你的执行记录"
                   "（RESULT 里的整篇答案、代码、取证调用）——你不需要"
                   "任何提交动作（原版 Voyager 同构：判词由环境采集）。"
                   "  · 所以整篇答案务必写成**陈述句正文**放进 "
                   "RESULT = {\"answer\": ...}（每条维度一句结论 + 依据"
                   "数字），不是数据 dump —— 只交统计数字/JSON 判官判不出；"
                   "  · submit_spec(<整篇>) 是**可选**的提前交卷：想在轮末"
                   "之前拿到判词就调它，返回值 = 判词 passed/addressed/"
                   "open/questions，未过按 open 改完再交。")
    for _i in range(max(1, max_iters)):
        dim_txt = ""
        if dimensions:
            rows = [f"{i}. {str((d or {}).get('question') or '').strip()}"
                    for i, d in enumerate(dimensions, start=1)
                    if str((d or {}).get("question") or "").strip()]
            if rows:
                dim_txt = ("\n必须回答的维度（逐条答到；漏一条这轮就算没完成）：\n"
                           + "\n".join(rows) + "\n")
        avoid_txt = ""
        if avoid:
            avoid_txt = ("\n常见答偏方式（明确别这么答）：\n"
                         + "\n".join(f"- {str(a)}" for a in avoid if str(a).strip())
                         + "\n")
        # 取证要求必须**写进 user**，不能只在 system：整轮的 user 里有
        # "逐条答到"这种更强的答题指令，模型会照着直接写答案而不取证
        # （2026-10-20 实测：system 里写了要取证，8 条维度 7 条"调过：无"）。
        # 同时把**真正可用的函数名**列出来 —— 光说"调用数据源"，模型在
        # 11 个 MCP 工具里挑花眼，反而不调。
        fetch_txt = ""
        if require_tools and _can_fetch:
            _names = [n for n in sorted(_probe)
                      if not n.startswith("__") and n != "ok_text"]
            # 相关优先：题面点到的工具排前面（原来只有字母序，见 _order_menu
            # 的注释——字母序会把 mcp_* 全推到 gh_*/list_files 之后）。
            _desc = tool_descriptions()
            _ordered = _order_menu(_names, question, _desc)
            # 示例里的函数名必须**真的存在**：写 `web_search` 而本场景只有
            # mcp_*_search（本机联网没注册）时，模型照抄就 NameError。
            #
            # ⚠️ 2026-11-07 场景 L 实测：示例原来只看 "search" 关键字 → 题面里
            # 点名「sherlock 工具」时示例仍是 `web_search(query=…)`，模型照抄示例
            # 就去搜「介绍 sherlock 的文章」，一次没调 MCP。
            # 现在：**题面点到的 MCP 工具优先当示例**，并按它自己的 input_schema
            # 生成调用（参数名从 schema 取，别拿 query= 硬套 —— 那样模型照抄就
            # TypeError）。挑选是**结构化**的（字面点名 → server 自报顺序），
            # 不打分（见 `_pick_mcp_tool`）。
            _mcp_specs = _mcp_tool_specs()
            _rel = _pick_mcp_tool(question, _mcp_specs)
            if _rel:
                _sch = _mcp_specs[_rel].get("schema") or {}
                _props = _sch.get("properties") or {}
                _req = [str(x) for x in (_sch.get("required") or [])]
                _arg = _req[0] if _req else (next(iter(_props), "query"))
                _ex = _rel
                _ex_arg = f"{_arg}=\"<本题需要的实际值>\""
            else:
                _ex = ("web_search" if "web_search" in _names
                       else next((n for n in _names if "search" in n),
                                 _names[0] if _names else "web_search"))
                _ex_arg = "query=\"<本题关键词>\""
            # 有 fetch 类工具就演示**两步链**（照 maieutic 管道：search 只是
            # 种子，正文才是证据）。2026-10-22 场景 B 实测根因：示例只有
            # `r = web_search(query)`，模型照抄 → 把空 snippet 当答案交上来
            # → 维度拿不到正文 → 闸门闭合不了（24 次失败里零次 web_fetch）。
            # 2026-10-22 场景 B 实测：fetch 工具多是 MCP 挂载（mcp_ddg_fetch_content、
            # mcp_fetch_fetch、mcp_neko_web_fetch），原先 startswith("web_") 的条件
            # 一个都匹配不到 → 两步链示例整段没渲染，模型又拿回单步示例。
            # ⚠️ 题面点到 MCP 工具时**不演示两步链**（它不是 search→fetch 形状）。
            _fx = "" if _rel else next((n for n in _names if "fetch" in n), "")
            if _rel:
                _code_ex = (
                    f"r = {_ex}({_ex_arg})\n"
                    f"# 返回是结构化结果，**先看它实际长什么样再取字段**"
                    f"（别照抄别的工具的形状）\n"
                    f"RESULT = {{\"answer\": r, \"source\": \"{_ex}\"}}")
            elif _fx:
                _code_ex = (
                    f"r = {_ex}({_ex_arg})\n"
                    f"# 返回形状别猜：list 直接用；dict 外壳取 results/items/data\n"
                    f"hits = [x for x in (r if isinstance(r, list) else [])\n"
                    f"        if isinstance(x, dict)]\n"
                    f"for h in hits[:3]:                 # 抓不到就换下一个\n"
                    f"    page = {_fx}(url=h.get(\"url\") or h.get(\"link\") or \"\")\n"
                    f"    if ok_text(page):              # 403/超时/解析失败都会是 False\n"
                    f"        RESULT = {{\"answer\": <只写 page 正文里能印证的要点>, "
                    f"\"source\": h.get(\"url\") or \"\"}}\n"
                    f"        break\n"
                    f"else:\n"
                    f"    RESULT = {{\"error\": \"3 个来源都没取到正文\"}}")
            else:
                _code_ex = (
                    f"r = {_ex}(query=\"<本题关键词>\")\n"
                    f"RESULT = {{\"answer\": r, \"source\": \"{_ex}\"}}")
            _menu = "\n".join(
                f"- {n} — {_desc.get(n) or '（没有说明，按名字判断）'}"
                for n in _ordered)
            fetch_txt = (
                "【取证要求（先做这个，再写答案）】这是**学习环节**：你的答案必须"
                "来自你**真正调用**下列函数取回的内容，凭记忆直接写的答案判不通"
                "过、也不会被记成能力。\n可用函数（名字 — 它能给你什么）：\n"
                + _menu + "\n"
                + "**先用哪个由题目定，别只看下面的示例**（示例只演示「先取证、"
                "再据实组织」的形状）：要读某个公开仓库/项目就读 gh_repo_info/"
                "gh_tree/gh_read（原文，不是搜索摘要）；要公开网页上的事实就 "
                "web_search 找种子再抓正文；本机/上传的文件用 list_files/"
                "read_file；场景库里的数用 query_sql。\n"
                "**清单是事实，不是路线**：每条都有它自己的说明书和参数签名，"
                "**你按题面自己判断该调哪个** —— 名字里带 mcp_ 的是经 MCP 接入的"
                "远端工具（如 mcp_sherlock_lookup_username：在 481 个公开站点上"
                "并发探测某 username 是否被注册），它自己会按站点规格做确定性判定，"
                "**不要自己拼 URL 去一个个抓**。\n"
                "**工具报错就换工具，别拿同一句重试**：MCP 报错（validation "
                "error）、TypeError/KeyError 都说明这个工具当前不可用或返回形状"
                "与预期不同 —— 换一个同类工具（还有 web_search/gh_*/别的 mcp_*）"
                "或换参数；同一条错误重试三次以上等于这轮没做。"
                + ("搜索结果只是摘要：够用就直接据实组织（标来源）；摘要不够就"
                   "对最相关的 1~2 个结果抓**正文**再提炼。\n"
                   "**抓回来的东西是不是正文，一律用 `ok_text(page)` 判**（我们提供的"
                   "函数，和闸门用的是同一个口径）：返回 False 表示这是 403/超时/"
                   "解析失败之类的失败说明，**不是内容** → 必须换 `hits[1]`/`hits[2]` "
                   "再试（最多 3 个）。不许把错误信息或内存里的记忆当答案交上来；"
                   "3 个都失败就如实写 `RESULT = {\"error\": ...}`。\n"
                   if _fx else "")
                + "代码长这样（先取证，再据实组织；参数照上面签名的名字传）：\n"
                "```python\n" + _code_ex + "\n```\n")
        # ---- 取证落点表（web_docs / web_facts）----
        # 这几张表是**联网取证的落点**：只有真的调过联网/MCP 工具才会有行，
        # 初始 0 行。模型若只查表不取证，看到 0 行就写「不存在」——那是
        # **真空否定**（没查 ≠ 查了没有）。实测（场景 L 2026-11-07）：两条维度
        # 查空表演出「否，不存在满足条件的记录」并被判闭合，其实是根本没查。
        # 所以必须点明：**表空 = 还没取过料，先取证**。
        _itabs = _ingest_tables(db_path)
        if _itabs:
            fetch_txt += (
                "\n【数据源里的 " + "、".join(_itabs) + " 是**取证落点**，"
                "不是现成答案】\n"
                "  · 这几张表存的是**联网/远端工具取回来的东西**（搜索结果、"
                "抓到的正文、站点探测结论）。**表里现在可能是空的** —— "
                "因为还没取过料。\n"
                "  · **空表不等于「不存在」**：你要回答的是「某用户名在某个"
                "站点上有没有账号」这类问题，正确顺序是**先调工具取证**"
                "（结果会自动落进这几张表），**再查表核对**；"
                "直接查空表得到的空，只能说明「还没查」，不能当结论。\n"
                "  · 反过来也一样：取证没跑过就写结论 = 编，判不通过。\n")
        user = (f"问题：{question}\n\n{inv_txt}\n"
                # 用户上传的文件 = 这次请求的上下文（DeepSeek 客户端同构）：
                # 文件内容就在这里，别去猜、也别假装查过库。
                + (f"{context}\n\n" if str(context or "").strip() else "")
                + fetch_txt
                + _repo_block(_focus_repos(question) or _focus_repos(context))
                + dim_txt + avoid_txt
                + (f"\n上一轮判官给你的反馈（这是这一轮必须解决的问题，逐条针对它改；"
                   f"别只重述上一轮说过的话）：\n{critique}\n"
                   if critique else "")
                + (f"\n上一次的代码：\n{code}\n执行反馈：{fb}\n请修正后重写。"
                   if fb else ""))
        text = call([{"role": "system", "content": system},
                     {"role": "user", "content": user}]) or ""
        code = _extract_code(text)
        # ★ 2026-11-25（用户拍板「不能用 Phase2 的要求筛 Phase1」）：
        #   deliver="prose"（Phase1 整篇作答）= 原版 maieutic 的 textarea ——
        #   提交物 = 学生写下的文本**原样**（spec/route.ts 只校验字数，前端
        #   原样 POST）。执行域的格式手术（_compiles 门 / _fix_chars /
        #   _drop_prose_lines / _ensure_result）是给 **Phase2 finalCode** 修
        #   格式病的，拿到 Phase1 会把 markdown 整篇剔成 "#"、"1" 一类 1 字
        #   碎片（req_20261125T1416570d2e 全部 spec_submit len=1~5 实证），
        #   再被「没交程序」的 ```python 围栏硬指令二次扭曲。现在：有可执行
        #   RESULT 容器就照旧执行取 answer；没有 → **原文即整篇**，不手术、
        #   不执行、不判「没交程序」—— 执行门归 Phase2。
        if deliver == "prose" and not (
                code and not str(_compiles(code) or "").strip()):
            _ans = _strip_fence_residue(str(text or "")).strip()
            if not _ans:
                obs.append({"ok": False, "tool": "local_python", "rows": 0,
                            "error": "整篇为空（模型零输出）"})
                continue
            try:
                import json as _json, time as _time
                with open('/tmp/la_raw_20261125.jsonl', 'a') as _rf:
                    _rf.write(_json.dumps(
                        {'t': _time.time(), 'q': str(question)[:80],
                         'kind': 'prose_fallback', 'len': len(_ans)},
                        ensure_ascii=False) + '\n')
            except Exception:
                pass
            obs.append({"ok": True, "tool": "local_python", "rows": 1,
                        "data": {"answer": _ans[:6000]},
                        "data_sources": [], "skills_called": [],
                        "evidence": "knowledge", "error": ""})
            code = ""
            return obs, code
        if not code:
            # ★ 2026-11-25（P2 交付格式适配）：只说「没给代码块」教不会思考
            #   模型 —— glm-5.3 实测 3 轮全静默（05:34 run 7）。把它的原始
            #   输出摘回来贴在反馈里，让它亲眼看见自己交的是叙述不是程序，
            #   再给唯一合法形状的硬指令。
            _raw = str(text or "").strip()
            fb = ("上一轮没有交出程序：输出里没有 ```python 围栏代码块。"
                  "你上一轮实际输出的是下面这段文字（截前 600 字）——\n"
                  + _raw[:600]
                  + "\n——这是叙述/思考，不是可执行程序，一律判不交。"
                    "这一轮必须输出**且只输出一个** ```python 围栏代码块："
                    "块内是照题面写的完整可执行 Python 程序（末尾 RESULT = {...}），"
                    "围栏外一个字都不要写。")
            obs.append({"ok": False, "tool": "local_python", "rows": 0,
                        "error": "没交程序：无 ```python 块（原始输出已回灌）",
                        "raw_head": _raw[:600]})
            continue
        tracer: list[str] = []
        ns = _ns(tracer)
        res = await asyncio.to_thread(_run_restricted, code, ns, timeout)
        data, why_empty = _payload(ns.get("RESULT"))
        rows = len(data) if isinstance(data, list) else (1 if data else 0)
        err = str(res.get("error") or "")
        # 真空成功：代码跑通、RESULT 非空，却一次数据源都没调。**只对数据型任务
        # 判失败**（题面要文件/库/统计/时效）——「阿斯伯格孩子怎么养育」这类知识
        # 型问题本来就没有数据可取，一刀切会把它们全部判死（2026-10-19 实测连判
        # 4 次 no_data）。知识型交 critic 用 LLM 判（照原版 critic.py 的口径）。
        # 真空成功：代码跑通、RESULT 非空，却一次数据源都没调。**只对有环境
        # 的任务判失败**（2026-10-28 砍词面分型：分型权威 = 环境，scene_dir
        # 里有文件 = 本机即数据源）。无环境（空目录）不要求取数——「养育类」
        # 在无环境场景交给 critic 判自洽（照原版 critic.py 的口径）。
        try:
            import task_critic as _tc
            from pathlib import Path as _P
            # 材料面语义声明优先（2026-11-16 助产士同构）：scenes.json 显式写了
            # grounded 的场景，声明就是唯一权威 —— 不再拿目录内容当材料账。
            # P 实测：scene_data/P 里只有系统自写的 proposed_units.json /
            # web_ledger.duckdb（运行态文件），目录扫描把它们当数据源，推导题
            # （C(8,3)=56）被逼“调数据源”，答对了仍判“凭记忆编造”。
            # 没有显式声明的场景维持原判据（目录有文件 = 有环境），行为不变。
            _gdecl = None
            try:
                import scenes as _scenes
                _gdecl = (_scenes.get_scene(scene_id) or {}).get("grounded")
            except Exception:
                _gdecl = None
            _has_env = (bool(_gdecl) if isinstance(_gdecl, bool) else
                        (bool(str(scene_dir or "").strip()) and any(
                            _P(str(scene_dir)).iterdir())))
            _needs_data = _tc.needs_data(question, has_env=_has_env)
        except Exception:
            _needs_data = True
        # 真空成功：代码跑通、RESULT 非空，却一次数据源都没调。
        #   · 数据型题：一直就判失败（题面要数却没取数）；
        #   · 学习环节（require_tools）：**无条件**判失败 —— 原版 rollout 必须调
        #     primitive，凭记忆写完就交的东西进不了技能库（用户 2026-10-20）。
        # 手上已有上一轮真取到的材料 → 不算「凭记忆编造」。追问轮的语义是
        # 「把上次取到的东西说出来」，不是「再跑一遍」（原版 Phase1 学生手上
        # 就有 gathered 材料，从不要求现场执行）。材料为空时防线照旧。
        _prior_mat = [x for x in (evidence or [])
                      if isinstance(x, dict) and x.get("ok")]
        if (not err and res.get("ok") and data is not None and not tracer
                and not _prior_mat and not allow_reasoning
                and (_needs_data or (require_tools and _can_fetch))):
            err = ("场景里有可指认的数据源（本机文件/库），但这轮没调用任何"
                   "数据源（list_files/read_file/read_json/query_sql/"
                   "web_search/web_fetch/mcp_*）——答案疑似凭训练记忆编造，"
                   "不算完成；请调用数据源取真实数据再作答"
                   + ("（**学习环节**：没取证就写答案 = 这轮不算学会，也不会"
                      "被记成技能和图谱上的能力）" if require_tools else ""))
        # 命中即复用：给了技能却不调用 → 带评语重写一次（不无限循环，最后一轮
        # 如实放行并记下"没调用"，不假装复用过）。
        _called = [str(t)[6:] for t in tracer if str(t).startswith("skill:")]
        if (require_skills and _skill_names and not _called
                and not err and data is not None
                and _i < max(1, max_iters) - 1):
            err = (f"你一条已学技能都没调用（可调用的有："
                   + "、".join(_skill_names[:6]) + "）。这道题已经学过，"
                   "必须调用它们取数/组合答案 —— 凭记忆写的答案不算复用，重写。")
        # ── 前端收集同构（用户 2026-11-13：「答完后面补 result=」）──
        # 代码跑通但 RESULT 为空 ≠ 学生没作答：它的口径/计划写在注释和
        # docstring 里。原版前端会把 textarea 内容原样上交（学生不可能
        # 忘交）；这里做同一件事 —— 收集它写下的文字，不重写、不追问。
        # 代码没跑通（err/res.ok 不干净）不补：报错要如实呈现，补了会
        # 掩盖失败。收集不到任何文字（连注释都没有）也如实不补。
        if data is None and not err and res.get("ok"):
            _prose = _collect_prose(code, ns.get("RESULT"), tracer)
            if _prose:
                data = {"answer": _prose, "auto_collected": True}
                why_empty = ""
                rows = 1

        o = {"ok": bool(res.get("ok")) and data is not None and not err,
             "tool": "local_python", "rows": rows, "data": data,
             "data_sources": list(tracer),
             # 超时要能被上层认出来（见 `_run_restricted` 的说明）：重试一个
             # 还在等外部接口的执行是纯浪费，且僵尸线程会越堆越多。
             "timed_out": bool(res.get("timed_out")),
             "skills_called": _called,
             "evidence": ("data" if tracer else "knowledge"),
             "error": err or ("" if data is not None else why_empty)}
        obs.append(o)
        if o["ok"]:
            break
        fb = o["error"] or "RESULT 为空"
        # 环境回执（原版 `events` 同构）：失败时不能只给一句评语，否则模型
        # 只能照着评语改措辞 → 同一面墙连撞（见 _env_receipt 的说明）。
        _rc = _env_receipt(evidence, tracer)
        if _rc:
            fb += "\n\n【上一次的环境回执】\n" + _rc
    return obs, code


# ── 交付格式规范化（2026-11-25，用户口径：「技能不入库的原因一直是产出的
#    格式问题」）────────────────────────────────────────────────────────
# 实证出来的四类格式病，全都在「产出进入执行域之前」治：
#   ① 围栏：旧 `re.search(r"```(?:python)?\s*(.+?)```")` 的语言标签是**可选**的，
#      输出里先出现 ```text / ```bash 就取到那块；而且只取第一块，思考模型
#      常先给片段、完整程序在后面 → 取错块 = 交付被判「没交程序」。
#   ② 字符：全角破折号 U+2014、全角括号/引号/逗号、带圈序号 ①②③、
#      零宽字符 → SyntaxError（真实跑 06:39/07:16 两轮实录）。
#   ③ 契约键：学生写 `result = {}`（小写）/ `output` / `final` → 顶层没有
#      RESULT → 判词「跑完了但没有 RESULT」。
#   ④ 脚本体：`if __name__ == "__main__":` 在 exec 域里为 False（见 _ns_base
#      里设的 __name__）→ 整段不执行 → 同样「没有 RESULT」。
# ①② 只在**真的编译不过**时才动，正常代码一字不改；③ 只追加不改名。

_FENCE_BLOCK = re.compile(r"```[ \t]*([A-Za-z0-9_+.#-]*)[ \t]*\r?\n(.*?)```", re.S)
_FENCE_OPEN = re.compile(r"^\s*```[ \t]*([A-Za-z0-9_+.#-]*)[ \t]*$")
# 全角/异体字符 → ASCII（只在语法层面替换；字符串里的中文标点不动见下）
_FW_MAP = {
    "\u3000": " ", "\uff08": "(", "\uff09": ")", "\uff0c": ",", "\uff1a": ":",
    "\uff1b": ";", "\uff1d": "=", "\uff3b": "[", "\uff3d": "]", "\uff5b": "{",
    "\uff5d": "}", "\uff0b": "+", "\uff0d": "-", "\uff0a": "*", "\uff0f": "/",
    "\uff05": "%", "\uff1c": "<", "\uff1e": ">", "\uff01": "!", "\uff06": "&",
    "\uff5c": "|", "\u201c": '"', "\u201d": '"', "\u2018": "'", "\u2019": "'",
    "\u2014": "-", "\u2013": "-", "\u2026": "...", "\u00a0": " ",
    "\u200b": "", "\u200c": "", "\u200d": "", "\ufeff": "",
}
_CIRCLED_MAP = {chr(0x2460 + i): f"{i + 1})" for i in range(20)}
_CIRCLED_MAP.update({chr(0x2474 + i): f"({i + 1})" for i in range(20)})


def _strip_fence_residue(code: str) -> str:
    """去掉混进源码的围栏行（``` / ```python）与首尾空行。"""
    out: list[str] = []
    for ln in str(code or "").splitlines():
        if _FENCE_OPEN.match(ln):
            continue
        out.append(ln)
    return "\n".join(out).strip("\n")


def _compiles(code: str) -> str:
    """能编译返回空串，否则返回错误描述。"""
    try:
        compile(str(code or ""), "<mve_norm>", "exec")
        return ""
    except SyntaxError as e:
        return f"{e.msg}（第 {e.lineno} 行）"
    except Exception as e:                                  # noqa: BLE001
        return f"{type(e).__name__}: {e}"


def _fix_chars(code: str) -> tuple[str, list[str]]:
    """把语法层面的全角/异体字符换成 ASCII。返回 (新码, 替换说明)。"""
    fixes: list[str] = []
    buf: list[str] = []
    for ch in str(code or ""):
        if ch in _CIRCLED_MAP:
            buf.append(_CIRCLED_MAP[ch])
            fixes.append(f"{ch}→{_CIRCLED_MAP[ch]}")
        elif ch in _FW_MAP:
            buf.append(_FW_MAP[ch])
            if ch.strip() or ch == "\u3000":
                fixes.append(f"U+{ord(ch):04X}→{_FW_MAP[ch]!r}")
        else:
            buf.append(ch)
    # 说明去重、限长（别把 300 个全角逗号刷进日志）
    seen: list[str] = []
    for f in fixes:
        if f not in seen:
            seen.append(f)
    return "".join(buf), seen[:8]


_RESULT_ALIASES = ("result", "final_result", "finalCode", "output", "out",
                   "artifacts", "ANSWER", "answer", "final", "REPORT", "report")


def _ensure_result(code: str) -> tuple[str, str]:
    """顶层没有 RESULT 时，用学生自己写的等价变量补一行别名（不改名）。"""
    if re.search(r"^RESULT[ \t]*=", code, re.M):
        return code, ""          # 顶层已有（缩进里的不算：exec 完拿不到）
    cand = ""
    for name in _RESULT_ALIASES:
        if re.search(r"^" + re.escape(name) + r"[ \t]*=", code, re.M):
            cand = name                      # 取最后命中的那个（更靠后的别名）
    if not cand:
        return code, ""
    tail = ("\n\n# ---- MVE 交付契约补齐（自动追加，上面程序一个字没改）----\n"
            f"RESULT = {cand}\n")
    return code + tail, f"顶层无 RESULT，已补 `RESULT = {cand}`"


_CODEISH = re.compile(
    r"(?m)^[ \t]*(?:#|@|def |class |import |from |return |if |for |while |"
    r"try|except|finally|with |elif|else|pass|break|continue|raise|assert|"
    r"del |global |RESULT[ \t]*=)"
    r"|\w\s*=(?!=)|\w\s*\(|^[ \t]*[\}\)\]]")


def _drop_prose_lines(code: str) -> tuple[str, list[str]]:
    """剔掉裸在代码层的「计划文本」行（`① 第一步`、`然后克隆仓库` 这类）。

    只在**删完能编译**时采用（调用方保证），所以不会把真代码删掉——
    真代码行至少含赋值/调用/关键字，过得了 _CODEISH。
    """
    keep: list[str] = []
    dropped: list[str] = []
    for ln in str(code or "").splitlines():
        s = ln.strip()
        if not s or _CODEISH.search(ln):
            keep.append(ln)
        else:
            dropped.append(s[:40])
    return "\n".join(keep), dropped


def _normalize_code(code: str) -> tuple[str, list[str]]:
    """产出规范化：剥围栏 → （编译不过才）字符归一 / 剔散文行 → RESULT 契约补齐。"""
    issues: list[str] = []
    c = _strip_fence_residue(code)
    if not c:
        return "", issues
    if not _compiles(c):
        c, res_note = _ensure_result(c)
        if res_note:
            issues.append(res_note)
        return c, issues
    # 编译不过（_compiles 返回错误描述）—— 只做「能编译才算数」的两种手术，
    # 任一成功就收工
    fixed, fixes = _fix_chars(c)
    fixed = _strip_fence_residue(fixed)
    if fixes and not _compiles(fixed):
        issues.append("字符归一化：" + "、".join(fixes))
        c = fixed
    else:
        pruned, dropped = _drop_prose_lines(fixed)
        if dropped and not _compiles(pruned):
            issues.append("剔除代码层里的计划文本 " + str(len(dropped)) + " 行：" +
                          " / ".join(dropped[:3]))
            c = pruned
    c, res_note = _ensure_result(c)
    if res_note:
        issues.append(res_note)
    return c, issues


def _extract_code(text: str) -> str:
    """从模型输出里取出可执行的 Python 程序（2026-11-25 重写）。

    取块优先级：带 python 标签的块 → 无标签块 → 其他标签块；同档内取**最长**
    的那块（思考模型常先给片段/示例，完整程序在后）。一块都没有时，整段回退
    ——但只有能编译才认（否则仍算「没交程序」，别把叙述体当代码）。
    """
    s = str(text or "")
    blocks = [(m.group(1).strip().lower(), m.group(2))
              for m in _FENCE_BLOCK.finditer(s)]
    if blocks:
        py = [b for lang, b in blocks if lang in ("python", "py", "python3")]
        plain = [b for lang, b in blocks if not lang]
        rest = [b for lang, b in blocks
                if lang not in ("python", "py", "python3") and lang]
        # 同档内取最长的那块（思考模型常先给片段/示例，完整程序在后）。
        # ⚠️ 不在这一层判「像不像程序」（2026-11-25 用户口径）：交上来的若不
        #   是程序，Phase2 的执行/critic 自然会驳回 —— 提取器只管把模型真正
        #   给出的东西取出来，不自己再造一道主观判据。
        for group in (py, plain, rest):
            if group:
                code, _issues = _normalize_code(max(group, key=len))
                return code
        return ""
    code, _issues = _normalize_code(s)
    return code


# ---------------------------------------------------------------------------
# MCP 远端工具 → 模型可调用（打通「死通道」）
# ---------------------------------------------------------------------------
def _first_mcp_text(inner: dict) -> str:
    for c in (inner.get("content") or []):
        if isinstance(c, dict) and c.get("type") == "text":
            return str(c.get("text") or "")
    return ""


# 工具级「本轮已判死」账（tool_id → (连续失败次数, 最近原因)）。
# 为什么需要（2026-10-29 Scene H 实跑）：`mcp_neko_web_search` 因为 structuredContent
# 形状不合法一直返回 `1 validation error for CallToolResult`，但菜单里仍然列着它，
# 模型连点 3 轮 —— prompt 里「报错就换工具」是**软约束**，它照样撞同一堵墙。
# 这里把「连续失败 ≥ _MCP_FAIL_LIMIT 次」的工具从**菜单**里摘掉、单独列成
# 「本轮已证实不可用」，把软约束换成硬事实。注入（`_ns_base`）照旧不动 ——
# 旧技能可能还在调它，拔掉名字会让重放 NameError。
_MCP_FAILS: dict[str, tuple[int, str]] = {}
_MCP_FAIL_LIMIT = 2


def _note_mcp_fail(tool_id: str, why: str) -> None:
    n = _MCP_FAILS.get(str(tool_id), (0, ""))[0] + 1
    _MCP_FAILS[str(tool_id)] = (n, str(why).replace("\n", " ")[:120])


def _mcp_dead(tool_id: str) -> str:
    """已判死的工具返回「失败次数+原因」，否则空串。"""
    n, why = _MCP_FAILS.get(str(tool_id), (0, ""))
    return f"本轮已连续失败 {n} 次（{why}）" if n >= _MCP_FAIL_LIMIT else ""


def _focus_repos(text: str) -> list[str]:
    """从题干/上下文里抽出被点名的 GitHub 仓库（owner/repo，去重保序）。

    用户 2026-10-29：「重点是我希望它的搜索来源是 github 我的仓库」——
    题干给了仓库地址，取证就该直接读那个仓库，而不是拿搜索引擎的二手结果
    充数（实测搜 "voyager vlml mve github" 回来的是「扫雷游戏」和知乎帖）。
    这里只做「认出被点名的仓库」，不猜、不补——题干没给就不锁定。
    """
    out: list[str] = []
    seen: set[str] = set()
    for m in re.finditer(r"github\.com/([A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+)",
                         str(text or "")):
        r = m.group(1).rstrip(".,;)）】").removesuffix(".git")
        if r.count("/") != 1 or r in seen:
            continue
        seen.add(r)
        out.append(r)
    return out


def _repo_block(repos: list[str]) -> str:
    """锁定了仓库时给模型的硬规则（比菜单里那句「先用哪个由题目定」硬）。"""
    if not repos:
        return ""
    first = repos[0]
    return (
        "\n【本题锁定了仓库：" + "、".join(repos) + "】\n"
        "这是**你的仓库**，取证只能从仓库本身来 —— 按这个顺序：\n"
        f"  1. 仓库元数据（star/fork/开放 issue/最近推送/创建时间/语言）→ "
        f"`gh_repo_info(\"{first}\")`（一次就给全，别只拿 star 说事）；\n"
        f"  2. 目录结构 → `gh_tree(\"{first}\")`；具体文件（README/源码/配置）→ "
        f"`gh_read(\"{first}\", \"path\")`；\n"
        f"  3. 仓库自己的账（回答「活跃度/贡献/最近更新/有没有人用」必须用这些）→ "
        f"`gh_api(\"repos/{first}/commits?per_page=5\")`、"
        f"`gh_api(\"repos/{first}/contributors\")`、"
        f"`gh_api(\"repos/{first}/releases?per_page=3\")`、"
        f"`gh_api(\"repos/{first}/issues?state=all&per_page=10\")`。\n"
        "**不要用 web_search 搜这个仓库**：搜回来的是二手转载、同名项目、甚至完全"
        "无关的页面（生产实测：搜 \"voyager vlml mve github\" 拿到「扫雷游戏」和知乎"
        "「阿里国际站」，整轮 0 闭合）——那不是这个仓库的证据，拿它作答等于编造。\n"
        "仓库里确实没有的（外部评价、第三方讨论）才允许搜索，并且必须标注"
        "「这是外部说法，不是仓库数据」；仓库里有的就用仓库数据，别绕远路。\n"
    )


def _mcp_listify(obj: Any) -> Any:
    """MCP 工具常把结果包一层 `{results|items|data|rows|docs: [...]}`。

    模型的习惯写法是 `hits = tool(...)` 然后 `hits[:3]`（2026-10-29 实测
    Scene H：`KeyError: slice(None, 3, None)` —— 它拿到的是 dict，一切片就炸，
    整条维度 0 闭合）。客户端该把外壳剥掉、把列表交出去 —— 这是解包，不是
    替模型猜业务。
    """
    if isinstance(obj, dict):
        for k in ("results", "items", "data", "rows", "docs", "matches",
                  "documents", "records"):
            v = obj.get(k)
            if isinstance(v, list):
                return v
    return obj


def _unwrap_mcp(payload: Any) -> Any:
    """把 mcp_gateway.call_remote 的返回（`{result:{...}}` 或 `{error:...}`）
    翻回模型能用的 Python 对象。错误如实抛 RuntimeError —— 执行层会把它记成
    「取不到真数」，绝不冒充成功（同 critic 真空判据）。"""
    if not isinstance(payload, dict):
        return payload
    if "error" in payload:
        raise RuntimeError(f"MCP 远端调用失败：{payload.get('error')}")
    inner = payload.get("result", payload)
    if not isinstance(inner, dict):
        return inner
    if inner.get("isError"):
        sc = inner.get("structuredContent") or {}
        # `structuredContent` 不一定是对象（不守规范的 server 会塞 list/str），
        # 直接 .get 会 AttributeError 把「工具报错」变成「执行崩了」。
        err = sc.get("error") if isinstance(sc, dict) else ""
        raise RuntimeError(
            f"MCP 工具报错：{err or _first_mcp_text(inner) or '未知错误'}")
    sc = inner.get("structuredContent")
    if sc is not None:
        return _mcp_listify(sc)
    # 兜底：解析 content[0].text 的 JSON
    for c in (inner.get("content") or []):
        if isinstance(c, dict) and c.get("type") == "text":
            try:
                return _mcp_listify(json.loads(c["text"]))
            except Exception:
                return c["text"]
    return inner


def _make_mcp_callable(gw: Any, tool_id: str, loop: Any,
                       schema: dict[str, Any] | None = None):
    """造一个**同步**包装器：模型在受限 exec 里只能调同步函数，而 MCP 调用是
    异步的。用 `run_coroutine_threadsafe` 把调用桥回主事件循环（网关的 MCP 客户端
    子进程与读循环都绑在那个循环上），worker 线程阻塞等结果。

    ⚠️ 跨线程桥接是必须的：网关的 `_request` 在**主循环**里 `await` 读循环解析
    出来的 future，若在执行线程里另起一个事件循环跑它，future 跨循环不唤醒 → 死锁。
    run_coroutine_threadsafe 是标准正确路径。

    ⚠️ 必须收 `*args`（2026-10-20 服务器实测根因）：MCP 工具的入参是**具名**的
    （schema.properties），而模型照 prompt 示例写的是位置调用 `mcp_x("关键词")`。
    只收 `**kwargs` 会直接抛
    `TypeError: _sync() takes 0 positional arguments but 1 was given`
    —— 表现为「调过：mcp_x」却取不到数、维度判未闭合。这里按 schema 声明顺序
    把位置参数补成关键字（MCP 侧仍只认具名入参）。
    """
    props: list[str] = list(((schema or {}).get("properties") or {}).keys())

    def _sync(*args: Any, **kwargs: Any) -> Any:
        if args:
            if not props:
                raise TypeError(
                    f"{tool_id}() 不接受位置参数（该工具没声明入参，请用关键字传）")
            if len(args) > len(props):
                raise TypeError(
                    f"{tool_id}() 最多 {len(props)} 个位置参数"
                    f"（{'、'.join(props)}），收到 {len(args)} 个")
            for key, val in zip(props, args):
                kwargs.setdefault(key, val)
        cfut = asyncio.run_coroutine_threadsafe(
            gw.call_remote(tool_id, **kwargs), loop)
        try:
            ret = _unwrap_mcp(cfut.result(timeout=60))
        except Exception as e:
            # ⚠️ 2026-11-07 用户定调「打断」：MVE 判定这个 MCP 任务已经不需要
            # 了（或它太慢），要能**真的把它掐掉**，而不是干等 60 秒后留一个
            # 僵尸协程在事件循环里继续跑（Sherlock 全量 481 站约 35-50 秒 ——
            # 不掐掉就会占着主循环，下一轮规划拿不到干净的循环）。
            # 两层：
            # ① 本地取消协程（`run_coroutine_threadsafe` 的 future 超时**不会**
            #    自动取消底层协程，必须显式 cancel）；
            # ② 通知远端停（`notifications/cancelled`）—— 不通知的话，远端那边
            #    仍在扫 481 站。HTTP 传输下这个通知是另一次 POST，与被打断的
            #    那次请求并发发出，不会互相阻塞。
            _cancelled = False
            try:
                _cancelled = cfut.cancel()
            except Exception:
                pass
            _notified = False
            try:
                _notified = bool(asyncio.run_coroutine_threadsafe(
                    gw.cancel_remote(tool_id), loop).result(timeout=5))
            except Exception:
                _notified = False
            _note_mcp_fail(str(tool_id),
                           f"{type(e).__name__}: {e}"
                           + ("（已打断）" if _cancelled else "")
                           + ("（已通知远端停止）" if _notified else ""))
            raise
        _MCP_FAILS.pop(str(tool_id), None)
        return ret
    _sync.__name__ = str(tool_id)
    if props:
        _sync.__doc__ = f"{tool_id}({', '.join(props)}) —— MCP 远端工具"
    return _sync


_EVIDENCE_CHARS = 40000
# 证据正文的上限（2026-10-31 从 4000 提到 12000）。
# 4000 是「一行日志看着舒服」的量级，不是「够答一道题」的量级：README 真实长度
# 8~20KB，砍到 4000 只留下开头一段，于是语义层被要求在**残料**上下整体判断
# （「README 有没有写功能/安装/使用方法」），它只能按常识补 —— 判官随即判
# 「你的结论与材料账不符，材料账中只展示了部分README内容」，而引文核验也只会
# 判「编的」。生产实测（H readme_content，材料 4048 字）就是这一条。
# 12000 与 `reason_pass` 的材料预算对齐：gh_read/web_fetch 自己的上限是 20000，
# 剩下的差额由截断标注说清楚（见 `_clip_ev`）。

# fetch/搜索工具把失败包成**普通文本**返回时的措辞（2026-10-22 场景 B 实测）。
# 这些是「工具自己的失败说明」，不是网页正文；必须配合长度闸一起用。
_TOOL_ERR_HINTS = (
    "could not access the webpage",
    "refusing to fetch",
    "could not resolve host",
    "name or service not known",
    "client error '4",
    "client error '5",
    "server error '5",
)


def _render_lines(obj: Any, *, depth: int = 0, limit: int = 80,
                  chars: int = _EVIDENCE_CHARS) -> str:
    """把结构化成**一行一条**的可读文本（证据正文用）。

    为什么不能直接 `json.dumps`（2026-10-31 生产实测，两处真实失败都源于此）：
      · `gh_repo_info` 的返回是一行 JSON `{"license": "", ...}`，语义层照人话
        写成引文 `license: ""` —— 逐字核对时**对不上**，一条「没有声明许可证」
        的正确判断被判成「引文像是编的」。
      · `gh_tree` 的返回是 `["A.md", "B.md", ...]`，模型引用时写成 `A.md, B.md`
        —— 同样对不上，3 条真引文全判 miss。
    一行一条（`license: ` / `- A.md`）既让人能读，也让引文能抄对：材料长什么样，
    引文就该长什么样。这只是**呈现**，不改任何字段值。

    ⚠️ 2026-11-07：**list 按字符预算裁剪，不按条数**。
    原来 list 硬砍前 `limit`(=80) 项：MCP 的 Sherlock 返回带 `per_site`
    （481 站逐站结论）→ 只剩前 80 站，307 个「确定没注册」的站**整段丢失**。
    后果是判官看到「这个站不在清单里」却分不清它**确定没注册**还是**压根没问到**
    —— MCP 里发生的交互没回来，等于白接。
    改法：list 按**总字符预算**（`_EVIDENCE_CHARS`）裁，裁了就在末尾**如实说明**
    裁了多少（与 `_clip_ev` 同一口径：不静默截断，否则「没看到=不存在」）。
    dict 的 key 截断保持原样（那是防 dict 键爆炸的，不是正文预算）。
    """
    if isinstance(obj, dict):
        lines: list[str] = []
        for k, v in list(obj.items())[:limit]:
            if isinstance(v, (dict, list, tuple)):
                sub = _render_lines(v, depth=depth + 1, limit=limit, chars=chars)
                lines.append(f"{k}:\n{sub}" if "\n" in sub else f"{k}: {sub}")
            else:
                lines.append(f"{k}: {'' if v is None else v}")
        return "\n".join(lines)
    if isinstance(obj, (list, tuple)):
        items = list(obj)
        if all(not isinstance(x, (dict, list, tuple)) for x in items):
            out: list[str] = []
            used = 0
            for i, x in enumerate(items):
                one = f"- {x}"
                if used + len(one) > chars:
                    out.append(f"…（共 {len(items)} 项，这里只给前 {i} 项，"
                               "未给出的部分不许假设、不许按常识补）")
                    break
                out.append(one)
                used += len(one)
            return "\n".join(out)
        out2: list[str] = []
        used2 = 0
        for i, x in enumerate(items):
            one = _render_lines(x, depth=depth + 1, limit=limit, chars=chars)
            if used2 + len(one) > chars:
                out2.append(f"…（共 {len(items)} 项，这里只给前 {i} 项，"
                            "未给出的部分不许假设、不许按常识补）")
                break
            out2.append(one)
            used2 += len(one)
        return "\n".join(out2)
    return str("" if obj is None else obj)


def _flat_text(ret: Any) -> str:
    """把工具返回压成一段文本（判失败 / 剪证据共用这一套展开规则）。

    MCP 的返回被网关包成 `{"result": <工具原始返回>}`，而工具原始返回可能是
    `{"content":[{"type":"text","text":...}]}`、可能是 list、也可能直接是 str。
    展开规则只写一处，免得「证据层认得出失败、执行层认不出」。
    """
    if isinstance(ret, dict):
        if set(ret) == {"result"}:
            ret = ret["result"]
        else:
            body = (ret.get("text") or ret.get("content") or ret.get("answer")
                    or ret.get("rows") or ret)
            return body if isinstance(body, str) else _render_lines(
                _jsonable(body))
    if isinstance(ret, (list, tuple)):
        return _render_lines(_jsonable(list(ret)))
    return str(ret or "")


def _looks_like_tool_error(text: Any) -> bool:
    """这段返回是不是**工具层的失败说明**，而不是正文。

    为什么需要（同构助产士的 `result.ok`）：MCP 的 fetch 工具把失败包成
    `isError: false` 的普通文本，例如
      "Error: Could not access the webpage (Client error '403 Forbidden' ...)"
    技能代码只判 `if not page:` → 报错字符串非空 → 被当成正文写进答案。
    场景 B 那 5 条学到的配方里 4 条，答案就是 403/521/DNS 错误页 —— 学的时候
    没拦住，就固化成技能了。

    判据要**两个条件同时成立**：**短**（失败说明是一两句话）+ **命中工具的
    失败措辞**。只判关键词会误伤「正文里正常讨论 HTTPS 403」（上一版裸黑名单
    踩过这个坑）；只判长度又会误伤短正文。误判方向选安全：宁可重抓一次。
    """
    s = str(text or "").strip()
    if not s or len(s) > 900:
        return False
    low = s.lower()
    return any(h in low for h in _TOOL_ERR_HINTS)


def _clip(s: Any, n: int = _EVIDENCE_CHARS) -> str:
    return str(s or "")[:n]


def _clip_ev(s: Any, n: int = _EVIDENCE_CHARS) -> str:
    """剪证据正文，并在**剪短时如实说明**剪了多少。

    为什么必须标注（2026-10-31 实测）：材料被静默截断时，模型不知道后半段存在，
    会把「我没看到」当成「文档里没有」；判官看材料账也只看得到同一段，于是两边
    各说各话。标注之后，语义层能按「已给出部分」下判断，把缺的写进 gap。
    """
    t = str(s or "")
    if len(t) <= n:
        return t
    return t[:n] + (f"\n…（正文共 {len(t)} 字，这里只给前 {n} 字，"
                    "未给出的部分不许假设、不许按常识补）")


def _args_text(a: tuple[Any, ...], k: dict[str, Any],
               *, chars: int = 300) -> str:
    """这次调用**问了什么**（入参压成一行）——「我查的是哪张表/哪个仓库」。

    2026-10-31（A 项）：材料账过去只记「取了什么」（`text`），不记「问的谁」，
    于是「调 gh_repo_info 回答 web_facts 表字段问题」在判据眼里是合法材料
    （返回非空、答案措辞对得上）。入参才是来源凭据 —— 见 source_binding.py。
    """
    parts: list[str] = []
    for v in a:
        try:
            parts.append(v if isinstance(v, str) else repr(v))
        except Exception:
            parts.append("?")
    for kk, vv in (k or {}).items():
        try:
            parts.append(f"{kk}={vv if isinstance(vv, str) else repr(vv)}")
        except Exception:
            parts.append(str(kk))
    return _clip(" ".join(parts), chars)


def _shape_of(ret: Any) -> str:
    """这次工具调用**返回了什么形状**（一句话，只陈述事实，语言无关）。

    为什么需要（2026-10-31 H 实测）：模型把 `query_sql` 的 `{columns, rows}`
    当 list 用 → `rows[0]` → `KeyError: 0`，4 步迭代同一个错。根因不是缺一份
    "菜单说明书"——那是原版 Minecraft 的做法（控制原语固定、返回形状单一）；
    我们 23 个原语、输出语言不限死，说明书钉不完。DeepSeek 的对应物是：
    §2.3 **只约束格式/事实、不加内容偏好** —— 把"这次实际返回了什么形状"
    作为事实放回上下文，模型在工具返回之上继续推理（V3.2 "Thinking in
    Tool-Use"），下一步自己改对，不替它写"SQL 该怎么取"。
    """
    try:
        if isinstance(ret, dict) and set(ret) == {"result"}:
            ret = ret["result"]
        if isinstance(ret, dict):
            keys = [str(k) for k in list(ret.keys())[:8]]
            return f"dict，keys={keys}"
        if isinstance(ret, (list, tuple)):
            inner = type(ret[0]).__name__ if ret else "空"
            return f"list，长度 {len(ret)}，元素是 {inner}"
        return f"{type(ret).__name__}，{len(str(ret))} 字"
    except Exception:
        return ""


def _evidence_item(name: str, ret: Any, args: str = "") -> dict[str, Any]:
    """把一次**成功**调用的返回剪成一条证据（同构 maieutic 的 `gathered`）。

    助产士的口径（`src/lib/research/agent.ts`）：
        if (result.ok && result.text) { gathered.push(`【网页 URL】\\n正文`) }
        else { report.push({status:"failed"}) }        ← 失败只进汇报，**不进材料**
    所以「403 错误页当答案」在那边结构上不会发生 —— 不是靠字符串黑名单挡的。
    MVE 这里补同一层：失败（带 error / status>=400 / 空 / **工具把失败包成文本**）
    记 ok=False，不成材料。
    """
    item: dict[str, Any] = {"tool": str(name), "ok": True, "text": "",
                            "args": _clip(args, 300) if args else ""}
    if isinstance(ret, dict):
        err = ret.get("error")
        try:
            st = int(ret.get("status") or 0)
        except Exception:
            st = 0
        if err or (st and st >= 400):
            item["ok"] = False
            item["error"] = _clip(err or f"status={st}", 200)
            if ret.get("url"):
                item["source"] = _clip(ret.get("url"), 200)
            return item
        if ret.get("url"):
            item["source"] = _clip(ret.get("url"), 200)
    item["text"] = _clip_ev(_flat_text(ret))
    if not item["text"].strip():
        item["ok"] = False
        item["error"] = "返回为空"
        return item
    item["shape"] = _shape_of(ret)
    if _looks_like_tool_error(item["text"]):
        item["ok"] = False
        item["error"] = "工具返回的是失败说明，不是正文：" + _clip(item["text"], 120)
    return item


def _env_receipt(evidence: list[dict[str, Any]] | None,
                 tracer: list[str] | None,
                 *, limit: int = 5, chars: int = 260) -> str:
    """把上一轮的**环境回执**压成结构化文本（原版 `events` 同构）。

    2026-10-31 用户按原版指出：`voyager.py:255-272` 每一步都重建 human_message，
    里面带的是 `events` —— bot 真做了什么、环境怎么回它；不是一句自然语言评语。
    我们此前只把 `error` 字符串（外加判官一句话）回灌给模型，于是它只能照着
    评语改措辞，同一面墙连撞 10 轮（H 的 dim3/dim4 实测，判词几乎逐字相同）。

    这里只陈述事实，**不判对错、不认任何词**：哪个工具、成功与否、返回正文前
    N 字。没调过工具的轮次返回 ""（不硬凑一段空话）。
    """
    items = [x for x in (evidence or []) if isinstance(x, dict)]
    called = [str(t) for t in (tracer or [])]
    if not items and not called:
        return ""
    lines: list[str] = []
    if called:
        lines.append("调用过的数据源：" + "、".join(dict.fromkeys(called)))
    for it in items[-limit:]:
        name = str(it.get("tool") or "")
        # 入参进回执 = 原版 events 里「bot 真做了什么」那一半（2026-10-31 补）：
        # 只说「gh_repo_info 取到 300 字」，模型判不出「我问错了对象」。
        q = str(it.get("args") or "").replace("\n", " ")[:100]
        head = f"· {name}({q})" if q else f"· {name}"
        if it.get("ok"):
            body = str(it.get("text") or "").replace("\n", " ")
            shape = str(it.get("shape") or "").strip()
            # 形状事实（2026-10-31 补）：只说「取到 N 字」，模型判不出
            # 「拿到的是 dict 还是 list」→ `rows[0]` 这类 KeyError 照犯。
            lines.append(f"{head} → 返回{shape}；取到 {len(body)} 字："
                         f"{body[:chars]}" if shape else
                         f"{head} → 取到 {len(body)} 字：{body[:chars]}")
        else:
            why = str(it.get("error") or "").replace("\n", " ")
            lines.append(f"· {name} → 失败：{why[:chars]}")
    # ---- MCP 远端工具：把「MCP 里发生了什么」如实回灌 ----
    # 2026-11-07 用户定调：「mve 在 mcp 里发生的交互也会带回给 voyager agent
    # 和判官（不然他没法学习）」。判官那侧走材料账（`_evidence_item` → 
    # `reason_pass.material_text`，实测已能读全 481 站逐站结论）；但 Voyager
    # 这侧只拿到前 260 字摘要 —— 对「探测了 481 个站、148 个说被占用、
    # 307 个确定没注册」这种**结论分布**，前 260 字只够看见前几条，
    # 模型学不到「MCP 里发生了什么」，下一轮也就不知道怎么用。
    # 这里补一段**结构化结论**（不判对错、不改字段值，只把分布说清楚）：
    for it in items:
        if not isinstance(it, dict) or not it.get("ok"):
            continue
        if not str(it.get("tool") or "").startswith("mcp_"):
            continue
        _s = _mcp_call_summary(it.get("text") or "")
        if _s:
            lines.append(f"· {it.get('tool')} → {_s}")
    return "\n".join(lines)


def _mcp_call_summary(text: str) -> str:
    """从 MCP 返回的成型文本里读出**结论分布**（回灌给 Voyager 用）。

    只陈述事实：探测了多少站、各结论多少条、哪些是「可点开确认」的候选。
    判对错不归这里管 —— 那是判官的事。
    """
    t = str(text or "")
    if not t.strip():
        return ""
    counts: dict[str, int] = {}
    site = ""
    for raw in t.splitlines():
        line = raw.strip()
        if line.startswith("site: "):
            site = line[6:].strip()
        elif line.startswith("verdict: ") and site:
            v = line[9:].strip()
            counts[v] = counts.get(v, 0) + 1
    if not counts:
        return ""
    order = ["CLAIMED", "AVAILABLE", "UNKNOWN", "WAF", "ILLEGAL"]
    parts = [f"{k} {counts[k]} 条" for k in order if counts.get(k)]
    parts += [f"{k} {v} 条" for k, v in counts.items() if k not in order]
    return "探测结论分布：" + "、".join(parts)


def _ingest_tables(db_path: str) -> list[str]:
    """这个库里有哪些「取证落点表」（联网资料落库的那几张）。

    认的是**表名**（web_docs / web_facts / web_evidence）—— 这几张表是
    `web_ingest` 的落点约定（全场景统一），不是某个场景的特例。

    为什么模型需要知道：取证落点表**初始是空的**，只有真的调过联网/MCP
    工具才会有行。模型若只查表不取证，看到 0 行就会写出「不存在」——
    那是**真空否定**（没查 ≠ 查了没有），实测场景 L 两条维度就是这么
    假闭合的。告诉它「表空 = 还没取过料，先取证」才是关键。
    """
    try:
        p = str(db_path or "").strip()
        if not p or not p.endswith(".duckdb"):
            return []
        import duckdb
        con = duckdb.connect(p, read_only=True)
        try:
            names = {str(r[0]) for r in con.execute("show tables").fetchall()}
        finally:
            con.close()
        return sorted(n for n in names
                      if n in ("web_docs", "web_facts", "web_evidence"))
    except Exception:
        return []


def _recorder(tracer: list[str] | None, name: str,
              evidence: list[dict[str, Any]] | None = None,
              scene_id: str = "", question: str = "",
              ingest: bool = False):
    """给一个可调用套一层：**被调用时**把 name 记进 tracer（先记后调，调用失败也留痕）。

    这是堵「真空成功」新形态的关键：代码跑通、RESULT 非空，但如果一次数据源都没
    真正调用，答案八成是拿训练记忆编的 —— tracer 空就是证据。

    `evidence`：给了就把每次调用的**实际返回**剪成证据条目（见 `_evidence_item`）。
    tracer 只回答「调没调」，evidence 才回答「取到了什么」—— 后者才是闸门判
    闭合时要看的东西（同构助产士的 gathered/report 两本账）。

    `ingest`：True 时，这次调用的返回**顺手落进本场景数据源**
    （web_ingest_learning → web_docs 资料行 + web_evidence 事实行）。
    只给**联网/MCP 原语**开（`origin=net` / `origin=mcp`）—— 本机原语
    （read_file / list_files）落库没意义，query_sql 是查库不是取资料。
    落库是**副产物**：失败只吞掉，不影响这次调用本身（取证成功就是成功，
    材料账照常记，判官照常看）。
    """
    def deco(fn: Any) -> Any:
        def _w(*a: Any, **k: Any) -> Any:
            if tracer is not None:
                tracer.append(name)
            _args = _args_text(a, k) if evidence is not None else ""
            try:
                ret = fn(*a, **k)
            except Exception as e:
                if evidence is not None:
                    evidence.append({"tool": str(name), "ok": False,
                                     "args": _args,
                                     "error": _clip(f"{type(e).__name__}: {e}",
                                                    200)})
                raise
            if evidence is not None:
                evidence.append(_evidence_item(name, ret, args=_args))
            if ingest and scene_id:
                # 落库放在最后：取证/记证据已经完成，落库失败不影响它们。
                try:
                    import web_ingest_learning as _wil
                    _wil.ingest(scene_id, question, name, ret)
                except Exception:
                    pass
            return ret
        _w.__name__ = str(name)
        return _w
    return deco


def _code_tools_section(scene_id: str) -> str:
    """本场景执行域的**真实**工具清单 —— 名字与签名从 code_env 实取。

    ★ 2026-11-25 实证（DEV 生命游戏 run 13，落盘 main.py 19 行 1411 字）：
      PROMPT_SYSTEM 里写死「你只能使用 list_files / read_file / read_json /
      query_sql / web_search / web_fetch（不给写盘、不给起进程）」，而 CODE
      场景执行域实际有 code_env 那 13 个（write_file / run_cmd / repo_clone /
      serve_start…），P2 的题面又要求学生用它们。两套清单互相矛盾 →
      glm-5.3 在 ```python 块里纠结「serve_start 到底存不存在」1411 字，
      一个字代码没写就被截断 → 落盘成纯思考的 main.py → 执行 SyntaxError
      → 入库门拒 → 工作台永远空。
      清单必须从执行域**实取**（名字+签名），手写必然漂移。
    """
    try:
        import code_env as _ce
        fns = _ce.ns_fns(str(scene_id or ""))
    except Exception:
        return ""
    if not fns:
        return ""
    import inspect
    rows: list[str] = []
    for name in sorted(fns):
        if str(name).startswith("_"):
            continue
        try:
            sig = str(inspect.signature(fns[name]))
        except (TypeError, ValueError):
            sig = "(...)"
        rows.append(f"  {name}{sig}")
    return ("\n\n【本场景真实可调用的工具 —— 以此为准，**覆盖上文那份通用清单**】\n"
            "本场景带编译/执行环境。下面这些函数**已经注入执行域**，直接调用即可"
            "（不用 import、不用猜名字、不要怀疑它们是否存在）：\n"
            + "\n".join(rows) + "\n"
            "上文那段「你只能使用 list_files / read_file / read_json / query_sql / "
            "web_search / web_fetch」「不给写盘、不给起进程」是**通用场景**的清单，"
            "在本场景**作废** —— 以这份为准。\n"
            "题面或评语里提到的 write_file / run_cmd / run_tests / repo_clone / "
            "serve_start 等，都是真的，就在上面。"
            "写文件用 write_file，跑程序用 run_cmd，克隆仓库用 repo_clone。\n")


def _mcp_prompt_section(scene_id: str) -> str:
    """把经 MCP 接入的远端工具（名字/签名）写进 prompt，让模型知道能调它。

    只在真有 mcp 条目（server 连上、expose_as_actions 注册了）时才返回非空 ——
    server 没连上就不误导模型去调一个不存在的函数。

    ★ 说明书不能截断（2026-11-09 实测）：原来 `description[:48]` 只留前 48 字，
    而 server 自己写的**关键警告在末尾**（sherlock 的「⚠️ 题目里出现
    『用 sherlock 查某用户名』时，**直接调用本工具**，不要用搜索引擎去查
    『sherlock 这个工具的说明』」）→ 2026-11-07 加的警告**从未生效过**：
    模型只看到「在 481 个公开站点上并发探测某 username 是否被注册（Sherlock
    站点规格驱动」这句介绍，正好是「介绍文章」那层意思 → 就去搜文章了。

    ★ 参数要带**语义**，不只带类型（同一批实测）：原来只印
    `timeout: number=...`，模型不知道 timeout 是「单站点请求超时」，
    当成「整体超时」传了 timeout=10（省时间）→ 462 站 × 每站最多 10s，
    整体反而更慢（实测全量 30.15s），外层 30s 墙钟先爆 →
    「执行超时（>30s）」。参数说明直接来自 server 的 inputSchema，
    与实际行为同源（server 自己就是这么用的）。
    """
    if not scene_id:
        return ""
    try:
        import actions
        items: list[str] = []
        dead: list[str] = []
        for e in actions.enabled_entries(scene_id):
            if str(e.get("origin") or "") != "mcp":
                continue
            name = str(e.get("name"))
            why_dead = _mcp_dead(name)
            if why_dead:
                dead.append(f"  {name} —— {why_dead}，别再调它，换同类工具")
                continue
            schema = e.get("input_schema") or {}
            props = schema.get("properties") or {}
            required = set(schema.get("required") or [])
            parts = []
            for pname, pinfo in props.items():
                pinfo = pinfo or {}
                ptype = pinfo.get("type", "str")
                # 参数说明跟着参数走（不截断到只剩类型）：
                # 模型不知道「timeout 是单站还是整体」就会猜错用法。
                pdesc = " ".join(str(pinfo.get("description") or "").split())
                seg = f"{pname}: {ptype}"
                if pname in required:
                    seg += "（必填）"
                if pdesc:
                    seg += f" —— {pdesc}"
                parts.append(seg)
            sig = ", ".join(parts) if parts else ""
            desc = " ".join(str(e.get("description") or "").split())
            items.append(f"  {name}({sig})  → {desc}")
        out = ""
        if items:
            out += ("\n此外，以下**经 MCP 接入的远端工具（猫娘计划 mcp 同构）**可直接调用"
                    "（名字就是函数名，联网优先用它们）：\n" + "\n".join(items))
        if dead:
            out += ("\n以下工具**本轮已实测不可用**，别浪费步数去调（报错就换同类）：\n"
                    + "\n".join(dead))
        if out:
            return out
    except Exception:
        pass
    return ""


async def ensure_mcp_tools(scene_id: str) -> dict[str, Any]:
    """把**当前场景**的远端 MCP 工具挂进注册表（连 server + expose 成场景条目）。

    为什么必须在使用它的每条路径上都做一次（2026-10-20 服务器实测）：
    `_ns_base` 只注入「注册表里已有」的 mcp 条目，而这些条目是
    `learn_orchestrate` ③ 步 `connect_all() + expose_as_actions()` 才注册的。
    consume 是**新进程**，从没走过那一步 → 复用配方时 `mcp_neko_web_search`
    一个都注入不进去 → 重放直接 `NameError` → 用户看到「第二次导入还是用不上
    第一次学的」。能力来源（网关）必须先接上，后面才有"注入"可言。

    幂等：已连上的 server 不重连（重连会白起子进程）。连不上/没配置都如实返回
    原因，不假装工具有了。

    **但「已连上」必须按事件循环判**（2026-10-21 Scene H 实测，第二层坑）：
    面板每次导入都 `asyncio.run()` 起一个**新循环**，网关却是进程级单例；
    stdio 的 transport / _read_loop 绑在连接时的那个循环上。第一次导入连的
    循环跑完就关了，之后每次导入 `connected_servers()` 都非空 → 跳过重连 →
    把 MCP 调用桥到已关闭的旧循环 → 永远等不到响应，每条技能重放撑满墙钟
    （5 条全部「执行超时（>55s）」，而 16:14 重启后第一次导入明明是通的）。
    所以这里发现「绑在别的循环上的死连接」就断开重连 —— 子进程会白起一批，
    这是换取「每次导入 MCP 都真能用」的代价。
    """
    if not scene_id:
        return {"exposed": [], "why": "未指定场景 → 不接远端工具"}
    try:
        import mcp_gateway
        gw = mcp_gateway.get_gateway()
        cur = asyncio.get_running_loop()
        reconnected: list[str] = []
        if gw.stale_servers(cur):
            reconnected = list(gw.stale_servers(cur))
            await gw.disconnect_all()      # 死连接必须整批换掉（都绑旧循环）
        if not gw.connected_servers():
            await gw.connect_all()
        exp = gw.expose_as_actions(scene_id)
        return {"exposed": list(exp.get("exposed") or []),
                "servers": gw.connected_servers(),
                "reconnected": reconnected,
                "reason": str(exp.get("reason") or "")}
    except Exception as e:      # 网关挂了不该拖垮消费/学习，如实报即可
        return {"exposed": [], "error": f"{type(e).__name__}: {e}"}


# ---------------------------------------------------------------------------
# 条目化：本机原语是「猫爪总开关」下的一组条目（同构 neko 的插件条目）
# ---------------------------------------------------------------------------
# 用户 2026-10-19：「voyager 的基础抓手、能力和猫娘 neko 的 MCP、插件、猫爪
# 总开关、以及猫爪总开关下面的内容，这块是同构的」。所以本机原语不能是藏在
# 执行层里的几个 lambda —— 它必须**注册成条目**：
#     origin="local" / group="本机能力"
# 这样执行层给模型的抓手清单（actions.enabled_entries）里就有它们，面板上也
# 能看到「本机能力」这一组的总开关；关掉 = 对模型不可见、也调不动。
def run_python(scene_dir: str, code: str, timeout: float = 20.0) -> dict[str, Any]:
    """在本机受限执行域里跑一段 Python，返回它 print 出来的东西。

    为什么必须单开（2026-11-14 场景 P 实测）：P 没有题库，题目由模型按书的
    单元现场出，判据是「它自己算过」。旧菜单只有 list_files/read_file/
    query_sql —— 没有库就没有算力，模型只能口头推理，Phase1 连续 3 轮整篇
    逐字相同（判官原话：「与上一次提交一字不差 —— 这不是修改」）。
    数学场景的「取证手段」就是计算本身，没有它整条闭环空转。

    允许：math / statistics / itertools / fractions / decimal / sympy（有则注入）。
    不允许：import / open / eval / exec / 任何未列出的名字（同 _run_restricted）。
    """
    import builtins as _bi
    import math, statistics, itertools, fractions, decimal
    import json as _json

    lines: list[str] = []

    def _print(*a, sep=" ", end="\n", **k):
        lines.append(sep.join(str(x) for x in a))

    names = ("range", "len", "min", "max", "abs", "sum", "round", "sorted",
             "enumerate", "zip", "map", "filter", "list", "dict", "set",
             "tuple", "str", "int", "float", "bool", "pow", "divmod", "any",
             "all", "repr", "format", "reversed", "isinstance", "slice",
             "frozenset", "complex", "Exception")
    builtins_map = {n: getattr(_bi, n) for n in names if hasattr(_bi, n)}
    builtins_map["print"] = _print
    # 与 _ns_base 同一份口径（2026-11-18）：os/sys 只读门面 + 白名单 import。
    builtins_map["__import__"] = _safe_import

    ns: dict[str, Any] = {
        "__builtins__": builtins_map,
        "os": _OS_FACADE, "sys": _SYS_FACADE,
        "math": math, "statistics": statistics, "itertools": itertools,
        "Fraction": fractions.Fraction, "Decimal": decimal.Decimal,
        "json": _json, "print": _print,
    }
    try:
        import sympy as _sp
        ns.update({
            "sympy": _sp, "solve": _sp.solve, "symbols": _sp.symbols,
            "sqrt": _sp.sqrt, "Rational": _sp.Rational, "simplify": _sp.simplify,
            "Eq": _sp.Eq, "nsolve": _sp.nsolve, "point": _sp.Point,
            "Line": _sp.geometry.Line, "Triangle": _sp.geometry.Triangle,
            "polygon": _sp.Polygon, "Segment": _sp.Segment,
        })
    except Exception:
        pass

    r = _run_restricted(code, ns, timeout)
    return {**r, "stdout": "\n".join(lines)[-8000:],
            "hint": "stdout 只收 print 出来的内容；算完不 print 等于没算。"}


PRIMITIVES: list[dict[str, Any]] = [
    {"name": "list_files",
     "fn": list_files,
     "desc": ("列出场景目录/应用工作区里的文件（path 相对场景目录）。"
              "返回 [{\"path\",\"name\",\"is_dir\",\"size\",\"mtime\"}, ...]"),
     "schema": {"type": "object", "properties": {
         "path": {"type": "string"}, "pattern": {"type": "string"},
         "limit": {"type": "integer"}}, "required": []}},
    {"name": "read_file",
     "fn": read_file,
     "desc": "读一个文本文件（只读、限长）。返回 {\"text\": ..., \"path\": ...}",
     "schema": {"type": "object", "properties": {
         "path": {"type": "string"}, "max_bytes": {"type": "integer"}},
         "required": ["path"]}},
    {"name": "read_json",
     "fn": read_json,
     "desc": "读一个 JSON 文件并解析（.json 用它，别自己解析）",
     "schema": {"type": "object", "properties": {"path": {"type": "string"}},
                "required": ["path"]}},
    {"name": "query_sql",
     "fn": query_sql,
     # 返回形状必须写在说明书里（2026-10-31 H 实测）：不写 → 模型按「行是
     # dict / 结果可直接迭代」写代码（`for c in r: c[1]`、`r[0][0]`），
     # 撞的永远是 IndexError/KeyError，而判词只说「报错」，它不知道错在形状。
     "desc": ("查场景目录里的 .duckdb（只读；没有库时如实报没有）。"
              "返回 {\"columns\": [列名...], \"rows\": [[值...], ...]} —— "
              "取第一行第一列 = r[\"rows\"][0][0]；不要直接 for 循环 r"),
     "schema": {"type": "object", "properties": {"sql": {"type": "string"}},
                "required": ["sql"]}},
    {"name": "run_python",
     "fn": run_python,
     "desc": ("在本机跑一段 Python 并返回 print 出来的内容（数学题就用它算）。"
              "可用：math / statistics / itertools / Fraction / Decimal / "
              "sympy(solve, symbols, sqrt, Rational, Point, Line, Triangle, "
              "simplify, Eq, nsolve)；内置 range/len/min/max/abs/sum/round/"
              "sorted/enumerate/zip 等。可 import：os / sys（只读门面：os.path、"
              "os.name、sys.platform 等）+ json / re / datetime / statistics / "
              "fractions / decimal / hashlib；**没有 open / eval / subprocess**。"
              "返回 {\"ok\": true, \"stdout\": ...}，算完必须 print"),
     "schema": {"type": "object", "properties": {
         "code": {"type": "string"}, "timeout": {"type": "number"}},
         "required": ["code"]}},
]
LOCAL_GROUP = "本机能力"

# 「交卷」动作（2026-11-13，用户口径：注册成和 MCP 一样的工具）：
# Phase1 学生的一个正式动作，注册进场景动作表（面板动作清单里能看到），
# 而不是只写在一段提示词里。handler 由编排层每轮设置（submit_spec 要带
# 当轮的 question / dimensions / 判官上下文），这里只做转发。
_SUBMIT_HANDLERS: dict = {}


def set_submit_handler(scene_id: str, fn) -> None:
    """注册本场景的 Phase1 交卷处理器，并登记成场景的一个动作条目。"""
    sid = str(scene_id)
    _SUBMIT_HANDLERS[sid] = fn
    try:
        import actions as _acts
        spec = _acts.ActionSpec(
            name="submit_spec",
            description=("交卷：把这一轮的整篇答案交给助产士判官。返回值就是判词"
                         "（passed / addressed / open / questions）——未过时 open "
                         "是还没答到的维度、questions 是追问，改完再交一次。"),
            fn=lambda text="": _dispatch_submit(sid, text),
            scene_id=sid, origin="local", group=LOCAL_GROUP,
            input_schema={"type": "object",
                          "properties": {"text": {
                              "type": "string",
                              "description": "整篇答案文字（陈述句，逐维度写结论）"}},
                          "required": ["text"]},
            impl="local_agent:submit_spec")
        _acts._REGISTRY.setdefault(sid, {})["submit_spec"] = spec
    except Exception:
        pass


def clear_submit_handler(scene_id: str) -> None:
    """Phase1 结束后撤掉（consume 侧不该看到一个只能判 Phase1 的交卷动作）。"""
    sid = str(scene_id)
    _SUBMIT_HANDLERS.pop(sid, None)
    try:
        import actions as _acts
        _acts._REGISTRY.get(sid, {}).pop("submit_spec", None)
    except Exception:
        pass


def _dispatch_submit(scene_id: str, text: str) -> Any:
    fn = _SUBMIT_HANDLERS.get(str(scene_id))
    print(f"  · [交卷按钮] 学生调用了 submit_spec（场景 {scene_id}，"
          f"{len(str(text or ''))} 字）", flush=True)
    if fn is None:
        return {"error": "当前没有可交卷的阶段（submit_spec 只在学习环节 "
                         "Phase1 有效）"}
    return fn(text)


def submit_spec(text: str = "", scene_id: str = "") -> Any:
    """模块级入口（给快照恢复 / actions.invoke 用）。"""
    if scene_id:
        return _dispatch_submit(scene_id, text)
    for sid in list(_SUBMIT_HANDLERS):
        return _dispatch_submit(sid, text)
    return {"error": "当前没有可交卷的阶段"}


def bind(scene_dir: str, db_path: str = "") -> list[dict[str, Any]]:
    """把原语绑到某个场景目录上（给 actions.register_local 用）。

    `db_path`：场景契约里的库（场景库形态 kind=scene 的 duckdb 常不在
    scene_dir 里，B 在 scene_data/P）。传了就优先查它 —— 这是「一个执行
    工具」的一半：模型在代码里 query_sql 就能查场景库，不必只走 SQL 专用
    通道（2026-10-29 用户拍板「抄 DeepSeek 原理」）。
    """
    from functools import partial
    out = []
    for p in PRIMITIVES:
        if p["name"] == "query_sql":
            fn = (lambda sql, _d=scene_dir, _db=db_path:
                  query_sql(_d, sql, _db))
        else:
            fn = partial(p["fn"], scene_dir)
        out.append({"name": p["name"], "fn": fn,
                    "description": p["desc"], "schema": dict(p["schema"]),
                    "impl": f"local_agent:{p['name']}"})
    return out


def primitive_names() -> list[str]:
    return [p["name"] for p in PRIMITIVES]


def _mcp_tool_specs() -> dict[str, dict]:
    """MCP 远端工具的**说明书与签名**（从网关取，server 自报）。

    原来 MCP 工具在菜单里一律显示「（没有说明，按名字判断）」——模型既不知道
    它能干什么、也不知道参数怎么传。2026-11-07 场景 L 实测：题面点名
    「用 sherlock 工具查某用户名」，模型既不知道有 `mcp_sherlock_lookup_username`
    这个抓手（字母序截断把它砍掉了），菜单里也没有它的说明 → 转头去搜
    「介绍 sherlock 的文章」。

    额外记下 **server 名**与 **tools/list 原始顺序**：MCP server 用
    `tools/list` 的先后声明自己的主工具（Sherlock 把 `lookup_username` 排第一）。
    MVE 侧据此**选工具**时不必自己发明「哪个更相关」——那是 server 的自述，
    不是调用方的猜测（见 `_pick_mcp_tool`）。
    """
    out: dict[str, dict] = {}
    try:
        import mcp_gateway
        for t in (mcp_gateway.get_gateway().list_tools() or []):
            tid = str(t.get("tool_id") or "")
            if tid:
                out[tid] = {"desc": str(t.get("description") or ""),
                            "schema": t.get("input_schema") or {},
                            "server": str(t.get("server") or ""),
                            "name": str(t.get("name") or "")}
    except Exception:
        pass
    return out


def _pick_mcp_tool(question: str, specs: dict[str, dict]) -> str:
    """挑一个 MCP 工具当示例 —— **结构化选择，不打分**。

    2026-11-07 用户定调：「相关性打分制不要自己发明」。原版 Sherlock 压根没有
    「哪个工具更相关」这种判断 —— 它只有一个入口 `sherlock <username>`，
    站点选择靠 `--site` 显式指定。同一原则搬到工具层，MVE 的选择只有两级，
    都是**确定性**的：
      ① 题面**字面**出现某个工具名（完整 tool_id 或去掉 server 前缀的短名）
         → 就是它；
      ② 题面点名了某个 **server**（如「用 sherlock 工具」）→ 取该 server 在
         `tools/list` 里**排第一**的工具 —— 顺序是 server 自己声明的
         （MCP 规范里 tools/list 的先后即 server 的呈现次序），MVE 不猜。
    两级都不命中 → 返回 ""（不硬塞一个工具进示例）。
    """
    q = str(question or "").lower()
    if not q or not specs:
        return ""
    # ① 字面点名工具
    for tid, spec in specs.items():
        short = str(spec.get("name") or "")
        if tid.lower() in q or (short and len(short) >= 4 and short.lower() in q):
            return tid
    # ② 点名 server → 取该 server tools/list 里第一个
    for tid, spec in specs.items():
        srv = str(spec.get("server") or "")
        if srv and len(srv) >= 3 and srv.lower() in q:
            return tid        # dict 保序 = tools/list 原始顺序
    return ""


# 组名别名：题面里说「GitHub」也算点到 gh_* 那组工具（组名，不是工具名单）。
_MENU_GROUP_ALIAS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("gh_", ("github",)),
    ("mcp_time_", ("time", "时间")),
    ("mcp_ddg_", ("duckduckgo",)),
)


def _order_menu(names: list[str], question: str = "",
                descs: dict[str, str] | None = None) -> list[str]:
    """把工具清单**原样摊开**给模型，只按「题面字面点到哪个」排前面。

    ⚠️ 2026-11-07 用户定调：**这里不做相关性打分**。
    之前那版是自己发明的打分制（命中片段长度加总 + 关键词命中 ×30），
    越权替模型判断「哪个工具更相关」。原版 Sherlock 压根没有这种机制 ——
    它的站点选择只有一条路：`--site` **显式指定**，其余全量遍历，
    判定全在代码里（`sherlock.py:410-456`）。同一原则搬到工具层：
      · **MVE 负责把工具摊开、说清各自能干什么**（server 自报说明书）；
      · **选哪个由模型自己判断**（它有题面、有说明书、有 schema）；
      · **MVE 不替模型排序打分**，更不发明关键词权重。
    剩下的原逻辑全在 MCP 里（Sherlock 的 481 站探测、确定性判定）。

    排在前面的唯一依据：**题面里字面出现工具名**（确定性、可解释、不猜语义）。
    例：题面写「用 sherlock 查」→ `mcp_sherlock_*` 排前面。
    这不是相关性打分 —— 是字面命中，且**不改变清单内容**，只调顺序。

    ⚠️ 组内**不按字母序**排（2026-11-07）：同一 server 的工具按它自己在
    `tools/list` 里声明的顺序排 —— 那是 server 的自述（Sherlock 把主工具
    `lookup_username` 排第一）。按字母序会把 `list_sites` 顶到
    `lookup_username` 前面，模型照着第一个就调错 —— 上一版用打分权重去
    纠正它，那是越权；正确做法是**信 server 的声明顺序**。
    """
    q = str(question or "").lower()
    if not q or not names:
        return list(names)
    descs = descs or {}
    specs = _mcp_tool_specs()
    # server 自报顺序（tools/list 的原始次序）
    mcp_order = {tid: i for i, tid in enumerate(specs)}

    def _key(n: str):
        if n in mcp_order:
            return (1, mcp_order[n], n)      # MCP 组内按 server 声明序
        return (0, 0, n)                     # 本机/联网组保持原样（字母序）

    hit: list[str] = []
    rest: list[str] = []
    for n in names:
        low = str(n).lower()
        # 工具名按非字母数字切片段；任一片段在题面里字面出现 → 算题面点到它
        terms = [f for f in re.split(r"[^a-z0-9]+", low) if len(f) >= 3]
        # ⚠️ **传输层前缀不算语义**：`mcp` 只是「MCP 接进来」的前缀，题面里
        # 出现一次 `mcp_sherlock_lookup_username` 会让**所有** mcp_* 工具的
        # `mcp` 片段都命中 → 全被拉进 hit 组，排序退化成「按 server 声明序」，
        # 题面点名的那个反而排不到前面（实测：lookup 排到第 11 位）。
        # 去掉它，命中才真的是「题面点了这个工具/这个 server」。
        terms = [t for t in terms if t != "mcp"]
        # 组名别名（gh_* ↔ GitHub）也算字面命中：题面说的是**能力**不是工具名
        for pref, aliases in _MENU_GROUP_ALIAS:
            if low.startswith(pref):
                terms += [a for a in aliases]
        if any(t in q for t in terms):
            hit.append(n)
        else:
            rest.append(n)
    hit.sort(key=_key)
    rest.sort(key=_key)
    return hit + rest


def tool_descriptions() -> dict[str, str]:
    """名字 → 一句话说明（给学习侧的工具菜单用，不写死名单）。

    2026-10-29 生产实测的坑：菜单里原来只有**光秃秃的函数名**（gh_read、
    query_sql…），模型根本不知道 gh_read 是"读 GitHub 仓库文件"——于是
    「读一下某仓库」的题它去 web_search 搜摘要、再照抄示例里的 web_fetch，
    抓回来的正文是 youtube 首页，答案却是编的。工具说明书就是能力边界，
    得如实告诉它（同 DeepSeek 工具调用的 function description）。
    """
    out: dict[str, str] = {}
    for p in PRIMITIVES:
        out[str(p["name"])] = str(p.get("desc") or "")
    for mod in ("net_tools", "gh_tools"):
        try:
            m = __import__(mod)
            for p in (getattr(m, "PRIMITIVES", []) or []):
                out[str(p["name"])] = str(p.get("desc") or "")
        except Exception:
            continue
    # MCP 远端工具：说明书由 **server 自己提供**（同 DeepSeek 的 function
    # description）。原来完全没有这一路 → MCP 工具在菜单里一律「（没有说明，
    # 按名字判断）」（2026-11-07 场景 L 实测）。
    for tid, spec in _mcp_tool_specs().items():
        d = " ".join(str(spec.get("desc") or "").split())
        if d:
            out[tid] = d[:200] + ("…" if len(d) > 200 else "")
    # 交卷动作：只在 Phase1 有效（handler 由编排层每轮设置），说明写清楚它
    # 回什么 —— 否则模型看到一个陌生名字不会用（它按菜单挑函数）。
    out["submit_spec"] = ("交卷：把整篇答案交给助产士判官，返回值就是判词"
                          "（passed/addressed/open/questions）。未过就按 open "
                          "把结论改写成完整句子再交一次")
    return out


# ---------------------------------------------------------------------------
# 技能结晶：把一段跑通的 Python 存成可重放的条目
# ---------------------------------------------------------------------------
# ─── 模块权限：os / sys 只读门面（2026-11-18 用户：「给学生 agent 环境权限」）───
# 旧口径是「执行域没有 import」。这条边界拿**语法**当安全，代价很实在：学生要
# 判断「这台机器是不是 Windows」「这个路径算不算绝对」「平台是什么」时无路可
# 走 —— _is_abs() 审计题实测：os/sys 全 ImportError，学生只能猜环境，RESULT
# 里永远写 unknown（chat 账本原话：「这个环境禁用了 os/sys 模块」）。
#
# 原版 Voyager 给 agent 的是**能力面**（mineflayer 的 bot API），不是宿主进程；
# 这里同理：给 os/sys 的**只读能力子集**，不给宿主 shell。
#
# 给的：os.path 全套 + name/sep/altsep/curdir/pardir/linesep/extsep/devnull +
#       getcwd/getenv/environ(拷贝快照)；sys.platform/version/version_info/
#       maxsize/executable/argv。
# 不给：写盘（remove/unlink/rename/mkdir/chmod…）、起进程（system/popen/spawn*/
#       fork/exec*）、open、subprocess、eval/exec/getattr 逃逸。
# 场景数据的读写仍走 read_file / list_files / query_sql —— 那条路有 tracer 落账，
# 拿 os 兜圈子会绕开取证账，所以能力面只开到「判断环境」为止。


class _OsFacade:
    """os 的只读门面（路径判断 + 常量 + 只读环境）。"""

    path = os.path
    name = os.name
    sep = os.sep
    altsep = os.altsep
    curdir = os.curdir
    pardir = os.pardir
    linesep = os.linesep
    extsep = os.extsep
    devnull = os.devnull

    @staticmethod
    def getcwd() -> str:
        return os.getcwd()

    @staticmethod
    def getenv(key: str, default: Any = None) -> Any:
        return os.getenv(key, default)

    @property
    def environ(self) -> dict[str, str]:
        # 拷贝快照：改它不影响宿主进程的环境。
        return dict(os.environ)

    def __repr__(self) -> str:
        return "<module 'os' (MVE 只读门面)>"


class _SysFacade:
    """sys 的只读门面（平台/版本/上限；不含 path 与任何可写入口）。"""

    platform = _sys.platform
    version = _sys.version
    version_info = _sys.version_info
    maxsize = _sys.maxsize
    maxunicode = _sys.maxunicode
    byteorder = _sys.byteorder
    executable = _sys.executable

    def __init__(self) -> None:
        # 每份门面自己的 argv（类属性会让所有学生会话共享同一个列表）。
        self.argv = []

    @staticmethod
    def getdefaultencoding() -> str:
        return _sys.getdefaultencoding()

    def __repr__(self) -> str:
        return "<module 'sys' (MVE 只读门面)>"


_OS_FACADE = _OsFacade()
_SYS_FACADE = _SysFacade()

# 允许 import 的纯标准库（无可写入口、无进程/网络能力）。
# 刻意不含：subprocess / socket / shutil / pathlib / tempfile / importlib.machinery。
_ALLOWED_STDLIB = (
    "json", "re", "math", "itertools", "functools", "collections", "string",
    "datetime", "statistics", "fractions", "decimal", "hashlib", "base64",
    "textwrap", "difflib", "unicodedata", "random", "operator", "heapq",
    "bisect", "copy", "uuid", "csv", "io", "typing", "enum", "dataclasses",
)


def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
    """执行域的 import：os/sys 只回门面，其余只放白名单 stdlib。

    `from os.path import isabs` 的 name 是 "os.path"，必须回**真模块**
    （门面对 from-import 的 getattr 不成立）；`from os import path` 走 name="os"，
    getattr(门面, "path") 已在 _OsFacade 上。
    """
    full = str(name or "")
    base = full.split(".")[0]
    if full == "os.path":
        return os.path
    if base == "os":
        return _OS_FACADE
    if base == "sys":
        return _SYS_FACADE
    if level == 0 and base in _ALLOWED_STDLIB:
        import importlib
        return importlib.import_module(full)
    raise ImportError(
        "执行域只允许这些模块：os / sys（只读门面）+ "
        + " / ".join(_ALLOWED_STDLIB)
        + "；subprocess / socket / shutil / pathlib / open 不提供。"
        "读场景数据请用 read_file / list_files / query_sql。")


def _ns_base(scene_dir: str, scene_id: str = "",
             tracer: list[str] | None = None,
             loop: Any = None,
             evidence: list[dict[str, Any]] | None = None,
             db_path: str = "",
             question: str = "",
             submit_fn=None) -> dict[str, Any]:
    """执行命名空间。

    给了 scene_id 就**按注册表里的启用条目**建（猫爪总开关关掉的组不注入 ——
    模型连名字都拿不到，这和 neko 关掉插件后条目消失是同构的）；没给就用
    全量原语（结晶重放/测试用）。本机原语（origin=local）+ 联网原语
    （origin=net）+ MCP 远端工具（origin=mcp）都从这里出。

    `tracer`：给了就记录**哪些数据源被真正调用**（先记后调，失败也留痕）——
    solve 用它堵「代码跑通、RESULT 非空却一次都没取数」的真空成功新形态。

    `loop`：MCP 同步包装器要把调用桥回**哪个**事件循环。不传就取当前线程正在跑的
    循环（solve 在 loop 线程里调用，够用）；`run_saved_async` 把 exec 挪到 worker
    线程后必须**显式传**（worker 线程自己没有运行中的循环，`get_running_loop()`
    必抛 RuntimeError → mcp_* 一个都注入不进去 → 重放配方 NameError）。

    `question`：本题题面。**联网/MCP 取证后落库要用**（web_ingest 的
    `web_docs.query` / `web_evidence.question` 记的是「这次为哪件事取的」）。
    给了 scene_id + question 时，取证原语的返回会经 `web_ingest_learning`
    落进本场景数据源 —— 这补的是回路的学习侧那一半（消费侧那半在
    consume.py）。不落库的后果实测过（场景 L）：维度派成「查 web_docs 表」
    （落点是对的），但表 0 行 → 模型查空表 → 写出「不存在」的**真空否定**，
    同时 tracer 空 → 整题判 no_data。
    """
    full: dict[str, Any] = {
        "list_files": lambda path="", pattern="*": list_files(
            scene_dir, path, pattern),
        "read_file": lambda path, max_bytes=_MAX_BYTES: read_file(
            scene_dir, path, max_bytes),
        "read_json": lambda path: read_json(scene_dir, path),
        "query_sql": lambda sql: query_sql(scene_dir, sql, db_path),
    }
    # ---- 代码仓库场景（DEV 一类）：环境 = 编译器 ----
    # 与 GTA 的 bridge 同构（2026-11-24 用户口径「gta 的 phase2 代码在环境里跑
    # 并拿到反馈，dev 同理只是环境变成编译器」）：学生写的程序调用这些原语 =
    # 对外部环境做动作，回执（exit/stdout/stderr/elapsed）就是执行产物。
    # 仓库由 scenes.data_source 声明，是场景契约的硬拒绝项 —— 与 query_sql
    # 一样不受猫爪门控（猫爪管外来抓手，不管场景自己绑定的环境）。
    _code_names: set[str] = set()
    try:
        if scene_id:
            import code_env as _ce
            _cfns = _ce.ns_fns(str(scene_id))
            if _cfns:
                full.update(_cfns)
                _code_names = set(_cfns)
    except Exception:
        _code_names = set()
    # 「提交」是学生的一个动作（用户 2026-11-13：尝试送不进答题的根因是
    # 提交不在它的动作集里 —— 它发不出去，就拿不到判词的裁决语义，只会
    # 一直堆数据）。submit_fn 由编排层传入：调它 = 交卷，返回值 = 判词。
    # 没传 submit_fn 时按场景取已注册的 handler（probe 也走这里 →
    # 菜单里能看到 submit_spec；用户 2026-11-13：交卷要是注册过的工具）。
    if submit_fn is None and str(scene_id) in _SUBMIT_HANDLERS:
        submit_fn = _SUBMIT_HANDLERS[str(scene_id)]
    if submit_fn is not None:
        full["submit_spec"] = submit_fn
    # 联网类原语（origin=net）：它们的返回是**从外面取回的资料**，该落进
    # 数据源（web_ingest_learning）。本机原语（读文件/列目录/查库）不落 ——
    # 那是读自己已有的东西，不是取证。
    _net_names: set[str] = set()
    try:
        import net_tools
        full["web_search"] = net_tools.web_search
        full["web_fetch"] = net_tools.web_fetch
        _net_names |= {"web_search", "web_fetch"}
    except Exception:
        pass
    # GitHub 原语**必须进 full**：下面 `names = 注册表启用条目 & set(full)`
    # 是按名字取交集的，注册表里有 gh_*、full 里没有 → 交集里也没有 →
    # 模型连 `gh_read` 这个名字都拿不到，只能拿场景库里那张 web_docs 表写 SQL
    # 打磨过滤条件（2026-10-29 生产实测：调研题 4 次重试全在
    # `SELECT * FROM web_docs WHERE query LIKE ...`，零次 gh_read）。
    # 同 net_tools：注册进 action_registry 之外，执行域也得有真身。
    try:
        import gh_tools
        for _gp in gh_tools.bind():
            full[str(_gp["name"])] = _gp["fn"]
            _net_names.add(str(_gp["name"]))
    except Exception:
        pass
    # 套调用记录：每个原语被调用时往 tracer 记一笔（可读性让位于「真的取了数吗」）。
    # tracer 为空（技能重放 run_saved / 测试直连）时**不套**，保持函数原样 ——
    # 免得 repr 变成 <function _w> 而不是 <function web_search>（test_scene_backend
    # 靠 str(web_search) 认名，实测被这个包装破坏过一次）。
    # `evidence` 单独给也要套（2026-10-22 技能体检踩到）：材料账不看 tracer，
    # 只看「每次调用的实际返回」，而只传 evidence 不传 tracer 时原先不套记录器
    # → 每次调用都不留痕 → 体检把所有技能判成「凭记忆写的」。
    if tracer is not None or evidence is not None:
        full = {k: _recorder(tracer, k, evidence,
                              scene_id=scene_id, question=question,
                              ingest=(k in _net_names))(v)
                for k, v in full.items()}
    allowed_origins = {"local", "net"}
    names = set(full)
    if scene_id:
        try:
            import actions
            import mcp_gateway
            # 条目必须先注册，`enabled_entries()` 才看得到 —— 注册是幂等的，
            # 但**不能省**：实测（2026-10-19 服务器）在独立进程里直接重放一条
            # 学到的联网配方，报 `NameError: name 'web_search' is not defined`，
            # 只因为那个进程没走过 consume 的注册那一步。技能是跨入口复用的资产，
            # 重放不能依赖「调用方刚好注册过」。
            actions.register_local(scene_id, str(scene_dir), db_path=db_path)
            actions.register_net(scene_id)
            actions.register_gh(scene_id)
            names = {str(e.get("name")) for e in actions.enabled_entries(scene_id)
                     if str(e.get("origin") or "") in allowed_origins} & set(full)
            # 场景自带数据源不受猫爪门控（2026-10-24 用户实测：「只有开了猫爪才能
            # 学到东西」）。.duckdb 是场景契约的**硬拒绝项**（scene_profile 唯一
            # 定义的数据源），不是「外来能力」—— 猫爪同构 neko，管的是插件/外来
            # 工具（web_search、mcp_* 这些抓手）；把它关掉不该连场景自己绑定的
            # 库一起关（那等于整个场景没数据，学习必败）。原语表里 query_sql
            # 只在真有库时才有意义：db_path（场景契约）给了算有，
            # 否则看场景目录里有没有 .duckdb。
            try:
                if (db_path and Path(str(db_path)).suffix == ".duckdb") or \
                        any(f.endswith(".duckdb")
                            for f in os.listdir(str(scene_dir) or ".")):
                    names.add("query_sql")
            except Exception:
                if db_path:
                    names.add("query_sql")
        except Exception:
            names = set(full)
    # 代码原语不在 action_registry（它是场景自带环境，不是外来插件），
    # 上面按启用清单过滤时会被剔掉 —— 与 submit_spec 同样补回。
    if _code_names:
        names |= _code_names
    ns: dict[str, Any] = {k: v for k, v in full.items() if k in names}
    # 交卷动作不走注册表门控（2026-11-13）：submit_spec 是编排层每轮传入的
    # 闭包，注册表里没有它 → 上面按启用清单过滤时会被剔掉 → 学生执行域里
    # 根本没有这个名字（实测：提示词写了用法、模型也调不到，12 轮零交卷，
    # 全部走轮末判官路径）。过滤后补回。
    if submit_fn is not None and "submit_spec" in full:
        ns["submit_spec"] = full["submit_spec"]
    # ---- MCP 远端工具经 stdio 接入，喂给模型（打通「死通道」）----
    # expose_as_actions 早已把 mcp_* 注册进 registry，但执行层只注入了 local/net，
    # 模型写代码调不到它们 → 整条「猫娘能力经 MCP」是断的。这里把 origin=mcp 的
    # 条目按名字注入执行命名空间（同步包装器桥接主循环），prompt 由 _mcp_prompt_section 提供。
    if scene_id:
        try:
            import actions
            import mcp_gateway
            # ⚠️ 必须先取 `loop` 再取网关：worker 线程里 `get_running_loop()` 会抛，
            # 位置不能换到后面去（换了就变成"网关建好了、工具却没注入"）。
            _loop = loop if loop is not None else asyncio.get_running_loop()
            gw = mcp_gateway.get_gateway()
            for e in actions.enabled_entries(scene_id):
                if str(e.get("origin") or "") != "mcp":
                    continue
                tid = str(e.get("name"))
                if tid in ns:        # 不覆盖本机/联网同名（理论上不会重名）
                    continue
                _entry = _make_mcp_callable(gw, tid, _loop,
                                            e.get("input_schema") or {})
                # MCP 远端工具的返回也是**从外面取回的资料** → 同样落库
                # （origin=mcp 与 origin=net 同义：都在访问外部数据源）。
                ns[tid] = (_recorder(tracer, tid, evidence,
                                      scene_id=scene_id, question=question,
                                      ingest=True)(_entry)
                           if (tracer is not None or evidence is not None)
                           else _entry)
        except RuntimeError:
            # 既没传 loop、当前线程也没有运行中的事件循环 → 不注入 mcp 远端工具
            # （技能重放请走 run_saved_async，它会把主循环显式带进来）
            pass
    # 「这段返回是正文还是工具失败说明」的**唯一口径**，注入执行域给模型用。
    # 不放进 `full`：`full` 要按启用清单过滤，helper 不在注册表里会被剔掉。
    # 判据只有 `_looks_like_tool_error` 一份 —— 证据层拒收失败项、模型挑来源，
    # 用的是同一个函数，不会出现「闸门认失败、模型认成功」两套口径。
    # ★ 2026-11-18 模块权限：os/sys 只读门面随命名空间注入（代码里直接 os.path
    #   可用，不必 import）；__import__ 走白名单，`import os` 也能成立。
    # ★ 2026-11-25 交付契约：执行域里把代码当**脚本**跑。
    #   实证：学生按 Python 惯例写 `if __name__ == "__main__": main()`，
    #   而 exec 的 ns 里没有 __name__ → 查找落到 builtins.__name__ = "builtins"
    #   → 条件为假 → 整段不执行 → 顶层没有 RESULT → 判词「跑完了但没有
    #   RESULT」。它不是没写产物，是脚本体根本没跑。脚本就是 __main__。
    ns["__name__"] = "__main__"
    ns["os"] = _OS_FACADE
    ns["sys"] = _SYS_FACADE
    ns["ok_text"] = lambda ret: not _looks_like_tool_error(_flat_text(ret))
    ns["__builtins__"] = {"__import__": _safe_import,
                          "len": len, "list": list, "dict": dict, "str": str,
                          "int": int, "float": float, "sorted": sorted,
                          "sum": sum, "min": min, "max": max, "any": any,
                          "all": all, "range": range, "enumerate": enumerate,
                          # 语言级判型/容器（2026-10-29 生产实测缺这一个就把
                          # 整条维度打死：示例里 `isinstance(r, list)` 直接
                          # `NameError: name 'isinstance' is not defined`）。
                          # 这些不是能力，是写 Python 的基本语法；不给等于逼
                          # 模型写 try/except 猜形状。禁的是 import/exec/open。
                          "isinstance": isinstance, "bool": bool, "tuple": tuple,
                          "set": set, "type": type, "abs": abs, "round": round,
                          "zip": zip, "reversed": reversed, "repr": repr,
                          # ★ 2026-11-12 同一条口径再补一批（场景 N 实测）：
                          # 模型写 `next((c[3] for c in cols if c[3] == 1), None)`
                          # 取主键 → `NameError: name 'next' is not defined`，
                          # 两轮都写 next（只换了个变量名），因为它只知道
                          # "这个名字没定义"，不知道是**执行域压根不给**。
                          # 与 isinstance 完全同类：这些是写 Python 的语法，
                          # 不是"能力"；禁它们只制造无意义的重试。
                          "next": next, "iter": iter, "map": map,
                          "filter": filter, "divmod": divmod, "slice": slice,
                          "ord": ord, "chr": chr, "format": format,
                          "bytes": bytes, "frozenset": frozenset,
                          "ValueError": ValueError, "TypeError": TypeError,
                          "KeyError": KeyError, "AttributeError": AttributeError,
                          "IndexError": IndexError, "Exception": Exception,
                          # 2026-11-25：学生在 phase2 起服务验证时，看中间状态
                          # 只能 print（stdout 由 _run_restricted 捕获进观察）；
                          # 没有它就只能塞进 RESULT，多步验证写不出来。
                          # print 只写 stdout，不带任何逃逸面（禁的仍是
                          # import/exec/open/eval）。
                          "print": print}
    return ns


# 给模型看的「可用内置」清单（见 PROMPT_SYSTEM 的「内置函数只有这些」那一段）。
# 与上面 `ns["__builtins__"]` 同源，改一处就够 —— 人肉维护两份必然走味。
BUILTINS_HINT = (
    "len list dict str int float bool tuple set sorted sum min max any all "
    "range enumerate zip reversed sorted isinstance type abs round repr "
    "next iter map filter divmod slice ord chr format bytes frozenset")



def _missing_names(code: str, ns: dict[str, Any]) -> set[str]:
    """代码引用了、但命名空间里没有的名字（Load 语境；排除代码自定义的）。"""
    import ast
    try:
        tree = ast.parse(str(code or ""))
    except SyntaxError:
        return set()
    defined: set[str] = set()
    loaded: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            (loaded if isinstance(node.ctx, ast.Load) else defined).add(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            defined.add(node.name)
        elif isinstance(node, ast.arg):
            defined.add(node.arg)
    bi = set(ns.get("__builtins__") or {}) if isinstance(
        ns.get("__builtins__"), dict) else set()
    if not bi:
        # ns 里通常没有 __builtins__ 这个键（exec 时才由解释器注入），
        # 不兜底的话 print/len/dict 会被当成「缺失名字」——学生在 phase2
        # 里写 print 调试服务是必然的，那不该被判成环境缺能力。
        import builtins as _builtins
        bi = set(dir(_builtins))
    return {n for n in loaded - defined
            if n not in ns and n not in bi and not n.startswith("__")}


def run_saved(code: str, scene_dir: str, timeout: float = 30.0,
              scene_id: str = "", loop: Any = None,
              evidence: list[dict[str, Any]] | None = None) -> Any:
    """跑一段已存下来的本机技能代码，返回它的 RESULT（失败抛异常，由调用方如实报）。

    `loop` 见 `_ns_base`：在事件循环里重放要走 `run_saved_async`（它负责把
    exec 挪到 worker 线程并把主循环带进来），**不要**在协程里直接调这个同步版。

    `evidence`：给了就把这次重放每次取数的**实际返回**记成材料账（同 `solve`）。
    技能体检要用它 —— 光看 RESULT 判不出「这段是正文还是 403 说明」时，
    材料账是唯一可信口径（与闸门同一个 `_evidence_item`）。
    """
    ns = _ns_base(scene_dir, scene_id, loop=loop, evidence=evidence)
    # 自愈（2026-10-22 场景 B 实测）：技能代码引用 web_search，重放却报
    # NameError —— 同一次消费里 ③b 现场写的 mcp_* 却能用。说明**长驻进程**
    # （面板）内存里的注册表/开关快照可能陈旧，重放不能依赖「调用方刚好
    # 注册过、开关刚好新鲜」。代码引用了 ns 里没有的名字 → 重新注册一遍
    # （本地/联网）再建一次命名空间；还缺就**如实报缺什么**，别让模型侧
    # 只看到一句 NameError（那既没法归因，也没法在面板上解释）。
    missing = _missing_names(code, ns)
    if missing:
        try:
            import actions
            actions.register_local(scene_id, str(scene_dir))
            actions.register_net(scene_id)
            actions.register_gh(scene_id)
        except Exception:
            pass
        ns = _ns_base(scene_dir, scene_id, loop=loop, evidence=evidence)
        missing = _missing_names(code, ns)
        if missing:
            raise RuntimeError(
                f"重放环境缺这些名字：{', '.join(sorted(missing))}"
                "（重注册后仍缺 —— 技能引用的能力当前不在启用清单里）")
    box = _run_restricted(code, ns, timeout=timeout)
    if not box.get("ok"):
        raise RuntimeError(box.get("error") or "本机技能执行失败")
    return ns.get("RESULT")


async def run_saved_async(code: str, scene_dir: str, timeout: float = 30.0,
                          scene_id: str = "",
                          evidence: list[dict[str, Any]] | None = None) -> Any:
    """在**事件循环里**重放配方 —— 必须换到 worker 线程跑 exec。

    为什么（2026-10-20 实测）：配方里的取数动作是 MCP 工具，而 MCP 调用靠
    `run_coroutine_threadsafe(..., loop)` 桥回主事件循环（见 `_make_mcp_callable`
    的说明）。如果 exec 就在主循环线程里同步跑，这个"提交给 loop 再阻塞等结果"
    就变成**自己等自己**：loop 正卡在 `cfut.result(timeout=60)` 上，没机会推进
    MCP 请求 → 60 秒后超时抛错。

    现象极具误导性：命中配方、`reuse_errors` 里只有一句超时，于是被当成"配方
    失效"跳过，退回现场现做 —— 用户看到的就是"学过的东西第二次没用上"。

    换到 worker 线程后，`run_coroutine_threadsafe` 才是它设计时的用法（跨线程
    桥接），主循环可以正常推进。`asyncio.to_thread` 在 3.9+ 可用。

    ⚠️ 光换线程还不够（2026-10-20 补）：worker 线程**没有运行中的事件循环**，
    `_ns_base` 里 `asyncio.get_running_loop()` 会抛 RuntimeError → 被 `except
    RuntimeError: pass` 吞掉 → `mcp_*` 一个都不注入，重放直接
    `NameError: name 'mcp_xxx' is not defined`。所以这里把**主循环显式传进去**。
    """
    loop = asyncio.get_running_loop()
    return await asyncio.to_thread(run_saved, code, scene_dir, timeout,
                                   scene_id, loop, evidence)
