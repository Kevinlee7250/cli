"""팩트체크 치환을 문장 단위로 적용 (2026-12-24, blog1·2·3 검토 대기 반복).

실제 사건 (blog-run 로그):
- 12/21 blog2 '겨울 골프장' — 치환 2건이 '문장을 훼손'으로 건너뛰어져 검토 대기.
- 12/22 blog1 '춘천 닭갈비' — 3건 건너뜀('문장을 훼손' 1, '중복 문구' 2) → 검토 대기.
- 12/23 blog2 'CES 2027' — CES 시작 요일 문장 1건 건너뜀 → 검토 대기.
- 12/23 blog3 '나스닥 2026' — '중복 문구' 1건 건너뜀 → 검토 대기.
팩트체커가 문장 일부(20자 이내)만 인용하고 fix는 완결 문장으로 줘서,
구절 자리 치환이 어절을 깨거나 문구를 겹치게 만들었습니다.

실행: cd blog-automation && python -m pytest tests/test_factcheck_sentence_fallback_20261224.py -v
"""
import json

import content_generator as cg


def _run(monkeypatch, html, issues):
    monkeypatch.delenv("FACT_CHECK", raising=False)
    monkeypatch.setattr(cg, "_match_experience", lambda *a, **k: None)
    monkeypatch.setattr(cg.anthropic, "Anthropic", lambda **k: object())
    answer = {"issues": issues, "verdict": "warn"}
    monkeypatch.setattr(cg, "claude_generate",
                        lambda *a, **k: json.dumps(answer, ensure_ascii=False))
    filler = "<p>" + "배경 설명 문장이에요. " * 40 + "</p>"
    post = {"content": filler + html}
    cg._fact_check_content(post, "키워드")
    return post


def test_ces_weekday_fragment_is_fixed_by_whole_sentence(monkeypatch):
    """12/23 CES 2027 — 요일 오류 문장의 일부만 인용, fix는 완결 문장."""
    html = "<p>CES는 해마다 1월에 열려요. CES 2027은 1월 5일 화요일에 시작했습니다. 일정은 공식 사이트에서 볼 수 있어요.</p>"
    post = _run(monkeypatch, html, [{
        "quote": "1월 5일 화요일에 시작",
        "problem": "자료팩 일정과 다름",
        "fix": "CES 2027은 1월 6일(수)부터 9일(토)까지 열려요",
    }])
    assert "화요일" not in post["content"]
    assert "CES 2027은 1월 6일(수)부터 9일(토)까지 열려요." in post["content"]
    assert "일정은 공식 사이트에서 볼 수 있어요." in post["content"]  # 앞뒤 문장은 그대로
    fc = post["fact_check"]
    assert fc["fixes_applied"] == 1 and fc["broken_fixes"] == 0


def test_duplicate_phrase_case_falls_back_to_sentence(monkeypatch):
    """12/23 나스닥 — fix에 주변 문맥이 들어 있어 구절 자리 치환이 문구를 겹치게 만듦."""
    html = "<p>엔비디아는 AI 매출 비중이 80%를 넘을 것이라는 전망이 제시됐습니다. 다음 문장이에요.</p>"
    post = _run(monkeypatch, html, [{
        "quote": "AI 매출 비중이 80%를 넘을",
        "problem": "자료팩에 없는 수치",
        "fix": "엔비디아는 AI 매출의 상당 부분을 차지할 것이라는 전망이 제시됐습니다",
    }])
    assert "80%" not in post["content"]
    assert post["content"].count("전망이 제시됐습니다") == 1
    assert post["fact_check"]["fixes_applied"] == 1


def test_empty_fix_deletes_the_unsupported_sentence(monkeypatch):
    html = "<p>겨울 라운딩은 준비물이 중요해요. 2026년 12월 3일 기사에 따르면 이용객이 37% 늘었습니다. 장갑을 챙기세요.</p>"
    post = _run(monkeypatch, html, [{
        "quote": "2026년 12월 3일 기사에 따르면 이용객이 37% 늘었습니다.",
        "problem": "존재를 확인할 수 없는 기사 날짜",
        "fix": "",
    }])
    assert "37%" not in post["content"]
    assert "<p>겨울 라운딩은 준비물이 중요해요. 장갑을 챙기세요.</p>" in post["content"]
    assert post["fact_check"]["fixes_applied"] == 1


def test_sentence_that_is_a_whole_list_item_is_not_deleted(monkeypatch):
    """빈 <li>가 남지 않게, 요소 안 유일한 문장은 지우지 않고 보류로 남깁니다."""
    html = "<ul><li>2026년 12월 3일 기사에 따르면 이용객이 37% 늘었습니다.</li></ul>"
    post = _run(monkeypatch, html, [{
        "quote": "2026년 12월 3일 기사에 따르면",
        "problem": "확인 불가",
        "fix": "",
    }])
    assert html in post["content"]
    assert post["fact_check"]["fixes_applied"] == 0


def test_decimal_point_is_not_a_sentence_end():
    h = "<p>금리는 3.5% 수준이에요. 연 2.75%로 내렸다는 기사가 있어요. 끝.</p>"
    q = "2.75%로 내렸다는"
    pos = h.find(q)
    s, e = cg._sentence_span(h, pos, pos + len(q))
    assert h[s:e] == "연 2.75%로 내렸다는 기사가 있어요."
