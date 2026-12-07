# -*- coding: utf-8 -*-
"""过程段（魔笛手化 2026-11-30）：Phase2 写码前的**确定性前置观察**。

同构 Pied Piper → 真实同构物 Dropbox Lepton：探索（过程码）是确定性环境
交互，零 token；LLM 只在过程段产物之上做差分收尾（改，不从零写）。

边界（必须守住）：
  · 这里只产出「环境事实」—— 库文件、表清单、提及表的 DDL 与行数；
  · **不含任何真值答案**：gold 数值不进学习（用户铁律），样本行都不取 ——
    结构观察足够定位，数据由学生自己的程序去取；
  · 联网面只报可用性，不代搜 —— 搜索词是学生的语言活，代搜 = 替它学习；
  · 通用实现，不针对任何场景/学科硬编码（用户契约：可执行动作、成功判据
    由 spec 说了算，这里只递材料）。
"""
import os

def preflight_observations(scene_id: str, scene_dir: str,
                           question: str, spec: str,
                           max_mentioned: int = 6) -> list:
    """返回 [{"tool","ok","text"}]，注入 Phase2 首轮 prompt 的过程段回执。"""
    obs: list = []
    # ---- db 面：sqlite 场景的结构观察（SHOW/DESCRIBE 的确定性替身）----
    db_path = ""
    try:
        import scene_profile as _sp
        db_path = str((_sp.profile(str(scene_id or "")) or {}).get("db_path") or "")
    except Exception:
        db_path = ""
    if db_path and os.path.isfile(db_path) and str(db_path).endswith(".sqlite"):
        try:
            import db_compat as _dc
            conn = _dc.connect_ro(db_path)
            cur = conn.cursor()
            cur.execute("SELECT name FROM sqlite_master WHERE type='table' "
                        "AND name NOT LIKE 'sqlite_%' ORDER BY name")
            tables = [r[0] for r in cur.fetchall()]
            lines = ["库文件（只读已连接）：" + db_path,
                     "表清单（共 %d 张）：%s" % (len(tables), ", ".join(tables[:40]))]
            corpus = str(question or "") + "\n" + str(spec or "")
            mentioned = [t for t in tables if t and t in corpus][:max_mentioned]
            if mentioned:
                lines.append("题面/spec 提及的表（结构如下，其余表同法可查）：")
            for t in mentioned:
                try:
                    cur.execute("SELECT sql FROM sqlite_master "
                                "WHERE type='table' AND name=?", (t,))
                    ddl = str((cur.fetchone() or ("",))[0])[:700]
                    cur.execute('SELECT COUNT(*) FROM "%s"' % t.replace('"', ''))
                    n = cur.fetchone()[0]
                    lines.append("\n· 表 %s（%d 行）：\n  %s" % (t, n, ddl))
                except Exception as _e:
                    lines.append("\n· 表 %s 读取失败：%s: %s"
                                 % (t, type(_e).__name__, _e))
            try:
                conn.close()
            except Exception:
                pass
            obs.append({"tool": "db_preflight", "ok": True,
                        "text": "\n".join(lines)})
        except Exception as _e:
            obs.append({"tool": "db_preflight", "ok": False,
                        "text": "前置观察失败：%s: %s" % (type(_e).__name__, _e)})
    # ---- 联网面：只报可用性（组开关已关则连提示都不出现）----
    try:
        import actions as _ac
        import net_tools as _nt
        _ac.restore_switches()  # 子进程先加载快照，开关才真实生效
        if _ac.group_enabled(str(scene_id or ""), _nt.NET_GROUP):
            obs.append({"tool": "net_preflight", "ok": True,
                        "text": "联网工具可用（web_search / web_fetch 已注册进执行域）；" 
                                "spec 承诺要联网时在程序里直接调用。"})
    except Exception:
        pass
    return obs
