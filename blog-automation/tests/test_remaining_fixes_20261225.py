"""2026-12-25 남은 보류 원인 3건 회귀 테스트.

1) '예약'의 '약' 때문에 여행 글이 건강 글로 분류돼 의료 면책 문구가 들어감
2) 독자에게 권하는 면책 문장('…바랍니다')을 편집 지시문으로 오판해 팩트체크 수정을 건너뜀
3) 후보 고갈 보충의 Claude 키워드 호출이 max_tokens 1200이라 생각 토큰에 다 쓰여 0개가 됨
"""
import os
import sys
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


def test_yak_inside_reservation_is_not_health():
    from content_generator import _kw_hit, _HEALTH_KW, _assess_risk_level, _detect_theme, _THEMES
    kw = "일본 프리미엄 여행 상품 비교 예약 늘어난 이유"
    assert _kw_hit(kw, _HEALTH_KW) is False
    assert _assess_risk_level(kw) == "low"
    assert _detect_theme(kw, "") != _THEMES["health"]


def test_real_medicine_still_health():
    from content_generator import _kw_hit, _HEALTH_KW
    assert _kw_hit("감기약 고르는 법", _HEALTH_KW)
    assert _kw_hit("약 복용 시간 정리", _HEALTH_KW)


def test_travel_prompt_gets_general_disclaimer():
    from content_generator import _build_blog1_prompt
    prompt = _build_blog1_prompt("일본 프리미엄 여행 상품 비교 예약 늘어난 이유", "")
    assert "진단이나 치료를 대신하지 않습니다" not in prompt


def _fact_check_with(monkeypatch, issue: dict, html: str):
    import json
    import content_generator as cg
    monkeypatch.delenv("FACT_CHECK", raising=False)
    monkeypatch.setattr(cg, "_match_experience", lambda *a, **k: None)
    monkeypatch.setattr(cg.anthropic, "Anthropic", lambda **k: object())
    answer = {"issues": [issue], "verdict": "warn"}
    monkeypatch.setattr(cg, "claude_generate",
                        lambda *a, **k: json.dumps(answer, ensure_ascii=False))
    filler = "<p>" + "배경 설명 문장이에요. " * 40 + "</p>"
    post = {"title": "t", "content": filler + html}
    cg._fact_check_content(post, "키워드")
    return post


def test_reader_directed_disclaimer_fix_is_applied(monkeypatch):
    quote = "이 글은 일반적인 정보 공유 목적이며, 진단이나 치료를 대신하지 않습니다."
    fix = "이 글은 일반적인 정보 공유 목적이며, 실제 예약 전에는 각 여행사의 최신 공지를 확인하시기 바랍니다."
    html = f"<p>여행 상품 비교입니다.</p><p>{quote}</p>"
    post = _fact_check_with(monkeypatch, {"quote": quote, "fix": fix, "problem": "주제와 맞지 않는 면책 문구"}, html)
    assert fix in post["content"]
    assert post["fact_check"]["fixes_applied"] == 1


def test_edit_instruction_fix_is_still_skipped(monkeypatch):
    quote = "53개 국제선을 운항합니다."
    html = f"<p>{quote}</p>"
    post = _fact_check_with(monkeypatch, {"quote": quote, "fix": "출처가 없으니 해당 수치를 삭제하세요.", "problem": "근거 없음"}, html)
    assert "삭제하세요" not in post["content"]
    assert post["fact_check"]["fixes_applied"] == 0


def test_refill_keywords_use_enough_tokens_and_log_failures(caplog):
    import keyword_collector as kc
    msg = MagicMock()
    msg.content = [MagicMock(type="thinking", text=""), MagicMock(type="text", text='["겨울 온천 여행 비용 비교"]')]
    msg.stop_reason = "end_turn"
    with patch("config.ANTHROPIC_API_KEY", "sk-ant-test"), patch("anthropic.Anthropic") as A:
        A.return_value.messages.create.return_value = msg
        out = kc._claude_ai_keywords("ko", 6)
        assert A.return_value.messages.create.call_args.kwargs["max_tokens"] >= 4000
    assert out == ["겨울 온천 여행 비용 비교"]

    empty = MagicMock()
    empty.content = [MagicMock(type="thinking", text="")]
    empty.stop_reason = "max_tokens"
    with patch("config.ANTHROPIC_API_KEY", "sk-ant-test"), patch("anthropic.Anthropic") as A:
        A.return_value.messages.create.return_value = empty
        with caplog.at_level("WARNING"):
            assert kc._claude_ai_keywords("ko", 6) == []
    assert "max_tokens" in caplog.text
