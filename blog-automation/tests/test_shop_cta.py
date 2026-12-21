"""AIOPS-457 (2026-12-21): Blogger 글 하단 호구와트몰 링크.

오너 지시(#67253)로 Blogger에도 호구와트몰 링크를 넣되, 블로그별 스위치로
켜고(blog1은 애드센스 재심사 중이라 마지막), 켜진 블로그는 링크가 빠진 채로
발행되지 않게 막습니다.
"""

import shop_cta


def _on(monkeypatch, blog_id):
    monkeypatch.setenv(f"FEATURE_SHOP_CTA_{blog_id.upper()}", "true")


def test_flags_are_explicitly_off_in_repo():
    """정의 안 된 스위치는 켜짐으로 읽히므로, 세 블로그 모두 false로 적혀 있어야 합니다."""
    from feature_flags import load_flags
    flags = load_flags()
    for b in ("blog1", "blog2", "blog3"):
        assert flags.get(f"shop_cta_{b}") is False


def test_off_blog_is_untouched(monkeypatch):
    monkeypatch.setenv("FEATURE_SHOP_CTA_BLOG1", "false")
    post = {"content": "<p>본문</p>"}
    assert shop_cta.apply(post, {"id": "blog1"}) == ""
    assert post["content"] == "<p>본문</p>"


def test_on_blog_gets_link_with_channel_utm(monkeypatch):
    _on(monkeypatch, "blog2")
    post = {"content": "<p>본문</p>"}
    assert shop_cta.apply(post, {"id": "blog2"}) == ""
    html = post["content"]
    assert "https://shop.hoguwhat.com/?utm_source=blogger" in html
    assert "utm_medium=post_cta" in html and "utm_campaign=shop_launch_2612" in html
    assert "utm_content=blog2" in html
    assert "수수료" in html  # 대가성 문구


def test_not_inserted_twice(monkeypatch):
    _on(monkeypatch, "blog3")
    post = {"content": "<p>본문</p>"}
    shop_cta.apply(post, {"id": "blog3"})
    once = post["content"]
    shop_cta.apply(post, {"id": "blog3"})
    assert post["content"] == once


def test_empty_body_is_held_not_published(monkeypatch):
    _on(monkeypatch, "blog2")
    reason = shop_cta.apply({"content": "  "}, {"id": "blog2"})
    assert "링크 누락" in reason


def test_unknown_blog_is_off():
    assert shop_cta.apply({"content": "<p>x</p>"}, {}) == ""
