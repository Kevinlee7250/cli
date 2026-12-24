"""2026-12-04 blog1 게시 0건 재발 방지 (AIOPS-162)

① json_repair가 list를 돌려주면 시리즈 편 하나가 통째로 버려졌습니다.
② 팩트체크가 어절 중간까지만 인용해 '있었어요였습니다' 같은 문장을 만들었습니다.
"""
import json

import pytest

import content_generator as cg

POST = {"title": "제목", "content": "<p>본문입니다.</p>"}


def test_trailing_braces_after_object_still_yields_post():
    pytest.importorskip("json_repair")
    raw = json.dumps(POST, ensure_ascii=False) + " 설명 {참고}"
    assert cg._parse_response(raw) == POST


def test_longest_complete_post_is_picked():
    short = {"title": "a", "content": "짧음"}
    long = {"title": "b", "content": "훨씬 더 긴 본문"}
    assert cg._pick_dict_from_list([short, long, ["x"], "y"]) == long


def test_list_without_usable_object_is_rejected():
    assert cg._pick_dict_from_list([{"title": "제목만"}, ["x"], "y"]) is None


def test_fact_check_shape_is_picked():
    fc = {"issues": [], "verdict": "pass"}
    assert cg._pick_dict_from_list(["x", fc]) == fc


def test_reparse_once_calls_model_exactly_once(monkeypatch):
    calls = []

    def fake(system, prompt, provider):
        calls.append(prompt)
        return json.dumps(POST, ensure_ascii=False)

    monkeypatch.setattr(cg, "_ai_generate", fake)
    assert cg._reparse_once("s", "p", "claude") == POST
    assert calls == ["p"]


def _run_fact_check(monkeypatch, html, quote, fix):
    monkeypatch.delenv("FACT_CHECK", raising=False)
    monkeypatch.setattr(cg, "_match_experience", lambda *a, **k: None)
    monkeypatch.setattr(cg.anthropic, "Anthropic", lambda **k: object())
    answer = {"issues": [{"quote": quote, "problem": "근거 없음", "fix": fix}], "verdict": "warn"}
    monkeypatch.setattr(cg, "claude_generate",
                        lambda *a, **k: json.dumps(answer, ensure_ascii=False))
    filler = "<p>" + "배경 설명 문장이에요. " * 40 + "</p>"
    post = {"content": filler + html}
    cg._fact_check_content(post, "키워드")
    return post


def test_replacement_that_breaks_a_sentence_goes_to_whole_sentence(monkeypatch):
    """어절 중간 인용 + 완결 문장 fix — 구절 자리 치환은 '있었어요였습니다'를 만듭니다.

    2026-12-04에는 건너뛰기만 했고, 그 주장이 남아 글이 검토 대기로 빠졌습니다
    (12/21~23 blog1·2·3). 2026-12-24부터는 문장 하나를 통째로 바꿉니다.
    """
    html = "<p>반응이 압도적이었습니다.</p>"
    post = _run_fact_check(monkeypatch, html, "반응이 압도적", "후기가 있었어요")
    assert "있었어요였습니다" not in post["content"]
    assert "<p>후기가 있었어요.</p>" in post["content"]
    assert post["fact_check"]["broken_fixes"] == 0
    assert post["fact_check"]["fixes_applied"] == 1


def test_clean_replacement_is_still_applied(monkeypatch):
    post = _run_fact_check(
        monkeypatch, "<p>반응이 압도적이었습니다.</p>",
        "반응이 압도적이었습니다", "반응이 있었어요")
    assert "<p>반응이 있었어요.</p>" in post["content"]
    assert post["fact_check"]["broken_fixes"] == 0


def test_noun_phrase_replacement_is_not_blocked(monkeypatch):
    post = _run_fact_check(
        monkeypatch, "<p>화제성 지표 1위라고 해요.</p>", "화제성 지표 1위", "화제성 지표 상위")
    assert "화제성 지표 상위라고" in post["content"]
    assert post["fact_check"]["broken_fixes"] == 0


def test_series_and_single_paths_both_hold_broken_fixes():
    """blog1은 시리즈 경로를 씁니다 — 두 발행 경로 모두 보류 조건을 읽어야 합니다."""
    import inspect

    import main

    for func in (main.run_once, main.run_series):
        assert "broken_fixes" in inspect.getsource(func), func.__name__
