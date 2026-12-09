"""
블로그 자동화 시스템 — 자동 수리 모듈

진단 → 수리 → 리포트 루프로 시스템을 항상 최적 상태로 유지합니다.

사용법:
  python auto_repair.py          # 진단 + 자동 수리
  python auto_repair.py --dry    # 진단만 (실제 수리 없음)
"""

import json
import logging
import os
import re
import shutil
import sys
from datetime import datetime, timedelta

_BASE = os.path.dirname(os.path.abspath(__file__))
_LOGS = os.path.join(_BASE, "logs")
_DOCS = os.path.join(_BASE, "..", "docs", "data")

REPAIR_FILE   = os.path.join(_LOGS, "repair_history.json")
RUN_HISTORY   = os.path.join(_LOGS, "run_history.json")
USED_KW_FILE  = os.path.join(_LOGS, "used_keywords.json")
SERIES_FILE   = os.path.join(_LOGS, "series.json")
PENDING_FILE  = os.path.join(_DOCS, "pending_posts.json")
LOG_FILE      = os.path.join(_LOGS, "automation.log")

logger = logging.getLogger(__name__)


# ── 유틸 ──────────────────────────────────────────────────────────────────────

def _load_json(path: str, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def _save_json(path: str, data) -> None:
    if _dir := os.path.dirname(path):
        os.makedirs(_dir, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


# ── 진단 함수들 ───────────────────────────────────────────────────────────────

def _diagnose_upload_failures(runs: list[dict]) -> list[dict]:
    """최근 5회 중 3회 이상 업로드 0건이면 critical 이슈로 등록.

    postsGenerated>0인데 bloggerUploaded==0인 실행은 두 가지 경우가 있음:
    ① 분량/AdSense 점수 미달로 검토 대기(pending_posts.json)로 정상 라우팅된 경우 —
       의도된 품질 게이트 동작이므로 실패로 보지 않음 (pendingReview == postsGenerated)
    ② 그 외 원인(업로드 API 오류 등)으로 조용히 누락된 경우 — 진짜 실패
    """
    issues = []
    recent = runs[:5]  # 최신순 (insert(0, …) 방식으로 저장됨)

    def _is_real_failure(r: dict) -> bool:
        if r.get("bloggerUploaded", 0) != 0:
            return False
        if r.get("errors", 0) > 0:
            return True
        posts_generated = r.get("postsGenerated", 0)
        if posts_generated == 0:
            return False
        pending = r.get("pendingReview", 0)
        return pending < posts_generated  # 일부라도 pending도 아니면 원인불명 실패

    fail_runs = [r for r in recent if _is_real_failure(r)]
    pending_runs = [
        r for r in recent
        if r.get("bloggerUploaded", 0) == 0 and r.get("errors", 0) == 0
        and r.get("postsGenerated", 0) > 0 and not _is_real_failure(r)
    ]
    if len(fail_runs) >= 3:
        issues.append({
            "id": "consecutive_upload_failures",
            "level": "critical",
            "message": f"최근 {len(fail_runs)}회 연속 업로드 실패 (0건 업로드)",
            "context": {"fail_count": len(fail_runs), "recent_dates": [r.get("date") for r in fail_runs]},
            "fix": "check_blogger_connection",
        })
    elif len(pending_runs) >= 3:
        issues.append({
            "id": "consecutive_pending_review",
            "level": "warning",
            "message": f"최근 {len(pending_runs)}회 연속 검토 대기 전환 (분량/AdSense 점수 미달)",
            "context": {"pending_count": len(pending_runs), "recent_dates": [r.get("date") for r in pending_runs]},
            "fix": None,
        })
    return issues


def _diagnose_no_runs_recently(runs: list[dict]) -> list[dict]:
    """마지막 실행이 30시간 이상 전이면 스케줄 중단 의심."""
    issues = []
    if not runs:
        return issues
    last_run_at = runs[0].get("runAt", "")
    if not last_run_at:
        return issues
    try:
        last_dt = datetime.fromisoformat(last_run_at)
        hours_ago = (datetime.now() - last_dt).total_seconds() / 3600
        if hours_ago > 30:
            issues.append({
                "id": "schedule_stalled",
                "level": "high",
                "message": f"마지막 실행이 {hours_ago:.0f}시간 전 — 스케줄 중단 의심",
                "context": {"last_run": last_run_at, "hours_ago": round(hours_ago, 1)},
                "fix": None,  # 수동 조치 필요
            })
    except (ValueError, TypeError):
        pass
    return issues


def _diagnose_keyword_exhaustion(used_kw: dict) -> list[dict]:
    """90일 이상 된 키워드가 많으면 풀 소진으로 판단."""
    issues = []
    if not isinstance(used_kw, dict):
        return issues
    # 신형 포맷: {"keywords": [...], "entries": [...], "updatedAt": "..."}
    # 구형 포맷: {keyword_str: date_str, ...}
    entries = used_kw.get("entries")
    if isinstance(entries, list):
        # 신형: entries 리스트에서 keyword/used_at 추출
        cutoff = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d")
        total = len(entries)
        if total < 100:
            return issues
        old_count = sum(1 for e in entries if isinstance(e, dict) and e.get("used_at", "9999-99-99") < cutoff)
    else:
        # 구형 포맷 호환
        total = len(used_kw)
        if total < 100:
            return issues
        cutoff = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d")
        def _kw_date(v) -> str:
            if isinstance(v, str): return v
            if isinstance(v, dict): return v.get("used_at", "9999-99-99")
            return "9999-99-99"
        old_count = sum(1 for v in used_kw.values() if _kw_date(v) < cutoff)
    if old_count > 50:
        issues.append({
            "id": "keyword_pool_exhaustion",
            "level": "warning",
            "message": f"사용 키워드 {total}개 중 {old_count}개 90일 초과 — 재사용 해제 필요",
            "context": {"total": total, "old_count": old_count, "cutoff": cutoff},
            "fix": "prune_old_keywords",
        })
    return issues


ANALYTICS_SUMMARY = os.path.join(_DOCS, "analytics_summary.json")
GSC_MISMATCH_MIN_URLS = 20   # 이보다 적은 URL로는 매칭률 비율 판정을 하지 않음 (표본 부족)


def _diagnose_measurement_health() -> list[dict]:
    """성과 측정이 조용히 죽어 있는지 감지합니다.

    등급·삭제·주간학습·프롬프트 폐루프가 전부 이 데이터 위에 서 있는데,
    Blogger 조회수 파싱 버그처럼 조용히 0이 되면 리포트는 정상으로 보이고
    판단만 근거를 잃습니다 (2026-08-10에 실제로 그 상태였음).
    """
    issues = []
    summary = _load_json(ANALYTICS_SUMMARY, None)
    if not summary:
        return issues   # 아직 분석 미실행 — 여기서 경보를 내면 소음이 됨

    ds = summary.get("dataSource", {}) or {}
    total_posts = summary.get("totalPosts", 0)

    if not ds.get("bloggerApi") and not ds.get("gscPageData"):
        issues.append({
            "id": "measurement_dead",
            "level": "critical",
            "message": "성과 데이터 수집 전면 실패 — 등급·학습 판단의 근거가 없음",
            "context": {"dataSource": ds},
            "fix": None,
        })
        return issues

    # gscMatchRate는 'URL 일치율'이 아니라 '노출이 붙은 글 비율'이다. 검색 유입이 거의
    # 없으면(2026-12 기준 30일 클릭 1회) 조인이 정상이어도 0이 되므로 이것만으로는
    # 불일치를 단정하지 않는다 (2026-12-08 AIOPS-216, 12/5~12/7 반복 기록).
    #  - 조인 실측(gscUrlsJoined)이 있으면: 글 URL을 2개 이상 받았는데 하나도 못 붙였을 때만.
    #    (blog_analytics가 추적 시작 이전 달의 레거시 URL은 gscPostUrlsSeen에서 이미 뺀다 —
    #     2026-12-09 AIOPS-216 b안. 골프 블로그 10월 글 2건이 그 경우였음.)
    #  - 없는 옛 요약이면: URL이 충분히(GSC_MISMATCH_MIN_URLS) 많을 때만 옛 규칙 적용.
    if ds.get("gscPageData") and ds.get("gscUrlsSeen", 0) > 0:
        if "gscUrlsJoined" in ds:
            mismatch = ds.get("gscPostUrlsSeen", 0) >= 2 and ds.get("gscUrlsJoined", 0) == 0
        else:
            mismatch = (ds.get("gscUrlsSeen", 0) >= GSC_MISMATCH_MIN_URLS
                        and ds.get("gscMatchRate", 0) < 20)
        if mismatch:
            issues.append({
                "id": "gsc_url_mismatch",
                "level": "high",
                "message": (
                    f"GSC가 글 URL {ds.get('gscPostUrlsSeen', ds.get('gscUrlsSeen'))}개를 반환했지만 "
                    f"글과 조인된 URL이 {ds.get('gscUrlsJoined', 0)}개 — "
                    "도메인 전환·URL 형식 불일치 의심 (gscUnmatchedPostUrls 확인)"
                ),
                "context": {"dataSource": ds},
                "fix": None,
            })

    if not ds.get("bloggerApi"):
        issues.append({
            "id": "blogger_pageviews_zero",
            "level": "warning",
            "message": "Blogger 조회수가 0 — API 권한 또는 통계 미집계 확인 필요",
            "context": {"dataSource": ds},
            "fix": None,
        })

    without_url = ds.get("postsWithoutUrl", 0)
    if total_posts and without_url / total_posts > 0.2:
        issues.append({
            "id": "posts_missing_url",
            "level": "warning",
            "message": f"발행 URL 없는 글 {without_url}/{total_posts}개 — 성과 추적 불가",
            "context": {"withoutUrl": without_url, "totalPosts": total_posts},
            "fix": None,
        })
    return issues


def _diagnose_history_bloat(runs: list[dict]) -> list[dict]:
    """실행 이력 200개 초과 시 정리."""
    issues = []
    if len(runs) > 200:
        issues.append({
            "id": "history_bloat",
            "level": "low",
            "message": f"실행 이력 {len(runs)}개 — 최근 150개로 정리 필요",
            "context": {"count": len(runs)},
            "fix": "trim_history",
        })
    return issues


def _diagnose_stuck_series(series_list: list[dict]) -> list[dict]:
    """24시간 이상 generating/partial 상태 시리즈 감지."""
    issues = []
    cutoff = (datetime.now() - timedelta(hours=24)).isoformat()
    stuck = [
        s for s in series_list
        if s.get("status") in ("generating", "partial")
        and s.get("created_at", "9999") < cutoff
    ]
    if stuck:
        issues.append({
            "id": "stuck_series",
            "level": "warning",
            "message": f"24시간 이상 멈춘 시리즈 {len(stuck)}개",
            "context": {"series": [s.get("series_title", "?")[:30] for s in stuck[:5]]},
            "fix": "reset_stuck_series",
        })
    return issues


def _diagnose_stale_pending(pending: list[dict]) -> list[dict]:
    """30일 이상 pending 상태인 포스트 감지."""
    issues = []
    cutoff = (datetime.now() - timedelta(days=30)).isoformat()[:10]
    old = [
        p for p in pending
        if p.get("status") == "pending"
        and p.get("date", "9999") < cutoff
    ]
    if old:
        issues.append({
            "id": "stale_pending_posts",
            "level": "low",
            "message": f"30일 이상 대기 중인 포스트 {len(old)}개",
            "context": {"count": len(old), "titles": [p.get("title", "?")[:30] for p in old[:3]]},
            "fix": "expire_old_pending",
        })
    return issues


def _diagnose_log_size() -> list[dict]:
    """자동화 로그 파일 10MB 초과 감지."""
    issues = []
    if os.path.exists(LOG_FILE):
        size_mb = os.path.getsize(LOG_FILE) / 1024 / 1024
        if size_mb > 10:
            issues.append({
                "id": "log_file_bloat",
                "level": "low",
                "message": f"로그 파일 {size_mb:.1f}MB — 회전 필요",
                "context": {"size_mb": round(size_mb, 1)},
                "fix": "rotate_log",
            })
    return issues


def _diagnose_json_corruption() -> list[dict]:
    """주요 JSON 데이터 파일 손상 감지."""
    issues = []
    check_map = [
        (RUN_HISTORY, list),
        (USED_KW_FILE, dict),
        (SERIES_FILE, list),
        (PENDING_FILE, list),
        (os.path.join(_DOCS, "post_registry.json"), list),
    ]
    corrupted = []
    for path, expected in check_map:
        if not os.path.exists(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, expected):
                corrupted.append(os.path.basename(path))
        except (json.JSONDecodeError, OSError):
            corrupted.append(os.path.basename(path))
    if corrupted:
        issues.append({
            "id": "json_file_corruption",
            "level": "critical",
            "message": f"JSON 파일 손상 감지: {', '.join(corrupted)}",
            "context": {"files": corrupted},
            "fix": "reset_corrupt_json",
        })
    return issues


def _diagnose_from_logs() -> list[dict]:
    """automation.log에서 Python 예외·CRITICAL 오류 감지."""
    issues = []
    if not os.path.exists(LOG_FILE):
        return issues
    try:
        with open(LOG_FILE, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()[-300:]
        # 이미 분석·수리한 예외까지 세면 고친 오류가 며칠씩 "최근 오류"로
        # 남습니다. code_repair의 판정을 그대로 씁니다 — 같은 규칙을 두 번
        # 구현하면 한쪽만 고쳐질 때 어긋납니다.
        try:
            from code_repair import new_tracebacks
            tb_count = len(new_tracebacks())
        except Exception:
            tb_count = "".join(lines).count("Traceback (most recent call last):")
        if tb_count > 0:
            issues.append({
                "id": "python_exception_in_log",
                "level": "high",
                "message": f"최근 로그에서 Python 예외 {tb_count}건 감지 — 코드 자동 수리 대상",
                "context": {"tb_count": tb_count},
                "fix": "code_repair_pending",
            })
        critical_lines = [l.strip() for l in lines if "[CRITICAL]" in l or ("CRITICAL" in l and "—" in l)]
        if critical_lines and tb_count == 0:
            issues.append({
                "id": "critical_errors_in_log",
                "level": "warning",
                "message": f"CRITICAL 오류 {len(critical_lines)}건 감지",
                "context": {"samples": [l[:120] for l in critical_lines[-3:]]},
                "fix": "code_repair_pending",
            })
    except OSError as e:
        logger.warning(f"로그 파싱 오류: {e}")
    return issues


def _diagnose_adsense_config() -> list[dict]:
    """AdSense 미설정 감지."""
    issues = []
    try:
        from config import ADSENSE_CLIENT_ID
        if not ADSENSE_CLIENT_ID or ADSENSE_CLIENT_ID == "ca-pub-XXXXXXXXXXXXXXXXX":
            issues.append({
                "id": "adsense_not_configured",
                "level": "warning",
                "message": "AdSense 미설정 — 광고 수익화 비활성화 상태",
                "context": {},
                "fix": None,
            })
    except Exception:
        pass
    return issues


# ── 수리 함수들 ────────────────────────────────────────────────────────────────

def _fix_prune_old_keywords(issue: dict) -> dict:
    """90일 초과 사용 키워드 삭제 — 키워드 풀 재사용."""
    used_kw = _load_json(USED_KW_FILE, {})
    if not isinstance(used_kw, dict):
        return {"success": False, "detail": "used_keywords.json 형식 오류"}
    cutoff = issue.get("context", {}).get("cutoff", "")
    entries = used_kw.get("entries")
    if isinstance(entries, list):
        # 신형 포맷: entries 리스트에서 cutoff 미만 항목만 유지
        before = len(entries)
        kept = [e for e in entries if not (isinstance(e, dict) and e.get("used_at", "9999-99-99") < cutoff)]
        removed = before - len(kept)
        used_kw["entries"] = kept
        used_kw["keywords"] = [e.get("keyword", "") for e in kept if isinstance(e, dict)]
        _save_json(USED_KW_FILE, used_kw)
    else:
        # 구형 포맷 호환
        before = len(used_kw)
        def _kw_date(v) -> str:
            if isinstance(v, str): return v
            if isinstance(v, dict): return v.get("used_at", "9999-99-99")
            return "9999-99-99"
        pruned = {k: v for k, v in used_kw.items() if not (_kw_date(v) < cutoff)}
        removed = before - len(pruned)
        _save_json(USED_KW_FILE, pruned)
    return {
        "success": True,
        "detail": f"키워드 {removed}개 삭제 (90일 경과, 재사용 가능 상태로 전환)",
        "removed": removed,
    }


def _fix_trim_history(issue: dict) -> dict:
    """실행 이력 최근 150개로 축소."""
    runs = _load_json(RUN_HISTORY, [])
    if not isinstance(runs, list):
        return {"success": False, "detail": "run_history.json 형식 오류"}
    if not runs:
        return {"success": False, "detail": "이력 없음 — 삭제 방지"}
    before = len(runs)
    trimmed = runs[:150]
    _save_json(RUN_HISTORY, trimmed)
    return {
        "success": True,
        "detail": f"이력 {before}개 → {len(trimmed)}개로 축소",
        "removed": before - len(trimmed),
    }


def _fix_reset_stuck_series(issue: dict) -> dict:
    """24시간 이상 멈춘 시리즈를 completed로 마킹."""
    series_list = _load_json(SERIES_FILE, [])
    if not isinstance(series_list, list):
        return {"success": False, "detail": "series.json 형식 오류"}
    cutoff = (datetime.now() - timedelta(hours=24)).isoformat()
    fixed = 0
    for s in series_list:
        if s.get("status") in ("generating", "partial") and s.get("created_at", "9999") < cutoff:
            s["status"] = "completed"
            s["auto_fixed_at"] = datetime.now().isoformat()
            fixed += 1
    _save_json(SERIES_FILE, series_list)
    return {
        "success": True,
        "detail": f"멈춘 시리즈 {fixed}개 → completed 처리",
        "fixed": fixed,
    }


def _fix_expire_old_pending(issue: dict) -> dict:
    """30일 이상 대기 포스트를 expired 처리."""
    pending = _load_json(PENDING_FILE, [])
    if not isinstance(pending, list):
        return {"success": False, "detail": "pending_posts.json 형식 오류"}
    cutoff = (datetime.now() - timedelta(days=30)).isoformat()[:10]
    expired = 0
    for p in pending:
        if p.get("status") == "pending" and p.get("date", "9999") < cutoff:
            p["status"] = "expired"
            p["expired_at"] = datetime.now().isoformat()
            expired += 1
    _save_json(PENDING_FILE, pending)
    return {
        "success": True,
        "detail": f"대기 포스트 {expired}개 → expired 처리",
        "expired": expired,
    }


def _fix_rotate_log(issue: dict) -> dict:
    """자동화 로그 최근 2MB만 유지."""
    if not os.path.exists(LOG_FILE):
        return {"success": False, "detail": "로그 파일 없음"}
    size_mb = os.path.getsize(LOG_FILE) / 1024 / 1024
    keep_bytes = 2 * 1024 * 1024
    try:
        with open(LOG_FILE, "rb") as f:
            f.seek(0, 2)
            file_size = f.tell()
            f.seek(max(0, file_size - keep_bytes))
            tail = f.read()
        with open(LOG_FILE, "wb") as f:
            f.write(tail)
        return {
            "success": True,
            "detail": f"로그 {size_mb:.1f}MB → 2MB로 축소",
            "before_mb": round(size_mb, 1),
        }
    except OSError as e:
        return {"success": False, "detail": f"로그 회전 실패: {e}"}


def _fix_check_blogger_connection(issue: dict) -> dict:
    """Blogger API 연결 상태 확인 (토큰·blog_id 검증)."""
    try:
        from config import BLOGGER_BLOG_ID
        from blogger_uploader import _get_access_token, get_blog_info

        token = _get_access_token()
        if not token:
            return {
                "success": False,
                "detail": "OAuth 토큰 발급 실패 — GOOGLE_REFRESH_TOKEN이 만료됐을 수 있습니다",
                "action_required": (
                    "blog-automation/get_refresh_token.py 실행 후 "
                    "GOOGLE_REFRESH_TOKEN GitHub Secret 교체 필요"
                ),
            }

        info = get_blog_info()
        if info:
            return {
                "success": True,
                "detail": (
                    f"Blogger 연결 정상: {info.get('name', '?')} "
                    f"({info.get('url', '?')}) — 업로드 파라미터 문제 가능성"
                ),
            }
        return {
            "success": False,
            "detail": (
                f"블로그 접근 실패 (blog_id='{BLOGGER_BLOG_ID}') — "
                "BLOGGER_BLOG_ID Secret 값 또는 OAuth 권한 확인 필요"
            ),
            "action_required": "BLOGGER_BLOG_ID가 올바른 숫자형 ID인지 확인",
        }
    except Exception as e:
        return {"success": False, "detail": f"연결 확인 오류: {e}"}


def _fix_reset_corrupt_json(issue: dict) -> dict:
    """손상된 JSON 파일을 안전한 기본값으로 초기화합니다."""
    files = issue.get("context", {}).get("files", [])
    if not files:
        return {"success": False, "detail": "초기화할 파일 목록 없음"}

    defaults = {
        "run_history.json": [],
        "used_keywords.json": {},
        "series.json": [],
        "pending_posts.json": [],
        "post_registry.json": [],
    }
    reset = []
    failed = []
    for fname in files:
        default_val = defaults.get(fname)
        if default_val is None:
            failed.append(fname)
            continue
        candidates = [
            os.path.join(_LOGS, fname),
            os.path.join(_DOCS, fname),
        ]
        for path in candidates:
            if os.path.exists(path):
                try:
                    # 손상 파일 백업
                    bak = path + ".corrupt_bak"
                    import shutil
                    shutil.copy2(path, bak)
                    _save_json(path, default_val)
                    reset.append(fname)
                    break
                except OSError as e:
                    failed.append(f"{fname}({e})")
    if reset:
        return {
            "success": True,
            "detail": f"손상 파일 초기화: {', '.join(reset)} (원본은 .corrupt_bak으로 백업)",
            "reset": reset,
        }
    return {"success": False, "detail": f"초기화 실패: {', '.join(failed)}"}


def _fix_code_repair_pending(issue: dict) -> dict:
    """코드 수리가 code_repair.py 단계에서 처리됨을 기록합니다."""
    return {
        "success": None,
        "detail": "코드 수리는 code_repair.py 워크플로우 스텝에서 처리됩니다.",
    }


_FIX_HANDLERS = {
    "prune_old_keywords":       _fix_prune_old_keywords,
    "trim_history":             _fix_trim_history,
    "reset_stuck_series":       _fix_reset_stuck_series,
    "expire_old_pending":       _fix_expire_old_pending,
    "rotate_log":               _fix_rotate_log,
    "check_blogger_connection": _fix_check_blogger_connection,
    "reset_corrupt_json":       _fix_reset_corrupt_json,
    "code_repair_pending":      _fix_code_repair_pending,
}


# ── 메인 ──────────────────────────────────────────────────────────────────────


# ──────────────────────────────────────────────────────────────────────────────
# 수리 전 백업 + 문제 발생 시 자동 롤백
# ──────────────────────────────────────────────────────────────────────────────

_BACKUP_ROOT = os.path.join(_LOGS, "repair_backups")
_MANAGED_DATA_FILES = [RUN_HISTORY, USED_KW_FILE, SERIES_FILE, PENDING_FILE]


def _backup_data_files() -> str:
    """수리 대상 데이터 파일을 타임스탬프 디렉터리에 백업하고 경로를 반환합니다."""
    import shutil
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir = os.path.join(_BACKUP_ROOT, ts)
    os.makedirs(backup_dir, exist_ok=True)
    for path in _MANAGED_DATA_FILES:
        if os.path.exists(path):
            shutil.copy2(path, os.path.join(backup_dir, os.path.basename(path)))
    # 오래된 백업 정리 (최근 10개 유지)
    try:
        dirs = sorted(os.listdir(_BACKUP_ROOT))
        for old in dirs[:-10]:
            shutil.rmtree(os.path.join(_BACKUP_ROOT, old), ignore_errors=True)
    except Exception:
        pass
    logger.info(f"[AutoRepair] 수리 전 백업 완료 → {backup_dir}")
    return backup_dir


def _validate_and_rollback(backup_dir: str) -> list[str]:
    """수리 후 데이터 파일을 검증하고, 손상된 파일은 백업에서 자동 복원합니다.

    Returns: 롤백된 파일 이름 목록
    """
    import shutil
    rolled_back = []
    for path in _MANAGED_DATA_FILES:
        if not os.path.exists(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                json.load(f)
        except Exception as exc:
            name = os.path.basename(path)
            src_file = os.path.join(backup_dir, name)
            if os.path.exists(src_file):
                shutil.copy2(src_file, path)
                rolled_back.append(name)
                logger.error(f"[AutoRepair] ⛑ {name} 손상 감지 ({exc}) → 백업에서 자동 롤백")
            else:
                logger.error(f"[AutoRepair] {name} 손상 감지했으나 백업 없음: {exc}")
    return rolled_back


def run_auto_repair(dry_run: bool = False) -> dict:
    """자동 진단·수리를 실행하고 결과 dict를 반환합니다."""
    os.makedirs(_LOGS, exist_ok=True)

    # 데이터 로드 (타입 검증 포함 — 파일 손상 시 기본값으로 폴백)
    runs       = _load_json(RUN_HISTORY, [])
    if not isinstance(runs, list):       runs = []
    used_kw    = _load_json(USED_KW_FILE, {})
    if not isinstance(used_kw, dict):   used_kw = {}
    series_lst = _load_json(SERIES_FILE, [])
    if not isinstance(series_lst, list): series_lst = []
    pending    = _load_json(PENDING_FILE, [])
    if not isinstance(pending, list):    pending = []

    # ── 진단 ─────────────────────────────────────────────────────────────────
    issues: list[dict] = []
    issues += _diagnose_upload_failures(runs)
    issues += _diagnose_no_runs_recently(runs)
    issues += _diagnose_keyword_exhaustion(used_kw)
    issues += _diagnose_history_bloat(runs)
    issues += _diagnose_stuck_series(series_lst)
    issues += _diagnose_stale_pending(pending)
    issues += _diagnose_log_size()
    issues += _diagnose_adsense_config()
    issues += _diagnose_json_corruption()
    issues += _diagnose_from_logs()
    issues += _diagnose_measurement_health()

    lvl_order = {"critical": 0, "high": 1, "warning": 2, "low": 3}
    issues.sort(key=lambda x: lvl_order.get(x["level"], 9))

    # ── 자가진단 자동 대조 — 새 이슈를 과거 인시던트와 매칭해 즉시 원인/수정 힌트 제공 ──
    try:
        from incident_log import match_known
        for iss in issues:
            known = match_known(iss["message"])
            if known:
                iss["known_incident"] = known
    except Exception as e:
        logger.warning(f"[AutoRepair] 인시던트 대조 실패 (무시하고 계속): {e}")

    logger.info(f"[AutoRepair] 진단 완료: {len(issues)}개 이슈")
    for iss in issues:
        icon = {"critical": "🔴", "high": "🟠", "warning": "🟡", "low": "🔵"}.get(iss["level"], "⚪")
        logger.info(f"  {icon} [{iss['level'].upper()}] {iss['message']}")
        known = iss.get("known_incident")
        if known:
            logger.info(f"      💡 기존 인시던트와 일치: \"{known['title']}\" → {known['fix']}")

    # ── 수리 전 백업 (문제 발생 시 자동 롤백용) ─────────────────────────────────
    backup_dir = ""
    if not dry_run and any(i.get("fix") for i in issues):
        try:
            backup_dir = _backup_data_files()
        except Exception as _be:
            logger.warning(f"[AutoRepair] 백업 실패 (수리는 계속): {_be}")

    # ── 수리 ─────────────────────────────────────────────────────────────────
    repairs: list[dict] = []
    for issue in issues:
        fix_key = issue.get("fix")
        base = {
            "issue_id":      issue["id"],
            "issue_level":   issue["level"],
            "issue_message": issue["message"],
            "fix_applied":   fix_key,
            "timestamp":     datetime.now().isoformat(),
        }

        if not fix_key:
            entry = {**base, "success": None, "detail": "수동 조치 필요 (자동 수리 불가)"}
            repairs.append(entry)
            logger.warning(f"  ⚠️  [{issue['id']}] 수동 조치 필요: {issue['message']}")
            continue

        if dry_run:
            repairs.append({**base, "success": None, "detail": f"[dry-run] {fix_key} 건너뜀"})
            continue

        handler = _FIX_HANDLERS.get(fix_key)
        if not handler:
            repairs.append({**base, "success": False, "detail": f"수리 핸들러 없음: {fix_key}"})
            continue

        try:
            result = handler(issue)
            entry = {**base, **result}
            repairs.append(entry)
            status = "✅" if result.get("success") else "❌"
            logger.info(f"  {status} [{issue['id']}] {result.get('detail', '')}")
        except Exception as e:
            logger.error(f"  ❌ [{issue['id']}] 수리 오류: {e}")
            repairs.append({**base, "success": False, "detail": f"수리 중 예외: {e}"})

    # ── 수리 후 검증 — 손상 시 백업에서 자동 롤백 ─────────────────────────────
    rolled_back: list[str] = []
    if backup_dir:
        rolled_back = _validate_and_rollback(backup_dir)
        if rolled_back:
            repairs.append({
                "issue_id": "post_repair_validation",
                "issue_level": "critical",
                "issue_message": f"수리 후 파일 손상 감지 → 자동 롤백: {', '.join(rolled_back)}",
                "fix_applied": "rollback_from_backup",
                "success": True,
                "detail": f"백업 {os.path.basename(backup_dir)}에서 복원",
                "timestamp": datetime.now().isoformat(),
            })

    # ── 건강 점수 계산 ────────────────────────────────────────────────────────
    score = 100
    for iss in issues:
        deduct = {"critical": 30, "high": 15, "warning": 7, "low": 3}.get(iss["level"], 2)
        score -= deduct
    health_score = max(0, score)

    fixed_count = sum(1 for r in repairs if r.get("success") is True)
    report = {
        "timestamp":       datetime.now().isoformat(),
        "health_score":    health_score,
        "issues_found":    len(issues),
        "issues":          issues,
        "repairs_applied": fixed_count,
        "repairs":         repairs,
        "dry_run":         dry_run,
    }

    # ── 저장 & 내보내기 ───────────────────────────────────────────────────────
    if not dry_run:
        # logs/repair_history.json
        history = _load_json(REPAIR_FILE, [])
        if not isinstance(history, list):
            history = []
        history.insert(0, report)
        history = history[:50]
        _save_json(REPAIR_FILE, history)

        # docs/data/repairs.json
        os.makedirs(_DOCS, exist_ok=True)
        _save_json(os.path.join(_DOCS, "repairs.json"), history)
        logger.info(f"[AutoRepair] 수리 이력 저장: {REPAIR_FILE}")

    logger.info(
        f"[AutoRepair] 완료 | 건강점수: {health_score}/100 | "
        f"이슈: {len(issues)}개 | 수리: {fixed_count}개"
    )
    return report


# ── CLI ───────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    _log_file = os.path.join(_LOGS, "auto_repair.log")
    os.makedirs(_LOGS, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(_log_file, encoding="utf-8"),
        ],
    )
    dry = "--dry" in sys.argv
    report = run_auto_repair(dry_run=dry)
    print(f"\n{'[DRY-RUN] ' if dry else ''}건강점수: {report['health_score']}/100")
    print(f"이슈: {report['issues_found']}개 | 수리: {report['repairs_applied']}개")
    if report["issues"]:
        for iss in report["issues"]:
            print(f"  [{iss['level'].upper()}] {iss['message']}")
