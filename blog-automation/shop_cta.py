"""호구와트몰 안내 블록 — 글 하단 삽입과 발행 전 확인 (AIOPS-457).

2026-12-21 오너 지시(#67253): Blogger 글에도 호구와트몰
(https://shop.hoguwhat.com/) 링크를 채널별 UTM과 함께 넣고, 발행 전에
링크가 실제로 들어갔는지 확인합니다.

켜고 끄기는 블로그마다 따로 합니다 (feature_flags.json).
  shop_cta_blog1 / shop_cta_blog2 / shop_cta_blog3
정의하지 않은 기능 스위치는 '켜짐'으로 읽히므로(feature_flags.is_enabled),
세 값 모두 파일에 false로 적어 두었습니다. 오너가 블로그별로 켭니다.
blog1은 애드센스 재심사 중이라 마지막에 켜는 것을 권합니다.

켜진 블로그는 다음 순서로 처리합니다.
  1) 본문에 이 블로그용 UTM 링크가 없으면 하단에 블록을 붙입니다.
  2) 붙인 뒤에도 없으면(본문이 비었거나 형식이 깨진 경우) 발행하지 않고
     검토 대기로 돌릴 사유를 돌려줍니다. 링크 없는 글을 그냥 올리지 않습니다.
꺼진 블로그는 아무것도 바꾸지 않고 빈 문자열을 돌려줍니다.
"""

from __future__ import annotations

import logging
from urllib.parse import urlencode

logger = logging.getLogger(__name__)

SHOP_URL = "https://shop.hoguwhat.com/"
SHOP_NAME = "호구와트몰"
UTM = {
    "utm_source": "blogger",
    "utm_medium": "post_cta",  # 사이드바(utm_medium=sidebar, AIOPS-340)와 구분
    "utm_campaign": "shop_launch_2612",
}


def flag_name(blog_id: str) -> str:
    return f"shop_cta_{blog_id}"


def enabled_for(blog_id: str) -> bool:
    """블로그별 스위치. blog_id를 모르면 꺼진 것으로 봅니다."""
    if not blog_id:
        return False
    try:
        from feature_flags import is_enabled
        return is_enabled(flag_name(blog_id))
    except Exception as e:  # 설정을 못 읽으면 넣지 않는 쪽이 안전합니다
        logger.warning(f"호구와트몰 스위치를 읽지 못해 건너뜁니다: {e}")
        return False


def shop_url(blog_id: str) -> str:
    """이 블로그 글 하단용 링크. utm_content로 블로그를 구분합니다."""
    return SHOP_URL + "?" + urlencode({**UTM, "utm_content": blog_id})


def build_block(blog_id: str) -> str:
    url = shop_url(blog_id)
    return (
        '\n<div class="hogu-shop-cta" style="margin-top:28px;padding:18px 20px;'
        'background:#f7f5ff;border:1px solid #d9d2ff;border-radius:12px;'
        "text-align:center;font-family:'Apple SD Gothic Neo','Malgun Gothic',sans-serif;\">\n"
        f'  <p style="font-size:15px;font-weight:700;color:#3b2f8f;margin:0 0 10px">'
        f'🛍️ {SHOP_NAME}에서 이번 주 골라 둔 상품 보기</p>\n'
        f'  <a href="{url}" target="_blank" rel="noopener sponsored" '
        'style="display:inline-block;padding:10px 20px;background:#5b47d6;color:#fff;'
        'text-decoration:none;border-radius:8px;font-size:14px;font-weight:700;">'
        f'{SHOP_NAME} 바로가기</a>\n'
        '  <p style="font-size:12px;color:#5c5678;margin:10px 0 0;line-height:1.6">'
        f'{SHOP_NAME}에는 제휴 링크가 포함되어 있어, 구매 시 일정액의 수수료를 받을 수 있어요.</p>\n'
        '</div>'
    )


def has_link(content_html: str, blog_id: str) -> bool:
    """이 블로그용 UTM이 붙은 호구와트몰 링크가 본문에 있는지."""
    if not content_html:
        return False
    return shop_url(blog_id).replace("&", "&amp;") in content_html or shop_url(blog_id) in content_html


def apply(post_data: dict, blog_config: dict | None) -> str:
    """켜진 블로그면 링크를 보장합니다. 발행을 막아야 하면 사유를, 아니면 ""."""
    blog_id = (blog_config or {}).get("id", "")
    if not enabled_for(blog_id):
        return ""

    content = post_data.get("content") or ""
    if content.strip() and not has_link(content, blog_id):
        post_data["content"] = content + build_block(blog_id)
        logger.info(f"  🛍️ {SHOP_NAME} 링크 삽입 ({blog_id})")

    if not has_link(post_data.get("content") or "", blog_id):
        return f"{SHOP_NAME} 링크 누락 — 본문에 {blog_id}용 UTM 링크를 넣지 못했습니다 (AIOPS-457)"
    return ""
