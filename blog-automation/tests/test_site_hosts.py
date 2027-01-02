"""site_hosts — 옛 주소 → 지금 주소, 도메인 속성 (2027-01-02 blog1 도메인 변경)."""
from site_hosts import canonical_url, domain_property_for, registrable_domain


def test_옛_www_주소는_지금_주소로():
    assert canonical_url("https://www.hoguwhat.com/2026/10/20.html") == \
        "https://blog.hoguwhat.com/2026/10/20.html"


def test_blogspot_기본_주소도_지금_주소로():
    assert canonical_url("http://hoguwhat1.blogspot.com/2026/10/20.html?m=1") == \
        "https://blog.hoguwhat.com/2026/10/20.html?m=1"


def test_다른_블로그와_하위_도메인은_그대로():
    for u in ("https://hoguasset.blogspot.com/2026/12/a.html",
              "https://shop.hoguwhat.com/", "https://blog.hoguwhat.com/x.html", ""):
        assert canonical_url(u) == u


def test_도메인_속성은_등록_도메인_기준():
    assert domain_property_for("https://blog.hoguwhat.com/") == "sc-domain:hoguwhat.com"
    assert domain_property_for("https://www.hoguwhat.com/") == "sc-domain:hoguwhat.com"
    assert domain_property_for("https://a.blogspot.com/") == "sc-domain:a.blogspot.com"
    assert registrable_domain("a.example.co.kr") == "example.co.kr"
    assert domain_property_for("") == ""
