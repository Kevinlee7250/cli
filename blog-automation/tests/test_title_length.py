"""제목 길이 기준이 생성·최종 편집·검색 최적화에서 같은지 확인합니다."""

import json
import re
from pathlib import Path

import pytest

import content_generator
import final_editor
import gsc_optimizer
from title_policy import TITLE_MAX_CHARS, title_length

LIMIT = f"{TITLE_MAX_CHARS}자 이내"
SHORT = "제주 3박4일 40만원 코스"
FIT = "제주 3박4일 비용 정리"
LONG = "제주 3박4일 여행 코스와 비용 총정리, 렌터카 포함 안내"
LONGER = LONG + "와 숙소 추천까지 한눈에"


def _polish(monkeypatch, old, new):
    seen = []

    def fake(_client, **kw):
        seen.append(kw["messages"][0]["content"])
        return json.dumps({"seo_title": new, "meta_description": "새 메타"}, ensure_ascii=False)

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setattr(final_editor, "claude_generate", fake)
    out = final_editor.polish_post(
        {"title": old, "content": "<h2>가</h2><p>나</p>", "keyword": "제주"})
    assert out["meta_description"] == "새 메타"
    return out["title"], seen[0]


@pytest.mark.parametrize("old,new,expected", [
    (SHORT, LONG, SHORT),
    (SHORT, FIT, FIT),
    (LONGER, LONG, LONG),
    (LONG, LONGER, LONG),
    (SHORT, "가" * TITLE_MAX_CHARS, "가" * TITLE_MAX_CHARS),
    (SHORT, "가" * (TITLE_MAX_CHARS + 1), SHORT),
    ("[2편] " + SHORT, "[2편] " + "가" * TITLE_MAX_CHARS, "[2편] " + "가" * TITLE_MAX_CHARS),
])
def test_final_editor_title(monkeypatch, old, new, expected):
    assert TITLE_MAX_CHARS < title_length(LONG) < title_length(LONGER)
    title, prompt = _polish(monkeypatch, old, new)
    assert title == expected
    assert LIMIT in prompt and "30~45자" not in prompt


@pytest.mark.parametrize("blog_id", ["blog1", "blog2", "blog3"])
def test_generation_prompt(blog_id):
    blog = {"id": blog_id, "name": blog_id, "language": "ko"}
    assert LIMIT in content_generator._build_prompt("ETF 투자 방법", "N/A", blog)


def test_search_optimizer_prompt():
    seen = []

    class Messages:
        def create(self, **kw):
            seen.append(kw["messages"][0]["content"])
            raise RuntimeError("stop")

    client = type("C", (), {"messages": Messages()})()
    gsc_optimizer.generate_improved_titles(client, SHORT, "제주", 100, 5.0)
    assert LIMIT in seen[0] and "50자" not in seen[0]


def test_series_planner_uses_same_limit():
    src = (Path(__file__).parent.parent / "series_planner.py").read_text(encoding="utf-8")
    limits = set(re.findall(r"(?:제목: 간결 \+ 임팩트 — |\[1편\] \.\.\. \()(\d+)자 이내", src))
    assert limits == {str(TITLE_MAX_CHARS)}
