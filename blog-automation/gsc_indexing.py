"""구글 색인 가속 — 사이트맵 재제출 + 색인 상태 추적

발행 직후 검색 노출까지 걸리는 시간을 줄입니다:
  1. submit_sitemaps: 각 블로그의 sitemap.xml을 GSC에 (재)제출
     → 구글 크롤러가 새 글을 더 빨리 발견
  2. inspect_recent: URL 검사 API로 최근 발행 글의 색인 상태 확인
     → docs/data/index_status.json 리포트 (대시보드 표시용)

사용법:
  python gsc_indexing.py                 # 사이트맵 제출 + 최근 20건 검사
  python gsc_indexing.py --submit        # 사이트맵 제출만
  python gsc_indexing.py --inspect 30    # 색인 검사만 (최근 30건)
  python gsc_indexing.py --blog blog1    # 특정 블로그만

필요 권한: GOOGLE_REFRESH_TOKEN에 webmasters 스코프 (gsc_register와 동일)
"""

import argparse
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from urllib.parse import quote

import requests
from dotenv import load_dotenv
load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

TOKEN_URL = "https://oauth2.googleapis.com/token"
GSC_API_BASE = "https://www.googleapis.com/webmasters/v3"
INSPECT_API = "https://searchconsole.googleapis.com/v1/urlInspection/index:inspect"
_DOCS_DATA = os.path.join(os.path.dirname(__file__), "..", "docs", "data")


from site_hosts import canonical_url, domain_property_for


def _access_token() -> str | None:
    from config import BLOGGER_CLIENT_ID, BLOGGER_CLIENT_SECRET, BLOGGER_REFRESH_TOKEN
    try:
        resp = requests.post(TOKEN_URL, data={
            "client_id": BLOGGER_CLIENT_ID,
            "client_secret": BLOGGER_CLIENT_SECRET,
            "refresh_token": BLOGGER_REFRESH_TOKEN,
            "grant_type": "refresh_token",
        }, timeout=15)
        if resp.status_code == 200:
            return resp.json().get("access_token")
        logger.error(f"토큰 발급 실패: {resp.status_code} {resp.text[:200]}")
    except Exception as e:
        logger.error(f"토큰 요청 오류: {e}")
    return None


def _site_url_for(cfg: dict) -> str:
    """블로그 설정에서 GSC 사이트 URL을 결정합니다."""
    site = (cfg.get("gsc_site_url") or cfg.get("url") or "").strip()
    # 설정(BLOGS_CONFIG Secret 포함)에 옛 주소가 남아 있어도 지금 주소로 씁니다.
    # 2026-12-28 blog1 도메인 변경 뒤 www 주소로 사이트맵·검사를 하던 문제 (site_hosts 참고)
    site = canonical_url(site)
    if site and not site.endswith("/"):
        site += "/"
    return site


def _domain_property_for(site_url: str) -> str:
    """URL-프리픽스 사이트 URL에서 도메인 속성(sc-domain:) 식별자를 만듭니다.

    커스텀 도메인은 Search Console에 도메인 속성으로 등록된 경우가 많아
    (예: hoguwhat.com), URL-프리픽스 형식(https://www.hoguwhat.com/)으로
    호출하면 403이 남 — 이 경우 sc-domain: 형식으로 재시도해야 함.
    """
    # 2027-01-02: 'www.'만 떼던 규칙은 blog.hoguwhat.com 을
    # sc-domain:blog.hoguwhat.com 으로 만들어 실제 속성(sc-domain:hoguwhat.com)을
    # 못 찾았습니다. 등록 도메인 기준으로 만듭니다.
    return domain_property_for(site_url)


def _is_scope_error(text: str) -> bool:
    """403이 권한(스코프) 부족 때문인지 판별합니다.

    같은 403이라도 원인이 둘입니다: (a) 토큰에 쓰기 권한이 없음,
    (b) 속성 유형이 URL-프리픽스가 아니라 도메인 속성임.

    두 응답 모두 "permission"이라는 단어를 담고 있어, 그 단어로 판별하면
    (b)를 (a)로 오해합니다. 실제로 그랬습니다 — blog1은 sc-domain 속성인데
    URL-프리픽스로 제출해 403을 받았고, 메시지의 "sufficient permission for
    site"를 스코프 부족으로 읽어 도메인 속성 재시도를 건너뛰었습니다.
    토큰에는 쓰기 권한(webmasters)이 멀쩡히 있었는데도요 (2026-08-22 확인).

      (a) 스코프: "Request had insufficient authentication scopes."
                  reason=ACCESS_TOKEN_SCOPE_INSUFFICIENT
      (b) 속성:   "User does not have sufficient permission for site '...'"

    그래서 스코프에만 나타나는 표현으로 좁힙니다. 애매하면 (b)로 봐서
    재시도하는 편이 안전합니다 — 재시도는 멱등이고, 오진은 멀쩡한 권한을
    "재발급하세요"로 몰아갑니다.
    """
    low = (text or "").lower()
    return ("authentication scope" in low
            or "access_token_scope_insufficient" in low
            or "insufficientpermissions" in low)


def submit_sitemaps(blogs: list[dict], token: str | None = None) -> dict:
    """각 블로그의 sitemap.xml을 GSC에 (재)제출합니다. 멱등 — 반복 호출 안전."""
    token = token or _access_token()
    if not token:
        return {"submitted": 0, "failed": 0, "scopeDenied": 0}
    submitted = failed = scope_denied = 0
    for cfg in blogs:
        site = _site_url_for(cfg)
        name = cfg.get("name") or cfg.get("id", "?")
        if not site:
            logger.info(f"[{name}] 사이트 URL 없음 — 건너뜀 (blogs.json에 url 또는 gsc_site_url 설정)")
            continue
        sitemap = site + "sitemap.xml"

        def _submit(property_id: str):
            return requests.put(
                f"{GSC_API_BASE}/sites/{quote(property_id, safe='')}/sitemaps/{quote(sitemap, safe='')}",
                headers={"Authorization": f"Bearer {token}"}, timeout=20,
            )

        try:
            r = _submit(site)
            if r.status_code == 403 and not _is_scope_error(r.text):
                domain_property = _domain_property_for(site)
                logger.info(f"[{name}] URL-프리픽스 속성 403 — 도메인 속성으로 재시도: {domain_property}")
                r = _submit(domain_property)
            if r.status_code in (200, 204):
                logger.info(f"✅ [{name}] 사이트맵 제출: {sitemap}")
                submitted += 1
            elif r.status_code == 403 and _is_scope_error(r.text):
                # 속성 유형 문제로 오해하면 엉뚱한 곳을 고치게 됨 — 원인을 명시한다
                logger.error(
                    f"❌ [{name}] 사이트맵 제출 권한 없음 — refresh_token이 읽기 전용입니다. "
                    "로컬에서 get_refresh_token.py를 다시 실행해 "
                    "https://www.googleapis.com/auth/webmasters (읽기 전용 아님) 권한으로 재발급하세요."
                )
                scope_denied += 1
                failed += 1
            else:
                logger.warning(f"⚠️ [{name}] 사이트맵 제출 실패 [{r.status_code}]: {r.text[:150]}")
                failed += 1
        except Exception as e:
            logger.warning(f"⚠️ [{name}] 사이트맵 제출 오류: {e}")
            failed += 1
    if scope_denied:
        logger.error(
            f"🚨 사이트맵 {scope_denied}건이 권한 부족으로 제출되지 않았습니다 — "
            "구글이 새 글을 발견하지 못하는 직접 원인입니다"
        )
    return {"submitted": submitted, "failed": failed, "scopeDenied": scope_denied}


LIVE_POSTS_PATH = os.path.join(os.path.dirname(__file__), "..", "docs", "data", "live_posts.json")


def _load_live_urls() -> set[str]:
    """지금 '발행 상태'인 글 주소 (sync_live_posts.py가 만듭니다). 못 읽으면 빈 집합."""
    try:
        with open(os.path.normpath(LIVE_POSTS_PATH), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return set()
    urls = (data or {}).get("urls") if isinstance(data, dict) else None
    if not isinstance(urls, list):
        return set()
    out = set()
    for u in urls:
        if isinstance(u, dict):
            u = u.get("url")
        if isinstance(u, str) and u.strip():
            out.add(canonical_url(u.strip()).rstrip("/"))
    return out


def _recent_published(blogs: list[dict], limit: int) -> list[dict]:
    """레지스트리에서 최근 발행 글을 (블로그 설정과 함께) 반환합니다."""
    reg_path = os.path.join(os.path.dirname(__file__), "logs", "post_registry.json")
    try:
        registry = json.load(open(reg_path, encoding="utf-8"))
    except Exception:
        return []
    by_id = {b.get("id"): b for b in blogs}
    live = _load_live_urls()
    items = []
    skipped_not_live = 0
    for p in registry:
        if p.get("status") != "published" or not p.get("blogUrl"):
            continue
        # 기록에는 글을 올린 당시 주소가 남아 있습니다. 도메인을 바꾼 뒤에는
        # 옛 주소가 열리지 않으므로 지금 주소로 물어야 합니다 (2027-01-02).
        url = canonical_url(p["blogUrl"])
        # 비공개·삭제된 글(404)은 색인될 수 없으니 검사 몫에서 뺍니다.
        # 발행 상태 목록(live_posts.json)이 없거나 비어 있으면 거르지 않습니다.
        if live and url.rstrip("/") not in live:
            skipped_not_live += 1
            continue
        cfg = by_id.get(p.get("blogId")) or {}
        site = _site_url_for(cfg)
        if not site:
            # 블로그 매칭 실패 시 URL 도메인으로 추정
            from urllib.parse import urlparse
            u = urlparse(url)
            site = f"{u.scheme}://{u.netloc}/"
        items.append({
            "title": p.get("title", "")[:60],
            "url": url,
            "site": site,
            "blog": cfg.get("name") or p.get("blogId", "?"),
            "published_at": p.get("publishedAt") or p.get("createdAt", ""),
        })
    if skipped_not_live:
        logger.info(f"비공개·삭제된 글 {skipped_not_live}건은 색인 검사에서 뺐습니다")
    items.sort(key=lambda x: x.get("published_at") or "", reverse=True)
    pinned, rest = _split_watchlist(items)
    return pinned + _allocate_by_blog(rest, limit - len(pinned))


def _sample_spread(items: list[dict], limit: int) -> list[dict]:
    """최신 절반 + 오래된 글에서 고르게 절반을 뽑습니다.

    최신순으로만 자르면 검사 대상이 항상 1~2일 된 글뿐이라, 발행 직후에는
    원래 색인이 안 되는 게 정상이므로 "미색인 20건"이 무엇을 뜻하는지 알 수
    없습니다. 정작 궁금한 건 "몇 주 지난 글이 색인됐는가"인데 그 표본이
    한 번도 포함되지 않았습니다 (2026-08-18 확인: 검사 20건 전부 1~2일 글).
    """
    if limit <= 0 or len(items) <= limit:
        return items[:limit] if limit > 0 else []
    recent_n = max(1, limit // 2)
    if limit - recent_n <= 0:
        # 몫이 1건이면 나눠 뽑을 자리가 없습니다. 최신 글 하나로 갑니다.
        # 2026-10-19: 여기서 0으로 나누고 있었습니다. 지금까지는 항상
        # 20건으로만 불러서 드러나지 않았는데, 블로그별로 몫을 나누기
        # 시작하면서 몫이 1이 되는 경우가 생겼습니다.
        return items[:limit]
    recent = items[:recent_n]
    older = items[recent_n:]
    step = max(1, len(older) // (limit - recent_n))
    spread = older[::step][:limit - recent_n]
    return recent + spread


def _allocate_by_blog(items: list[dict], limit: int) -> list[dict]:
    """블로그마다 검사 몫을 나눠서 뽑습니다.

    2026-10-19: 지금까지는 세 블로그를 한 묶음에 넣고 최근순으로 잘랐습니다.
    그러면 가장 많이 발행하는 블로그가 검사 창을 거의 다 차지하고, 발행이
    적은 블로그는 표본에서 통째로 빠집니다. 애드센스 심사를 받는 blog1 이
    바로 그 경우였습니다 (10/14 발행 재개 뒤 고정 20건 창에서 직접 쓴
    삼양 글이 밀려나, 정작 보려던 색인 상태를 못 봤습니다).

    한 건씩 돌아가며 나눠 담아 몫이 자연히 고르게 떨어지게 하고, 글 수가
    몫보다 적은 블로그가 남긴 자리는 다음 바퀴에서 다른 블로그가 씁니다.
    """
    if limit <= 0 or not items:
        return []
    groups: dict[str, list[dict]] = {}
    for it in items:
        groups.setdefault(it.get("blog") or "?", []).append(it)
    names = sorted(groups)
    counts = {n: 0 for n in names}
    remaining = limit
    while remaining > 0:
        grew = False
        for name in names:
            if remaining <= 0:
                break
            if counts[name] < len(groups[name]):
                counts[name] += 1
                remaining -= 1
                grew = True
        if not grew:
            break  # 모든 블로그의 글을 다 담았습니다
    out: list[dict] = []
    for name in names:
        if counts[name]:
            out.extend(_sample_spread(groups[name], counts[name]))
    return out


WATCHLIST_PATH = os.path.join(os.path.dirname(__file__), "index_watchlist.json")


def load_watchlist() -> list[str]:
    """색인 검사에서 '항상' 확인할 글 주소 목록. 없으면 빈 목록입니다."""
    try:
        with open(WATCHLIST_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        logger.warning(f"관찰 목록을 읽지 못했습니다 ({exc}) — 목록 없이 진행합니다")
        return []
    urls = (data or {}).get("urls")
    if not isinstance(urls, list):
        return []
    return [u.strip() for u in urls if isinstance(u, str) and u.strip()]


def _split_watchlist(items: list[dict]) -> tuple[list[dict], list[dict]]:
    """관찰 목록에 있는 글을 앞으로 빼냅니다.

    2026-10-19: 검사 창이 고정 20건이라, 특정 글의 색인 상태를 며칠 이어서
    보려 해도 새 글이 쌓이면 밀려나 사라졌습니다. 어떤 글이 색인되는지
    알아보려고 직접 쓴 글이 이렇게 묻혔습니다. 목록에 적은 주소는 몫과
    무관하게 항상 검사합니다.
    """
    watch = {canonical_url(u).rstrip("/") for u in load_watchlist()}
    if not watch:
        return [], items
    pinned = [it for it in items
              if canonical_url(it.get("url") or "").rstrip("/") in watch]
    pinned_ids = {id(it) for it in pinned}
    rest = [it for it in items if id(it) not in pinned_ids]
    return pinned, rest


def inspect_recent(blogs: list[dict], limit: int = 20, token: str | None = None) -> dict:
    """최근 발행 글의 색인 상태를 URL 검사 API로 확인하고 리포트를 저장합니다."""
    token = token or _access_token()
    if not token:
        return {}
    posts = _recent_published(blogs, limit)
    if not posts:
        logger.info("검사할 발행 글이 없습니다")
        return {}

    results = []
    counts = {"indexed": 0, "not_indexed": 0, "unknown": 0}
    for p in posts:
        try:
            def _inspect(site_id: str):
                return requests.post(
                    INSPECT_API,
                    headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                    json={"inspectionUrl": p["url"], "siteUrl": site_id},
                    timeout=20,
                )

            # 어느 속성 형식이 통했는지 기록해 둡니다. 대시보드가 GSC
            # "URL 검사" 딥링크를 만들 때 resource_id로 그대로 써야 하는데,
            # 속성 형식(URL-프리픽스 vs sc-domain)을 틀리면 링크가 열리지
            # 않습니다. 여기서 실제로 200을 받은 값이 유일하게 확실한 정답입니다.
            used_property = p["site"]
            r = _inspect(used_property)
            if r.status_code == 403:
                used_property = _domain_property_for(p["site"])
                r = _inspect(used_property)
            if r.status_code != 200:
                logger.debug(f"검사 실패 [{r.status_code}]: {p['url']} {r.text[:100]}")
                results.append({**p, "verdict": "unknown", "coverage": f"API {r.status_code}"})
                counts["unknown"] += 1
                time.sleep(0.5)
                continue
            idx = r.json().get("inspectionResult", {}).get("indexStatusResult", {})
            verdict = idx.get("verdict", "VERDICT_UNSPECIFIED")
            coverage = idx.get("coverageState", "")
            last_crawl = idx.get("lastCrawlTime", "")
            indexed = verdict == "PASS"
            counts["indexed" if indexed else "not_indexed"] += 1
            mark = "🟢" if indexed else "🟡"
            logger.info(f"{mark} [{p['blog']}] {coverage or verdict}: {p['title'][:40]}")
            # 왜 색인이 안 되는지는 coverageState만으로 알 수 없습니다.
            # "Discovered - currently not indexed"는 robots 차단·페치 실패·
            # 표준 URL 불일치 중 무엇 때문인지 말해주지 않습니다.
            # 2026-09-18: 20편 전부 미색인인데 원인 판정이 불가능했습니다.
            results.append({**p, "verdict": "indexed" if indexed else "not_indexed",
                            "coverage": coverage, "last_crawl": last_crawl[:10],
                            "gsc_property": used_property,
                            "robots": idx.get("robotsTxtState", ""),
                            "fetch": idx.get("pageFetchState", ""),
                            "crawled_as": idx.get("crawledAs", ""),
                            "google_canonical": idx.get("googleCanonical", ""),
                            "user_canonical": idx.get("userCanonical", ""),
                            "sitemaps": idx.get("sitemap", []),
                            "referring_urls": idx.get("referringUrls", [])[:3]})
        except Exception as e:
            logger.debug(f"검사 오류: {p['url']} — {e}")
            results.append({**p, "verdict": "unknown", "coverage": str(e)[:60]})
            counts["unknown"] += 1
        time.sleep(0.5)  # API rate limit 배려 (분당 60)

    report = {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "total": len(results),
        **counts,
        "items": results,
    }
    try:
        os.makedirs(_DOCS_DATA, exist_ok=True)
        with open(os.path.join(_DOCS_DATA, "index_status.json"), "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        logger.info(
            f"📋 색인 리포트 저장: 색인됨 {counts['indexed']} / "
            f"미색인 {counts['not_indexed']} / 확인불가 {counts['unknown']}"
        )
    except Exception as e:
        logger.warning(f"리포트 저장 실패: {e}")
    return report


SITEMAP_STATUS_PATH = os.path.join(
    os.path.dirname(__file__), "..", "docs", "data", "sitemap_status.json")


def save_sitemap_status(result: dict, blogs: list[dict]) -> None:
    """사이트맵 제출 결과를 산출물로 남깁니다.

    워크플로가 `|| true`로 이 단계를 감싸고 있어, 403·404로 실패해도
    실행은 성공으로 끝납니다. 발행을 막을 이유는 없지만 결과가 어딘가에는
    남아야 합니다 — 지금은 로그에만 있어 대시보드에도 알림에도 안 나옵니다
    (2026-08-22 확인. 같은 패턴으로 발행 중단·검증 실패를 며칠씩 놓쳤습니다).
    """
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    names = [b.get("name") or b.get("id", "") for b in blogs]
    ok = result.get("failed", 0) == 0 and result.get("submitted", 0) > 0
    path = os.path.normpath(SITEMAP_STATUS_PATH)
    # 블로그마다 따로 제출하면(blog-run.yml의 --blog blogN) 마지막 블로그 결과만
    # 남아, 파일만 보면 blog1·blog2는 제출 기록이 없는 것처럼 보였습니다
    # (2027-01-01 파일: '금융NEWS' 1곳뿐). 블로그별 마지막 결과를 쌓아 둡니다.
    by_blog: dict = {}
    try:
        with open(path, encoding="utf-8") as f:
            prev = json.load(f)
        if isinstance(prev, dict) and isinstance(prev.get("byBlog"), dict):
            by_blog = dict(prev["byBlog"])
    except (OSError, ValueError):
        pass
    for n in names:
        if n:
            by_blog[n] = {"checkedAt": now, "ok": ok,
                          "submitted": result.get("submitted", 0),
                          "failed": result.get("failed", 0)}
    payload = {
        "checkedAt": now,
        "blogs": names,
        **result,
        "ok": ok,
        "byBlog": by_blog,
    }
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    except OSError as e:
        logger.warning(f"사이트맵 상태 저장 실패 (무시): {e}")


def main() -> int:
    parser = argparse.ArgumentParser(description="구글 색인 가속")
    parser.add_argument("--submit", action="store_true", help="사이트맵 제출만")
    parser.add_argument("--inspect", type=int, nargs="?", const=20, default=None,
                        help="색인 검사만 (최근 N건, 기본 20)")
    parser.add_argument("--blog", default="", help="특정 블로그 ID만")
    args = parser.parse_args()

    from config import get_blog_configs
    blogs = get_blog_configs()
    if args.blog:
        blogs = [b for b in blogs if b.get("id") == args.blog] or blogs

    token = _access_token()
    if not token:
        logger.warning("GSC 토큰 발급 실패 — 색인 요청 건너뜀 (게시에는 영향 없음)")
        return 0

    do_submit = args.submit or args.inspect is None
    do_inspect = args.inspect is not None or not args.submit

    exit_code = 0
    if do_submit:
        result = submit_sitemaps(blogs, token)
        save_sitemap_status(result, blogs)
        if result.get("failed"):
            # 워크플로가 || true로 감싸므로 발행을 막지는 않습니다.
            # 다만 종료 코드는 사실대로 돌려줘야 나중에 판단할 수 있습니다.
            logger.error(
                f"사이트맵 제출 실패 {result['failed']}건 "
                f"(성공 {result.get('submitted', 0)}건"
                + (f", 권한 부족 {result['scopeDenied']}건" if result.get("scopeDenied") else "")
                + ")"
            )
            exit_code = 1
    if do_inspect:
        inspect_recent(blogs, args.inspect or 20, token)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
