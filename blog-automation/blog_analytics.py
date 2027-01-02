"""
블로그 성과 분석 모듈 — Feature 4: 데이터 기반 의사결정
========================================================
A. Blogger API로 실제 블로그 전체 조회수(30일) 수집
B. GSC 페이지별 클릭/노출/CTR 수집 (dimensions=["page"])
C. 포스트별 추정 조회수 및 실제 수익 재계산
D. S/A/B/C 등급 자동 분류 (C급 = 리라이팅 or 삭제 대상)
E. docs/data/posts.json에 분석 필드 업데이트
F. logs/analytics_report.json에 요약 리포트 저장

등급 기준 (30일 GSC 데이터 기준):
  S: composite_score ≥ 200  — 최상위 성과, 시리즈 확장 권장
  A: composite_score ≥ 50   — 양호, 유지 관리
  B: composite_score ≥ 15   — 기본 성과, 개선 가능
  C: composite_score < 15   — 성과 미흡, 리라이팅/삭제 검토
  (14일 미만 신규 포스트는 자동으로 B 이상 보장)

CLI 사용법:
  python blog_analytics.py              # 전체 분석 + posts.json 업데이트
  python blog_analytics.py --dry        # 미리보기만 (파일 수정 없음)
  python blog_analytics.py --limit 20   # 최신 20개 포스트만 처리
  python blog_analytics.py --report     # 성과 리포트만 출력 (업데이트 없음)
"""

import argparse
import json
import re
import logging
import os
import sys
from datetime import datetime, timedelta
from typing import Optional

import requests

# ──────────────────────────────────────────────────────────────────────────────
# 로거 설정
# ──────────────────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)

# ──────────────────────────────────────────────────────────────────────────────
# 경로 상수
# ──────────────────────────────────────────────────────────────────────────────
_DIR = os.path.dirname(__file__)
_POSTS_JSON = os.path.join(_DIR, "..", "docs", "data", "posts.json")
_ANALYTICS_LOG = os.path.join(_DIR, "logs", "analytics_report.json")
_ANALYTICS_EXPORT = os.path.join(_DIR, "..", "docs", "data", "analytics_summary.json")

BLOGGER_API_BASE = "https://www.googleapis.com/blogger/v3"
GSC_API_BASE = "https://searchconsole.googleapis.com/webmasters/v3"
TOKEN_URL = "https://oauth2.googleapis.com/token"

# ──────────────────────────────────────────────────────────────────────────────
# CPC 테이블 (dashboard_exporter._cpc_for_category 와 동기화)
# ──────────────────────────────────────────────────────────────────────────────
_CPC_MAP: dict[str, float] = {
    "법률": 3.2, "부동산": 2.8, "금융": 2.5, "건강": 1.8,
    "기술": 1.5, "교육": 1.3, "여행": 1.2, "스포츠": 1.1, "쇼핑": 0.9,
}
_DEFAULT_CPC = 0.9
_ADSENSE_CTR = 0.025  # AdSense 평균 CTR 2.5%


# ──────────────────────────────────────────────────────────────────────────────
# OAuth 토큰 발급 (Blogger / GSC 공용)
# ──────────────────────────────────────────────────────────────────────────────

def _get_oauth_token(client_id: str, client_secret: str, refresh_token: str) -> Optional[str]:
    """Google OAuth2 refresh_token으로 access_token을 발급합니다."""
    if not client_id or not refresh_token:
        return None
    try:
        resp = requests.post(
            TOKEN_URL,
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
            timeout=15,
        )
        if resp.status_code == 200:
            return resp.json().get("access_token")
        logger.warning(f"OAuth 토큰 발급 실패: HTTP {resp.status_code}")
        return None
    except Exception as exc:
        logger.debug(f"OAuth 토큰 오류: {exc}")
        return None


# ──────────────────────────────────────────────────────────────────────────────
# Feature A: Blogger API 실제 조회수 수집
# ──────────────────────────────────────────────────────────────────────────────

def fetch_blogger_pageviews(blog_id: str, token: str) -> dict[str, int]:
    """
    Blogger API로 블로그 전체 조회수를 수집합니다.
    반환값: {"total_30d": 12345, "total_7d": 3456, "total_1d": 567}
    실패 시 모두 0 반환.
    """
    if not blog_id or not token:
        logger.debug("BLOGGER_BLOG_ID 또는 토큰 없음 — Blogger 조회수 수집 생략")
        return {"total_30d": 0, "total_7d": 0, "total_1d": 0}

    headers = {"Authorization": f"Bearer {token}"}
    result: dict[str, int] = {"total_30d": 0, "total_7d": 0, "total_1d": 0}

    # 요청 파라미터는 30DAYS/7DAYS지만 응답의 timeRange는 THIRTY_DAYS/SEVEN_DAYS 형식이라
    # 둘을 == 로 비교하면 영원히 매칭되지 않아 조회수가 항상 0이 됐음 (2026-08-10 발견).
    # 한 번에 한 range만 요청하므로 응답 counts의 첫 항목을 그대로 쓴다.
    # ("1DAYS"는 Blogger가 지원하지 않는 값이라 400을 냄 — 호출하지 않는다)
    for range_label, key in [("30DAYS", "total_30d"), ("7DAYS", "total_7d")]:
        try:
            url = f"{BLOGGER_API_BASE}/blogs/{blog_id}/pageviews"
            resp = requests.get(
                url,
                headers=headers,
                params={"range": range_label},
                timeout=15,
            )
            if resp.status_code == 200:
                counts = resp.json().get("counts", []) or []
                if counts:
                    result[key] = int(counts[0].get("count", 0) or 0)
                else:
                    logger.warning(f"Blogger 조회수 [{range_label}]: counts 비어 있음 — 통계 미집계 상태일 수 있음")
            elif resp.status_code == 403:
                logger.warning("Blogger 조회수 API 권한 없음 (블로그 소유자 확인 필요)")
                break
            else:
                logger.warning(f"Blogger 조회수 [{range_label}]: HTTP {resp.status_code} — {resp.text[:150]}")
        except Exception as exc:
            logger.warning(f"Blogger 조회수 API 오류 [{range_label}]: {exc}")

    logger.info(
        f"Blogger 실제 조회수 — 30일: {result['total_30d']:,} | 7일: {result['total_7d']:,}"
    )
    return result


# ──────────────────────────────────────────────────────────────────────────────
# Feature A/B: GSC 페이지별 데이터 수집
# ──────────────────────────────────────────────────────────────────────────────

def fetch_gsc_page_data(
    site_url: str,
    token: str,
    days: int = 30,
    row_limit: int = 500,
) -> dict[str, dict]:
    """
    GSC API에서 페이지(URL)별 클릭/노출/CTR/순위를 수집합니다.
    반환값: {
      "https://blog.com/post1": {"clicks": 5, "impressions": 230, "ctr": 2.17, "position": 8.3},
      ...
    }
    """
    if not site_url or not token:
        return {}

    end_date = datetime.now() - timedelta(days=3)  # GSC는 3일 지연
    start_date = end_date - timedelta(days=days)

    payload = {
        "startDate": start_date.strftime("%Y-%m-%d"),
        "endDate": end_date.strftime("%Y-%m-%d"),
        "dimensions": ["page"],
        "rowLimit": row_limit,
        "orderBy": [{"fieldName": "clicks", "sortOrder": "DESCENDING"}],
    }

    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    def _query(property_id: str):
        encoded = requests.utils.quote(property_id, safe="")
        u = f"{GSC_API_BASE}/sites/{encoded}/searchAnalytics/query"
        try:
            return requests.post(u, json=payload, headers=headers, timeout=30)
        except Exception as exc:
            logger.warning(f"GSC 페이지 데이터 요청 실패 ({property_id}): {exc}")
            return None

    resp = _query(site_url)

    # 커스텀 도메인이 "도메인 속성"(sc-domain:)으로 등록된 경우 URL-프리픽스 형식은
    # 403을 반환함 — netloc만 뽑아 sc-domain: 형식으로 한 번 더 시도.
    if resp is not None and resp.status_code == 403:
        # 등록 도메인 기준 (blog.hoguwhat.com → sc-domain:hoguwhat.com). site_hosts 참고.
        from site_hosts import domain_property_for
        domain_property = domain_property_for(site_url)
        if domain_property.startswith("sc-domain:"):
            logger.info(f"GSC URL-프리픽스 속성 403 — 도메인 속성으로 재시도: {domain_property}")
            retry_resp = _query(domain_property)
            if retry_resp is not None and retry_resp.status_code == 200:
                resp = retry_resp

    if resp is None:
        return {}
    if resp.status_code == 403:
        logger.warning(f"GSC 권한 없음 ({site_url}) — Search Console에 사이트 등록/속성 유형(도메인 vs URL-프리픽스) 확인")
        return {}
    if resp.status_code != 200:
        logger.debug(f"GSC 페이지 데이터 오류: HTTP {resp.status_code}")
        return {}

    rows = resp.json().get("rows", [])
    page_data: dict[str, dict] = {}
    for row in rows:
        page_url = row.get("keys", [""])[0]
        if page_url:
            page_data[page_url] = {
                "clicks": int(row.get("clicks", 0)),
                "impressions": int(row.get("impressions", 0)),
                "ctr": round(row.get("ctr", 0) * 100, 2),
                "position": round(row.get("position", 0), 1),
            }

    logger.info(f"GSC 페이지별 데이터 수집: {len(page_data)}개 URL")
    return page_data


# ──────────────────────────────────────────────────────────────────────────────
# Feature B/C: 포스트별 추정 조회수 계산
# ──────────────────────────────────────────────────────────────────────────────

def _normalize_url(url: str) -> str:
    """URL 비교용 정규화 — 스킴·www·트레일링 슬래시·쿼리 차이를 흡수합니다.

    GSC가 돌려주는 URL과 posts.json의 blogUrl이 문자열로 정확히 같아야만
    매칭되던 구조라, 커스텀 도메인 전환(blogspot→자체도메인)이나 www 유무
    차이만으로도 성과가 전부 0으로 집계될 수 있었습니다.
    """
    if not url:
        return ""
    from urllib.parse import urlparse
    try:
        p = urlparse(url.strip())
    except Exception:
        return url.strip().lower()
    # 옛 주소(www.hoguwhat.com·hoguwhat1.blogspot.com)는 지금 주소로 맞춥니다 (2027-01-02)
    from site_hosts import canonical_host
    netloc = canonical_host(p.netloc or "").removeprefix("www.")
    path = (p.path or "").rstrip("/")
    return f"{netloc}{path}" if netloc else path


def _build_gsc_lookup(gsc_page_data: dict[str, dict]) -> dict[str, dict]:
    """정규화 키로 조회 가능한 GSC 데이터 사본을 만듭니다."""
    return {_normalize_url(u): v for u, v in (gsc_page_data or {}).items() if u}


_POST_URL_RE = re.compile(r"/\d{4}/\d{2}/[^/]+\.html$")
_URL_DATE_RE = re.compile(r"/(\d{4})/(\d{2})/")


def _url_year_month(url: str) -> tuple[int, int] | None:
    """Blogger 글 URL(/YYYY/MM/slug.html)에서 발행 연·월을 뽑습니다. 없으면 None."""
    from urllib.parse import urlparse
    try:
        m = _URL_DATE_RE.search(urlparse((url or "").strip()).path or "")
    except Exception:
        return None
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def _tracking_start_year_month(posts: list[dict]) -> tuple[int, int] | None:
    """posts.json에 남아 있는 가장 이른 글의 연·월 — 자동화가 추적을 시작한 시점.

    이 달보다 앞선 URL은 우리가 등록·관리한 적이 없는 레거시 글입니다. 매일
    조회하는 블로그에는 그런 옛 글이 남아 있을 수 있고, posts.json에 없으니
    URL 조인이 될 수 없습니다. 그런 URL을 '글 URL이 있는데 조인 0'으로 세면
    영원히 gsc_url_mismatch로 남습니다 (2026-12-09 AIOPS-216, b안).
    """
    months: list[tuple[int, int]] = []
    for p in posts or []:
        head = str(p.get("date") or "")[:7]
        try:
            y, m = head.split("-")
            months.append((int(y), int(m)))
        except ValueError:
            continue
    return min(months) if months else None


def _is_post_url(url: str) -> bool:
    """Blogger 글 URL(/YYYY/MM/slug.html)인지. 홈·라벨·검색·고정 페이지는 제외합니다.

    GSC page 차원은 글이 아닌 URL(홈, /search/label/…)도 돌려주므로, 그런 URL이
    '글과 매칭 안 됨'으로 세어지면 URL 조인이 정상이어도 불일치로 오판합니다.
    """
    from urllib.parse import urlparse
    try:
        return bool(_POST_URL_RE.search(urlparse((url or "").strip()).path or ""))
    except Exception:
        return False


def estimate_post_pageviews(
    post_url: str,
    gsc_page_data: dict[str, dict],
    total_blog_views_30d: int,
    total_gsc_clicks: int,
    total_posts: int,
) -> int:
    """
    포스트 1개의 추정 조회수(30일)를 계산합니다.

    공식:
      GSC 데이터 있음: blog_total × (post_clicks / all_clicks)
      GSC 데이터 없음: blog_total / total_posts (균등 배분)
      Blogger API 조회수 없음: GSC 클릭 × 경험적 배율(15배)
    """
    post_gsc = gsc_page_data.get(post_url)
    if post_gsc is None:
        post_gsc = _build_gsc_lookup(gsc_page_data).get(_normalize_url(post_url), {})
    post_clicks = post_gsc.get("clicks", 0)

    if total_blog_views_30d > 0 and total_gsc_clicks > 0:
        # 비례 배분: 해당 포스트의 GSC 클릭 비중 × 전체 블로그 조회수
        ratio = post_clicks / total_gsc_clicks
        return max(1, int(total_blog_views_30d * ratio))
    elif total_blog_views_30d > 0 and total_posts > 0:
        # GSC 클릭 없으면 균등 배분
        return max(1, int(total_blog_views_30d / total_posts))
    elif post_clicks > 0:
        # Blogger 조회수 없을 때: 검색 클릭 × 15 (경험적 배율)
        return post_clicks * 15
    else:
        # 최소 추정 (포스트 나이 기반: 30일 지나면 80뷰/일 × 30일)
        return 0


# ──────────────────────────────────────────────────────────────────────────────
# Feature D: S/A/B/C 등급 분류
# ──────────────────────────────────────────────────────────────────────────────

def calculate_grade(
    clicks: int,
    impressions: int,
    ctr: float,
    position: float,
    estimated_views: int,
    post_date_str: str,
) -> tuple[str, float, str]:
    """
    포스트 성과 등급을 계산합니다.

    반환값: (grade, score, action_hint)
    grade: "S" | "A" | "B" | "C"
    score: composite score
    action_hint: 권장 조치 설명
    """
    today = datetime.now()
    try:
        post_date = datetime.strptime(post_date_str, "%Y-%m-%d")
        age_days = max(0, (today - post_date).days)
    except ValueError:
        age_days = 30  # 날짜 파싱 실패 시 30일로 간주

    # ── 복합 점수 계산 ─────────────────────────────────────────────────────
    # 클릭: 수익 직결 (가중치 최고)
    score = clicks * 15.0
    # 노출: 잠재 트래픽
    score += impressions * 0.05
    # CTR: 콘텐츠 매력도
    score += ctr * 3.0
    # 1페이지 진입 보너스 (순위 1~10위)
    if 1.0 <= position <= 10.0:
        score += 20.0
    # 추정 조회수 보조 지표
    score += estimated_views * 0.02

    # ── 나이 보정 ─────────────────────────────────────────────────────────
    # 14일 미만 신규 포스트는 데이터 축적 전: B 이상 보장
    if age_days < 14:
        score = max(score, 20.0)
    # 90일 이상 노출이 거의 없으면 C 확정
    if age_days >= 90 and impressions < 10:
        score = min(score, 10.0)

    score = round(score, 1)

    # ── 등급 판정 ─────────────────────────────────────────────────────────
    if score >= 200:
        grade = "S"
        hint = "최상위 성과 — 유사 주제 시리즈 포스트 확장 권장"
    elif score >= 50:
        grade = "A"
        hint = "양호 — 내부 링크 강화 및 제목 A/B 테스트 고려"
    elif score >= 15:
        grade = "B"
        hint = "기본 성과 — 키워드 최적화 및 콘텐츠 보강 검토"
    else:
        if age_days < 14:
            grade = "B"
            hint = f"신규 포스트 ({age_days}일) — 데이터 축적 대기 중"
        else:
            grade = "C"
            hint = "성과 미흡 — 리라이팅 또는 삭제 검토 대상"

    return grade, score, hint


# ──────────────────────────────────────────────────────────────────────────────
# Feature C: 수익 재계산
# ──────────────────────────────────────────────────────────────────────────────

def _domain_of(url: str) -> str:
    """수익 매칭용 도메인 (www·스킴 제거)."""
    host = str(url or "").split("//")[-1].split("/")[0].lower()
    return host[4:] if host.startswith("www.") else host


def calculate_revenue(
    estimated_views_30d: int,
    adsense_category: str,
    cpc: float = 0.0,
    real_rpm: float = 0.0,
) -> dict[str, float]:
    """
    실제 조회수 기반 수익을 재계산합니다.
    반환값: {"estimated30d": 1.23, "estimatedMonthly": 1.23, "cpc": 0.9}

    real_rpm(AdSense 실측 RPM)이 있으면 CPC×가정CTR 대신 실측을 씁니다 —
    카테고리 CPC 표는 가정값이라 실제 수익과 자릿수가 다를 수 있습니다.
    """
    if real_rpm and real_rpm > 0:
        revenue_30d = round(estimated_views_30d / 1000 * real_rpm, 4)
        return {
            "estimated30d": revenue_30d,
            "estimatedMonthly": revenue_30d,
            "cpc": 0.0,
            "rpm": round(real_rpm, 2),
            "revenueSource": "adsense",
            "estimatedClicks30d": round(estimated_views_30d * _ADSENSE_CTR, 1),
        }

    effective_cpc = cpc if cpc > 0 else _CPC_MAP.get(adsense_category, _DEFAULT_CPC)
    clicks = estimated_views_30d * _ADSENSE_CTR
    revenue_30d = round(clicks * effective_cpc, 4)
    return {
        "estimated30d": revenue_30d,
        "estimatedMonthly": revenue_30d,  # 30일 = 월 수익
        "cpc": round(effective_cpc, 2),
        "revenueSource": "estimate",
        "estimatedClicks30d": round(clicks, 1),
    }


# ──────────────────────────────────────────────────────────────────────────────
# posts.json 읽기/쓰기
# ──────────────────────────────────────────────────────────────────────────────

def load_posts(limit: int = 0) -> list[dict]:
    """docs/data/posts.json을 로드합니다."""
    if not os.path.exists(_POSTS_JSON):
        logger.warning(f"posts.json 없음: {_POSTS_JSON}")
        return []
    with open(_POSTS_JSON, encoding="utf-8") as f:
        posts = json.load(f)
    if limit > 0:
        posts = posts[:limit]
    logger.info(f"posts.json 로드: {len(posts)}개 포스트")
    return posts


def save_posts(posts: list[dict]) -> None:
    """docs/data/posts.json에 저장합니다."""
    os.makedirs(os.path.dirname(_POSTS_JSON), exist_ok=True)
    with open(_POSTS_JSON, "w", encoding="utf-8") as f:
        json.dump(posts, f, ensure_ascii=False, indent=2)
    logger.info(f"posts.json 저장 완료: {len(posts)}개")


# ──────────────────────────────────────────────────────────────────────────────
# 리포트 저장
# ──────────────────────────────────────────────────────────────────────────────

def save_analytics_report(report: dict) -> None:
    """분석 결과를 logs/analytics_report.json 및 docs/data/analytics_summary.json에 저장합니다."""
    os.makedirs(os.path.dirname(_ANALYTICS_LOG), exist_ok=True)
    with open(_ANALYTICS_LOG, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    os.makedirs(os.path.dirname(_ANALYTICS_EXPORT), exist_ok=True)
    with open(_ANALYTICS_EXPORT, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    logger.info(f"분석 리포트 저장: {_ANALYTICS_LOG}")


# ──────────────────────────────────────────────────────────────────────────────
# 메인 실행 함수
# ──────────────────────────────────────────────────────────────────────────────

def run_analytics(
    dry_run: bool = False,
    limit: int = 0,
    report_only: bool = False,
) -> dict:
    """
    블로그 성과 분석 메인 함수.
    반환값: 분석 결과 요약 딕셔너리
    """
    # ── 설정 로드 ────────────────────────────────────────────────────────────
    # 3개 블로그는 같은 Google 계정 소유라 OAuth 자격증명(client_id/secret/refresh_token)은
    # 공용이지만, blog_id(Blogger 숫자 ID)와 gsc_site_url은 블로그마다 다름.
    # 예전에는 blogs.json을 무시하고 단일 BLOGGER_BLOG_ID/GSC_SITE_URL만 써서
    # blog2·blog3 포스트는 항상 조회수 0으로 처리되던 버그가 있었음 — 블로그별로 분리 수집.
    try:
        from config import (  # noqa: PLC0415
            BLOGGER_CLIENT_ID, BLOGGER_CLIENT_SECRET, BLOGGER_REFRESH_TOKEN,
            BLOGGER_BLOG_ID, GSC_SITE_URL, get_blog_configs,
        )
        client_id = BLOGGER_CLIENT_ID or ""
        client_secret = BLOGGER_CLIENT_SECRET or ""
        refresh_token = BLOGGER_REFRESH_TOKEN or ""
        default_blog_id = BLOGGER_BLOG_ID or ""
        default_gsc_site_url = GSC_SITE_URL or ""
        blog_configs = get_blog_configs() or [{
            "id": "blog1", "blog_id": default_blog_id, "gsc_site_url": default_gsc_site_url,
        }]
    except ImportError:
        client_id = os.getenv("GOOGLE_CLIENT_ID", "")
        client_secret = os.getenv("GOOGLE_CLIENT_SECRET", "")
        refresh_token = os.getenv("GOOGLE_REFRESH_TOKEN", "")
        default_blog_id = os.getenv("BLOGGER_BLOG_ID", "")
        default_gsc_site_url = os.getenv("GSC_SITE_URL", "")
        blog_configs = [{"id": "blog1", "blog_id": default_blog_id, "gsc_site_url": default_gsc_site_url}]

    # ── OAuth 토큰 (공용) ────────────────────────────────────────────────────
    token = _get_oauth_token(client_id, client_secret, refresh_token)
    if not token:
        logger.warning("OAuth 토큰 발급 실패 — Blogger/GSC 데이터 없이 기본값으로 등급 분류")

    # ── posts.json 로드 후 블로그별 그룹화 ──────────────────────────────────
    posts = load_posts(limit)
    if not posts:
        return {"error": "posts.json 없음 또는 빈 파일"}

    posts_by_blog: dict[str, list[dict]] = {}
    for post in posts:
        bid = post.get("blogId") or "blog1"
        posts_by_blog.setdefault(bid, []).append(post)

    # ── 블로그별로 실제 조회수·GSC 데이터 수집 ──────────────────────────────
    grade_counts: dict[str, int] = {"S": 0, "A": 0, "B": 0, "C": 0}
    # AdSense 실측 RPM이 있으면 CPC 가정 대신 실제 값으로 수익을 계산합니다.
    # 권한·데이터가 없으면 빈 dict이고, 기존 추정 로직이 그대로 돌아갑니다.
    try:
        from adsense_revenue import load_real_rpm
        _real_rpm = load_real_rpm()
    except Exception as exc:            # 수익 연동 실패가 분석 전체를 막으면 안 됨
        logger.debug(f"실측 RPM 로드 생략: {exc}")
        _real_rpm = {}
    if _real_rpm:
        logger.info(f"💰 AdSense 실측 RPM 적용: {len(_real_rpm)}개 도메인")
    total_revenue_30d = 0.0
    total_blog_views_30d_all = 0
    total_blog_views_7d_all = 0
    total_gsc_clicks_all = 0
    rewrite_targets: list[dict] = []
    top_performers: list[dict] = []
    updated_posts: list[dict] = []
    blog_breakdown: dict[str, dict] = {}
    # 글작성 고도화 실험(카테고리별 도입부 후킹) 효과 비교용 — content_generator.py의
    # _detect_content_category()가 남긴 태그별로 등급 분포를 집계
    content_category_breakdown: dict[str, dict] = {}
    # 검색의도별 성과 — 어떤 의도의 글이 실제로 잘 나가는지 비교용 (search_intent.py)
    search_intent_breakdown: dict[str, dict] = {}
    total_gsc_urls_seen = 0   # GSC가 돌려준 URL 총 개수 (블로그 전체 누적)
    # URL 조인 자체의 건전성 — '노출이 붙은 글 비율'(gscMatchRate)과 별개로 센다.
    # 검색 유입이 거의 없으면 조인이 정상이어도 gscMatchRate는 0이 된다 (2026-12-08 AIOPS-216).
    gsc_post_urls_seen = 0
    gsc_urls_joined = 0
    gsc_unmatched_post_urls: list[str] = []
    # 추적 시작 이전 달의 글 URL — 집계에서 빼되, 몇 건이었는지는 남겨 둡니다.
    gsc_pre_tracking_url_count = 0
    gsc_pre_tracking_urls: list[str] = []
    tracking_start = _tracking_start_year_month(posts)
    any_gsc_data = False

    cfg_by_id = {c.get("id", "blog1"): c for c in blog_configs}
    for bid, blog_posts in posts_by_blog.items():
        cfg = cfg_by_id.get(bid, {"blog_id": default_blog_id, "gsc_site_url": default_gsc_site_url})
        blog_numeric_id = cfg.get("blog_id") or default_blog_id
        gsc_site_url = cfg.get("gsc_site_url") or default_gsc_site_url

        blogger_views = fetch_blogger_pageviews(blog_numeric_id, token or "")
        blog_views_30d = blogger_views["total_30d"]

        gsc_page_data: dict[str, dict] = {}
        if gsc_site_url and token:
            gsc_page_data = fetch_gsc_page_data(gsc_site_url, token)
        blog_gsc_clicks = sum(d["clicks"] for d in gsc_page_data.values())
        if gsc_page_data:
            any_gsc_data = True

        total_blog_views_30d_all += blog_views_30d
        total_blog_views_7d_all += blogger_views["total_7d"]
        total_gsc_clicks_all += blog_gsc_clicks

        gsc_lookup = _build_gsc_lookup(gsc_page_data)
        total_gsc_urls_seen += len(gsc_page_data or {})
        _post_keys = {_normalize_url(p.get("blogUrl", "")) for p in blog_posts if p.get("blogUrl")}
        for _u in (gsc_page_data or {}):
            if not _is_post_url(_u):
                continue
            if _normalize_url(_u) in _post_keys:
                gsc_post_urls_seen += 1
                gsc_urls_joined += 1
                continue
            _ym = _url_year_month(_u)
            if tracking_start and _ym and _ym < tracking_start:
                # 추적 시작 전 레거시 글 — 조인 실패가 아니라 애초에 대상이 아님
                gsc_pre_tracking_url_count += 1
                if len(gsc_pre_tracking_urls) < 10:
                    gsc_pre_tracking_urls.append(_u)
                continue
            gsc_post_urls_seen += 1
            if len(gsc_unmatched_post_urls) < 10:
                gsc_unmatched_post_urls.append(_u)
        blog_bd = {"posts": len(blog_posts), "grade_counts": {"S": 0, "A": 0, "B": 0, "C": 0},
                   "pageviews30d": blog_views_30d, "gscClicks30d": blog_gsc_clicks}

        for post in blog_posts:
            post_url = post.get("blogUrl", "")
            category = post.get("adsenseCategory", "일반")
            content_category = post.get("contentCategory", "")
            post_intent = post.get("searchIntent", "")
            cpc = float(post.get("estimatedCPC", 0))
            post_date = post.get("date", "2020-01-01")

            gsc_info = gsc_page_data.get(post_url)
            if gsc_info is None:
                gsc_info = gsc_lookup.get(_normalize_url(post_url), {})
            clicks = gsc_info.get("clicks", 0)
            impressions = gsc_info.get("impressions", 0)
            ctr = gsc_info.get("ctr", 0.0)
            position = gsc_info.get("position", 0.0)

            est_views = estimate_post_pageviews(
                post_url, gsc_page_data, blog_views_30d,
                blog_gsc_clicks, len(blog_posts)
            )

            grade, score, hint = calculate_grade(
                clicks, impressions, ctr, position, est_views, post_date
            )

            revenue = calculate_revenue(
                est_views, category, cpc,
                real_rpm=_real_rpm.get(_domain_of(post_url), 0.0),
            )
            total_revenue_30d += revenue["estimated30d"]

            post.update({
                "grade": grade,
                "gradeScore": score,
                "gradeHint": hint,
                "gscClicks30d": clicks,
                "gscImpressions30d": impressions,
                "gscCTR30d": ctr,
                "gscPosition30d": position,
                "estimatedPageviews30d": est_views,
                "estimatedRevenue30d": revenue["estimated30d"],
                "revenueUpdatedAt": datetime.now().strftime("%Y-%m-%d"),
            })
            updated_posts.append(post)
            grade_counts[grade] += 1
            blog_bd["grade_counts"][grade] += 1

            if content_category:
                cc_bd = content_category_breakdown.setdefault(
                    content_category, {"posts": 0, "grade_counts": {"S": 0, "A": 0, "B": 0, "C": 0}, "totalPageviews30d": 0}
                )
                cc_bd["posts"] += 1
                cc_bd["grade_counts"][grade] += 1
                cc_bd["totalPageviews30d"] += est_views

            if post_intent:
                si_bd = search_intent_breakdown.setdefault(
                    post_intent, {"posts": 0, "grade_counts": {"S": 0, "A": 0, "B": 0, "C": 0},
                                  "totalPageviews30d": 0, "totalClicks30d": 0}
                )
                si_bd["posts"] += 1
                si_bd["grade_counts"][grade] += 1
                si_bd["totalPageviews30d"] += est_views
                si_bd["totalClicks30d"] += clicks

            if grade == "C":
                rewrite_targets.append({
                    "id": post.get("id", ""), "blogId": bid,
                    "title": post.get("title", ""),
                    "keyword": post.get("keyword", ""),
                    "blogUrl": post_url,
                    "score": score,
                    "date": post_date,
                    "clicks30d": clicks,
                    "impressions30d": impressions,
                    "hint": hint,
                })
            elif grade == "S":
                top_performers.append({
                    "id": post.get("id", ""), "blogId": bid,
                    "title": post.get("title", ""),
                    "keyword": post.get("keyword", ""),
                    "blogUrl": post_url,
                    "score": score,
                    "clicks30d": clicks,
                    "impressions30d": impressions,
                    "revenue30d": revenue["estimated30d"],
                })

        blog_breakdown[bid] = blog_bd

    # 성과 순 정렬
    rewrite_targets.sort(key=lambda x: x["score"])
    top_performers.sort(key=lambda x: -x["score"])

    # ── 요약 리포트 생성 ─────────────────────────────────────────────────────
    report = {
        "generatedAt": datetime.now().isoformat(),
        "period": "30days",
        "totalPosts": len(posts),
        "bloggerPageviews30d": total_blog_views_30d_all,
        "bloggerPageviews7d": total_blog_views_7d_all,
        "totalGscClicks30d": total_gsc_clicks_all,
        "totalEstimatedRevenue30d": round(total_revenue_30d, 4),
        "totalEstimatedRevenueMonthly": round(total_revenue_30d, 4),
        # 수익이 실측(AdSense RPM)인지 CPC 가정 추정인지 — 대시보드가 구분해 표시
        "revenueSource": "adsense" if _real_rpm else "estimate",
        "revenueRpmDomains": len(_real_rpm),
        "gradeDistribution": grade_counts,
        "gradePercentage": {
            g: round(cnt / len(posts) * 100, 1)
            for g, cnt in grade_counts.items()
        },
        "blogBreakdown": blog_breakdown,
        "contentCategoryBreakdown": content_category_breakdown,
        "searchIntentBreakdown": search_intent_breakdown,
        "rewriteTargets": rewrite_targets[:20],       # 상위 20개 C급
        "topPerformers": top_performers[:10],           # 상위 10개 S급
        "dataSource": {
            "bloggerApi": total_blog_views_30d_all > 0,
            "gscPageData": any_gsc_data,
            "gscUrlsMatched": sum(1 for p in posts if p.get("grade") and p.get("gscClicks30d", 0) > 0),
            # GSC가 데이터를 돌려줬는데 우리 글과 매칭된 비율 — 도메인 전환·URL 형식
            # 불일치로 성과가 조용히 0으로 집계되는 것을 감지하기 위한 지표
            "gscUrlsSeen": total_gsc_urls_seen,
            "gscPostUrlsSeen": gsc_post_urls_seen,
            "gscUrlsJoined": gsc_urls_joined,
            "gscUnmatchedPostUrls": gsc_unmatched_post_urls,
            # 추적 시작(가장 이른 posts.json 글) 이전 달이라 집계에서 뺀 URL.
            # 도메인 전환 사고가 아니라 우리가 관리하지 않은 옛 글입니다.
            "gscTrackingStart": f"{tracking_start[0]:04d}-{tracking_start[1]:02d}" if tracking_start else "",
            "gscPreTrackingUrls": gsc_pre_tracking_url_count,
            "gscPreTrackingUrlExamples": gsc_pre_tracking_urls,
            "gscMatchRate": round(
                sum(1 for p in posts if p.get("gscImpressions30d", 0) > 0) / len(posts) * 100, 1
            ) if posts else 0.0,
            "postsWithoutUrl": sum(1 for p in posts if not p.get("blogUrl")),
        },
    }

    # ── 결과 출력 ────────────────────────────────────────────────────────────
    logger.info("\n" + "="*60)
    logger.info(f"  블로그 성과 분석 결과")
    logger.info("="*60)
    logger.info(f"  분석 포스트: {len(posts)}개")
    logger.info(f"  Blogger 실제 조회수(30일, 전체 블로그 합산): {total_blog_views_30d_all:,}회")
    logger.info(f"  GSC 총 클릭(30일, 전체 블로그 합산): {total_gsc_clicks_all:,}회")
    logger.info(f"  추정 월 수익: ${total_revenue_30d:.2f} USD")
    logger.info(f"  등급 분포:")
    for g in ["S", "A", "B", "C"]:
        cnt = grade_counts[g]
        pct = cnt / len(posts) * 100 if posts else 0
        bar = "█" * min(cnt, 30)
        label = {"S": "최우수", "A": "양호", "B": "기본", "C": "요주의"}[g]
        logger.info(f"    {g} ({label}): {cnt}개 ({pct:.0f}%) {bar}")
    logger.info(f"  C급 리라이팅 대상: {len(rewrite_targets)}개")
    if rewrite_targets[:3]:
        for t in rewrite_targets[:3]:
            logger.info(f"    ⚠️  [{t['title'][:30]}] score={t['score']}")
    if top_performers[:3]:
        logger.info(f"  S급 최고 성과:")
        for t in top_performers[:3]:
            logger.info(f"    ⭐ [{t['title'][:30]}] score={t['score']} clicks={t['clicks30d']}")
    logger.info("="*60 + "\n")

    # ── 저장 ─────────────────────────────────────────────────────────────────
    if not dry_run and not report_only:
        save_posts(updated_posts)
        save_analytics_report(report)
        logger.info("✅ posts.json 및 analytics_summary.json 업데이트 완료")
    elif report_only:
        save_analytics_report(report)
        logger.info("📊 분석 리포트만 저장 (posts.json 미변경)")
    else:
        logger.info("🔍 --dry 모드: 실제 파일 변경 없음")

    return report


# ──────────────────────────────────────────────────────────────────────────────
# CLI 엔트리포인트
# ──────────────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="블로그 성과 분석 — Blogger 조회수 + GSC + S/A/B/C 등급",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
사용 예:
  python blog_analytics.py              # 전체 분석 + posts.json 업데이트
  python blog_analytics.py --dry        # 미리보기만 (파일 변경 없음)
  python blog_analytics.py --limit 30   # 최신 30개만 처리
  python blog_analytics.py --report     # 리포트 저장만 (posts.json 유지)
        """,
    )
    parser.add_argument("--dry", action="store_true", help="미리보기 모드 (파일 변경 없음)")
    parser.add_argument("--limit", type=int, default=0, help="처리할 최대 포스트 수 (0=전체)")
    parser.add_argument("--report", action="store_true", help="리포트 저장만 (posts.json 유지)")
    args = parser.parse_args()

    result = run_analytics(
        dry_run=args.dry,
        limit=args.limit,
        report_only=args.report,
    )

    if "error" in result:
        print(f"❌ 오류: {result['error']}")
        sys.exit(1)

    print(f"\n✅ 분석 완료: {result['totalPosts']}개 포스트")
    print(f"   등급: S={result['gradeDistribution']['S']} | A={result['gradeDistribution']['A']} | B={result['gradeDistribution']['B']} | C={result['gradeDistribution']['C']}")
    print(f"   추정 월 수익: ${result['totalEstimatedRevenueMonthly']:.2f} USD")
    print(f"   C급 리라이팅 대상: {len(result['rewriteTargets'])}개")
    if result['rewriteTargets']:
        print("   C급 포스트 목록:")
        for t in result['rewriteTargets'][:5]:
            print(f"     ⚠️  {t['title'][:50]}")


if __name__ == "__main__":
    main()
