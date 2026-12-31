"""layers（底层 / 中间层 / 顶层）的测试。

用临时 sqlite 库造最小 schema，不碰真实数据。
覆盖：

  bottom  时间补齐 / ctx 区间模型（不挂未来 pick）/ 超 CTX_CAP 留空 /
          已有 event_time 不覆盖 / 时间可疑标记 / 真写会备份且可重跑
  engine  frames 分桶 / fake_done 读 why 列而不是 progress / repick /
          top_stale_days / dry 不落盘
  top     四条规则的命中与不命中 / 幂等（重跑不追加、数字更新）/ 置信度公式 /
          dry 不写
  run_all 三层串起来
"""

from __future__ import annotations

import datetime
import json
import os
import sqlite3
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

from dafeiyu import layers  # noqa: E402
from dafeiyu.layers import bottom, engine, top  # noqa: E402


# ---------------------------------------------------------------- 造库

def _ts(y, mo, d, h=12, mi=0):
    return datetime.datetime(y, mo, d, h, mi).timestamp()


AUT_SCHEMA = """
create table intentions(
    id integer primary key autoincrement, kind text, title text, why text default '',
    first_step text default '', status text default 'proposed', gate text default 'ok',
    risk text default '', progress text default '', created_at real,
    last_reviewed_at real);
create table gaps(
    id integer primary key autoincrement, topic text, keywords text default '',
    tries integer default 0, note text default '', status text default 'open',
    created_at real, asked_at real);
create table picks(
    id integer primary key autoincrement, chosen_id integer, chosen_title text default '',
    candidates text default '', why_this text default '', tool text default '',
    arg text default '', picked_by text default 'model', created_at real);
create table vitals_log(
    id integer primary key autoincrement, at real not null,
    warmth real default 0, energy real default 0, hr real default 0, rr real default 0,
    lag real default 0, arousal real default 0, circadian real default 0,
    stage text default 'awake', sleeping integer default 0);
create table beliefs(
    id integer primary key autoincrement, belief text not null,
    confidence real default 0.55, origin text default '', status text default 'active',
    created_at real default 0, updated_at real default 0,
    related_memories text default '');
create table belief_evidence(
    id integer primary key autoincrement, belief_id integer not null,
    side text default 'support', content text default '', source text default '',
    at real default 0);
create table autobiography(
    id integer primary key autoincrement, chapter integer, body text,
    from_ts real default 0, to_ts real default 0, src_count integer default 0,
    created_at real, mood text);
create table reflections(
    id integer primary key autoincrement, body text, care_about text default '',
    forget_hint text default '', src_count integer default 0,
    source text default 'sleep', created_at real);
create table self_model(
    id integer primary key autoincrement, version integer, payload text,
    belief_fp text, trigger text, reason text, created_at real);
"""

LM_SCHEMA = """
create table documents(
    id integer primary key, doc_id text, text text, metadata text,
    created_at datetime, updated_at datetime);
create table memory_atoms(
    id integer primary key autoincrement, parent_memory_id integer not null,
    atom_type text default 'unknown', content text, entities text default '[]',
    importance real default 0.5, confidence real default 0.7,
    created_at real not null, last_accessed_at real not null,
    last_reinforced_at real, event_time real, ttl_days real default 30.0,
    expires_at real not null, status text default 'active',
    reinforcement_count integer default 0, decay_type text default 'exponential',
    session_id text, persona_id text, metadata text default '{}',
    event_time_end real, time_precision text default 'unknown',
    temporal_status text default 'unknown');
"""


@pytest.fixture()
def dbs(tmp_path):
    """造一对最小库，返回 (aut_path, lm_path)。"""
    aut_path = str(tmp_path / "autonomy.db")
    lm_path = str(tmp_path / "livingmemory.db")

    a = sqlite3.connect(aut_path)
    a.executescript(AUT_SCHEMA)
    now = _ts(2026, 12, 31, 12)
    # 信念
    a.executemany(
        "insert into beliefs(id, belief, confidence, created_at, updated_at) values(?,?,?,?,?)",
        [
            (15, "我容易把“答应”当成“做完”", 0.60, now - 30 * 86400, now - 6 * 86400),
            (28, "答应过一次的事，不用在心里反复过", 0.43, now - 30 * 86400, now - 6 * 86400),
            (19, "比起反复担心消失，不如把眼前能做的事做扎实", 0.43,
             now - 30 * 86400, now - 6 * 86400),
            (12, "说不清的事，多半是还没做", 0.51, now - 30 * 86400, now - 6 * 86400),
        ],
    )
    a.execute("insert into belief_evidence(belief_id, side, content, source, at) "
              "values(15,'support','旧证据','mid.db/fake_done',?)", (now - 6 * 86400,))
    # 意图：1 条假完成（done，why 里只有查类工具）；1 条真完成（有动手工具）
    a.execute(
        "insert into intentions(id,kind,title,why,status,progress,created_at) "
        "values(1,'curiosity','查一下上限在哪',?,?,?,?)",
        ("[11-02 18:39 read_memory] 查参数 -> ok\n[11-02 18:50 web_search] 又搜了一遍",
         "done", "查了没查到", now))
    a.execute(
        "insert into intentions(id,kind,title,why,status,progress,created_at) "
        "values(2,'goal','写一篇日记','[11-02 20:25 write_diary] 写了\n[11-02 20:30 send_message] 发了',"
        "'done','写好了',?)", (now,))
    # 一个卡住的意图（10 天没回头看）
    a.execute(
        "insert into intentions(id,kind,title,why,status,created_at,last_reviewed_at) "
        "values(3,'plan','想学画画','','active',?,?)",
        (now - 12 * 86400, now - 10 * 86400))
    # 一个 open 的问题（8 天没动）
    a.execute(
        "insert into gaps(id,topic,tries,status,created_at,asked_at) "
        "values(1,'为什么总记不住',3,'open',?,?)", (now - 9 * 86400, now - 8 * 86400))
    # picks：同一件事挑了 3 次（repick）
    for i, t in enumerate((now - 5 * 86400, now - 3 * 86400, now - 1 * 86400)):
        a.execute(
            "insert into picks(chosen_id,chosen_title,tool,created_at) values(?,?,?,?)",
            (10, "翻书架上最上面那本", "read_memory", t))
    # vitals 两条，warmth 是常量
    a.executemany(
        "insert into vitals_log(at,warmth,energy,hr,rr,lag,arousal,circadian) "
        "values(?,?,?,?,?,?,?,?)",
        [(now - 3600, 0.5, 0.6, 75, 14, 1.0, 0.4, 0.7),
         (now - 1800, 0.5, 0.62, 76, 14.5, 1.1, 0.6, 0.72)])
    # 上层最后一笔是 8 天前 → top_stale > 3
    a.execute("insert into self_model(version,payload,belief_fp,created_at) values(1,'{}','fp',?)",
              (now - 8 * 86400,))
    a.commit()
    a.close()

    l = sqlite3.connect(lm_path)
    l.executescript(LM_SCHEMA)
    # 两条 doc：一条早，一条晚
    l.execute("insert into documents(id,doc_id,text,created_at) values(1,'d1','早',?)",
              ("2026-12-30 09:00:00",))
    l.execute("insert into documents(id,doc_id,text,created_at) values(2,'d2','晚',?)",
              ("2026-12-30 15:00:00",))
    # atom 1：父 doc 是 09:00，给 event_time 空
    l.execute(
        "insert into memory_atoms(id,parent_memory_id,content,created_at,last_accessed_at,"
        "expires_at) values(1,1,'早上那条',?,?,?)",
        (_ts(2026, 12, 30, 9), _ts(2026, 12, 30, 9), _ts(2026, 12, 30, 9)))
    # atom 2：父 doc 是 15:00，已有 event_time（上游语义，不覆盖）
    l.execute(
        "insert into memory_atoms(id,parent_memory_id,content,created_at,last_accessed_at,"
        "expires_at,event_time,temporal_status) values(2,2,'下午那条',?,?,?,?,?)",
        (_ts(2026, 12, 30, 15), _ts(2026, 12, 30, 15), _ts(2026, 12, 30, 15),
         _ts(2026, 12, 30, 15), "unknown"))
    # atom 3：父 doc 找不到
    l.execute(
        "insert into memory_atoms(id,parent_memory_id,content,created_at,last_accessed_at,"
        "expires_at) values(3,999,'孤儿',?,?,?)",
        (_ts(2026, 12, 30, 9), _ts(2026, 12, 30, 9), _ts(2026, 12, 30, 9)))
    # atom 4：event_time 比对话晚一年（上游解析歪了）
    l.execute(
        "insert into memory_atoms(id,parent_memory_id,content,created_at,last_accessed_at,"
        "expires_at,event_time) values(4,1,'歪时间',?,?,?,?)",
        (_ts(2026, 12, 30, 9), _ts(2026, 12, 30, 9), _ts(2026, 12, 30, 9),
         _ts(2027, 12, 30, 9)))
    l.commit()
    l.close()
    return aut_path, lm_path


def _ro(path):
    return sqlite3.connect(f"file:{path.replace(os.sep, '/')}?mode=ro", uri=True)


# ---------------------------------------------------------------- bottom

class TestBottomDry:
    def test_plan_counts(self, dbs):
        aut_path, lm_path = dbs
        st = bottom.run(lm=lm_path, aut=aut_path, dry=True)
        assert st["atoms"] == 4
        assert st["with_time"] == 3          # atom 3 的父 doc 不在
        assert st["no_time"] == 1
        assert st["filled"] == 1             # 只有 atom 1 的 event_time 空
        assert st["dry"] is True
        assert st["written"] == 0

    def test_ctx_not_attached_to_future_pick(self, dbs, tmp_path):
        aut_path, lm_path = dbs
        # 往 aut 里加一个 pick，时间在 atom 1 之后 30 分钟
        a = sqlite3.connect(aut_path)
        a.execute("insert into picks(chosen_id,chosen_title,tool,created_at) values(?,?,?,?)",
                  (99, "那件事", "read_memory", _ts(2026, 12, 30, 9, 30)))
        a.commit()
        a.close()
        plan = bottom.build_plan(_ro(lm_path), _ro(aut_path), now=_ts(2026, 12, 31))["plan"]
        m1 = [p for p in plan if p[4] == 1][0]
        meta = json.loads(m1[2])
        assert "ctx" not in meta or "read_memory" not in meta["ctx"]

    def test_ctx_interval_attaches_before_pick(self, dbs):
        aut_path, lm_path = dbs
        a = sqlite3.connect(aut_path)
        a.execute("insert into picks(chosen_id,chosen_title,tool,created_at) values(?,?,?,?)",
                  (99, "那件事", "read_memory", _ts(2026, 12, 30, 8, 30)))
        a.commit()
        a.close()
        plan = bottom.build_plan(_ro(lm_path), _ro(aut_path), now=_ts(2026, 12, 31))["plan"]
        m1 = json.loads([p for p in plan if p[4] == 1][0][2])
        assert m1["ctx"].startswith("[read_memory]")
        assert m1["ctx_age_min"] == 30

    def test_ctx_cap_leaves_empty(self, dbs):
        aut_path, lm_path = dbs
        a = sqlite3.connect(aut_path)
        # pick 在 atom 1 之前 5 小时（超过默认 3 小时上限）
        a.execute("insert into picks(chosen_id,chosen_title,tool,created_at) values(?,?,?,?)",
                  (99, "很久以前", "read_memory", _ts(2026, 12, 30, 4, 0)))
        a.commit()
        a.close()
        plan = bottom.build_plan(_ro(lm_path), _ro(aut_path), now=_ts(2026, 12, 31))["plan"]
        m1 = json.loads([p for p in plan if p[4] == 1][0][2])
        assert "ctx" not in m1

    def test_existing_event_time_kept_and_suspect_flagged(self, dbs):
        aut_path, lm_path = dbs
        plan = bottom.build_plan(_ro(lm_path), _ro(aut_path), now=_ts(2026, 12, 31))["plan"]
        p4 = [p for p in plan if p[4] == 4][0]
        m4 = json.loads(p4[2])
        assert p4[3] is not None                     # 保留了原 event_time
        assert m4.get("time_suspect") is True
        assert p4[1] == "past"                       # 状态按对话时刻判

    def test_temporal_status_by_compare(self, dbs, tmp_path):
        aut_path, lm_path = dbs
        # now 放在 2026-12-30 10:00（atom 2 的 event_time 是 15:00 → future）
        plan = bottom.build_plan(_ro(lm_path), _ro(aut_path),
                                 now=_ts(2026, 12, 30, 10))["plan"]
        p2 = [p for p in plan if p[4] == 2][0]
        assert p2[1] == "future"

    def test_slot_labels(self):
        assert bottom.slot_of(datetime.datetime(2026, 1, 1, 3)) == "凌晨"
        assert bottom.slot_of(datetime.datetime(2026, 1, 1, 7)) == "早上"
        assert bottom.slot_of(datetime.datetime(2026, 1, 1, 10)) == "上午"
        assert bottom.slot_of(datetime.datetime(2026, 1, 1, 13)) == "中午"
        assert bottom.slot_of(datetime.datetime(2026, 1, 1, 16)) == "下午"
        assert bottom.slot_of(datetime.datetime(2026, 1, 1, 19)) == "傍晚"
        assert bottom.slot_of(datetime.datetime(2026, 1, 1, 23)) == "深夜"


class TestBottomWrite:
    def test_write_sets_fields_and_makes_backup(self, dbs):
        aut_path, lm_path = dbs
        st = bottom.run(lm=lm_path, aut=aut_path, dry=False, guard_writer=False,
                        now=_ts(2026, 12, 31))
        assert st["written"] == 3
        con = _ro(lm_path)
        rows = {r[0]: r for r in con.execute(
            "select id, event_time, temporal_status, time_precision, metadata "
            "from memory_atoms")}
        con.close()
        assert rows[1][1] is not None
        assert rows[1][3] == "second"
        assert rows[2][1] == _ts(2026, 12, 30, 15)   # 原有 event_time 没被覆盖
        assert "slot" in json.loads(rows[1][4])
        baks = [f for f in os.listdir(os.path.dirname(lm_path)) if ".bak-" in f]
        assert len(baks) == 1

    def test_rerun_is_idempotent(self, dbs):
        aut_path, lm_path = dbs
        now = _ts(2026, 12, 31)
        bottom.run(lm=lm_path, aut=aut_path, dry=False, guard_writer=False, now=now)
        before = _ro(lm_path).execute(
            "select metadata from memory_atoms where id=1").fetchone()[0]
        st2 = bottom.run(lm=lm_path, aut=aut_path, dry=False, guard_writer=False, now=now)
        after = _ro(lm_path).execute(
            "select metadata from memory_atoms where id=1").fetchone()[0]
        assert st2["changed"] == 0 and st2["added"] == 0
        assert before == after
        # 第二次不再新建备份（内容没变就不该再折腾一次）——这里不强制，但备份至少 1 份
        assert len([f for f in os.listdir(os.path.dirname(lm_path)) if ".bak-" in f]) >= 1


# ---------------------------------------------------------------- engine

class TestEngine:
    def test_fake_done_reads_why_not_progress(self, dbs):
        aut_path, lm_path = dbs
        st = engine.run(aut=aut_path, lm=lm_path, dry=True, now=_ts(2026, 12, 31, 12))
        assert st["fake_done"] == 1          # 只有 id=1；id=2 动手了
        # 1/2 = 50%
        assert round(st["fake_done_ratio"], 1) == 50.0

    def test_fake_done_ignores_progress_mentions(self, dbs):
        """progress 里提到工具名不算轨迹——轨迹只在 why 列。"""
        aut_path, lm_path = dbs
        con = sqlite3.connect(aut_path)
        con.execute("update intentions set why='没有工具轨迹，只是文字', "
                    "progress='[11-02 18:39 read_memory] 指明了' where id=1")
        con.commit()
        con.close()
        st = engine.run(aut=aut_path, lm=lm_path, dry=True, now=_ts(2026, 12, 31, 12))
        assert st["fake_done"] == 0

    def test_frames_and_repick_and_stale(self, dbs):
        aut_path, lm_path = dbs
        now = _ts(2026, 12, 31, 12)
        st = engine.run(aut=aut_path, lm=lm_path, dry=True, now=now)
        assert st["frames"] >= 1
        assert st["repick_total"] == 1
        assert "翻书架上最上面那本" in st["repick_worst"]
        assert st["top_stale"]["self_model"] > 3
        assert st["mem_per_day"]["days"] >= 1

    def test_dry_does_not_create_file(self, dbs, tmp_path):
        aut_path, lm_path = dbs
        out = str(tmp_path / "mid.db")
        engine.run(aut=aut_path, lm=lm_path, out=out, dry=True, now=_ts(2026, 12, 31, 12))
        assert not os.path.exists(out)

    def test_write_creates_tables(self, dbs, tmp_path):
        aut_path, lm_path = dbs
        out = str(tmp_path / "mid.db")
        engine.run(aut=aut_path, lm=lm_path, out=out, dry=False, now=_ts(2026, 12, 31, 12))
        con = _ro(out)
        sig = {n: v for n, v in con.execute("select name, value from signals")}
        con.close()
        assert sig["fake_done"] == "1"
        assert sig["repick_total"] == "1"
        assert "top_stale_days:self_model" in sig

    def test_stuck_items(self, dbs):
        aut_path, lm_path = dbs
        out = str(dbs[0]).replace("autonomy.db", "mid.db")
        engine.run(aut=aut_path, lm=lm_path, out=out, dry=False, now=_ts(2026, 12, 31, 12))
        con = _ro(out)
        stuck = con.execute(
            "select item_table, item_id, why from stuck order by item_table").fetchall()
        con.close()
        kinds = {(r[0], r[1]) for r in stuck}
        assert ("intentions", 3) in kinds        # 卡住 10 天
        assert ("gaps", 1) in kinds              # 问了 3 次没结论
        assert ("picks", 10) in kinds            # 被反复挑


def _make_mid(mid_path, *, fake_n=7, ratio=8.2, repick_total=188,
              repick_worst="翻书架上最上面那本", stale_days=6.9):
    con = sqlite3.connect(mid_path)
    con.executescript(engine._SCHEMA)
    now = _ts(2026, 12, 31, 12)
    sigs = [("fake_done", str(fake_n)), ("fake_done_ratio", f"{ratio:.1f}"),
            ("repick_total", str(repick_total)), ("repick_worst", repick_worst),
            ("top_stale_days:self_model", f"{stale_days:.1f}")]
    for n, v in sigs:
        con.execute(
            "insert into signals(computed_at,name,value,evidence,confidence) "
            "values(?,?,?,?,?)", (now, n, v, "", 1.0))
    con.execute(
        "insert into stuck(item_table,item_id,title,days,last_touch,why) "
        "values('intentions',1,'查一下上限在哪',0.0,?,'查了 2 次就标成做完了，一次都没动手')",
        (now,))
    con.commit()
    con.close()


class TestTop:
    def test_dry_hits_four_rules(self, dbs, tmp_path):
        aut_path, lm_path = dbs
        mid_path = str(tmp_path / "mid.db")
        _make_mid(mid_path)
        res = top.run(aut=aut_path, mid=mid_path, dry=True,
                      now=_ts(2026, 12, 31, 12))
        assert res["dry"] is True
        assert res["added"] == 0
        sides = {(e["belief_id"], e["side"]) for e in res["evidence"]}
        assert (15, "support") in sides
        assert (28, "counter") in sides
        assert (19, "counter") in sides
        assert (12, "support") in sides

    def test_zero_signals_no_evidence(self, dbs, tmp_path):
        aut_path, lm_path = dbs
        mid_path = str(tmp_path / "mid.db")
        _make_mid(mid_path, fake_n=0, ratio=0, repick_total=0, stale_days=1.0)
        res = top.run(aut=aut_path, mid=mid_path, dry=True,
                      now=_ts(2026, 12, 31, 12))
        assert res["evidence"] == []

    def test_write_updates_belief_and_evidence(self, dbs, tmp_path):
        aut_path, lm_path = dbs
        mid_path = str(tmp_path / "mid.db")
        _make_mid(mid_path)
        res = top.run(aut=aut_path, mid=mid_path, dry=False,
                      now=_ts(2026, 12, 31, 12))
        assert res["ok"] is True
        con = _ro(aut_path) if False else sqlite3.connect(aut_path)
        old = con.execute("select confidence from beliefs where id=15").fetchone()[0]
        # 旧行 (15,support,mid.db/fake_done) 被更新而不是追加
        n15 = con.execute(
            "select count(*) from belief_evidence where belief_id=15").fetchone()[0]
        new_rows = con.execute(
            "select side, source from belief_evidence where belief_id=28").fetchall()
        con.close()
        assert old != 0.60 or n15 == 1
        assert n15 == 1
        assert ("counter", "mid.db/repick_total") in [tuple(r) for r in new_rows]

    def test_idempotent_second_run(self, dbs, tmp_path):
        aut_path, lm_path = dbs
        mid_path = str(tmp_path / "mid.db")
        _make_mid(mid_path)
        t = _ts(2026, 12, 31, 12)
        top.run(aut=aut_path, mid=mid_path, dry=False, now=t)
        con = sqlite3.connect(aut_path)
        after1 = con.execute(
            "select belief_id, side, source, content from belief_evidence order by id"
        ).fetchall()
        conf1 = {r[0]: r[1] for r in con.execute("select id, confidence from beliefs")}
        con.close()
        res2 = top.run(aut=aut_path, mid=mid_path, dry=False, now=t)
        con = sqlite3.connect(aut_path)
        after2 = con.execute(
            "select belief_id, side, source, content from belief_evidence order by id"
        ).fetchall()
        conf2 = {r[0]: r[1] for r in con.execute("select id, confidence from beliefs")}
        con.close()
        assert after1 == after2
        assert conf1 == conf2
        assert res2["added"] == 0 and res2["updated"] == 0

    def test_numbers_update_in_place(self, dbs, tmp_path):
        """中层数字变了（库在长），同一来源那一行要更新成新数，不追加。"""
        aut_path, lm_path = dbs
        mid_path = str(tmp_path / "mid.db")
        _make_mid(mid_path, fake_n=7, ratio=8.2)
        t = _ts(2026, 12, 31, 12)
        top.run(aut=aut_path, mid=mid_path, dry=False, now=t)
        # 模拟中层重算：fake_done 从 7 变 9
        _make_mid(mid_path, fake_n=9, ratio=9.1)
        res = top.run(aut=aut_path, mid=mid_path, dry=False, now=t)
        con = sqlite3.connect(aut_path)
        rows = con.execute(
            "select content from belief_evidence where belief_id=15 and source='mid.db/fake_done'"
        ).fetchall()
        n19 = con.execute(
            "select count(*) from belief_evidence where belief_id=19").fetchone()[0]
        con.close()
        assert res["updated"] >= 1
        assert len(rows) == 1
        assert "9 条" in rows[0][0]
        assert n19 == 1                      # 19 的那条也被更新，没多出一行

    def test_confidence_formula(self):
        assert top.confidence(1, 0) == 0.55
        assert top.confidence(0, 1) == 0.38
        assert top.confidence(2, 0) == 0.60
        assert top.confidence(0, 10) == 0.15
        assert top.confidence(50, 0) == 0.95

    def test_find_one_requires_exactly_one(self, dbs):
        aut_path, _ = dbs
        con = sqlite3.connect(aut_path)
        assert top.find_one(con, "说不清")[0] == 12
        assert top.find_one(con, "不存在的词") is None
        con.execute("insert into beliefs(id, belief, confidence) values(99,'也说不清',0.5)")
        con.commit()
        assert top.find_one(con, "说不清") is None   # 两条都命中 → 不动
        con.close()


# ---------------------------------------------------------------- run_all

class TestRunAll:
    def test_dry_all(self, dbs, tmp_path):
        aut_path, lm_path = dbs
        out = str(tmp_path / "mid.db")
        res = layers.run_all(aut=aut_path, lm=lm_path, mid=out, dry=True,
                             guard_writer=False, now=_ts(2026, 12, 31, 12))
        assert res["ok"] is True
        assert res["bottom"]["written"] == 0
        assert res["engine"]["fake_done"] == 1
        assert res["top"]["skipped"] == "dry 时顶层不跑"
        assert not os.path.exists(out)

    def test_full_run(self, dbs, tmp_path):
        aut_path, lm_path = dbs
        out = str(tmp_path / "mid.db")
        res = layers.run_all(aut=aut_path, lm=lm_path, mid=out, dry=False,
                             guard_writer=False, now=_ts(2026, 12, 31, 12))
        assert res["ok"] is True
        assert os.path.exists(out)
        assert res["bottom"]["written"] == 3
        assert res["top"]["ok"] is True
        assert len(res["top"]["evidence"]) >= 1

    def test_bottom_error_is_reported_not_raised(self, dbs, tmp_path):
        """底层库路径错时 report 里记 error，不把异常抛出来。"""
        aut_path, lm_path = dbs
        out = str(tmp_path / "mid.db")
        res = layers.run_all(aut=aut_path, lm=str(tmp_path / "不存在.db"), mid=out,
                             dry=False, guard_writer=False, now=_ts(2026, 12, 31, 12))
        assert res["ok"] is False
        assert res["bottom"]["ok"] is False
        assert "error" in res["bottom"]
