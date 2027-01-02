"""성과 측정 복구 회귀 테스트 (2026-08-10 점검에서 발견).

Blogger 조회수가 항상 0이던 파싱 버그, URL 형식 차이로 GSC 매칭이
전멸하던 문제, 그리고 이런 상태를 조용히 넘기지 않기 위한 진단.

실행: cd blog-automation && python -m pytest tests/test_measurement_health.py -v
"""

import json
import os
import sys
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


# ──────────────────────────────────────────────────────────────────────────────
# Blogger pageviews 파싱 — 요청 라벨과 응답 timeRange 형식이 다름
# ──────────────────────────────────────────────────────────────────────────────

def test_pageviews_parsed_when_response_uses_different_label():
    """요청은 30DAYS, 응답 timeRange는 THIRTY_DAYS — 이 불일치로 항상 0이었음."""
    import blog_analytics as ba
    resp = MagicMock(status_code=200)
    resp.json.return_value = {"counts": [{"timeRange": "THIRTY_DAYS", "count": "1234"}]}
    with patch("requests.get", return_value=resp):
        result = ba.fetch_blogger_pageviews("blogid", "tok")
    assert result["total_30d"] == 1234


def test_pageviews_does_not_request_unsupported_1days():
    """1DAYS는 Blogger가 400을 내는 값 — 호출하면 안 됨."""
    import blog_analytics as ba
    ranges = []

    def fake_get(url, headers=None, params=None, timeout=None):
        ranges.append(params.get("range"))
        r = MagicMock(status_code=200)
        r.json.return_value = {"counts": [{"timeRange": "X", "count": 1}]}
        return r

    with patch("requests.get", side_effect=fake_get):
        ba.fetch_blogger_pageviews("blogid", "tok")
    assert "1DAYS" not in ranges
    assert set(ranges) == {"30DAYS", "7DAYS"}


def test_pageviews_zero_when_counts_empty():
    import blog_analytics as ba
    resp = MagicMock(status_code=200)
    resp.json.return_value = {"counts": []}
    with patch("requests.get", return_value=resp):
        result = ba.fetch_blogger_pageviews("blogid", "tok")
    assert result["total_30d"] == 0


def test_pageviews_stops_on_403():
    import blog_analytics as ba
    with patch("requests.get", return_value=MagicMock(status_code=403, text="denied")) as m:
        result = ba.fetch_blogger_pageviews("blogid", "tok")
    assert result["total_30d"] == 0
    assert m.call_count == 1      # 권한 없으면 즉시 중단


# ──────────────────────────────────────────────────────────────────────────────
# URL 정규화 — 도메인 전환·www·슬래시 차이 흡수
# ──────────────────────────────────────────────────────────────────────────────

def test_normalize_url_absorbs_www_scheme_slash():
    from blog_analytics import _normalize_url
    a = _normalize_url("https://www.hoguwhat.com/2026/08/a.html")
    b = _normalize_url("http://hoguwhat.com/2026/08/a.html/")
    # 2027-01-02: 옛 주소는 지금 주소(blog.hoguwhat.com)로 맞춥니다 (site_hosts)
    assert a == b == "blog.hoguwhat.com/2026/08/a.html"


def test_normalize_url_handles_empty():
    from blog_analytics import _normalize_url
    assert _normalize_url("") == ""
    assert _normalize_url(None) == ""


def test_estimate_pageviews_matches_despite_url_format_difference():
    """GSC는 www 있는 URL, posts.json은 없는 URL이어도 매칭돼야 함."""
    from blog_analytics import estimate_post_pageviews
    gsc = {"https://www.hoguwhat.com/2026/08/a.html": {"clicks": 10}}
    views = estimate_post_pageviews(
        "http://hoguwhat.com/2026/08/a.html/", gsc,
        total_blog_views_30d=0, total_gsc_clicks=0, total_posts=1,
    )
    assert views == 150   # clicks 10 × 경험적 배율 15


def test_estimate_pageviews_exact_match_still_works():
    from blog_analytics import estimate_post_pageviews
    gsc = {"https://x.com/a": {"clicks": 2}}
    assert estimate_post_pageviews("https://x.com/a", gsc, 0, 0, 1) == 30


# ──────────────────────────────────────────────────────────────────────────────
# 측정 상태 진단 — 조용한 실패를 경보로
# ──────────────────────────────────────────────────────────────────────────────

def _write_summary(tmp_path, monkeypatch, data):
    import auto_repair as ar
    p = tmp_path / "analytics_summary.json"
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(ar, "ANALYTICS_SUMMARY", str(p))
    return ar


def test_measurement_dead_is_critical(tmp_path, monkeypatch):
    ar = _write_summary(tmp_path, monkeypatch, {
        "totalPosts": 100,
        "dataSource": {"bloggerApi": False, "gscPageData": False},
    })
    issues = ar._diagnose_measurement_health()
    assert any(i["id"] == "measurement_dead" and i["level"] == "critical" for i in issues)


def test_gsc_url_mismatch_detected(tmp_path, monkeypatch):
    """GSC는 데이터를 주는데 매칭률이 바닥 — 도메인 전환 사고의 신호."""
    ar = _write_summary(tmp_path, monkeypatch, {
        "totalPosts": 100,
        "dataSource": {"bloggerApi": True, "gscPageData": True,
                       "gscUrlsSeen": 300, "gscMatchRate": 0.0, "postsWithoutUrl": 0},
    })
    issues = ar._diagnose_measurement_health()
    assert any(i["id"] == "gsc_url_mismatch" for i in issues)


def test_healthy_measurement_reports_nothing(tmp_path, monkeypatch):
    ar = _write_summary(tmp_path, monkeypatch, {
        "totalPosts": 100,
        "dataSource": {"bloggerApi": True, "gscPageData": True,
                       "gscUrlsSeen": 300, "gscMatchRate": 85.0, "postsWithoutUrl": 2},
    })
    assert ar._diagnose_measurement_health() == []


def test_missing_url_ratio_flagged(tmp_path, monkeypatch):
    ar = _write_summary(tmp_path, monkeypatch, {
        "totalPosts": 100,
        "dataSource": {"bloggerApi": True, "gscPageData": True,
                       "gscUrlsSeen": 300, "gscMatchRate": 85.0, "postsWithoutUrl": 30},
    })
    issues = ar._diagnose_measurement_health()
    assert any(i["id"] == "posts_missing_url" for i in issues)


def test_no_alert_before_first_analysis(tmp_path, monkeypatch):
    """분석을 아직 안 돌린 상태에서 경보를 내면 소음이 됨."""
    import auto_repair as ar
    monkeypatch.setattr(ar, "ANALYTICS_SUMMARY", str(tmp_path / "nope.json"))
    assert ar._diagnose_measurement_health() == []


# ──────────────────────────────────────────────────────────────────────────────
# 2026-12-08 AIOPS-216: gsc_url_mismatch 가 12/5~12/7 내내 반복 기록됨
# ──────────────────────────────────────────────────────────────────────────────

def test_low_traffic_does_not_trigger_url_mismatch_legacy_summary(tmp_path, monkeypatch):
    """2026-12-07 실제 값(gscUrlsSeen 4 / matchRate 0.0). 30일 GSC 클릭이 1회뿐이라
    조인이 정상이어도 '노출 있는 글 비율'은 0이 된다 — URL 4개는 표본 부족."""
    ar = _write_summary(tmp_path, monkeypatch, {
        "totalPosts": 61,
        "dataSource": {"bloggerApi": True, "gscPageData": True, "gscUrlsMatched": 0,
                       "gscUrlsSeen": 4, "gscMatchRate": 0.0, "postsWithoutUrl": 0},
    })
    assert not any(i["id"] == "gsc_url_mismatch" for i in ar._diagnose_measurement_health())


def test_joined_urls_present_means_no_mismatch(tmp_path, monkeypatch):
    ar = _write_summary(tmp_path, monkeypatch, {
        "totalPosts": 61,
        "dataSource": {"bloggerApi": True, "gscPageData": True, "gscUrlsSeen": 4,
                       "gscPostUrlsSeen": 3, "gscUrlsJoined": 3, "gscMatchRate": 0.0,
                       "postsWithoutUrl": 0},
    })
    assert not any(i["id"] == "gsc_url_mismatch" for i in ar._diagnose_measurement_health())


def test_post_urls_all_unjoined_is_mismatch_even_with_few_urls(tmp_path, monkeypatch):
    """도메인 전환 사고: 글 URL을 2개 이상 받았는데 하나도 못 붙으면 URL 수가 적어도 경보."""
    ar = _write_summary(tmp_path, monkeypatch, {
        "totalPosts": 61,
        "dataSource": {"bloggerApi": True, "gscPageData": True, "gscUrlsSeen": 4,
                       "gscPostUrlsSeen": 4, "gscUrlsJoined": 0, "gscMatchRate": 0.0,
                       "postsWithoutUrl": 0},
    })
    assert any(i["id"] == "gsc_url_mismatch" for i in ar._diagnose_measurement_health())


def test_is_post_url_excludes_home_label_and_pages():
    import blog_analytics as ba
    assert ba._is_post_url("https://www.hoguwhat.com/2026/12/2026_01862056410.html")
    assert ba._is_post_url("https://hoguasset.blogspot.com/2026/12/blog-post_07.html")
    assert not ba._is_post_url("https://www.hoguwhat.com/")
    assert not ba._is_post_url("https://hogugolfntraval.blogspot.com/search/label/영화")
    assert not ba._is_post_url("https://www.hoguwhat.com/p/about.html")
    assert not ba._is_post_url("")
