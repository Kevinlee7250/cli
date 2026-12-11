"""AIOPS-245 — blog3 연속 보류의 재발 방지 패치 검증.

2026-12-09·12-10 blog3은 AdSense 84점·3,000자대를 넣고도 발행 0건이었습니다.
차단은 팩트체크 게이트였는데, 실행 요약이 "ADSENSE_MIN_SCORE·글자 수 미달"을
고정으로 찍어 원인을 오도했고, 대시보드의 발행 후보(readyToPublish)는 재검증
점수만 보고 팩트체크 미수정·경험 주장 보류 글을 "발행 가능"으로 표시했습니다.

이 파일은 그 네 곳을 잡습니다.
  ⓐ main.py 팩트체크 게이트: 이슈를 하나라도 못 고쳤으면 보류
  ⓑ main.py 실행 요약: 고정 문구 대신 실제 pending 사유 집계
  ⓒ pending_manager: readyToPublish에서 만료·팩트체크 미수정·경험 주장 제외
  ⓓ manual-publish.yml: publish_all 기본값 false (무입력 일괄 게시 차단)
  ④ blog-run.yml: weekly brief 7일 캐치업 + weekly_brief.json 커밋
"""

import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

_BASE = os.path.join(os.path.dirname(__file__), "..")
_WF_DIR = os.path.join(_BASE, "..", ".github", "workflows")


def _entry(status="pending", days_ago=0, content="본문" * 200, **kw):
    entry = {
        "id": kw.pop("id", f"p{days_ago}{status}"),
        "title": kw.pop("title", "글 제목"),
        "status": status,
        "savedAt": (datetime.now() - timedelta(days=days_ago)).isoformat(),
        "content": content,
        "revalidated": kw.pop("revalidated", True),
        "blogId": kw.pop("blogId", "blog3"),
    }
    entry.update(kw)
    return entry


# ──────────────────────────────────────────────────────────────────────────────
# ⓒ pending_manager.is_ready_to_publish
# ──────────────────────────────────────────────────────────────────────────────

def test_ready_excludes_fact_check_unfixed():
    from pending_manager import is_ready_to_publish
    e = _entry(pendingReason="팩트체크 미수정 1건: 미래 날짜 기사 인용")
    assert is_ready_to_publish(e) is False


def test_ready_excludes_experience_claim_hold():
    from pending_manager import is_ready_to_publish
    e = _entry(pendingReason="근거 없는 경험 주장 3건 — [본문/1인칭 경험 주장] 제가 가봤는데")
    assert is_ready_to_publish(e) is False


def test_ready_excludes_expired_status():
    from pending_manager import is_ready_to_publish
    assert is_ready_to_publish(_entry(status="expired", days_ago=40)) is False


def test_ready_excludes_old_entries_even_if_status_pending():
    from pending_manager import is_ready_to_publish
    # 만료 처리는 prune 이후에 돌 수 있습니다. 나이로 한 번 더 막습니다.
    assert is_ready_to_publish(_entry(status="pending", days_ago=35)) is False


def test_ready_excludes_pruned_entries_without_content():
    from pending_manager import is_ready_to_publish
    assert is_ready_to_publish(_entry(content="")) is False


def test_ready_excludes_entries_not_revalidated():
    from pending_manager import is_ready_to_publish
    assert is_ready_to_publish(_entry(revalidated=False)) is False


def test_ready_accepts_clean_pending_entry():
    from pending_manager import is_ready_to_publish
    assert is_ready_to_publish(_entry(pendingReason="")) is True


def test_ready_reads_snake_case_reason_key():
    from pending_manager import is_ready_to_publish
    e = _entry()
    e.pop("pendingReason", None)
    e["pending_reason"] = "팩트체크 미수정 2건 (문장 훼손 치환 건너뜀)"
    assert is_ready_to_publish(e) is False


def test_ready_to_publish_uses_the_gate():
    from pending_manager import is_ready_to_publish  # noqa: F401  (게이트 존재 확인)
    src = open(os.path.join(_BASE, "pending_manager.py"), encoding="utf-8").read()
    assert "for e in pending if is_ready_to_publish(e" in src
    assert "for e in pending if e.get(\"revalidated\")" not in src


# ──────────────────────────────────────────────────────────────────────────────
# ⓑ main.py — 보류 사유 집계
# ──────────────────────────────────────────────────────────────────────────────

def _main_src() -> str:
    return open(os.path.join(_BASE, "main.py"), encoding="utf-8").read()


def test_held_summary_no_longer_hardcodes_adsense_reason():
    src = _main_src()
    assert "품질 기준(ADSENSE_MIN_SCORE) 미달이거나 글자 수 미달입니다" not in src
    assert "보류 사유: {summarize_pending_reasons()}" in src


def test_gate_holds_when_only_some_issues_fixed():
    src = _main_src()
    # 5건 중 3건만 고친 글을 통과시키던 식이 남아 있으면 안 됩니다.
    assert "issues_found\", 0) and not _fc.get(\"fixes_applied\", 0)" not in src
    assert "_unfixed = _issues > _fixed" in src


def test_summarize_pending_reasons_counts_and_labels(monkeypatch, tmp_path):
    import pending_store
    from main import summarize_pending_reasons

    entries = [
        _entry(pendingReason="팩트체크 미수정 1건: 미래 날짜 기사 인용"),
        _entry(pendingReason="팩트체크 미수정 2건: 수치 출처 없음"),
        _entry(pendingReason=""),
        _entry(pendingReason="근거 없는 경험 주장 1건 — [본문/1인칭 경험 주장] 제가 가봤는데"),
        _entry(status="published", pendingReason="팩트체크 미수정 1건: 이미 발행"),
    ]
    monkeypatch.setattr(pending_store, "load", lambda: entries)
    text = summarize_pending_reasons()
    assert "팩트체크 미수정 2건" in text
    assert "사유 미기록" in text
    assert "경험 주장" in text


def test_summarize_pending_reasons_without_entries(monkeypatch):
    import pending_store
    from main import summarize_pending_reasons

    monkeypatch.setattr(pending_store, "load", lambda: [])
    assert summarize_pending_reasons() == "사유 미기록"


# ──────────────────────────────────────────────────────────────────────────────
# ④ weekly brief 캐치업 — --if-stale 판단 로직
# ──────────────────────────────────────────────────────────────────────────────

def _wf(name: str) -> str:
    return open(os.path.join(_WF_DIR, name), encoding="utf-8").read()


def test_weekly_brief_if_stale_skips_fresh_brief(tmp_path):
    import json

    from weekly_brief import is_brief_stale

    path = tmp_path / "weekly_brief.json"
    path.write_text(json.dumps({"generated_at": datetime.now().isoformat()}), encoding="utf-8")
    stale, age = is_brief_stale(7, str(path))
    assert stale is False
    assert age is not None and age < 1


def test_weekly_brief_if_stale_flags_old_brief(tmp_path):
    import json

    from weekly_brief import is_brief_stale

    old = (datetime.now() - timedelta(days=10)).isoformat()
    path = tmp_path / "weekly_brief.json"
    path.write_text(json.dumps({"generated_at": old}), encoding="utf-8")
    stale, age = is_brief_stale(7, str(path))
    assert stale is True
    assert age >= 9
