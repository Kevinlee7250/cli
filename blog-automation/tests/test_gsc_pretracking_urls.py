"""추적 시작 이전 레거시 글 URL은 gsc_url_mismatch 집계에서 뺀다 (2026-12-09 AIOPS-216 b안).

배경: 12/8 PR #129로 '노출 있는 글 비율'과 'URL 조인 실패'를 분리했더니, 남은
2건이 골프 블로그의 10월 레거시 글(posts.json 첫 글은 11/20)이라 조인이 될 수
없었다. 그대로 두면 다음 자동 수리 회차에도 high로 다시 기록된다.

실행: cd blog-automation && python -m pytest tests/test_gsc_pretracking_urls.py -v
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


# ──────────────────────────────────────────────────────────────────────────────
# URL에서 발행 연·월 뽑기
# ──────────────────────────────────────────────────────────────────────────────

def test_url_year_month_from_blogger_path():
    import blog_analytics as ba
    assert ba._url_year_month("https://hogugolfntraval.blogspot.com/2026/10/2026-ott.html") == (2026, 10)
    assert ba._url_year_month("https://www.hoguwhat.com/2026/12/2026-6.html/") == (2026, 12)


def test_url_year_month_none_for_non_post_urls():
    import blog_analytics as ba
    assert ba._url_year_month("https://www.hoguwhat.com/") is None
    assert ba._url_year_month("https://www.hoguwhat.com/p/about.html") is None
    assert ba._url_year_month("") is None


# ──────────────────────────────────────────────────────────────────────────────
# 추적 시작 시점 = posts.json에 남은 가장 이른 글
# ──────────────────────────────────────────────────────────────────────────────

def test_tracking_start_is_earliest_post_month():
    import blog_analytics as ba
    posts = [
        {"date": "2026-11-24"}, {"date": "2026-11-20"},
        {"date": "2026-12-08"}, {"date": ""}, {},
    ]
    assert ba._tracking_start_year_month(posts) == (2026, 11)


def test_tracking_start_none_when_posts_empty_or_datelss():
    import blog_analytics as ba
    assert ba._tracking_start_year_month([]) is None
    assert ba._tracking_start_year_month([{"title": "x"}]) is None


# ──────────────────────────────────────────────────────────────────────────────
# 집계 판정 — 수집 루프와 같은 규칙을 함수로 고정
# ──────────────────────────────────────────────────────────────────────────────

def _classify(url, post_urls, tracking_start):
    """blog_analytics.analyze의 URL 조인 집계 부분과 같은 규칙."""
    import blog_analytics as ba
    post_keys = {ba._normalize_url(u) for u in post_urls}
    if ba._normalize_url(url) in post_keys:
        return "joined"
    ym = ba._url_year_month(url)
    if tracking_start and ym and ym < tracking_start:
        return "pre_tracking"
    return "unmatched"


def test_october_legacy_urls_excluded_from_mismatch():
    """12/8 실제 값: 골프 블로그 10월 글 2건 → 집계 제외, 미조인 목록에 안 남음."""
    posts = ["https://hogugolfntraval.blogspot.com/2026/11/2026-11-22.html",
             "https://hogugolfntraval.blogspot.com/2026/12/2026-12-01.html"]
    start = (2026, 11)
    assert _classify("https://hogugolfntraval.blogspot.com/2026/10/2026-ott.html", posts, start) == "pre_tracking"
    assert _classify("https://hogugolfntraval.blogspot.com/2026/10/ott-2026-8.html", posts, start) == "pre_tracking"


def test_same_month_unjoined_url_still_counted_as_mismatch():
    """추적 시작과 같은 달의 미등록 URL은 진짜 이상 신호일 수 있으니 그대로 센다."""
    start = (2026, 11)
    assert _classify("https://hogugolfntraval.blogspot.com/2026/11/unknown.html", [], start) == "unmatched"


def test_joined_url_is_counted_even_if_month_old():
    """posts.json에 있는 글은 날짜와 무관하게 조인 성공으로 센다."""
    posts = ["https://www.hoguwhat.com/2026/11/2026-11-20.html"]
    start = (2026, 11)
    assert _classify("http://hoguwhat.com/2026/11/2026-11-20.html/", posts, start) == "joined"


def test_no_tracking_start_keeps_old_behaviour():
    """posts.json에 날짜가 하나도 없으면 예전처럼 전부 조인 실패로 센다(과잉 제외 금지)."""
    assert _classify("https://hogugolfntraval.blogspot.com/2026/10/2026-ott.html", [], None) == "unmatched"


# ──────────────────────────────────────────────────────────────────────────────
# 요약 → 자동 수리 판정: 10월 레거시 2건만 남은 상황은 경보가 아니어야 함
# ──────────────────────────────────────────────────────────────────────────────

def test_pretracking_only_summary_does_not_raise_mismatch(tmp_path, monkeypatch):
    import json
    import auto_repair as ar
    p = tmp_path / "analytics_summary.json"
    p.write_text(json.dumps({
        "totalPosts": 68,
        "dataSource": {
            "bloggerApi": True, "gscPageData": True,
            "gscUrlsSeen": 4,
            "gscPostUrlsSeen": 0,      # 10월 레거시 2건은 집계에서 빠진 뒤
            "gscUrlsJoined": 0,
            "gscUnmatchedPostUrls": [],
            "gscMatchRate": 0.0, "postsWithoutUrl": 0,
            "gscPreTrackingUrls": 2,
        },
    }, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(ar, "ANALYTICS_SUMMARY", str(p))
    assert not any(i["id"] == "gsc_url_mismatch" for i in ar._diagnose_measurement_health())


def test_real_unjoined_urls_still_raise_mismatch(tmp_path, monkeypatch):
    """도메인 전환 사고는 추적 기간 안의 URL에서 잡혀야 한다."""
    import json
    import auto_repair as ar
    p = tmp_path / "analytics_summary.json"
    p.write_text(json.dumps({
        "totalPosts": 68,
        "dataSource": {
            "bloggerApi": True, "gscPageData": True,
            "gscUrlsSeen": 4, "gscPostUrlsSeen": 3, "gscUrlsJoined": 0,
            "gscUnmatchedPostUrls": ["https://hogugolfntraval.blogspot.com/2026/12/x.html"],
            "gscMatchRate": 0.0, "postsWithoutUrl": 0, "gscPreTrackingUrls": 1,
        },
    }, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(ar, "ANALYTICS_SUMMARY", str(p))
    assert any(i["id"] == "gsc_url_mismatch" for i in ar._diagnose_measurement_health())
