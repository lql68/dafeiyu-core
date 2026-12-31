"""底层：给记忆补上「什么时候」「当时在做什么」。

livingmemory 里每条记忆（``memory_atoms``）本来只有文字和 ``created_at``，
时间字段大量空着、``metadata`` 里也没有上下文。这一层把它补起来：

    event_time       事件发生的时间（优先取父 doc 的 time，不覆盖上游已有值）
    time_precision   ``second``
    temporal_status  ``past`` / ``future``（按 event_time 比 now，不按写入时刻）
    metadata.ctx     当时在做什么：覆盖这一刻的那次 pick（``[tool] 标题``）
    metadata.ctx_age_min  那次 pick 距这一刻多少分钟
    metadata.slot    时段（凌晨 / 早上 / 上午 / 中午 / 下午 / 傍晚 / 深夜）

规则（踩过坑才定下来的）：

  1. **ctx 是区间模型**：最后一次 ``<= t`` 的 pick 覆盖到下一次 pick 为止。
     换活间隔超过 ``CTX_CAP``（默认 3 小时）就留空——空着比编一个强，
     挂错的上下文下次检索会拿它当事实。绝不往回挂「后来」的 pick。
  2. 已有 ``event_time`` 的不覆盖（那是上游语义，比如「下周三到期」）。
     但若它离对话时刻超过 180 天，标记 ``time_suspect``，状态改按对话时刻判。
  3. 每次重算会清掉旧的错挂 ctx——只「不再新增」不够。
  4. 真写之前先备份：用 sqlite backup API（读的是库 + WAL 的当前视图），
     校验 integrity 与条数，再开写连接。
  5. 真实库上写之前要确认 AstrBot 主进程没在跑。``DFY_LM`` 指到别处（演练副本）
     时不受这条限制。

纯标准库，零依赖。
"""

from __future__ import annotations

import bisect
import datetime
import json
import os
import sqlite3
import subprocess
from typing import Any, Optional

#: 环境变量覆盖默认库路径（不是真实库时跳过「AstrBot 在跑」这道门）。
ENV_LM = "DFY_LM"

#: ctx 区间模型的上限（秒）：换活间隔超过 3 小时就留空。
CTX_CAP = 180 * 60

#: 事件时间与对话时间差超过 180 天，视为上游时间解析歪了。
SUSPECT_DAYS = 180

#: 默认库路径（真实的 livingmemory 库；通常由 configure() 覆盖）。
LM = ""


def configure(*, lm: Optional[str] = None) -> None:
    """注入库路径（宿主装成包之后必须调一次，或在环境变量 DFY_LM 里给）。"""
    global LM
    if lm is not None:
        LM = lm


def _lm_path(lm: Optional[str] = None) -> str:
    return lm or LM or os.environ.get(ENV_LM, "")


def _running() -> bool:
    """AstrBot 主进程还在不在。在就不动库。"""
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
             "Where-Object { $_.CommandLine -like '*astrbot*main.py*' } | "
             "Measure-Object | Select-Object -ExpandProperty Count"],
            capture_output=True, text=True, timeout=20,
        ).stdout.strip()
        return out.isdigit() and int(out) > 0
    except Exception:
        return True  # 判不了就当它在跑，宁可不写


def slot_of(dt: datetime.datetime) -> str:
    """时段名（比 kernel.temporal.band 细一档，语义同底层原版）。"""
    h = dt.hour
    if h < 5:
        return "凌晨"
    if h < 8:
        return "早上"
    if h < 12:
        return "上午"
    if h < 14:
        return "中午"
    if h < 18:
        return "下午"
    if h < 21:
        return "傍晚"
    return "深夜"


def _parse_doc_time(created: Any) -> Optional[float]:
    """documents.created_at 可能是 ISO 字符串或 epoch 秒。"""
    if created is None:
        return None
    try:
        if isinstance(created, (int, float)):
            return float(created)
        return datetime.datetime.fromisoformat(str(created)).timestamp()
    except Exception:
        try:
            return float(created)
        except Exception:
            return None


def _as_epoch(v: Any) -> Optional[float]:
    if v is None:
        return None
    try:
        return float(v)
    except Exception:
        return None


def _readonly(path: str) -> sqlite3.Connection:
    """只读连接（--dry 时不该在 WAL 库上留写句柄）。路径转 URI 前先统一斜杠。"""
    return sqlite3.connect("file:" + path.replace("\\", "/") + "?mode=ro", uri=True)


def build_plan(lm: sqlite3.Connection, aut: sqlite3.Connection,
               now: Optional[float] = None,
               ctx_cap: int = CTX_CAP) -> dict[str, Any]:
    """算计划，不写库。返回 ``{"plan": [...], "rows": [...], "stats": {...}}``。"""
    now_ts = now if now is not None else datetime.datetime.now().timestamp()

    doc_time: dict[int, float] = {}
    for did, created in lm.execute("select id, created_at from documents"):
        t = _parse_doc_time(created)
        if t is not None:
            doc_time[did] = t

    # picks 按时间排序，用于找「当时在做什么」
    picks = aut.execute(
        "select created_at, tool, chosen_title from picks where created_at is not null "
        "order by created_at"
    ).fetchall()
    pick_ts: list[float] = []
    pick_rows: list[tuple[float, str, str]] = []
    for pt, tool, title in picks:
        try:
            pick_ts.append(float(pt))
            pick_rows.append((float(pt), str(tool or ""), str(title or "")))
        except (TypeError, ValueError):
            continue

    def ctx_for(t: float) -> Optional[tuple[str, int]]:
        """覆盖时刻 t 的那次 pick；离得太远（> CTX_CAP）就留空。"""
        i = bisect.bisect_right(pick_ts, t)  # 第一个 > t 的位置；它左边才是「之前」
        j = i - 1
        if j < 0:
            return None
        pt, tool, title = pick_rows[j]
        age = t - pt
        if age > ctx_cap:
            return None
        return f"[{tool}] {title[:40]}", int(age // 60)

    rows = lm.execute(
        "select a.id, a.parent_memory_id, a.event_time, a.metadata "
        "from memory_atoms a"
    ).fetchall()

    plan: list[tuple[float, str, str, Optional[float], int]] = []
    no_time = 0
    for aid, pid, ev, meta_raw in rows:
        t = doc_time.get(pid)
        if t is None:
            no_time += 1
            continue
        t_ev = _as_epoch(ev)
        if t_ev is None:
            t_ev = t
        dt = datetime.datetime.fromtimestamp(t_ev)
        try:
            meta = json.loads(meta_raw) if meta_raw else {}
            if not isinstance(meta, dict):
                meta = {}
        except Exception:
            meta = {}
        meta["slot"] = slot_of(dt)
        if t_ev != t:
            meta["talk_slot"] = slot_of(datetime.datetime.fromtimestamp(t))
        suspect = abs(t_ev - t) > SUSPECT_DAYS * 86400
        if suspect:
            meta["time_suspect"] = True
            t_stat = "past" if t <= now_ts else "future"
        else:
            t_stat = "past" if t_ev <= now_ts else "future"
        c = ctx_for(t)  # 上下文挂「说话那一刻我在干什么」，不挂未来事件
        if c:
            meta["ctx"], meta["ctx_age_min"] = c
        else:
            # 留空要留得干净：旧算法挂错的值如果还在，必须删掉。
            meta.pop("ctx", None)
            meta.pop("ctx_age_min", None)
        plan.append((t_ev, t_stat, json.dumps(meta, ensure_ascii=False), _as_epoch(ev), aid))

    # 与现有 ctx 逐条比：按 plan 走，不能 zip(rows, ...)（missing 的 atom 不进 plan，会错位）
    old_metas: dict[int, dict[str, Any]] = {}
    for aid, _pid, _ev, raw in rows:
        try:
            old_metas[aid] = json.loads(raw) if raw else {}
        except Exception:
            old_metas[aid] = {}
    same = changed = cleared = added = 0
    ages: list[int] = []
    for p in plan:
        aid = p[4]
        try:
            m = json.loads(p[2])
        except Exception:
            m = {}
        o = old_metas.get(aid, {}).get("ctx")
        n = m.get("ctx")
        if o == n:
            same += 1
        elif n is None:
            cleared += 1
        elif o is None:
            added += 1
        else:
            changed += 1
        if "ctx_age_min" in m:
            ages.append(int(m["ctx_age_min"]))
    ages.sort()
    stats = {
        "atoms": len(rows),
        "with_time": len(plan),
        "no_time": no_time,
        "filled": sum(1 for p in plan if p[3] is None),
        "ctx_n": sum(1 for p in plan if json.loads(p[2]).get("ctx") is not None),
        "same": same, "changed": changed, "cleared": cleared, "added": added,
        "ages": ages,
    }
    return {"plan": plan, "rows": rows, "stats": stats, "now": now_ts}


def _backup(lm: sqlite3.Connection, path: str) -> str:
    """用 sqlite backup API 备份（WAL 库单拷 .db 会拿到旧快照）。不覆盖已有备份。"""
    bak = path + ".bak-" + datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    while os.path.exists(bak):
        bak += "x"
    dst = sqlite3.connect(bak)
    try:
        lm.backup(dst)
    finally:
        dst.close()
    return bak


def apply_plan(lm_path: str, plan: list[tuple[Any, ...]]) -> int:
    """真写：备份 → 校验 → 换写连接 → 逐条 update。返回写入条数。"""
    lm = _readonly(lm_path)
    try:
        src_atoms = lm.execute("select count(*) from memory_atoms").fetchone()[0]
        bak = _backup(lm, lm_path)
        chk = _readonly(bak)
        try:
            if chk.execute("pragma integrity_check").fetchone()[0] != "ok":
                raise RuntimeError("备份 integrity_check 不通过，不写了")
            bak_atoms = chk.execute("select count(*) from memory_atoms").fetchone()[0]
        finally:
            chk.close()
        if bak_atoms != src_atoms:
            raise RuntimeError(f"备份条数对不上（{bak_atoms} vs {src_atoms}），不写了")
    finally:
        lm.close()

    con = sqlite3.connect(lm_path)
    try:
        for t, tstat, meta, ev, aid in plan:
            if ev is None:
                con.execute(
                    "update memory_atoms set event_time=?, time_precision='second', "
                    "temporal_status=?, metadata=? where id=?",
                    (t, tstat, meta, aid),
                )
            else:
                con.execute(
                    "update memory_atoms set temporal_status=?, metadata=? where id=?",
                    (tstat, meta, aid),
                )
        con.commit()
    finally:
        con.close()
    return len(plan)


def run(*, lm: Optional[str] = None, aut: Optional[str] = None, dry: bool = False,
        ctx_cap: int = CTX_CAP, guard_writer: bool = True,
        now: Optional[float] = None) -> dict[str, Any]:
    """跑一遍底层。返回统计字典（不打印）。

    参数：
      lm / aut   库路径；缺省用 ``configure()`` / 环境变量 DFY_LM / DFY_AUT
      dry        只统计，不写
      ctx_cap    覆盖 ``CTX_CAP``（测试用）
      guard_writer  真写前是否检查 AstrBot 进程；DFY_LM 指到别处时自动跳过
      now        覆盖当前时间（测试用）
    """
    lm_path = _lm_path(lm)
    aut_path = aut or os.environ.get("DFY_AUT", "")
    if not lm_path:
        raise ValueError("未配置 livingmemory 库路径（lm= 或 DFY_LM）")
    if not aut_path:
        raise ValueError("未配置 autonomy 库路径（aut= 或 DFY_AUT）")
    if not os.path.exists(lm_path):
        raise FileNotFoundError(lm_path)
    if not os.path.exists(aut_path):
        raise FileNotFoundError(aut_path)

    lmcon = _readonly(lm_path)
    autcon = _readonly(aut_path)
    try:
        built = build_plan(lmcon, autcon, now=now, ctx_cap=int(ctx_cap))
    finally:
        lmcon.close()
        autcon.close()
    plan = built["plan"]
    stats = built["stats"]
    stats["dry"] = bool(dry)
    stats["written"] = 0
    if dry:
        return stats
    # 真实目标（没被 DFY_LM / lm= 指到别处）上，AstrBot 在跑就不写
    real_target = lm is None and ENV_LM not in os.environ
    if guard_writer and real_target and _running():
        stats["skipped"] = "astrbot running"
        return stats
    stats["written"] = apply_plan(lm_path, plan)
    return stats


def main(argv: Optional[list[str]] = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="底层：给记忆补时间与上下文")
    ap.add_argument("--dry", action="store_true", help="只统计，不写")
    ap.add_argument("--lm", default=None)
    ap.add_argument("--aut", default=None)
    args = ap.parse_args(argv)

    stats = run(lm=args.lm, aut=args.aut, dry=args.dry)
    print(f"总共 {stats['atoms']} 条 atom，能给上时间 {stats['with_time']} 条，"
          f"父 doc 找不到 {stats['no_time']} 条")
    print(f"其中 event_time 还空着的 {stats['filled']} 条")
    print(f"能挂上「当时在做什么」的 {stats['ctx_n']} 条")
    print(f"  与现有 ctx 比：不变 {stats['same']} / 换成另一次 pick {stats['changed']} / "
          f"清空 {stats['cleared']} / 新增 {stats['added']}")
    ages = stats["ages"]
    if ages:
        print(f"  ctx 新鲜度（分钟）：中位 {ages[len(ages) // 2]}，"
              f"p75 {ages[int(len(ages) * .75)]}，p90 {ages[int(len(ages) * .9)]}，"
              f"最大 {ages[-1]}")
    if args.dry:
        print("--dry，到此为止。")
    elif stats.get("skipped"):
        print("AstrBot 还开着，库可能正被它握着，这次不写。")
    else:
        print(f"写了 {stats['written']} 条。")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
