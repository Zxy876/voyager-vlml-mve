#!/usr/bin/env python3
"""通用方言适配：duckdb 习惯（SHOW TABLES / DESCRIBE）→ sqlite 只读连接。

为什么存在：MVE 的 SQL 环境层原本假设场景库是 duckdb —— db_observation
（spec 的「数据源的真实结构」）、query_sql、出题自检多处 `duckdb.connect`
直接打开场景库；场景 O 的库是 sqlite 时 duckdb 打不开/打空，整条学习链
拿不到真实结构（2026-11-28 实测：spec 数据源结构为空 → 学生摸到空壳
scene.duckdb → 判库空 → 全 0 计数）。这里一处定义，多处使用。
"""
from __future__ import annotations

import re

_SHOW_RE = re.compile(
    r"^\s*SHOW\s+(?:ALL\s+)?TABLES(?:\s+FROM\s+\w+)?(?:\s+LIKE\s+'([^']*)')?\s*;?\s*$",
    re.IGNORECASE)
_DESC_RE = re.compile(
    r"^\s*(?:DESCRIBE|DESC)\s+\"?(\w+)\"?\s*;?\s*$", re.IGNORECASE)


class SqliteDuckCompat:
    """duckdb 习惯 → sqlite 适配（通用引擎适配层，与具体题目无关）。

    · SHOW TABLES [FROM db] [LIKE 'p'] → sqlite_master 真表名查询
    · DESCRIBE/DESC <table>            → pragma_table_info（列名对齐
      duckdb 的 column_name/column_type/null/key/default）
    · 其余 SQL 原生执行；连接是 URI 只读，写语句天然被拒。
    """

    def __init__(self, raw):
        self._raw = raw

    def execute(self, sql, *args, **kwargs):
        s = str(sql or "")
        m = _SHOW_RE.match(s)
        if m:
            q = ("SELECT name FROM sqlite_master "
                 "WHERE type='table' AND name NOT LIKE 'sqlite_%'")
            if m.group(1):
                q += " AND name LIKE '%s'" % m.group(1).replace("'", "''")
            return self._raw.execute(q + " ORDER BY name")
        m = _DESC_RE.match(s)
        if m:
            t = m.group(1).replace("'", "''")
            return self._raw.execute(
                "SELECT name AS column_name, type AS column_type, "
                "CASE WHEN \"notnull\" THEN 'YES' ELSE 'NO' END AS [null], "
                "CASE WHEN pk THEN 'PRI' ELSE '' END AS key, "
                "dflt_value AS [default] "
                "FROM pragma_table_info('%s')" % t)
        return self._raw.execute(s, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._raw, name)


def connect_ro(db_path: str):
    """打开 sqlite 场景库（只读），返回 duckdb 同形连接。"""
    import sqlite3
    return SqliteDuckCompat(
        sqlite3.connect(f"file:{db_path}?mode=ro", uri=True))
