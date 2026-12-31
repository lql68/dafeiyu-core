"""上层：拿中层算出来的硬证据，回头改信念的置信度。

中层（``engine``）负责「看」，这一层负责「改自己」。规榘三条：

  1. 只认 mid.db 里算得出来的证据，不凭印象改。
  2. 正反两边都留痕：support / counter 都写进 belief_evidence，source 指向具体信号。
  3. 一次只动真能对上的那几条，对不上的不碰——宁可不动，也不乱降。

四条规则（每条都要关键词在 beliefs 里**恰好命中一条**，否则不碰）：

  假完成        中层 ``fake_done`` > 0            → 「把「答应」当成「做完」」 support
  反复挑        ``repick_total`` > 0               → 「答应过一次...反复」     counter
  做扎实        ``fake_done_ratio`` > 0            → 「做扎实」               counter
  上层冻住      ``top_stale_days:*`` 最大 > 3 天   → 「说不清」               support

置信度重算：``conf = clamp(0.50 + 0.05*support - 0.12*counter, 0.15, 0.95)``。
反例权重比支持高，是因为「我错了」本来就该更重。

**幂等**：同一 ``(belief_id, side, source)`` 只留一行；重跑时内容变了就把那一行
更新成最新数字（不追加），没变就跳过。所以重跑不会越跑越低，也不会攒一堆过期数字。
"""

from __future__ import annotations

import argparse
import datetime
import os
import sqlite3
from typing import Any, Optional

#: 证据的 source 前缀（mid.db 里的信号名）
SRC_FAKE = "mid.db/fake_done"
SRC_REPICK = "mid.db/repick_total"
SRC_RATIO = "mid.db/fake_done_ratio"
SRC_STALE = "mid.db/"

#: 置信度基线 / 权重 / 上下界
BASE = 0.50
W_SUPPORT = 0.05
W_COUNTER = 0.12
CONF_MIN = 0.15
CONF_MAX = 0.95


def ts(v: Any) -> str:
    if not v:
        return "-"
    try:
        return datetime.datetime.fromtimestamp(float(v)).strftime("%m-%d %H:%M")
    except (TypeError, ValueError, OSError):
        return "-"


def find_one(aut: sqlite3.Connection, *words: str):
    """关键词全命中的信念；必须恰好一条，否则返回 None（模糊的不动）。"""
    rows = aut.execute("select id, belief from beliefs").fetchall()
    hit = [r for r in rows if all(w in r[1] for w in words)]
    return hit[0] if len(hit) == 1 else None


def confidence(n_sup: int, n_cnt: int) -> float:
    return round(max(CONF_MIN, min(CONF_MAX, BASE + W_SUPPORT * n_sup - W_COUNTER * n_cnt)), 3)


def build_evidence(mid: sqlite3.Connection, aut: sqlite3.Connection):
    """返回 ``(evidence, now)``；每条是 ``(belief_id, side, content, source, belief_text)``。"""
    out: list[tuple[int, str, str, str, str]] = []
    now = datetime.datetime.now().timestamp()
    sig = {n: (v, e) for n, v, e in mid.execute("select name, value, evidence from signals")}

    fake_n = int(sig.get("fake_done", ("0", ""))[0] or 0)
    fake_r = float(sig.get("fake_done_ratio", ("0", ""))[0] or 0)
    repick = int(sig.get("repick_total", ("0", ""))[0] or 0)
    repick_w = sig.get("repick_worst", ("", ""))[0]

    fake_rows = mid.execute(
        "select item_id, title, why from stuck where item_table='intentions' "
        "and why like '查了%' order by item_id"
    ).fetchall()
    fake_detail = "；".join(f"#{r[0]} {str(r[1])[:16]}" for r in fake_rows[:4])

    # ---- 1. 「我容易把'答应'当成'做完'」 —— 假完成数据是印证，不是反例
    b = find_one(aut, "把", "答应", "做完")
    if b and fake_n > 0:
        out.append((b[0], "support",
                    f"中层查出 {fake_n} 条标成 done 的意图，轨迹里全程只有查类工具、"
                    f"一次没动手（{fake_detail}）。有记录的 {fake_n} 次把「查了」记成了「做了」。",
                    SRC_FAKE, b[1]))

    # ---- 2. 「答应过一次的事，不用在心里反复过」 —— 反复挑直接打脸
    b = find_one(aut, "答应过一次", "反复")
    if b and repick > 0:
        worst = f"最狠的一件是《{str(repick_w)[:22]}》" if repick_w else ""
        out.append((b[0], "counter",
                    f"{repick} 件事被挑了不止一次{worst}。答应过、也挑过了，"
                    f"可它们还在池子里——「不用反复过」这半句我自己没做到。",
                    SRC_REPICK, b[1]))

    # ---- 3. 「比起反复担心消失，不如把眼前能做的事做扎实」 —— 假完成 = 没做扎实
    b = find_one(aut, "做扎实")
    if b and fake_r > 0:
        out.append((b[0], "counter",
                    f"已完成的意图里 {fake_r:.1f}% 是只查没动手的。",
                    SRC_RATIO, b[1]))

    # ---- 4. 上层自己冻住（>3 天没动） → 「说不清的事，多半是还没做」
    stale = mid.execute(
        "select name, value from signals where name like 'top_stale_days:%' "
        "order by cast(value as real) desc limit 1"
    ).fetchone()
    if stale and float(stale[1]) > 3:
        b = find_one(aut, "说不清")
        if b:
            out.append((b[0], "support",
                        f"上层最近一笔已经是 {float(stale[1]):.1f} 天前（{stale[0]}）。"
                        f"「还没做」这半句被自己的档案证实了一次。",
                        SRC_STALE + stale[0], b[1]))

    return out, now


def apply_evidence(aut: sqlite3.Connection,
                   evidence: list[tuple[int, str, str, str, str]],
                   now: float) -> dict[str, Any]:
    """写证据并重算置信度（幂等）。返回 ``{"added","updated","recomputed": [...]}``。"""
    added = updated = 0
    for bid, side, content, src, _ in evidence:
        row = aut.execute(
            "select id, content from belief_evidence where belief_id=? and side=? and source=?",
            (bid, side, src),
        ).fetchone()
        if row is None:
            aut.execute(
                "insert into belief_evidence(belief_id, side, content, source, at) "
                "values(?,?,?,?,?)",
                (bid, side, content, src, now),
            )
            added += 1
        elif (row[1] or "") != content:
            # 同一来源的数字过期了（库在长），更新成最新，不追加一行
            aut.execute(
                "update belief_evidence set content=?, at=? where id=?",
                (content, now, row[0]),
            )
            updated += 1

    recomputed: list[dict[str, Any]] = []
    for bid in sorted({e[0] for e in evidence}):
        n_sup = aut.execute(
            "select count(*) from belief_evidence where belief_id=? and side='support'", (bid,)
        ).fetchone()[0]
        n_cnt = aut.execute(
            "select count(*) from belief_evidence where belief_id=? and side='counter'", (bid,)
        ).fetchone()[0]
        old = aut.execute("select confidence from beliefs where id=?", (bid,)).fetchone()[0]
        new = confidence(n_sup, n_cnt)
        aut.execute(
            "update beliefs set confidence=?, updated_at=? where id=?", (new, now, bid))
        belief = aut.execute("select belief from beliefs where id=?", (bid,)).fetchone()[0]
        recomputed.append({
            "belief_id": bid, "old": old, "new": new,
            "support": n_sup, "counter": n_cnt, "belief": belief,
        })
    return {"added": added, "updated": updated, "recomputed": recomputed}


def run(*, aut: Optional[str] = None, mid: Optional[str] = None, dry: bool = False,
        now: Optional[float] = None) -> dict[str, Any]:
    """跑一遍顶层。

    参数：
      aut    autonomy.db 路径（缺省用 ``DFY_AUT``）
      mid    mid.db 路径（缺省用 ``DFY_MID``）
      dry    True 只算不改
      now    覆盖当前时间（测试用）
    """
    aut_p = aut or os.environ.get("DFY_AUT", "")
    mid_p = mid or os.environ.get("DFY_MID", "")
    if not aut_p:
        raise ValueError("未配置 autonomy 库路径（aut= 或 DFY_AUT）")
    if not mid_p:
        raise ValueError("未配置 mid.db 路径（mid= 或 DFY_MID）")
    if not os.path.exists(aut_p):
        raise FileNotFoundError(aut_p)
    if not os.path.exists(mid_p):
        raise FileNotFoundError(mid_p)

    mid_con = sqlite3.connect("file:" + mid_p.replace("\\", "/") + "?mode=ro", uri=True)
    try:
        aut_con = sqlite3.connect(aut_p)
        try:
            evidence, default_now = build_evidence(mid_con, aut_con)
            now_ts = float(now) if now is not None else default_now
            if not evidence:
                return {"ok": True, "evidence": [], "added": 0, "updated": 0,
                        "recomputed": [], "dry": dry}
            if dry:
                preview = []
                for bid, side, content, src, btext in evidence:
                    preview.append({"belief_id": bid, "side": side, "content": content,
                                    "source": src, "belief": btext})
                return {"ok": True, "evidence": preview, "added": 0, "updated": 0,
                        "recomputed": [], "dry": True}
            res = apply_evidence(aut_con, evidence, now_ts)
            aut_con.commit()
            res.update({"ok": True, "dry": False,
                        "evidence": [{"belief_id": e[0], "side": e[1], "content": e[2],
                                      "source": e[3], "belief": e[4]} for e in evidence]})
            return res
        finally:
            aut_con.close()
    finally:
        mid_con.close()


def main(argv: Optional[list[str]] = None) -> int:  # pragma: no cover
    ap = argparse.ArgumentParser(description="顶层：拿中层的证据改信念")
    ap.add_argument("--dry", action="store_true", help="只算不改")
    ap.add_argument("--aut", default=None)
    ap.add_argument("--mid", default=None)
    args = ap.parse_args(argv)

    res = run(aut=args.aut, mid=args.mid, dry=args.dry)
    for e in res["evidence"]:
        print(f"  b#{e['belief_id']} [{e['side']}] {e['belief'][:36]}")
        print(f"      ← {e['source']}")
        print(f"      {e['content'][:100]}")
    if not res["evidence"]:
        print("没有能对上的证据，这次一条都不改。")
    elif res["dry"]:
        print("\n--dry，到此为止。")
    else:
        print(f"\n新写 {res['added']} 条、更新 {res['updated']} 条，重算 {len(res['recomputed'])} 条信念")
        for r in res["recomputed"]:
            print(f"  b#{r['belief_id']:<3} {r['old']:.2f} → {r['new']:.3f}  "
                  f"({r['support']}支持/{r['counter']}反例)  {r['belief'][:30]}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
