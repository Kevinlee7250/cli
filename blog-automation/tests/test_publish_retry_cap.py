"""AIOPS-457 (2026-12-21): 08·09·10시 재확인 실행의 시도 한도.

07:00 예약이 빠지는 날을 메우려고 매시간 다시 부르는데, 품질 보류는 '발행'이
아니라서 한도가 없으면 매시간 새 글을 만들며 비용을 씁니다.
"""

import json
from datetime import datetime

import publish_schedule as ps

NOW = datetime(2026, 12, 21, 9, 5, tzinfo=ps.KST)


def _reg(tmp_path, rows):
    p = tmp_path / "reg.json"
    p.write_text(json.dumps(rows), encoding="utf-8")
    return str(p)


def _row(blog, status, created="2026-12-21T00:10:00Z", source="auto"):
    return {"blogId": blog, "status": status, "source": source, "createdAt": created,
            "publishedAt": created if status == "published" else ""}


def test_held_twice_stops_retry(tmp_path):
    reg = _reg(tmp_path, [_row("blog2", "pending"), _row("blog2", "pending")])
    plan = {"blog1": 0, "blog2": 1, "blog3": 0}
    remaining = ps.remaining_plan(plan, reg, NOW)
    assert remaining["blog2"] == 1  # 발행은 아직 0편
    capped = ps.cap_retries(remaining, plan, 1, reg, NOW)
    assert capped["blog2"] == 0


def test_one_hold_still_retries(tmp_path):
    reg = _reg(tmp_path, [_row("blog2", "pending")])
    plan = {"blog1": 0, "blog2": 1, "blog3": 0}
    capped = ps.cap_retries(ps.remaining_plan(plan, reg, NOW), plan, 2, reg, NOW)
    assert capped["blog2"] == 1


def test_yesterday_and_manual_do_not_count(tmp_path):
    reg = _reg(tmp_path, [
        _row("blog3", "pending", created="2026-12-19T23:00:00Z"),  # KST 12/20
        _row("blog3", "pending", source="manual"),
    ])
    assert ps.attempts_today("blog3", reg, NOW) == 0


def test_published_today_leaves_nothing(tmp_path):
    reg = _reg(tmp_path, [_row("blog1", "published")])
    plan = {"blog1": 1, "blog2": 0, "blog3": 0}
    assert ps.cap_retries(ps.remaining_plan(plan, reg, NOW), plan, 2, reg, NOW)["blog1"] == 0
