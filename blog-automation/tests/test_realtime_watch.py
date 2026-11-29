"""실시간 감시 2단계 판정 규칙 (AIOPS-106 · 2026-11-29 오너 승인 #32684).

주의: 03 업무 매뉴얼 '테스트 중단 규칙'에 따라 작성만 했고 실행하지 않았습니다.
"""

import realtime_watch as W

NOW = 1_800_000_000.0


def _page(n, status, nxt, due=None):
    return {"id": f"p{n}", "url": f"https://n/{n}", "last_edited_time": "2026-11-29T07:00:00Z", "properties": {
        "업무 ID": {"unique_id": {"prefix": "AIOPS", "number": n}},
        "업무명": {"title": [{"plain_text": f"업무{n}"}]},
        "상태": {"status": {"name": status}},
        "담당 AI": {"select": {"name": "Claude"}},
        "마감": {"date": {"start": due} if due else None},
        "결과 및 다음 행동": {"rich_text": [{"plain_text": nxt}]}}}


def test_first_run_only_saves_baseline():
    assert W.diff_rows({}, [W.parse_row(_page(1, "확인 필요", "[긴급] x"))], NOW) == []


def test_new_grade_line_and_need_are_detected():
    old = W.parse_row(_page(1, "진행 중", "[완료] ok"))
    prev = {old["id"]: {**W.row_digest(old), "_over": False}}
    cur = W.parse_row(_page(1, "확인 필요", "[완료] ok\n[긴급] 17:00 공개 오류 · blog1 · 체리 · 17:30"))
    kinds = [e["kind"] for e in W.diff_rows(prev, [cur], NOW)]
    assert kinds == ["확인 필요", "긴급"]


def test_urgent_is_not_swallowed_by_cooldown():
    """같은 회차의 확인 필요 + 긴급은 둘 다, 쿨다운 중에도 긴급은 통과."""
    ev = [{"kind": "확인 필요", "id": "A", "key": "A|n"}, {"kind": "긴급", "id": "A", "key": "A|g1"}]
    new, sent = W.dedupe(ev, {}, NOW)
    assert [e["kind"] for e in new] == ["확인 필요", "긴급"]
    new2, _ = W.dedupe([{"kind": "예외", "id": "A", "key": "A|e"}, {"kind": "긴급", "id": "A", "key": "A|g2"}], sent, NOW + 600)
    assert [e["kind"] for e in new2] == ["긴급"]


def test_same_event_is_reported_once():
    ev = [{"kind": "마감 초과", "id": "B", "key": "B|over|2026-11-28"}]
    _, sent = W.dedupe(ev, {}, NOW)
    assert W.dedupe(ev, sent, NOW + 3 * 3600)[0] == []


def test_limit_allows_observed_delay():
    """2026-11-29 실측: 예약이 4.5시간 늦게 돌았다 — 3시간 주기도 9시간까지 기다린다."""
    assert W.limit_hours(3) == 9 and W.limit_hours(24) == 48 and W.limit_hours(168) == 336
