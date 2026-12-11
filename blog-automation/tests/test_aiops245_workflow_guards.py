"""AIOPS-245 ④~⑥ — 워크플로·감시 설정 가드.

이 파일은 `.github/workflows` 를 고치는 묶음과 함께 적용합니다. Pickle의 GitHub
앱에 workflows 쓰기 권한이 없어(AIOPS-67) 코드 PR과 분리해, 오너가 GitHub 웹에서
적용하는 쪽에 붙입니다. 코드 쪽 검증은 tests/test_aiops245_hold_gate.py 에 있습니다.
"""

from datetime import datetime, timedelta, timezone
import os

_WF_DIR = os.path.join(os.path.dirname(__file__), "..", "..", ".github", "workflows")


def _wf(name: str) -> str:
    return open(os.path.join(_WF_DIR, name), encoding="utf-8").read()


# ──────────────────────────────────────────────────────────────────────────────
# ④ blog-run — weekly brief 7일 캐치업
# ──────────────────────────────────────────────────────────────────────────────

def test_blog_run_has_weekly_catchup_step():
    src = _wf("blog-run.yml")
    assert "python weekly_brief.py --if-stale 7" in src
    assert "주간 브리프 캐치업 (blog1)" in src


def test_blog_run_commits_weekly_brief_in_blog1_job():
    src = _wf("blog-run.yml")
    blog1 = src.split("publish-blog2:")[0]
    assert "docs/data/weekly_brief.json" in blog1


# ──────────────────────────────────────────────────────────────────────────────
# ⑤ weekly-brief cron — 정각 혼잡 회피
# ──────────────────────────────────────────────────────────────────────────────

def test_weekly_brief_cron_moved_off_the_hour():
    src = _wf("weekly-brief.yml")
    assert "cron: '37 0 * * 1'" in src
    assert "cron: '0 0 * * 1'" not in src


def test_schedule_config_matches_new_weekly_brief_cron():
    import json
    cfg = json.load(open(os.path.join(_WF_DIR, "..", "..", "docs", "data",
                                      "schedule_config.json"), encoding="utf-8"))
    entry = next(s for s in cfg["schedules"] if s.get("id") == "weekly-brief")
    assert entry["cron_utc"] == "37 0 * * 1"


# ──────────────────────────────────────────────────────────────────────────────
# ⓓ manual-publish — 무입력 일괄 게시 차단
# ──────────────────────────────────────────────────────────────────────────────

def test_manual_publish_defaults_to_not_publishing_everything():
    src = _wf("manual-publish.yml")
    block = src.split("publish_all:", 1)[1].split("permissions:", 1)[0]
    assert "default: 'false'" in block
    assert "default: 'true'" not in block


def test_manual_publish_still_allows_explicit_publish_all():
    src = _wf("manual-publish.yml")
    assert 'PUBLISH_ALL" != "true"' in src


# ──────────────────────────────────────────────────────────────────────────────
# ⑥ ops-watch — 주간 브리프 정체 자동 복구
# ──────────────────────────────────────────────────────────────────────────────

def test_ops_watch_runs_brief_watch_with_actions_permission():
    src = _wf("ops-watch.yml")
    assert "python weekly_brief_watch.py" in src
    assert "actions: write" in src
    assert "docs/data/weekly_brief_watch.json" in src


# ──────────────────────────────────────────────────────────────────────────────
# ⑥ weekly_brief_watch — 정체 판단·회차당 1회 재실행
# ──────────────────────────────────────────────────────────────────────────────

def _write_brief(path, generated_at):
    import json
    path.write_text(json.dumps({"generated_at": generated_at}), encoding="utf-8")


def test_brief_watch_leaves_fresh_brief_alone(tmp_path):
    from weekly_brief_watch import check

    brief = tmp_path / "weekly_brief.json"
    watch = tmp_path / "watch.json"
    _write_brief(brief, datetime.now(timezone.utc).isoformat())
    calls = []

    rec = check(brief_path=str(brief), watch_path=str(watch),
                dispatch=lambda: calls.append(1) or (True, ""))
    assert rec["stale"] is False
    assert rec["dispatched"] is False
    assert calls == []
    assert watch.exists()


def test_brief_watch_redispatches_once_when_stale(tmp_path):
    from weekly_brief_watch import check

    brief = tmp_path / "weekly_brief.json"
    watch = tmp_path / "watch.json"
    _write_brief(brief, (datetime.now(timezone.utc) - timedelta(hours=244)).isoformat())
    calls = []

    rec = check(brief_path=str(brief), watch_path=str(watch),
                dispatch=lambda: calls.append(1) or (True, "재실행 요청 완료"))
    assert rec["stale"] is True
    assert rec["dispatched"] is True
    assert rec["dispatch_ok"] is True
    assert len(calls) == 1          # 회차당 한 번
    assert rec["age_hours"] >= 240


def test_brief_watch_keeps_warning_when_dispatch_fails(tmp_path):
    from weekly_brief_watch import check

    brief = tmp_path / "weekly_brief.json"
    watch = tmp_path / "watch.json"
    _write_brief(brief, (datetime.now(timezone.utc) - timedelta(hours=200)).isoformat())

    rec = check(brief_path=str(brief), watch_path=str(watch),
                dispatch=lambda: (False, "gh 없음"))
    assert rec["stale"] is True
    assert rec["dispatch_ok"] is False


def test_brief_watch_treats_missing_brief_as_stale(tmp_path):
    from weekly_brief_watch import check

    rec = check(brief_path=str(tmp_path / "none.json"),
                watch_path=str(tmp_path / "watch.json"), dry_run=True)
    assert rec["stale"] is True
    assert rec["age_hours"] is None
    assert rec["dispatched"] is False        # dry-run에서는 걸지 않습니다


def test_brief_watch_dry_run_does_not_dispatch(tmp_path):
    from weekly_brief_watch import check

    brief = tmp_path / "weekly_brief.json"
    _write_brief(brief, (datetime.now(timezone.utc) - timedelta(hours=300)).isoformat())
    calls = []
    rec = check(brief_path=str(brief), watch_path=str(tmp_path / "w.json"),
                dispatch=lambda: calls.append(1) or (True, ""), dry_run=True)
    assert rec["stale"] is True and rec["dispatched"] is False and calls == []
