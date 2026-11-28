"""写入路径的汇算加速（hourly_team_state）：

- 改报：汇算只读提交队伍自己的原始报单（SQL 追踪佐证）；
- 换队：只读该小时新增/撤下队伍的原始报单，不动的队伍零读取；
- 换队后立即采信新负责队此前交的最新版；同号同级有人报就继续算；
- 冲突解除后按原口径恢复计数；仍缺报的小时不给险情数；
- 老库升级免重报：首个写入事务一次性补建加速表，之后回到稳态；
- 加速表与单据新版、日报同事务生效，写失败一起回滚。
"""
from __future__ import annotations

import json

import pytest

from app import db, service
from helpers import danger, obligation_map, zero_report


# ------------------------------------------------------------------  helpers

def _trace_statements(monkeypatch) -> list[str]:
    """给后续所有新连接装 SQL 追踪，返回共享的语句列表。"""
    orig_connect = db.connect
    statements: list[str] = []

    def spying_connect():
        conn = orig_connect()
        conn.set_trace_callback(lambda sql: statements.append(sql))
        return conn

    monkeypatch.setattr(db, "connect", spying_connect)
    return statements


def _report_selects(statements: list[str]) -> list[str]:
    """对原始报单表 report_versions 的 SELECT（INSERT 不算读取）。"""
    return [
        s for s in statements
        if "report_versions" in s and s.lstrip().upper().startswith("SELECT")
    ]


def _state_rows(section: str, day: str) -> list[tuple]:
    with db.read_connection() as conn:
        return [
            tuple(r)
            for r in conn.execute(
                """SELECT * FROM hourly_team_state
                    WHERE section = ? AND day = ? ORDER BY hour, team""",
                (section, day),
            ).fetchall()
        ]


def _simulate_pre_upgrade_db() -> None:
    """删掉加速表并按新版 schema 重建空表，等价于“老库被新版代码打开”。"""
    with db.write_transaction() as conn:
        conn.execute("DROP TABLE hourly_team_state")
    db.init_db(db.get_db_path())


def _hour(section: str, day: str, h: int) -> dict:
    return service.get_daily_report(section, day)["hours_by_hour"][str(h)]


# ------------------------------------------------------------------  改报只读本队

def test_report_correction_reads_only_own_raw_report(monkeypatch):
    SEC, DAY = "trace-report", "2026-10-20"
    teams = ["t1", "t2", "t3", "t4", "t5"]
    service.submit_obligation(SEC, DAY, obligation_map("t1", **{"8": teams}), 1)
    for i, t in enumerate(teams):
        service.submit_report(
            SEC, DAY, t, zero_report(**{"8": [danger(f"N{i}", 1)]}), 1
        )

    statements = _trace_statements(monkeypatch)
    resp = service.submit_report(
        SEC, DAY, "t1", zero_report(**{"8": [danger("N0", 2)]}), 2
    )
    assert resp["recomputed_hours"] == [8]

    selects = _report_selects(statements)
    # 8 时有 5 支负责队，但对原始报单表只有 1 次 SELECT：本队最新版（版号校验+差异比对）
    assert len(selects) == 1, selects
    # 重算走的是加速表，而不是其他队的原始报单
    assert any("hourly_team_state" in s for s in statements)

    # 结果仍正确：t1 改等级后 5 个不同号各自计一次
    assert _hour(SEC, DAY, 8)["danger_count"] == 5


# ------------------------------------------------------------------  换队只读增/撤队

def test_obligation_change_reads_only_added_or_removed_teams(monkeypatch):
    SEC, DAY = "trace-ob", "2026-10-21"
    service.submit_obligation(SEC, DAY, obligation_map("t1", **{"8": ["t1", "t2"]}), 1)
    for t in ("t1", "t2", "t3"):
        service.submit_report(SEC, DAY, t, zero_report(), 1)

    statements = _trace_statements(monkeypatch)

    # 加一队（t3）：只读新增队伍 t3 的原始报单，t1/t2 零读取
    mark = len(statements)
    resp = service.submit_obligation(
        SEC, DAY, obligation_map("t1", **{"8": ["t1", "t2", "t3"]}), 2
    )
    assert resp["recomputed_hours"] == [8]
    assert len(_report_selects(statements[mark:])) == 1

    # 撤两队（t2、t3）：谁的原始报单都不读
    mark = len(statements)
    resp = service.submit_obligation(SEC, DAY, obligation_map("t1", **{"8": ["t1"]}), 3)
    assert resp["recomputed_hours"] == [8]
    assert _report_selects(statements[mark:]) == []

    # 换一队（t1 -> t2）：只读新上的 t2
    mark = len(statements)
    resp = service.submit_obligation(SEC, DAY, obligation_map("t1", **{"8": ["t2"]}), 4)
    assert resp["recomputed_hours"] == [8]
    assert len(_report_selects(statements[mark:])) == 1


# ------------------------------------------------------------------  换队语义

def test_team_change_adopts_new_teams_latest_version_immediately():
    SEC, DAY = "adopt-latest", "2026-10-22"
    service.submit_obligation(SEC, DAY, obligation_map("t1"), 1)
    service.submit_report(SEC, DAY, "t1", zero_report(**{"8": [danger("X-8", 2)]}), 1)
    # t2 尚不负责任何小时，先交两版：v1 报 X-8/3，v2 改报 X-8/5
    service.submit_report(SEC, DAY, "t2", zero_report(**{"8": [danger("X-8", 3)]}), 1)
    service.submit_report(SEC, DAY, "t2", zero_report(**{"8": [danger("X-8", 5)]}), 2)

    # 换队：8 时加派 t2 => 立即采信其此前交的最新版 v2（X-8/5），与 t1 的 2 冲突
    resp = service.submit_obligation(
        SEC, DAY, obligation_map("t1", **{"8": ["t1", "t2"]}), 2
    )
    assert resp["recomputed_hours"] == [8]
    h8 = _hour(SEC, DAY, 8)
    assert h8["status"] == "conflict"
    assert h8["conflict_details"] == [{"number": "X-8", "levels": ["2", "5"]}]
    assert h8["danger_count"] is None

    # 冲突解除：t2 改报与 t1 一致的 X-8/2 => 按原口径恢复计数（同号同级一次）
    service.submit_report(SEC, DAY, "t2", zero_report(**{"8": [danger("X-8", 2)]}), 3)
    h8 = _hour(SEC, DAY, 8)
    assert h8["status"] == "ok"
    assert h8["danger_count"] == 1


def test_same_number_level_kept_while_any_responsible_team_reports_it():
    SEC, DAY = "keep-level", "2026-10-23"
    service.submit_obligation(SEC, DAY, obligation_map("t1", **{"8": ["t1", "t2"]}), 1)
    service.submit_report(SEC, DAY, "t1", zero_report(**{"8": [danger("X-8", 2)]}), 1)
    service.submit_report(SEC, DAY, "t2", zero_report(**{"8": [danger("X-8", 2)]}), 1)
    assert _hour(SEC, DAY, 8)["danger_count"] == 1

    # 改报：t1 把 8 时改为零报；t2 仍报 X-8/2 => 该等级继续参与汇算
    service.submit_report(SEC, DAY, "t1", zero_report(), 2)
    h8 = _hour(SEC, DAY, 8)
    assert h8["status"] == "ok" and h8["danger_count"] == 1

    # 换队：撤下 t1（其最新版 8 时已零报），只剩 t2 => 仍算 X-8/2
    service.submit_obligation(SEC, DAY, obligation_map("t1", **{"8": ["t2"]}), 2)
    assert _hour(SEC, DAY, 8)["danger_count"] == 1

    # 再撤 t2、只留已零报的 t1 => 没有任何负责队报 X-8/2，才归零
    service.submit_obligation(SEC, DAY, obligation_map("t1", **{"8": ["t1"]}), 3)
    assert _hour(SEC, DAY, 8)["danger_count"] == 0


def test_team_change_to_unreported_team_stays_missing_not_zero():
    SEC, DAY = "still-missing", "2026-10-24"
    service.submit_obligation(SEC, DAY, obligation_map("t1"), 1)
    service.submit_report(SEC, DAY, "t1", zero_report(**{"9": [danger("A", 1)]}), 1)

    # 换队：9 时改由从未交单的 t3 负责 => 仍缺报，不给险情数
    service.submit_obligation(SEC, DAY, obligation_map("t1", **{"9": ["t3"]}), 2)
    h9 = _hour(SEC, DAY, 9)
    assert h9["status"] == "missing"
    assert h9["missing_teams"] == ["t3"]
    assert h9["danger_count"] is None


# ------------------------------------------------------------------  加速表内容

def test_state_table_tracks_latest_report_digest():
    SEC, DAY = "state-content", "2026-10-27"
    service.submit_obligation(SEC, DAY, obligation_map("t1", **{"8": ["t1", "t2"]}), 1)
    service.submit_report(
        SEC, DAY, "t1",
        zero_report(**{"8": [danger("A", 1), danger("A", 1), danger("B", 2)]}),
        1,
    )
    rows = {(r[2], r[3]): r for r in _state_rows(SEC, DAY)}
    assert len(rows) == 23 + 2  # 23 小时仅 t1，8 时 t1+t2

    # 列序：section, day, hour, team, report_version, status, entries_json, updated_at
    h8_t1 = rows[(8, "t1")]
    assert h8_t1[4] == 1 and h8_t1[5] == "reported"
    assert json.loads(h8_t1[6]) == [["A", "1"], ["B", "2"]]  # 去重 + 排序
    # t2 未交单 => missing 行，版号 NULL
    assert rows[(8, "t2")][5] == "missing" and rows[(8, "t2")][4] is None

    # 改报后状态行跟进最新版
    service.submit_report(SEC, DAY, "t1", zero_report(), 2)
    rows = {(r[2], r[3]): r for r in _state_rows(SEC, DAY)}
    assert rows[(8, "t1")][4] == 2
    assert json.loads(rows[(8, "t1")][6]) == []

    # 换队撤下 t2 => 其状态行删除
    service.submit_obligation(SEC, DAY, obligation_map("t1"), 2)
    rows = {(r[2], r[3]): r for r in _state_rows(SEC, DAY)}
    assert len(rows) == 24 and (8, "t2") not in rows


# ------------------------------------------------------------------  老库升级免重报

def test_upgrade_existing_db_needs_no_resubmission(monkeypatch):
    SEC, DAY = "upgrade-report", "2026-10-10"
    service.submit_obligation(SEC, DAY, obligation_map("t1", **{"8": ["t1", "t2"]}), 1)
    service.submit_report(SEC, DAY, "t1", zero_report(**{"8": [danger("X-8", 2)]}), 1)
    service.submit_report(SEC, DAY, "t2", zero_report(), 1)
    before = service.get_daily_report(SEC, DAY)["hours"]

    _simulate_pre_upgrade_db()
    assert _state_rows(SEC, DAY) == []

    # 升级后不做任何重报：日报查询照旧（只读物化结果表）
    assert service.get_daily_report(SEC, DAY)["hours"] == before

    # 首个写入事务一次性补建加速表；本次改报结果正确
    resp = service.submit_report(
        SEC, DAY, "t1",
        zero_report(**{"8": [danger("X-8", 2), danger("Y-8", 1)]}), 2,
    )
    assert resp["recomputed_hours"] == [8]
    assert len(_state_rows(SEC, DAY)) == 23 + 2  # 23 小时仅 t1，8 时 t1+t2
    h8 = _hour(SEC, DAY, 8)
    assert h8["status"] == "ok" and h8["danger_count"] == 2
    # 未受影响的小时保持原样
    assert _hour(SEC, DAY, 3)["danger_count"] == 0

    # 补建之后回到稳态：再次改报仍只读本队报单
    statements = _trace_statements(monkeypatch)
    service.submit_report(SEC, DAY, "t1", zero_report(**{"8": [danger("X-8", 2)]}), 3)
    assert len(_report_selects(statements)) == 1


def test_upgrade_backfill_on_obligation_write():
    SEC, DAY = "upgrade-ob", "2026-10-11"
    service.submit_obligation(SEC, DAY, obligation_map("t1"), 1)
    service.submit_report(SEC, DAY, "t1", zero_report(**{"5": [danger("A", 1)]}), 1)
    service.submit_report(SEC, DAY, "t2", zero_report(**{"8": [danger("Z", 3)]}), 1)
    _simulate_pre_upgrade_db()

    # 首个写入是应报表换队：8 时改由 t2 负责 => 补建 + 只读新增队 t2 的报单
    resp = service.submit_obligation(SEC, DAY, obligation_map("t1", **{"8": ["t2"]}), 2)
    assert resp["recomputed_hours"] == [8]
    h8 = _hour(SEC, DAY, 8)
    assert h8["status"] == "ok"
    assert h8["dangers"] == [{"number": "Z", "level": "3"}]  # 采信 t2 此前交的 v1
    # 其余小时不受影响（t1 的 5 时 A/1 仍在）
    assert _hour(SEC, DAY, 5)["danger_count"] == 1
    # 补建后：23 小时 t1 + 8 时 t2，共 24 行
    rows = {(r[2], r[3]) for r in _state_rows(SEC, DAY)}
    assert len(rows) == 24
    assert (8, "t2") in rows and (8, "t1") not in rows


# ------------------------------------------------------------------  失败一起回滚

def test_failed_report_write_rolls_back_state_rows(monkeypatch):
    SEC, DAY = "atomic-report", "2026-10-25"
    service.submit_obligation(SEC, DAY, obligation_map("t1"), 1)
    service.submit_report(SEC, DAY, "t1", zero_report(**{"8": [danger("A", 1)]}), 1)
    before_state = _state_rows(SEC, DAY)
    before_daily = service.get_daily_report(SEC, DAY)["hours"]

    def boom(*a, **k):
        raise RuntimeError("simulated disk failure")

    monkeypatch.setattr(service, "recompute_hours", boom)
    with pytest.raises(RuntimeError):
        service.submit_report(SEC, DAY, "t1", zero_report(**{"8": [danger("B", 2)]}), 2)
    monkeypatch.undo()

    # 加速表、日报、报单版号全部保持旧状态
    assert _state_rows(SEC, DAY) == before_state
    assert service.get_daily_report(SEC, DAY)["hours"] == before_daily
    resp = service.submit_report(SEC, DAY, "t1", zero_report(**{"8": [danger("B", 2)]}), 2)
    assert resp["version"] == 2  # v2 未落库过，可重提
    assert _hour(SEC, DAY, 8)["danger_count"] == 1


def test_failed_obligation_change_rolls_back_state_rows(monkeypatch):
    SEC, DAY = "atomic-ob", "2026-10-26"
    service.submit_obligation(SEC, DAY, obligation_map("t1"), 1)
    service.submit_report(SEC, DAY, "t1", zero_report(), 1)
    before_state = _state_rows(SEC, DAY)
    before_daily = service.get_daily_report(SEC, DAY)["hours"]

    def boom(*a, **k):
        raise RuntimeError("simulated disk failure")

    monkeypatch.setattr(service, "recompute_hours", boom)
    with pytest.raises(RuntimeError):
        service.submit_obligation(SEC, DAY, obligation_map("t1", **{"8": ["t2"]}), 2)
    monkeypatch.undo()

    assert _state_rows(SEC, DAY) == before_state
    assert service.get_daily_report(SEC, DAY)["hours"] == before_daily
    assert service.get_obligation(SEC, DAY)["version"] == 1

    # 恢复后重提 v2 正常生效：8 时换给未交单的 t2 => 缺报
    resp = service.submit_obligation(SEC, DAY, obligation_map("t1", **{"8": ["t2"]}), 2)
    assert resp["version"] == 2
    h8 = _hour(SEC, DAY, 8)
    assert h8["status"] == "missing" and h8["missing_teams"] == ["t2"]
