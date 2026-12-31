"""中间层：把几份库按时间对齐，算出「这阵子我怎么了」。

不调模型，不算 mood，只做能验证的统计与关联。结果落 ``mid.db``（四张表）：

    frames   按天分桶的三条时间线（memories / intentions / picks）
    links    同一天里「动作和记忆对不上」的对子，以及被反复挑的同一件事
    signals  能直接引用的结论（计数、分布、卡住分类、假完成率、上层冻住的表）
    stuck    卡住不动的东西（意图 / 问题池 / 被反复挑的 pick / 假完成的意图）

能算出什么（每条都带来源，可被上层当证据引用）：

  * ``fake_done`` / ``fake_done_ratio`` —— status=done 的意图里，轨迹（写在 ``why`` 列）
    全程只有查类工具的那几条
  * ``repick_total`` / ``repick_worst`` —— 同一件事被挑了不止一次
  * ``top_stale_days:<table>`` —— 上层（信念 / 反证 / 自传 / 自我模型）最后一笔距今多少天
  * ``vitals_flat`` —— vitals 里哪些字段常年不动（标准差极小）
  * ``mem_per_day`` —— 每天落多少条记忆
  * ``emotion_state`` —— 那份情绪文件与 vitals 是不是两套

``dry=True`` 时不算到文件里，只在内存库里算完并返回报告。
"""

from __future__ import annotations

import datetime
import json
import os
import re
import sqlite3
import statistics as st
import time
from typing import Any, Optional

#: 写成 done 但轨迹全是「只查类」工具的判定口径
READ_ONLY = ("read_memory", "web_search", "fetch_url", "read_file", "run_tool")

_TOOL_RE = re.compile(r"\[[^\]]*?\s([a-z_]+)\]")

_SCHEMA = """
create table if not exists frames(
    id integer primary key, start_ts real, end_ts real,
    kind text, label text, extra text);
create table if not exists links(
    id integer primary key, ts real, src text, src_id text,
    dst text, dst_id text, why text);
create table if not exists signals(
    id integer primary key, computed_at real, name text,
    value text, evidence text, confidence real);
create table if not exists stuck(
    id integer primary key, item_table text, item_id integer,
    title text, days real, last_touch real, why text);
"""


def ts(x: Any) -> Optional[datetime.datetime]:
    """把各种存法（epoch / ISO / 常见日期串）换成 naive 本地 datetime。"""
    if x is None:
        return None
    if isinstance(x, (int, float)):
        try:
            return datetime.datetime.fromtimestamp(float(x))
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(x, str):
        s = x.strip()
        if not s:
            return None
        for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                return datetime.datetime.strptime(s, fmt)
            except ValueError:
                pass
        try:
            d = datetime.datetime.fromisoformat(s)
            return d.replace(tzinfo=None) if d.tzinfo else d
        except ValueError:
            pass
        try:
            return datetime.datetime.fromtimestamp(float(s))
        except (ValueError, OSError, OverflowError):
            return None
    return None


def epoch(x: Any) -> Optional[float]:
    d = ts(x)
    return d.timestamp() if d else None


def day_of(x: Any) -> Optional[str]:
    d = ts(x)
    return d.strftime("%Y-%m-%d") if d else None


def _ro(path: str) -> sqlite3.Connection:
    con = sqlite3.connect("file:" + path.replace("\\", "/") + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def connect(out: Optional[str]) -> sqlite3.Connection:
    con = sqlite3.connect(out or ":memory:")
    con.executescript(_SCHEMA)
    return con


def _insert_signal(con: sqlite3.Connection, now: float, name: str, value: str,
                   evidence: str, confidence: float = 1.0) -> None:
    con.execute(
        "insert into signals(computed_at,name,value,evidence,confidence) values(?,?,?,?,?)",
        (now, name, value, evidence, confidence),
    )


def compute(*, aut: str, lm: str, out: Optional[str], plugin_dir: Optional[str] = None,
            dry: bool = False, now: Optional[float] = None) -> dict[str, Any]:
    """算一遍并落库。返回报告字典（``stats`` 与 ``report`` 都在里面）。"""
    now_ts = float(now) if now is not None else time.time()
    con = connect(":memory:" if dry else out)
    try:
        a = _ro(aut)
        l = _ro(lm)
        try:
            _fill(con, a, l, now_ts, plugin_dir or os.path.dirname(aut))
            if not dry:
                con.commit()
            stats = _collect_stats(con)
        finally:
            a.close()
            l.close()
    finally:
        con.close()
    return stats


def run(*, aut: Optional[str] = None, lm: Optional[str] = None, out: Optional[str] = None,
        plugin_dir: Optional[str] = None, dry: bool = False, now: Optional[float] = None
        ) -> dict[str, Any]:
    """按路径跑中间层。``dry=True`` 时算到内存库，不碰磁盘。"""
    aut_p = aut or os.environ.get("DFY_AUT", "")
    lm_p = lm or os.environ.get("DFY_LM", "")
    if not aut_p:
        raise ValueError("未配置 autonomy 库路径（aut= 或 DFY_AUT）")
    if not lm_p:
        raise ValueError("未配置 livingmemory 库路径（lm= 或 DFY_LM）")
    if not os.path.exists(aut_p):
        raise FileNotFoundError(aut_p)
    if not os.path.exists(lm_p):
        raise FileNotFoundError(lm_p)
    return compute(aut=aut_p, lm=lm_p, out=out, plugin_dir=plugin_dir or os.path.dirname(aut_p),
                   dry=dry, now=now)


def _collect_stats(con: sqlite3.Connection) -> dict[str, Any]:
    q = lambda sql, *p: con.execute(sql, p).fetchall()  # noqa: E731
    signals = {r[0]: r[1] for r in q("select name, value from signals")}
    return {
        "frames": q("select count(*) from frames")[0][0],
        "links": q("select count(*) from links")[0][0],
        "stuck": q("select count(*) from stuck")[0][0],
        "signals": len(signals),
        "fake_done": int(signals.get("fake_done", 0) or 0),
        "fake_done_ratio": float(signals.get("fake_done_ratio", 0) or 0),
        "repick_total": int(signals.get("repick_total", 0) or 0),
        "repick_worst": signals.get("repick_worst", ""),
        "top_stale": {k.split(":", 1)[1]: float(v) for k, v in signals.items()
                      if k.startswith("top_stale_days:")},
        "mem_per_day": json.loads(signals.get("mem_per_day") or "{}"),
        "vitals_flat": json.loads(signals.get("vitals_flat") or "{}"),
    }


def _fill(con: sqlite3.Connection, a: sqlite3.Connection, l: sqlite3.Connection,
          now: float, plug: str) -> None:
    con.execute("delete from frames")
    con.execute("delete from links")
    con.execute("delete from signals")
    con.execute("delete from stuck")

    # ---------- 1. 事实：几份库各自的时间线 ----------
    facts: dict[str, tuple] = {}
    facts["vitals"] = a.execute(
        "select count(*), min(at), max(at) from vitals_log").fetchone()[:]
    facts["intent"] = a.execute(
        "select count(*), min(created_at), max(created_at) from intentions").fetchone()[:]
    facts["gaps"] = a.execute(
        "select count(*), min(created_at), max(created_at) from gaps").fetchone()[:]
    facts["beliefs"] = a.execute(
        "select count(*), min(created_at), max(created_at) from beliefs").fetchone()[:]
    facts["chapters"] = a.execute(
        "select count(*), min(from_ts), max(to_ts) from autobiography").fetchone()[:]
    facts["picks"] = a.execute(
        "select count(*), min(created_at), max(created_at) from picks").fetchone()[:]
    facts["atoms"] = l.execute(
        "select count(*), min(created_at), max(created_at) from memory_atoms").fetchone()[:]
    facts["docs"] = l.execute(
        "select count(*), min(created_at), max(created_at) from documents").fetchone()[:]
    for k, v in facts.items():
        _insert_signal(con, now, f"count:{k}", str(v[0]), f"{ts(v[1])} → {ts(v[2])}", 1.0)

    # ---------- 2. 按天分桶：记忆原子 × 意图 × pick ----------
    mem_by_day: dict[str, int] = {}
    for r in l.execute("select created_at from memory_atoms"):
        d = day_of(r[0])
        if d:
            mem_by_day[d] = mem_by_day.get(d, 0) + 1
    act_by_day: dict[str, int] = {}
    for r in a.execute("select created_at from intentions"):
        d = day_of(r[0])
        if d:
            act_by_day[d] = act_by_day.get(d, 0) + 1
    picks_by_day: dict[str, int] = {}
    for r in a.execute("select created_at from picks"):
        d = day_of(r[0])
        if d:
            picks_by_day[d] = picks_by_day.get(d, 0) + 1
    days = sorted(set(mem_by_day) | set(act_by_day))
    frames = []
    for d in days:
        start = datetime.datetime.strptime(d, "%Y-%m-%d").timestamp()
        frames.append((start, start + 86399, "day", d, json.dumps(
            {"mem": mem_by_day.get(d, 0), "intent": act_by_day.get(d, 0),
             "picks": picks_by_day.get(d, 0)}, ensure_ascii=False)))
    con.executemany(
        "insert into frames(start_ts,end_ts,kind,label,extra) values(?,?,?,?,?)", frames)

    # ---------- 3. 卡住的东西 ----------
    for r in a.execute(
        "select id,kind,title,status,created_at,last_reviewed_at,progress "
        "from intentions where status in ('blocked','active')"
    ):
        last = r["last_reviewed_at"] or r["created_at"]
        last_f = epoch(last) or now
        dz = (now - last_f) / 86400
        if dz < 2:
            continue
        why = "从来没回头看过" if not r["last_reviewed_at"] else f"上次看是 {dz:.0f} 天前"
        con.execute(
            "insert into stuck(item_table,item_id,title,days,last_touch,why) "
            "values(?,?,?,?,?,?)",
            ("intentions", r["id"], r["title"], dz, last_f, why))
    for r in a.execute("select id,topic,tries,asked_at,created_at from gaps where status='open'"):
        last = r["asked_at"] or r["created_at"]
        last_f = epoch(last) or now
        dz = (now - last_f) / 86400
        if dz < 7:
            continue
        con.execute(
            "insert into stuck(item_table,item_id,title,days,last_touch,why) "
            "values(?,?,?,?,?,?)",
            ("gaps", r["id"], r["topic"], dz, last_f, f"问了 {r['tries']} 次都没结论"))

    # ---------- 4. 同一天里，动作和记忆有没有对上 ----------
    for d in days:
        i, m = act_by_day.get(d, 0), mem_by_day.get(d, 0)
        t0 = datetime.datetime.strptime(d, "%Y-%m-%d").timestamp()
        if i > 0 and m == 0:
            con.execute(
                "insert into links(ts,src,src_id,dst,dst_id,why) values(?,?,?,?,?,?)",
                (t0, "intentions", str(i), "memory_atoms", "0", "这天有动作但一条记忆都没落"))
        if m > 0 and i == 0:
            con.execute(
                "insert into links(ts,src,src_id,dst,dst_id,why) values(?,?,?,?,?,?)",
                (t0, "memory_atoms", str(m), "intentions", "0", "这天有记忆但没动作"))

    # ---------- 5. 能直接引用的结论 ----------
    for r in a.execute(
        "select kind,count(*) c from intentions "
        "where status in ('blocked','active') group by kind order by c desc"
    ):
        _insert_signal(con, now, f"stuck_kind:{r[0]}", str(r[1]),
                       "intentions 里 blocked/active 按 kind 分组", 0.9)
    if days:
        vals = [mem_by_day.get(d, 0) for d in days]
        _insert_signal(con, now, "mem_per_day", json.dumps({
            "days": len(days), "mean": round(st.mean(vals), 2),
            "median": st.median(vals), "max": max(vals),
            "zero_days": sum(1 for v in vals if v == 0)}, ensure_ascii=False),
            "memory_atoms 按天分桶", 0.95)

    vt = [dict(r) for r in a.execute(
        "select warmth,arousal,hr,rr,lag,energy,circadian from vitals_log")]
    consts: dict[str, float] = {}
    for f in ("warmth", "arousal"):
        vs = [r[f] for r in vt if r.get(f) is not None]
        consts[f] = round(st.pstdev(vs), 4) if len(vs) > 1 else 0.0
    _insert_signal(con, now, "vitals_flat", json.dumps(consts, ensure_ascii=False),
                   "标准差极小 = 这些字段常年不动", 0.99)

    # 上层冻住了没有
    layer_last: dict[str, Any] = {}
    for tbl, col in (("beliefs", "updated_at"), ("belief_evidence", "at"),
                     ("reflections", "created_at"), ("autobiography", "created_at"),
                     ("self_model", "created_at")):
        try:
            v = a.execute(f"select max({col}) from {tbl}").fetchone()[0]
        except sqlite3.Error:
            v = None
        layer_last[tbl] = v
        vf = epoch(v)
        if vf is not None:
            stale = (now - vf) / 86400
            _insert_signal(con, now, f"top_stale_days:{tbl}", f"{stale:.1f}",
                           f"{tbl}.{col} 最后一笔 = {ts(v)}", 0.99)
    _insert_signal(con, now, "top_layer_last",
                   json.dumps({k: str(ts(v)) for k, v in layer_last.items()},
                              ensure_ascii=False),
                   "上层几张表的最后一笔时间", 1.0)

    # ---------- 6. picks：同一件事被反复挑 = 它其实没解决 ----------
    rep = a.execute(
        "select chosen_id, chosen_title, count(*) c, min(created_at), max(created_at) "
        "from picks group by chosen_id having c > 1 order by c desc"
    ).fetchall()
    for r in rep:
        last_f = epoch(r[4]) or now
        first_f = epoch(r[3]) or now
        con.execute(
            "insert into links(ts,src,src_id,dst,dst_id,why) values(?,?,?,?,?,?)",
            (last_f, "picks", str(r[0]), "picks", str(r[2]),
             f"同一件事被挑了 {r[2]} 次：{str(r[1])[:40]}"))
        con.execute(
            "insert into stuck(item_table,item_id,title,days,last_touch,why) "
            "values(?,?,?,?,?,?)",
            ("picks", r[0], r[1], (now - first_f) / 86400, last_f,
             f"被反复挑了 {r[2]} 次，说明一直没真解决"))
    for r in a.execute("select tool, count(*) c from picks group by tool order by c desc"):
        _insert_signal(con, now, f"pick_tool:{r[0]}", str(r[1]), "picks 按 tool 分组", 1.0)
    _insert_signal(con, now, "repick_total", str(len(rep)),
                   f"{len(rep)} 件事被挑过不止一次"
                   f"（最多的 {max([r[2] for r in rep], default=0)} 次）", 0.95)
    if rep:
        _insert_signal(con, now, "repick_worst", str(rep[0][1])[:60],
                       f"被挑了 {rep[0][2]} 次还没解决", 0.9)

    # ---------- 7. 真假完成 ----------
    # 轨迹（[11-02 18:39 read_memory] ...）写在 why 列；progress 是自由文字，里面没有工具名。
    fake: list[tuple[int, str, int]] = []
    real = 0
    for r in a.execute("select id,title,why from intentions where status='done'"):
        tools = _TOOL_RE.findall(r[2] or "")
        if not tools:
            continue
        if all(t in READ_ONLY for t in tools):
            fake.append((r[0], r[1], len(tools)))
        else:
            real += 1
    total = len(fake) + real
    _insert_signal(con, now, "fake_done", str(len(fake)),
                   f"标成 done 的 {total} 条里，{len(fake)} 条全程只查没动手", 0.99)
    _insert_signal(con, now, "fake_done_ratio",
                   f"{len(fake) / max(1, total) * 100:.1f}",
                   "假完成占全部完成的比例（%）", 0.99)
    for iid, title, n in fake[:40]:
        con.execute(
            "insert into stuck(item_table,item_id,title,days,last_touch,why) "
            "values(?,?,?,?,?,?)",
            ("intentions", iid, title, 0.0, now,
             f"查了 {n} 次就标成做完了，一次都没动手"))

    # ---------- 8. 情绪状态：跟 vitals 是不是两套 ----------
    try:
        ep = os.path.join(plug, "emotion_state.json")
        with open(ep, "r", encoding="utf-8") as f:
            emo = json.load(f)
        upd = epoch(emo.get("updated_at")) or 0.0
        _insert_signal(con, now, "emotion_state", json.dumps({
            "top": emo.get("top"),
            "valence": round(float(emo.get("valence") or 0), 3),
            "distress": round(float(emo.get("distress") or 0), 3),
            "at": str(ts(emo.get("updated_at"))) if upd else None,
            "stale_days": round((now - upd) / 86400, 1) if upd else None,
        }, ensure_ascii=False),
            "emotion_state.json（她真实那套情绪，跟 vitals_log 不是同一个来源）", 1.0)
    except Exception as e:  # noqa: BLE001
        _insert_signal(con, now, "emotion_state", "ERR " + repr(e)[:80],
                       "emotion_state.json 读不到", 0.5)


def report(con: sqlite3.Connection) -> str:
    """把 mid.db 的内容打成人能看的几节。"""
    out: list[str] = []
    add = out.append
    nf = con.execute("select count(*) from frames").fetchone()[0]
    nl = con.execute("select count(*) from links").fetchone()[0]
    ns = con.execute("select count(*) from stuck").fetchone()[0]
    add(f"分桶 {nf} 天，对不上的 {nl} 处，卡住的 {ns} 项")
    add("\n卡得最久的十件")
    for r in con.execute(
        "select item_table,item_id,title,days,why from stuck order by days desc limit 10"
    ):
        add(f"  {float(r[3]):>5.0f} 天  [{r[0]}#{r[1]}] {r[4]}  {str(r[2])[:34]}")
    add("\n动作和记忆对不上的日子（前十条）")
    for r in con.execute("select * from links order by ts desc limit 10"):
        add(f"  {datetime.datetime.fromtimestamp(r[1]).strftime('%m-%d')}  {r[6]}")
    add("\n上层冻住了没有（天）")
    for n, v in con.execute(
        "select name,value from signals where name like 'top_stale_days:%' "
        "order by cast(value as real) desc"
    ):
        add(f"  {n.split(':')[1]:<18}{float(v):>7.1f} 天前最后一笔")
    add("\n没人住的那几块")
    for name in ("fake_done", "fake_done_ratio", "repick_total", "repick_worst"):
        row = con.execute("select value from signals where name=?", (name,)).fetchone()
        if row:
            add(f"  {name:<18}{row[0]}")
    return "\n".join(out)


def main(argv: Optional[list[str]] = None) -> int:  # pragma: no cover
    import argparse

    ap = argparse.ArgumentParser(description="中间层：算「这阵子我怎么了」")
    ap.add_argument("--dry", action="store_true", help="只算不写 mid.db")
    ap.add_argument("--aut", default=None)
    ap.add_argument("--lm", default=None)
    ap.add_argument("--out", default=None)
    ap.add_argument("--plugin-dir", default=None)
    args = ap.parse_args(argv)

    out = args.out
    if not out and not args.dry:
        raise SystemExit("需要 --out，或加 --dry 只在内存里算")
    stats = run(aut=args.aut, lm=args.lm, out=out, plugin_dir=args.plugin_dir,
                dry=args.dry)
    print(json.dumps(stats, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
