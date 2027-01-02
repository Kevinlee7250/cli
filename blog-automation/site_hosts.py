"""블로그 주소(호스트) 정리 — 옛 주소를 지금 주소로, GSC 도메인 속성 찾기.

왜 있나
──────
2026-12-28 blog1(HOGU What?)의 맞춤 도메인이 www.hoguwhat.com 에서
blog.hoguwhat.com 으로 바뀌었습니다. 그런데 게시 기록(post_registry.json)·
관찰 목록·blogs.json은 옛 www 주소를 그대로 들고 있었고, 옛 www 주소는
12/30부터 아예 열리지 않습니다. 그래서 색인 검사는 열리지 않는 주소를
물어 "구글이 URL을 모름"만 돌려받았고(1/1 기준 blog1 16건 중 13건),
사이트맵도 옛 주소로 제출됐습니다.

한 곳에서 옛 → 새 호스트 표를 관리하고, 주소를 쓰는 모듈은 이 표를 거쳐
씁니다. 다음에 도메인을 또 바꾸면 LEGACY_HOSTS 에 한 줄만 더하면 됩니다.

GSC 도메인 속성
──────────────
URL-프리픽스 속성이 없는 호스트는 도메인 속성(sc-domain:)으로 다시 물어야
합니다. 예전 규칙은 'www.'만 떼어 sc-domain:blog.hoguwhat.com 처럼 하위
도메인째로 만들었는데, 실제 등록된 속성은 sc-domain:hoguwhat.com 입니다.
그래서 마지막 두 마디(국가 도메인은 세 마디)를 씁니다. blogspot.com 처럼
여러 사람이 나눠 쓰는 도메인은 하위 도메인이 곧 사이트라 그대로 둡니다.
"""

from urllib.parse import urlparse, urlunparse

#: 옛 호스트 → 지금 호스트. 정확히 같은 호스트만 바꿉니다
#: (shop.hoguwhat.com 같은 다른 하위 도메인은 건드리지 않습니다).
LEGACY_HOSTS = {
    "www.hoguwhat.com": "blog.hoguwhat.com",   # 2026-12-28 도메인 변경
    "hoguwhat.com": "blog.hoguwhat.com",
    "hoguwhat1.blogspot.com": "blog.hoguwhat.com",  # Blogger 기본 주소 (301로 넘어감)
}

#: 하위 도메인이 곧 개별 사이트인 공용 도메인 — 도메인 속성으로 줄이지 않습니다.
_SHARED_SUFFIXES = ("blogspot.com", "tistory.com", "github.io")

#: 두 마디짜리 2단계 국가 도메인 (예: example.co.kr)
_SECOND_LEVEL = {"co", "or", "ne", "go", "ac", "re", "pe", "com", "net", "org"}


def canonical_host(host: str) -> str:
    """옛 호스트면 지금 호스트를, 아니면 그대로 돌려줍니다 (소문자)."""
    h = (host or "").strip().lower()
    return LEGACY_HOSTS.get(h, h)


def canonical_url(url: str) -> str:
    """주소의 호스트만 지금 호스트로 바꿉니다. 경로·쿼리는 그대로입니다.

    Blogger는 도메인을 바꿔도 글 경로(/2026/10/20.html)를 유지하므로
    호스트만 갈아 끼우면 같은 글입니다. http 주소는 https로 맞춥니다.
    """
    u = (url or "").strip()
    if not u.startswith(("http://", "https://")):
        return u
    p = urlparse(u)
    host = canonical_host(p.hostname or "")
    if host == (p.hostname or "").lower() and p.scheme == "https":
        return u
    netloc = host + (f":{p.port}" if p.port else "")
    return urlunparse(("https", netloc, p.path, p.params, p.query, p.fragment))


def registrable_domain(host: str) -> str:
    """도메인 속성(sc-domain:)에 쓰는 등록 도메인.

    blog.hoguwhat.com → hoguwhat.com, www.hoguwhat.com → hoguwhat.com,
    a.example.co.kr → example.co.kr, x.blogspot.com → x.blogspot.com (공용 도메인).
    """
    h = (host or "").strip().lower().rstrip(".")
    if not h:
        return ""
    for suffix in _SHARED_SUFFIXES:
        if h == suffix or h.endswith("." + suffix):
            return h
    labels = h.split(".")
    if len(labels) <= 2:
        return h
    if len(labels[-1]) == 2 and labels[-2] in _SECOND_LEVEL:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def domain_property_for(site_url: str) -> str:
    """URL-프리픽스 사이트 URL → 도메인 속성 식별자 (sc-domain:hoguwhat.com)."""
    netloc = urlparse(site_url or "").hostname or ""
    domain = registrable_domain(netloc)
    return f"sc-domain:{domain}" if domain else site_url
