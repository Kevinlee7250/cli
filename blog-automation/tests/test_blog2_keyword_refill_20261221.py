"""blog2 게시 0건·검토 대기 반복 재발 방지 (2026-12-21, AIOPS-427 후속).

실제 사건:
- 12/17·12/18(22:49)·12/19(22:50)·12/20·12/20(22:37) blog2 다섯 회차가
  '최종 선정 키워드 0개'로 끝났습니다. 후보 15개 남짓이 전부 최근 글과
  비슷하거나 이미 쓴 것이었고, Claude 키워드 생성은 필터 전 후보가 적을
  때만 불려서 필터 후 0개가 된 경우엔 한 번도 돌지 않았습니다.
- 12/19 '서울 근교 드라이브 코스 직접 가본 솔직 평가', 12/21 '한 해 마무리
  여행지 솔직 비교'처럼 경험 주장형 키워드가 선정돼, 글을 다 쓴 뒤에야
  제목 정책·팩트체크에 걸려 검토 대기로 빠졌습니다.
- 12/21 '새해맞이 명소' 글이 2027년 1월 1일 요일을 틀려 검토 대기로 빠졌습니다
  (글쓰기 프롬프트에 요일 정보가 없었음).
- 12/16·12/18·12/21 주장-출처 대조 응답 JSON의 쉼표 하나 때문에 대조가 통째로
  버려지고, 사실이 대조 없이 '6/6개 통과'로 찍혔습니다.

실행: cd blog-automation && python -m pytest tests/test_blog2_keyword_refill_20261221.py -v
"""

import os
import sys
from datetime import datetime
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


# ── 경험 주장형 키워드는 선정 단계에서 뺀다 ─────────────────────────────────

def test_experience_keywords_from_real_runs_are_detected():
    """2026-12-19·21 실제로 선정됐던 경험 주장형 키워드."""
    from keyword_collector import _is_experience_keyword
    assert _is_experience_keyword("서울 근교 드라이브 코스 직접 가본 솔직 평가")
    assert _is_experience_keyword("한 해 마무리 여행지 솔직 비교")
    assert _is_experience_keyword("연말 결산 재테크 방법 직접 해봤다")
    # 조사형 키워드는 그대로 둔다
    assert not _is_experience_keyword("새해맞이 명소 저렴하게 다녀오기")
    assert not _is_experience_keyword("2027 새해 해돋이 명소 교통편 정리")


def _isolate_collector(monkeypatch, kc, *, season, fresh):
    monkeypatch.setattr(kc, "_naver_realtime_news", lambda *a, **k: [])
    monkeypatch.setattr(kc, "_google_trends_rss", lambda *a, **k: [])
    monkeypatch.setattr(kc, "_load_scheduled_keywords", lambda *a, **k: list(season))
    monkeypatch.setattr(kc, "_mark_scheduled_keywords_consumed", lambda kws: None)
    monkeypatch.setattr(kc, "_load_used_keywords", lambda path: {})
    # 고정 폴백 1개를 '최근 사용 + 이미 공개 중'으로 만들어 후보 고갈 상황을 재현
    published = ["부산 1박2일 혼자 여행 현실 비용 공개"]
    monkeypatch.setattr(kc, "_FALLBACK_KEYWORDS_TRAVEL_SPORTS", list(published))
    monkeypatch.setattr(kc, "_get_active_used_set", lambda data: set(published))
    monkeypatch.setattr(kc, "_load_recent_post_corpus", lambda blog_id="": [])
    monkeypatch.setattr(kc, "_load_other_blogs_recent_keywords", lambda blog_id, days=2: [])
    monkeypatch.setattr(kc, "_load_live_post_corpus", lambda blog_id="": list(published))
    monkeypatch.setattr(kc, "_save_used_keywords", lambda used_data, file_path=None: None)
    calls = []

    def _fake_claude(language="ko", count=10, topics=None, avoid=None):
        # 필터 전 2순위 호출(avoid 없음)은 비워 두고, 고갈 보충 호출만 기록합니다
        if avoid is None:
            return []
        calls.append({"count": count, "avoid": avoid})
        return list(fresh)

    monkeypatch.setattr(kc, "_claude_ai_keywords", _fake_claude)
    return calls


def test_exhausted_candidates_are_refilled_without_experience_keywords(monkeypatch):
    import keyword_collector as kc
    calls = _isolate_collector(
        monkeypatch, kc,
        season=["한 해 마무리 여행지 솔직 비교", "서울 근교 드라이브 코스 직접 가본 솔직 평가"],
        fresh=[
            "강원도 겨울 캠핑 직접 해봤다",          # 경험 주장 → 제외
            "2027 새해 해돋이 명소 교통편 정리",
            "겨울 국내 온천 지역별 입장료 비교",
        ],
    )
    cfg = {"id": "blog2", "topics": ["국내여행", "해외여행", "스포츠", "드라마", "영화", "연예", "K-POP"]}
    result = kc.get_trending_keywords(country="KR", language="ko", count=2, blog_config=cfg)

    assert calls, "후보가 바닥나면 Claude 키워드 보충이 불려야 함"
    assert result == ["2027 새해 해돋이 명소 교통편 정리", "겨울 국내 온천 지역별 입장료 비교"]
    assert not any(kc._is_experience_keyword(k) for k in result)


def test_refill_can_be_switched_off(monkeypatch):
    import keyword_collector as kc
    calls = _isolate_collector(monkeypatch, kc, season=[], fresh=["2027 새해 해돋이 명소 교통편 정리"])
    monkeypatch.setattr(kc, "_REFILL_ON_EXHAUST", False)
    cfg = {"id": "blog2", "topics": ["국내여행", "스포츠", "드라마"]}
    kc.get_trending_keywords(country="KR", language="ko", count=2, blog_config=cfg)
    assert calls == []


# ── 글쓰기 프롬프트에 요일표 ────────────────────────────────────────────────

def test_date_context_has_weekdays_and_new_year():
    """2026-12-21: 2027년 1월 1일 요일을 틀려 검토 대기로 빠졌다."""
    from content_generator import _date_context_ko
    line = _date_context_ko(datetime(2026, 12, 21, 10, 0))
    assert "2026년 12월 21일 (월요일" in line
    assert "2027년 1월 1일(금요일)" in line
    assert "12/31(목)" in line


# ── 주장-출처 대조: 깨진 JSON 복구 + 미대조 표기 ────────────────────────────

def test_verify_claims_repairs_missing_comma(monkeypatch):
    """2026-12-21: "Expecting ',' delimiter" 로 대조 전체가 버려졌다."""
    import anthropic
    import config
    import source_validator as sv

    broken = (
        '{"results": [\n'
        '  {"index": 0, "supported": true, "conflicts_with": []}\n'
        '  {"index": 1, "supported": false, "conflicts_with": []}\n'
        ']}'
    )
    reply = SimpleNamespace(content=[SimpleNamespace(type="text", text=broken)])

    class _FakeClient:
        def __init__(self, *a, **k):
            self.messages = SimpleNamespace(create=lambda **kw: reply)

    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "sk-test-not-real")
    monkeypatch.setattr(anthropic, "Anthropic", _FakeClient)
    facts = [
        {"claim": "a", "source_url": "https://moef.go.kr/1"},
        {"claim": "b", "source_url": "https://moef.go.kr/2"},
    ]
    pages = {f["source_url"]: {"text": "본문"} for f in facts}
    results = sv._verify_claims_with_claude(facts, pages)
    assert {r["index"]: r["supported"] for r in results} == {0: True, 1: False}
