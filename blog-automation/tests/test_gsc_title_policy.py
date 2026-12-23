"""클릭률 개선 제목이 제목 정책을 지키는지 확인합니다.

gsc_optimizer가 고른 제목은 발행된 글에 바로 적용되므로, 생성 단계가 막는
표현이 이 경로로 되돌아오면 안 됩니다.
"""

import json
from datetime import datetime
from types import SimpleNamespace

import pytest

import gsc_optimizer
from title_policy import TITLE_MAX_CHARS, check_title

GOOD = "제주 렌터카 비용 비교 3가지"


def _run(monkeypatch, titles):
    seen = []

    def create(**kw):
        seen.append(kw["messages"][0]["content"])
        return None

    monkeypatch.setattr(gsc_optimizer, "claude_text",
                        lambda _msg: json.dumps(titles, ensure_ascii=False))
    client = SimpleNamespace(messages=SimpleNamespace(create=create))
    out = gsc_optimizer.generate_improved_titles(client, "제주 렌터카", "제주 렌터카", 100, 5.0)
    return out, seen[0]


@pytest.mark.parametrize("bad", [
    "직장인이 실제 해봤어요 제주 렌터카",
    "제주 렌터카 솔직 후기",
    "충격! 제주 렌터카 가격",
    "가" * (TITLE_MAX_CHARS + 1),
])
def test_bad_title_is_not_applied(monkeypatch, bad):
    out, _ = _run(monkeypatch, [bad, GOOD])
    assert out == [GOOD]


def test_no_usable_title_returns_empty(monkeypatch):
    """전부 걸리면 빈 목록 — 호출부는 기존 제목을 유지합니다."""
    out, _ = _run(monkeypatch, ["제주 렌터카 솔직 후기"])
    assert out == []


def test_prompt_examples_follow_policy(monkeypatch):
    _, prompt = _run(monkeypatch, [GOOD])
    examples = next(l for l in prompt.splitlines() if "핵심" in l and "예:" in l)
    assert check_title(examples) == []
    assert f"{datetime.now().year}년 기준" in examples
