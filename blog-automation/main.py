#!/usr/bin/env python3
"""
블로그 자동화 시스템 — 메인 실행 파일

사용법:
  python main.py                                              # 스케줄 모드
  python main.py --once                                       # 즉시 1회 실행
  python main.py --test                                       # 글 생성만 (업로드 없음)
  python main.py --keyword "재테크" --once                    # 특정 키워드로 1회 실행
  python main.py --interactive                                # 키워드 직접 입력 후 실행
  python main.py --series --keyword "재테크 완전정복"         # 시리즈 4편 자동 기획·생성·게시
  python main.py --series --series-count 3 --keyword "ETF"   # 시리즈 3편 실행
  python main.py --series --keyword "재테크" --test           # 시리즈 테스트 (업로드 없음)
  python main.py --series --keyword "재테크" --review         # 시리즈 검토 모드
  python main.py --setup                                       # AdSense 필수 페이지 생성 (개인정보처리방침·소개)
"""

import argparse
import logging
import os
import re
import sys
import time
from datetime import datetime

from dotenv import load_dotenv

load_dotenv()

# 로그 설정
_log_level = os.getenv("LOG_LEVEL", "info").upper()
_log_file = os.getenv("LOG_FILE", "./logs/automation.log")
_log_dir = os.path.dirname(_log_file)
if _log_dir:
    os.makedirs(_log_dir, exist_ok=True)

logging.basicConfig(
    level=getattr(logging, _log_level, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(_log_file, encoding="utf-8"),
    ],
)
logger = logging.getLogger("main")

from config import (
    ANTHROPIC_API_KEY,
    BLOGGER_CLIENT_ID,
    BLOGGER_CLIENT_SECRET,
    BLOGGER_BLOG_ID,
    BLOGGER_REFRESH_TOKEN,
    BLOG_LANGUAGE,
    POSTS_PER_RUN,
    TREND_COUNTRY,
    SCHEDULE_CRON,
    AUTO_SERIES,
    AUTO_SERIES_COUNT,
    AUTO_SERIES_MIN_DAYS,
    ADSENSE_VALIDATION,
    ADSENSE_MIN_SCORE,
    SOCIAL_AUTO_PUBLISH,
    get_blog_configs,
)
from content_generator import generate_post, generate_series_post
from adsense_validator import validate_adsense
from blogger_uploader import upload_post
from experience_gate import hold_reason as experience_hold_reason
import shop_cta
from keyword_collector import (
    get_trending_keywords, filter_published_duplicates, _migrate_used_keywords,
)
from dashboard_exporter import (
    log_run, export_dashboard, save_pending_posts, classify_run_outcome,
)
from post_manager import (
    register_post, update_post_status, save_draft, get_failed_posts,
    retry_failed_posts,
    Status as PostStatus, migrate_from_run_history,
)

# ── 실패 없는 흐름 보장 상수 ─────────────────────────────────────────────────────
MAX_ADSENSE_RETRY = 2   # AdSense 사전검증 불합격 시 콘텐츠 재생성 최대 횟수
MAX_UPLOAD_RETRY  = 3   # Blogger API 업로드 실패 시 재시도 최대 횟수
# ─────────────────────────────────────────────────────────────────────────────


# ──────────────────────────────────────────────────────────────────────────────
# 사전 점검
# ──────────────────────────────────────────────────────────────────────────────

def _check_config(skip_blogger: bool = False) -> bool:
    """필수 환경 변수가 모두 설정됐는지 확인합니다.
    skip_blogger=True 이면 Blogger OAuth 키 검사를 생략합니다 (test/review 모드).
    """
    errors = []
    if not ANTHROPIC_API_KEY.strip() or ANTHROPIC_API_KEY.startswith("sk-ant-xxx"):
        errors.append("ANTHROPIC_API_KEY")
    if not skip_blogger:
        if not BLOGGER_CLIENT_ID.strip() or BLOGGER_CLIENT_ID.startswith("your_"):
            errors.append("GOOGLE_CLIENT_ID")
        if not BLOGGER_CLIENT_SECRET.strip() or BLOGGER_CLIENT_SECRET.startswith("your_"):
            errors.append("GOOGLE_CLIENT_SECRET")
        if not BLOGGER_BLOG_ID.strip() or BLOGGER_BLOG_ID.startswith("your_"):
            errors.append("BLOGGER_BLOG_ID")
        if not BLOGGER_REFRESH_TOKEN.strip() or BLOGGER_REFRESH_TOKEN.startswith("your_"):
            errors.append("GOOGLE_REFRESH_TOKEN")

    if errors:
        for e in errors:
            logger.error(f"⚠️  설정 누락: {e} (.env 또는 GitHub Secrets 확인)")
        return False
    return True


# ──────────────────────────────────────────────────────────────────────────────
# 단일 실행
# ──────────────────────────────────────────────────────────────────────────────

def run_once(
    keywords: list[str] | None = None,
    dry_run: bool = False,
    review: bool = False,
    blog_config: dict | None = None,
) -> dict:
    """키워드를 수집해 포스트를 생성하고 Blogger에 업로드합니다.

    Returns: {"blog", "attempted", "success", "failed", "errors"}
    호출부가 성공 0건을 감지해 종료 코드로 올릴 수 있도록 집계를 돌려줍니다.
    예전에는 None을 반환해 무엇이 실패해도 워크플로가 success로 끝났습니다.
    """
    # 구버전 used_keywords.json 포맷 자동 마이그레이션
    _migrate_used_keywords()

    cfg = blog_config or {}
    blog_label = f"[{cfg.get('name', '기본')}] " if cfg.get("name") else ""
    language = cfg.get("language") or BLOG_LANGUAGE

    logger.info("=" * 60)
    logger.info(f"{blog_label}블로그 자동화 시작: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    logger.info("=" * 60)

    # 색인율 연동 발행량 조절 (기능 스위치 index_rate_throttle, 기본 꺼짐 · 2026-11-29).
    # 자동 키워드 실발행만 대상입니다. 건너뛰면 '시도 0건'(idle)으로 끝나 실패로 세지 않습니다.
    if not keywords and not dry_run and not review:
        from feature_flags import is_enabled
        if is_enabled("index_rate_throttle"):
            from index_throttle import decide as _throttle_decide
            _td = _throttle_decide(cfg)
            logger.info(f"{blog_label}색인율 연동 발행 조절: {_td['reason']}")
            if _td["skip"]:
                return {"blog": cfg.get("name") or "기본", "attempted": 0, "published": 0,
                        "pending": 0, "success": 0, "failed": 0, "errors": [],
                        "throttled": _td["reason"]}

    # 수동 키워드가 있으면 포스팅 이력 대비 유사도 사전 점검 (경고만, 차단 없음)
    if keywords:
        try:
            from keyword_collector import _load_recent_post_corpus, _is_too_similar
            _corpus = _load_recent_post_corpus(blog_id=cfg.get("id", ""))
            for _kw in keywords:
                if _is_too_similar(_kw, _corpus):
                    logger.warning(
                        f"  ⚠️ 수동 키워드 '{_kw}'는 최근 포스팅 이력과 유사합니다 — "
                        "제목이 중복되면 업로드 단계에서 차단됩니다."
                    )
        except Exception as _ke:
            logger.debug(f"수동 키워드 유사도 점검 실패 (무시): {_ke}")

    # 키워드 수집 (자동 시리즈를 위해 여유분 +1개 더 수집)
    if not keywords:
        collect_count = POSTS_PER_RUN + (1 if AUTO_SERIES and not dry_run and not review else 0)
        keywords = get_trending_keywords(
            country=TREND_COUNTRY,
            language=language,
            count=collect_count,
            naver_client_id=os.getenv("NAVER_CLIENT_ID", ""),
            naver_client_secret=os.getenv("NAVER_CLIENT_SECRET", ""),
            blog_config=blog_config,
        )
        # 주간 학습 키워드를 트렌드 키워드 부족 시 보완
        if len(keywords) < collect_count:
            learned_kw_path = os.path.join(os.path.dirname(__file__), "logs", "learned_keywords.json")
            if os.path.exists(learned_kw_path):
                try:
                    import json as _json
                    with open(learned_kw_path, encoding="utf-8") as _f:
                        learned = _json.load(_f)
                    need = collect_count - len(keywords)
                    existing_set = set(keywords)
                    candidates = [kw for kw in learned if kw not in existing_set]
                    # 학습 키워드도 공개 중인 글과 겹치면 쓰지 않습니다 (AIOPS-86)
                    extras = filter_published_duplicates(candidates, cfg.get("id", ""))[:need]
                    if extras:
                        keywords += extras
                        logger.info(f"학습 키워드 {len(extras)}개 보완: {extras}")
                except Exception as e:
                    logger.warning(f"학습 키워드 로드 실패: {e}")
    keywords = keywords[:POSTS_PER_RUN + 1]
    logger.info(f"수집된 키워드 {len(keywords)}개: {keywords}")

    # ── 자동 시리즈 체크 ─────────────────────────────────────────
    # 조건: AUTO_SERIES=true + live 모드 + 마지막 시리즈로부터 MIN_DAYS 경과
    auto_series_keyword: str | None = None
    auto_series_plan: dict | None = None   # 드라마 기획 시 미리 생성된 플랜

    if AUTO_SERIES and not dry_run and not review:
        from series_planner import get_last_series_date, pick_series_keyword, plan_drama_series
        blog_id = cfg.get("id", "")

        last_date = get_last_series_date(blog_id=blog_id)
        days_elapsed = (datetime.now() - last_date).days if last_date else AUTO_SERIES_MIN_DAYS + 1

        if days_elapsed >= AUTO_SERIES_MIN_DAYS:
            logger.info(
                f"자동 시리즈 조건 충족 "
                f"(마지막 시리즈: {'없음' if not last_date else f'{days_elapsed}일 전'})"
            )

            # ① blog1 전용 — 인기 드라마 탐지 (여행·드라마·연예·K-POP 블로그)
            if blog_id in ("blog1", ""):
                from keyword_collector import _naver_drama_news, extract_drama_titles
                drama_headlines = _naver_drama_news(
                    os.getenv("NAVER_CLIENT_ID", ""),
                    os.getenv("NAVER_CLIENT_SECRET", ""),
                )
                drama_titles = extract_drama_titles(drama_headlines)
                if drama_titles:
                    drama_name = drama_titles[0]
                    logger.info(f"[자동 드라마 시리즈] '{drama_name}' 감지 — 리뷰 시리즈 기획 시작")
                    auto_series_plan = plan_drama_series(drama_name, AUTO_SERIES_COUNT)
                    if auto_series_plan:
                        auto_series_plan["blog_id"] = blog_id
                        auto_series_keyword = drama_name
                    else:
                        logger.warning("드라마 시리즈 기획 실패 — 일반 트렌드 시리즈로 폴백")

            # ② 드라마 미탐지 / blog2 / blog3 → 블로그 주제에 맞는 키워드 선정
            if not auto_series_keyword:
                auto_series_keyword = pick_series_keyword(keywords, blog_config=blog_config)

        else:
            logger.info(
                f"자동 시리즈 대기 중 "
                f"(마지막 시리즈 {days_elapsed}일 전, {AUTO_SERIES_MIN_DAYS - days_elapsed}일 후 활성화)"
            )

    # 시리즈 키워드를 단독 목록에서 제거하고 먼저 시리즈 실행
    series_tally: dict | None = None
    if auto_series_keyword:
        remaining = [kw for kw in keywords if kw != auto_series_keyword][:POSTS_PER_RUN - 1]
        logger.info(
            f"[자동 시리즈] '{auto_series_keyword}' {AUTO_SERIES_COUNT}편 기획 시작 "
            f"(이후 단독 포스트 {len(remaining)}개)"
        )
        series_tally = run_series(auto_series_keyword, AUTO_SERIES_COUNT, series_plan=auto_series_plan, blog_config=blog_config)
        keywords = remaining
    else:
        keywords = keywords[:POSTS_PER_RUN]
    # ─────────────────────────────────────────────────────────────

    logger.info(f"단독 포스트 대상 키워드 {len(keywords)}개: {keywords}")

    success_count = 0
    blogger_count = 0
    fail_count = 0
    completed_posts: list[dict] = []
    error_messages: list[str] = []

    # run_history → post_registry 마이그레이션 (최초 1회)
    try:
        from dashboard_exporter import _load_history as _lh
        _hist = _lh()
        if _hist:
            migrate_from_run_history(_hist)
    except Exception:
        pass

    _run_number = int(os.getenv("GITHUB_RUN_NUMBER", "0"))
    _source     = "manual" if (dry_run or review) else "auto"

    for i, keyword in enumerate(keywords, 1):
        logger.info(f"\n[{i}/{len(keywords)}] 키워드: '{keyword}'")

        # ── ① 콘텐츠 생성 + AdSense 사전 검증 (최대 MAX_ADSENSE_RETRY회) ─────────────
        # 목표: harmful_content 또는 심각한 품질 문제 조기 감지 → 재생성
        post_data = None
        for gen_attempt in range(1, MAX_ADSENSE_RETRY + 1):
            _post = generate_post(keyword, blog_config=cfg)
            if not _post:
                logger.warning(f"  콘텐츠 생성 실패 (시도 {gen_attempt}/{MAX_ADSENSE_RETRY})")
                if gen_attempt < MAX_ADSENSE_RETRY:
                    time.sleep(3)
                    continue
                break  # 전체 실패 → post_data=None

            # AdSense 사전 검증: 유해 콘텐츠 또는 점수 < 55이면 재생성
            if ADSENSE_VALIDATION:
                _pre = validate_adsense(_post)
                if _pre["recommendation"] == "reject" and gen_attempt < MAX_ADSENSE_RETRY:
                    logger.warning(
                        f"  ⚠️ 사전 검증 불합격 (점수: {_pre['score']}/100, "
                        f"이유: {_pre.get('issues', [])[:1]}) — "
                        f"재생성 {gen_attempt+1}/{MAX_ADSENSE_RETRY}"
                    )
                    time.sleep(3)
                    continue

            post_data = _post
            break

        if not post_data:
            msg = f"콘텐츠 생성 최종 실패 ({MAX_ADSENSE_RETRY}회 시도): '{keyword}'"
            logger.error(f"  ❌ {msg}")
            fail_count += 1
            error_messages.append(msg)
            continue
        # ─────────────────────────────────────────────────────────────────────────────

        # ── ② 내부 링크 삽입 (SEO — non-blocking) ───────────────────────────────────
        try:
            from internal_linker import insert_internal_links
            post_data["content"] = insert_internal_links(post_data)
        except Exception as _ile:
            logger.debug(f"내부 링크 삽입 건너뜀: {_ile}")

        title = post_data.get("title", "?")
        images = post_data.get("images_inserted", 0)
        word_count = post_data.get("word_count", 0)
        logger.info(f"  제목: {title}")
        logger.info(f"  이미지: {images}개 삽입")
        logger.info(f"  글자 수: {word_count}자")

        # 2500자 미달 → pending 저장 (thin content 업로드 방지)
        if not (dry_run or review) and word_count < 2500:
            msg = f"글자 수 미달 — pending 저장: '{title}' ({word_count}자 < 2500자)"
            logger.warning(f"  ⚠️ {msg}")
            post_data["status"] = "pending"
            _pid = register_post(post_data, PostStatus.PENDING, blog_config, source=_source, run_number=_run_number)
            save_draft(_pid, post_data)
            save_pending_posts([post_data], blog_config)
            completed_posts.append(post_data)
            success_count += 1
            continue

        # 팩트체크가 문제를 찾았는데 한 건도 못 고친 경우 → pending 저장
        #
        # 팩트체크는 지금까지 결과를 기록만 하고 아무도 읽지 않았습니다.
        # 최근 80편 중 68편이 warn인데 발행에는 아무 영향이 없었고,
        # 대시보드에 표시되지도 않았습니다.
        #
        # 그렇다고 warn 전부를 막으면 85%가 걸려 파이프라인이 멈춥니다.
        # 실제로 위험한 것은 "검증되지 않은 내용을 찾았는데 고치지 못한" 글
        # 입니다 — 같은 80편에서 8편(10%)이고, 사람이 보면 되는 양입니다.
        _fc = post_data.get("fact_check") or {}
        _issues = int(_fc.get("issues_found", 0) or 0)
        _fixed = int(_fc.get("fixes_applied", 0) or 0)
        # 이슈를 하나라도 고치지 못했으면 보류합니다.
        # 예전 식(`issues_found and not fixes_applied`)은 5건 중 3건만 고친 글을
        # 통과시켜, 고치지 못한 주장이 본문에 남은 채 발행될 수 있었습니다.
        # 12/09·12/10 blog3 연속 보류가 이 판정으로 원인을 흐렸습니다 (AIOPS-245).
        _unfixed = _issues > _fixed
        # 문장을 훼손할 치환을 건너뛴 글도 그 주장이 본문에 남아 있어 사람이 봅니다.
        _broken = _fc.get("broken_fixes", 0)
        if not (dry_run or review) and (_unfixed or _broken):
            _probs = "; ".join(i.get("problem", "")[:60]
                               for i in (_fc.get("issues") or [])[:3])
            _left = max(_issues - _fixed, 0)
            if _left:
                _why = f"팩트체크 미수정 {_left}건"
            else:
                _why = f"문장 훼손 치환 {int(_broken or 0)}건 건너뜀"
            logger.warning(
                f"  ⚠️ 팩트체크 이슈 {_left}건을 고치지 못했습니다 "
                f"— pending 저장: '{title}'")
            logger.warning(f"     {_probs}")
            post_data["status"] = "pending"
            post_data["pending_reason"] = f"{_why}: {_probs}"[:200]
            _pid = register_post(post_data, PostStatus.PENDING, blog_config, source=_source, run_number=_run_number)
            save_draft(_pid, post_data)
            save_pending_posts([post_data], blog_config)
            completed_posts.append(post_data)
            success_count += 1
            continue

        if dry_run or review:
            mode_label = "검토 모드" if review else "테스트 모드"
            logger.info(f"  [{mode_label}] 업로드 건너뜀")
            register_post(post_data, PostStatus.PENDING, blog_config, source=_source, run_number=_run_number)
            completed_posts.append(post_data)
            success_count += 1
            continue

        # ── ③ AdSense 최종 검증 ──────────────────────────────────────────────────────
        # 정책: harmful_content → reject(skip) / 65-79(review) → pending 저장 / 80+ → 업로드
        if ADSENSE_VALIDATION:
            validation = validate_adsense(post_data)
            post_data["adsense_score"] = validation["score"]
            post_data["adsense_recommendation"] = validation["recommendation"]

            if validation["recommendation"] == "reject":
                # harmful_content fail = 유해 콘텐츠 → 업로드 불가
                msg = (
                    f"AdSense 유해 콘텐츠 감지 — 업로드 취소: '{title}' "
                    f"(점수: {validation['score']}/100)"
                )
                logger.error(f"  ❌ {msg}")
                for issue in validation.get("issues", []):
                    logger.error(f"     🔴 {issue}")
                register_post(post_data, PostStatus.SKIPPED, blog_config, source=_source, run_number=_run_number)
                fail_count += 1
                error_messages.append(msg)
                continue

            # review(65-79) 또는 ADSENSE_MIN_SCORE(80) 미달 → 자동 수정 1회 시도 후 재검증
            if validation["recommendation"] == "review" or validation["score"] < ADSENSE_MIN_SCORE:
                logger.warning(
                    f"  ⚠️ AdSense 기준 미달 (점수: {validation['score']}/100, "
                    f"권장: {validation['recommendation']}) — 자동 수정 시도"
                )
                for issue in validation.get("issues", []):
                    logger.warning(f"     🔴 {issue}")
                for warn in validation.get("warnings", [])[:3]:
                    logger.warning(f"     🟡 {warn}")

                # ── 자동 수정 (Claude가 지적 항목 개선) ───────────────────────
                try:
                    from adsense_validator import fix_adsense_issues
                    fixed = fix_adsense_issues(post_data, validation)
                    if fixed:
                        logger.info("  🔧 자동 수정 완료 — 재검증 시작")
                        re_val = validate_adsense(fixed)
                        if re_val["score"] >= ADSENSE_MIN_SCORE and re_val["recommendation"] != "reject":
                            logger.info(
                                f"  ✅ 자동 수정 후 AdSense 통과 "
                                f"(점수: {validation['score']} → {re_val['score']}/100)"
                            )
                            post_data = fixed
                            post_data["adsense_score"] = re_val["score"]
                            post_data["adsense_recommendation"] = re_val["recommendation"]
                            validation = re_val
                            # 통과했으므로 아래 업로드 단계로 진행
                        else:
                            logger.warning(
                                f"  ⚠️ 자동 수정 후에도 기준 미달 "
                                f"(점수: {re_val['score']}/100) — pending 저장"
                            )
                            post_data = fixed  # 그래도 수정본 저장
                            post_data["adsense_score"] = re_val["score"]
                            validation = re_val
                    else:
                        logger.warning("  ⚠️ 자동 수정 불가 — pending 저장")
                except Exception as _fe:
                    logger.warning(f"  ⚠️ 자동 수정 오류 (무시): {_fe}")

                # 재검증 후에도 기준 미달이면 pending 저장
                if validation["recommendation"] != "upload" or validation["score"] < ADSENSE_MIN_SCORE:
                    msg = (
                        f"AdSense 기준 미달 — pending 저장: '{title}' "
                        f"(점수: {validation['score']}/100, 권장: {validation['recommendation']})"
                    )
                    logger.warning(f"  ⚠️ {msg}")
                    post_data["status"] = "pending"
                    _pid = register_post(post_data, PostStatus.PENDING, blog_config, source=_source, run_number=_run_number)
                    save_draft(_pid, post_data)
                    save_pending_posts([post_data], blog_config)
                    completed_posts.append(post_data)
                    success_count += 1
                    continue

            logger.info(f"  ✅ AdSense 검증 통과 (점수: {validation['score']}/100) — 업로드")
        # ─────────────────────────────────────────────────────────────────────────────

        # ── ③.5 최종 편집 (제목↔소제목 정합성·문체·SEO 마무리) ────────────────────
        try:
            from final_editor import polish_post
            post_data = polish_post(post_data)
        except Exception as _fe:
            logger.debug(f"  최종 편집 건너뜀 (무시): {_fe}")
        # ─────────────────────────────────────────────────────────────────────────────

        # ── ③.7 경험 주장 게이트 — 마지막으로 글이 바뀐 뒤에 검사합니다 ──────────
        # 호구와트몰 링크(AIOPS-457): 켜진 블로그만 삽입·확인, 빠지면 보류합니다
        _hold = (shop_cta.apply(post_data, blog_config)
                 or experience_hold_reason(post_data, (blog_config or {}).get("id", "")))
        if _hold:
            logger.warning(f"  ⛔ 품질 보류 — pending 저장: '{post_data.get('title', '')}' — {_hold}")
            post_data["status"] = "pending"
            post_data["pending_reason"] = _hold
            _pid = register_post(post_data, PostStatus.PENDING, blog_config, source=_source, run_number=_run_number)
            save_draft(_pid, post_data)
            save_pending_posts([post_data], blog_config)
            completed_posts.append(post_data)
            success_count += 1
            continue

        # ── ④ 레지스트리 등록 (pending) + 초안 저장 ─────────────────────────────────
        _post_id = register_post(post_data, PostStatus.PENDING, blog_config, source=_source, run_number=_run_number)
        save_draft(_post_id, post_data)

        # ── ⑤ Blogger 업로드 (최대 MAX_UPLOAD_RETRY회 재시도) ───────────────────────
        result = None
        for upload_try in range(1, MAX_UPLOAD_RETRY + 1):
            result = upload_post(post_data, blog_config)
            if result:
                break  # 성공 또는 "DUPLICATE" — 중복은 재시도해도 결과가 같으므로 즉시 중단
            if upload_try < MAX_UPLOAD_RETRY:
                _wait = 5 * upload_try
                logger.warning(
                    f"  업로드 실패 — {_wait}s 대기 후 재시도 "
                    f"({upload_try}/{MAX_UPLOAD_RETRY})"
                )
                time.sleep(_wait)

        if result == "EXPERIENCE_HOLD":
            update_post_status(_post_id, PostStatus.PENDING, error=post_data.get("pending_reason"))
            post_data["status"] = "pending"
            save_pending_posts([post_data], blog_config)
            completed_posts.append(post_data)
            success_count += 1
            continue

        if result == "DUPLICATE":
            # 실패가 아니라 중복 가드의 정상 차단 — 실패 집계·재시도 큐에서 제외
            msg = f"중복 주제 — 업로드 건너뜀: '{title}' (유사 제목 이미 발행됨)"
            update_post_status(_post_id, PostStatus.SKIPPED, error=msg)
            logger.warning(f"  ⏭ {msg}")
            if i < len(keywords):
                time.sleep(2)
            continue

        if result:
            url = result.get("url", "")
            post_data["blogUrl"] = url
            update_post_status(_post_id, PostStatus.PUBLISHED, blog_url=url)
            logger.info(f"  ✅ 업로드 성공: {url}")

            # ── ⑥ 소셜 미디어 콘텐츠 생성 (완전 non-blocking) ──────────────────────
            try:
                from feature_flags import is_enabled as _flag
                from social_publisher import publish_all, generate_social_content
                if not _flag("social_content"):
                    # 스위치가 꺼져 있으면 생성 자체를 하지 않습니다. 지금까지는
                    # SOCIAL_AUTO_PUBLISH=false여도 콘텐츠는 매번 만들어 두고
                    # 게시만 건너뛰었습니다 — 한 번도 쓰이지 않는 것을 만드느라
                    # Claude 호출과 356KB를 계속 썼습니다.
                    logger.info("  📱 소셜 콘텐츠 스위치 꺼짐 — 생성 건너뜀")
                    social_result = None
                elif SOCIAL_AUTO_PUBLISH:
                    _img_m = re.search(r'<img[^>]+src="([^"]+)"', post_data.get("content", ""))
                    social_result = publish_all(
                        post_data, blog_url=url,
                        image_url=_img_m.group(1) if _img_m else None,
                    )
                else:
                    social_content = generate_social_content(post_data, blog_url=url)
                    _skip = {"skipped": True, "reason": "SOCIAL_AUTO_PUBLISH=false"}
                    social_result = {
                        "socialContent": social_content,
                        "instagram": _skip, "threads": _skip, "tiktok": _skip,
                    }
                    logger.info(f"  📱 소셜 콘텐츠 생성 완료")
                if social_result:
                    post_data["socialContent"]    = social_result.get("socialContent")
                    post_data["social_instagram"] = social_result.get("instagram")
                    post_data["social_threads"]   = social_result.get("threads")
                    post_data["social_tiktok"]    = social_result.get("tiktok")
            except Exception as _se:
                logger.warning(f"  ⚠️ 소셜 콘텐츠 생성 실패 (무시): {_se}")

            # ── ⑦ 씨앗 댓글 (완전 non-blocking — 업로드 성공에 영향 없음) ────────────
            try:
                from comment_manager import seed_new_post as _seed_post
                _blogger_post_id = result.get("id", "")
                post_data["_blogger_post_id"] = _blogger_post_id
                _seed_post(post_data, blog_config or {}, blogger_post_id=_blogger_post_id)
            except Exception as _cm_e:
                logger.debug(f"  씨앗 댓글 건너뜀 (무시): {_cm_e}")

            completed_posts.append(post_data)
            success_count += 1
            blogger_count += 1
        else:
            msg = f"Blogger 업로드 최종 실패 ({MAX_UPLOAD_RETRY}회 시도): '{title}'"
            update_post_status(_post_id, PostStatus.FAILED, error=msg)
            logger.error(f"  ❌ {msg}")
            fail_count += 1
            error_messages.append(msg)

        # API 과부하 방지 (포스트 사이 2초 대기)
        if i < len(keywords):
            time.sleep(2)

    logger.info("\n" + "=" * 60)
    # success_count에는 검토 대기(pending) 저장도 들어 있어 '성공 1개'가
    # 실제로는 게시 0건인 회차가 많았습니다(blog2 12/16·12/18·12/21). 나눠 적습니다.
    logger.info(
        f"{blog_label}완료: 게시 {blogger_count}개 / 검토 대기 {max(0, success_count - blogger_count)}개 "
        f"/ 실패 {fail_count}개"
    )
    logger.info("=" * 60)

    # 대시보드 데이터 업데이트
    try:
        if review and completed_posts:
            save_pending_posts(completed_posts, blog_config)
            logger.info("검토 대기 포스트 저장 완료")
        log_run(
            keywords=keywords,
            results=completed_posts,
            blogger_uploaded=blogger_count if not (dry_run or review) else 0,
            errors=fail_count,
            blog_config=blog_config,
            error_messages=error_messages,
        )
        export_dashboard()
        logger.info("대시보드 데이터 업데이트 완료")
    except Exception as e:
        logger.warning(f"대시보드 업데이트 실패 (무시): {e}")

    # 자동 시리즈 결과를 이번 실행 집계에 합칩니다 (AIOPS-65 ④-가).
    # 2026-11-27 blog1: 시리즈 1·2편 생성 실패, 3편 검토 대기였는데 run_series가
    # None을 돌려줘 집계에서 빠졌고, 결과가 "발행 시도 없음·실패 0"(idle)으로
    # 남아 실패 알림도 건너뛰었습니다.
    st = series_tally or {}
    return {
        "blog": cfg.get("name") or "기본",
        "attempted": success_count + fail_count + st.get("attempted", 0),
        # success_count는 pending 저장(품질 미달·글자 수 미달)까지 성공으로 셉니다.
        # 블로그에 실제로 올라간 건수는 blogger_count뿐이라, 발행 여부를 판단할
        # 때는 반드시 이 값을 봐야 합니다. 이걸 구분하지 않으면 "성공 1건"인데
        # 블로그는 비어 있는 상태를 놓칩니다 (2026-08-22 확인).
        "published": blogger_count + st.get("published", 0),
        "pending": max(0, success_count - blogger_count) + st.get("pending", 0),
        "success": success_count + st.get("published", 0) + st.get("pending", 0),
        "failed": fail_count + st.get("failed", 0),
        "errors": list(error_messages) + list(st.get("errors", [])),
    }


# ──────────────────────────────────────────────────────────────────────────────
# 시리즈 모드
# ──────────────────────────────────────────────────────────────────────────────

def _series_publishing_paused(blog_id: str) -> bool:
    """이 블로그의 자동 발행이 멈춰 있는지. 모르겠으면 '멈춤'으로 봅니다.

    발행 스케줄을 읽을 수 없거나 blog_id 가 비어 있으면 올리지 않습니다 —
    잘못된 블로그에 올리거나 멈춰야 할 때 올리는 쪽이 안 올리는 쪽보다
    되돌리기 어렵습니다.
    """
    if not blog_id:
        logger.warning("시리즈 계획에 blog_id 가 없습니다 — 발행하지 않습니다")
        return True
    try:
        from publish_schedule import posts_for_today
        return posts_for_today(blog_id) <= 0
    except Exception as exc:
        logger.error(f"발행 스케줄을 읽지 못했습니다 ({exc}) — 발행하지 않습니다")
        return True


def process_scheduled_series() -> None:
    """발행 예약된 시리즈 편을 처리합니다 (매일 스케줄 실행용).

    logs/series.json에서 status=scheduled인 편 중 예약일이 오늘 이하인 것을
    찾아 run_series로 이어서 생성·게시합니다. run_series는 이미 처리된 편과
    예약일 미도래 편을 건너뛰므로 안전하게 재실행됩니다.
    자료 부족(방영 직후) 시 다음 날로 자동 재예약됩니다.
    """
    from datetime import date as _date
    from series_planner import load_series

    today = _date.today().isoformat()
    all_series = load_series()
    blogs = {b.get("id"): b for b in get_blog_configs()}

    due_plans = []
    for plan in all_series:
        eps = plan.get("episodes", [])
        due = [
            e for e in eps
            if e.get("status") == "scheduled"
            and (not e.get("scheduled_date") or e["scheduled_date"] <= today)
        ]
        waiting = [e for e in eps if e.get("status") == "scheduled"]
        if due:
            due_plans.append((plan, due))
        elif waiting:
            nxt = min((e.get("scheduled_date") or "미정") for e in waiting)
            logger.info(
                f"⏳ '{plan.get('series_title','?')}' 예약 {len(waiting)}편 대기 중 (다음 {nxt})"
            )

    if not due_plans:
        logger.info("오늘 처리할 발행 예약 편이 없습니다")
        return

    for plan, due in due_plans:
        blog_id = plan.get("blog_id") or ""
        # 발행 스케줄이 내려가 있으면 예약 시리즈도 올리지 않습니다.
        # 2026-10-08: publish_schedule.json 으로 세 블로그를 모두 멈췄는데도
        # 이 함수는 그 파일을 보지 않아서 series-schedule.yml 이 매일 계속
        # 발행하고 있었습니다. blog-run.yml 만 막고 옆문을 열어둔 셈이었습니다.
        if _series_publishing_paused(blog_id):
            logger.info(
                f"⏸ '{plan.get('series_title','?')}' 예약 {len(due)}편 보류 — "
                f"{blog_id or '블로그 미지정'}의 발행 스케줄이 꺼져 있습니다 "
                f"(publish_schedule.json 에서 enabled 를 true 로 바꾸면 재개)"
            )
            continue
        cfg = blogs.get(blog_id)
        logger.info("=" * 60)
        logger.info(
            f"📅 예약 처리: '{plan.get('series_title','?')}' — "
            f"오늘 도래 {len(due)}편 ({', '.join(str(e.get('drama_episode') or e.get('episode')) + '화' for e in due)})"
        )
        run_series(
            plan.get("keyword", ""),
            plan.get("total_episodes", len(plan.get("episodes", []))),
            series_plan=plan,
            blog_config=cfg,
        )


def run_series(
    keyword: str,
    count: int = 4,
    dry_run: bool = False,
    review: bool = False,
    series_plan: dict | None = None,  # 기획이 이미 완료된 경우 바로 전달
    blog_config: dict | None = None,
) -> dict:
    """시리즈 포스트를 순서대로 기획·생성·게시합니다.

    Returns: 이번 실행에서 처리한 편만 센 집계
      {"attempted", "published", "pending", "failed", "errors"}
    이전 실행에서 이미 done/pending_review 인 편, 예약일 전 편은 세지 않습니다.
    """
    from series_planner import plan_series, build_series_nav, save_series, save_series_with_blog

    cfg = blog_config or {}
    blog_label = f"[{cfg.get('name', '기본')}] " if cfg.get("name") else ""

    logger.info("=" * 60)
    logger.info(f"{blog_label}시리즈 모드 시작: '{keyword}' {count}편")
    logger.info("=" * 60)

    if series_plan is None:
        series_plan = plan_series(keyword, count, blog_config=blog_config)
    if not series_plan:
        logger.error("시리즈 기획 실패 — 종료")
        return {"attempted": 1, "published": 0, "pending": 0, "failed": 1,
                "errors": [f"시리즈 기획 실패: {keyword}"]}
    # blog_id 태깅 보장
    if cfg.get("id") and not series_plan.get("blog_id"):
        series_plan["blog_id"] = cfg["id"]
        series_plan["blog_name"] = cfg.get("name", "")
    save_series(series_plan)
    logger.info(f"시리즈 기획 완료: '{series_plan.get('series_title')}'")
    for ep in series_plan.get("episodes", []):
        logger.info(f"  편 {ep['episode']}: {ep.get('title', '')}")

    generated_posts: list[dict] = []
    pending_list: list[dict] = []
    # 회차 ↔ 방금 만든 글의 짝. 저장 후 배정된 id를 회차에 적기 위한 것으로,
    # series.json에는 들어가지 않습니다 (회차 레코드를 오염시키면 안 됩니다).
    pending_eps: list[tuple[dict, dict]] = []
    episodes = series_plan.get("episodes", [])
    # 실행 전 상태를 적어 두고, 끝난 뒤 바뀐 편만 이번 실행 결과로 셉니다
    status_before = [ep.get("status") for ep in episodes]

    from datetime import date as _date
    today_str = _date.today().isoformat()

    # 드라마 회차 글은 하루 한 편까지. 기획 단계에서 날짜를 하루씩 나눠
    # 배정하지만, 하루에 실행이 두 번 돌면 그것만으로는 막히지 않습니다.
    # 2026-09-16에 같은 드라마 글 3편이 하루에 올라간 뒤 넣은 안전장치입니다.
    is_drama_series = series_plan.get("type") == "drama_episode_review"
    published_today = sum(
        1 for e in episodes if e.get("published_date") == today_str
    ) if is_drama_series else 0
    if is_drama_series and published_today:
        logger.info(
            f"📺 오늘 이미 {published_today}편 발행됨 — 드라마 회차 글은 하루 한 편까지입니다"
        )

    for ep_idx, ep in enumerate(episodes):
        ep_num = ep["episode"]
        ep_keyword = ep.get("search_keyword", keyword)

        # 하루 한 편 상한 — 방영 스케줄에 맞춰 한 회차씩 따라갑니다
        if is_drama_series and published_today >= 1:
            logger.info(f"--- [{ep_num}/{len(episodes)}편] 📺 하루 1편 상한 도달 — 내일 이어감 ---")
            continue

        # 이미 처리된 편은 건너뜀 (재실행·예약 처리 시 중복 방지)
        if ep.get("status") in ("done", "pending_review"):
            logger.info(f"--- [{ep_num}/{len(episodes)}편] 이미 처리됨({ep['status']}) — 건너뜀 ---")
            continue
        # 발행 예약 편: 예약일 전이면 건너뜀 (매일 예약 처리기가 도래 시 생성)
        if ep.get("status") == "scheduled":
            sched = ep.get("scheduled_date")
            if sched and sched > today_str:
                logger.info(
                    f"--- [{ep_num}/{len(episodes)}편] 📅 발행 예약 "
                    f"(방영 {ep.get('air_date','?')} → {sched} 작성 예정) — 건너뜀 ---"
                )
                continue
            logger.info(f"--- [{ep_num}/{len(episodes)}편] 📅 예약일 도래 — 생성 시도 ---")

        logger.info(f"\n--- [{ep_num}/{len(episodes)}편] '{ep_keyword}' 생성 중 ---")

        series_context = {
            **series_plan,
            "episode": ep_num,
            "focus": ep.get("focus", ""),
            "title": ep.get("title", ""),
            "drama_episode": ep.get("drama_episode"),  # 회차별 리뷰: 실제 드라마 회차
        }

        post_data = generate_series_post(ep_keyword, "N/A", series_context, blog_config=blog_config)
        if not post_data:
            if ep.get("scheduled_date") or ep.get("air_date"):
                # 예약 편: 자료 부족(방영 직후 기사 미집계 등) — 다음 날 재시도
                from datetime import timedelta as _td
                attempts = ep.get("schedule_attempts", 0) + 1
                ep["schedule_attempts"] = attempts
                if attempts >= 7:
                    logger.error(f"편 {ep_num} 예약 생성 7회 실패 — failed 처리")
                    ep["status"] = "failed"
                else:
                    ep["status"] = "scheduled"
                    ep["scheduled_date"] = (_date.today() + _td(days=1)).isoformat()
                    logger.warning(
                        f"편 {ep_num} 방영 후 자료 부족 — {ep['scheduled_date']}로 재예약 "
                        f"(시도 {attempts}/7)"
                    )
            else:
                logger.error(f"편 {ep_num} 생성 실패 — 건너뜀")
                ep["status"] = "failed"
            save_series(series_plan)
            continue

        ep["status"] = "generated"
        nav_html = build_series_nav(series_plan, ep_num, blog_url=cfg.get("url", ""))
        post_data["series_nav"] = nav_html
        post_data["series_label"] = series_plan.get("series_label", "")

        if dry_run:
            logger.info(f"[테스트] 편 {ep_num}: '{post_data.get('title','?')}' ({post_data.get('word_count',0)}자)")
            ep["status"] = "done"
            generated_posts.append(post_data)
            save_series(series_plan)
            continue

        if review:
            post_data["status"] = "pending"
            pending_list.append(post_data)
            ep["status"] = "pending_review"
            pending_eps.append((ep, post_data))   # 저장 후 id를 받아 적을 짝
            generated_posts.append(post_data)
            save_series(series_plan)
            continue

        # 분량 미달 → pending 저장 (thin content 업로드 방지)
        # 드라마 회차별 리뷰는 단일 회차 주제 특성상 기준 완화 (2000자)
        series_min_wc = 2000 if series_plan.get("type") == "drama_episode_review" else 2500
        series_wc = post_data.get("word_count", 0)
        if series_wc < series_min_wc:
            logger.warning(f"  ⚠️ [편 {ep_num}] 글자 수 미달 ({series_wc}자 < {series_min_wc}자) — pending 저장")
            post_data["status"] = "pending"
            pending_list.append(post_data)
            ep["status"] = "pending_review"
            pending_eps.append((ep, post_data))   # 저장 후 id를 받아 적을 짝
            generated_posts.append(post_data)
            save_series(series_plan)
            continue

        # 문장을 훼손할 팩트체크 치환을 건너뛴 편은 그 주장이 남아 있어 pending 저장
        _fc = post_data.get("fact_check") or {}
        if _fc.get("broken_fixes"):
            _left = _fc.get("issues_found", 0) - _fc.get("fixes_applied", 0)
            post_data["pending_reason"] = f"팩트체크 미수정 {_left}건 (문장 훼손 치환 건너뜀)"
            logger.warning(f"  ⚠️ [편 {ep_num}] {post_data['pending_reason']} — pending 저장")
            post_data["status"] = "pending"
            pending_list.append(post_data)
            ep["status"] = "pending_review"
            pending_eps.append((ep, post_data))   # 저장 후 id를 받아 적을 짝
            generated_posts.append(post_data)
            save_series(series_plan)
            continue

        # AdSense 정책 검증
        if ADSENSE_VALIDATION:
            validation = validate_adsense(post_data)
            post_data["adsense_score"] = validation["score"]
            post_data["adsense_recommendation"] = validation["recommendation"]
            if validation["recommendation"] == "reject":
                logger.error(
                    f"  ❌ [편 {ep_num}] AdSense 정책 위반 — 업로드 취소 (점수: {validation['score']}/100)"
                )
                for issue in validation["issues"]:
                    logger.error(f"     🔴 {issue}")
                ep["status"] = "rejected_policy"
                save_series(series_plan)
                continue
            if validation["recommendation"] == "review" or validation["score"] < ADSENSE_MIN_SCORE:
                logger.warning(
                    f"  ⚠️ [편 {ep_num}] AdSense 검토 필요 — pending 저장 (점수: {validation['score']}/100)"
                )
                post_data["status"] = "pending"
                pending_list.append(post_data)
                ep["status"] = "pending_review"
                pending_eps.append((ep, post_data))   # 저장 후 id를 받아 적을 짝
                generated_posts.append(post_data)
                save_series(series_plan)
                continue

        # ── 최종 편집 (제목↔소제목 정합성·문체·SEO 마무리) ──────────────────────
        try:
            from final_editor import polish_post
            post_data = polish_post(post_data)
        except Exception as _fe:
            logger.debug(f"  최종 편집 건너뜀 (무시): {_fe}")

        # 경험 주장 게이트 — 걸리면 업로드하지 않고 검토 대기로 보냅니다
        # 호구와트몰 링크(AIOPS-457): 켜진 블로그만 삽입·확인, 빠지면 보류합니다
        _hold = (shop_cta.apply(post_data, blog_config)
                 or experience_hold_reason(post_data, (blog_config or {}).get("id", "")))
        if _hold:
            post_data["pending_reason"] = _hold
        result = "EXPERIENCE_HOLD" if _hold else upload_post(post_data, blog_config)
        if result == "EXPERIENCE_HOLD":
            logger.warning(f"  ⛔ [편 {ep_num}] 품질 보류 — pending 저장: {post_data.get('pending_reason', '')}")
            post_data["status"] = "pending"
            pending_list.append(post_data)
            ep["status"] = "pending_review"
            pending_eps.append((ep, post_data))
        elif result == "DUPLICATE":
            ep["status"] = "skipped_duplicate"
            logger.warning(f"  ⏭ 편 {ep_num} 중복 주제 — 업로드 건너뜀")
        elif result:
            blogger_url = result.get("url", "")
            ep["status"] = "done"
            ep["blogger_url"] = blogger_url
            ep["post_id"] = result.get("id", "")
            ep["published_date"] = today_str   # 하루 1편 상한 판정 기준
            published_today += 1
            post_data["blogUrl"] = blogger_url
            logger.info(f"  ✅ 편 {ep_num} 업로드 완료: {blogger_url}")
        else:
            ep["status"] = "upload_failed"
            logger.error(f"  ❌ 편 {ep_num} 업로드 실패")

        generated_posts.append(post_data)
        save_series(series_plan)

        if ep_idx < len(episodes) - 1:
            time.sleep(3)

    has_scheduled = any(ep.get("status") == "scheduled" for ep in episodes)
    all_done = all(ep.get("status") in ("done", "pending_review", "skipped_duplicate") for ep in episodes)
    if has_scheduled:
        series_plan["status"] = "scheduled_wait"  # 예약 편 대기 중 — 매일 예약 처리기가 이어감
    else:
        series_plan["status"] = "completed" if all_done else "partial"
    save_series(series_plan)

    uploaded = sum(1 for ep in episodes if ep.get("status") == "done")
    errors = sum(1 for ep in episodes if ep.get("status") in ("failed", "upload_failed"))
    series_error_messages = [
        f"시리즈 편 {ep['episode']} 생성 실패: {ep.get('title', '')}"
        for ep in episodes if ep.get("status") == "failed"
    ] + [
        f"시리즈 편 {ep['episode']} Blogger 업로드 실패: {ep.get('title', '')}"
        for ep in episodes if ep.get("status") == "upload_failed"
    ]

    try:
        if pending_list:
            # 배정된 id를 회차에 적어 둡니다. 지금까지 회차와 글을 잇는 유일한
            # 끈이 제목이었는데, final_editor가 생성 후 제목을 교정하므로
            # (post_data["title"] = new_title) 그 순간 연결이 끊깁니다.
            # 실제로 pending_review 41편 중 35편이 어느 목록에서도 제목으로
            # 찾히지 않았습니다. id는 바뀌지 않으므로 끊길 일이 없습니다.
            assigned_ids = save_pending_posts(pending_list, blog_config)
            by_obj = {id(post): pid for post, pid in zip(pending_list, assigned_ids) if pid}
            for ep, post in pending_eps:
                pid = by_obj.get(id(post))
                if pid:
                    ep["post_id"] = pid
            save_series(series_plan)
        if generated_posts:
            log_run(
                keywords=[keyword],
                results=generated_posts,
                blogger_uploaded=uploaded if not (dry_run or review) else 0,
                errors=errors,
                blog_config=blog_config,
                error_messages=series_error_messages,
            )
            export_dashboard()
            logger.info("대시보드 데이터 업데이트 완료")
    except Exception as e:
        logger.warning(f"대시보드 업데이트 실패 (무시): {e}")

    logger.info("\n" + "=" * 60)
    logger.info(f"{blog_label}시리즈 완료: {uploaded}/{len(episodes)}편 성공")
    logger.info("=" * 60)

    return _series_run_tally(episodes, status_before)


_SERIES_FAILED = ("failed", "upload_failed", "rejected_policy")


def _series_run_tally(episodes: list[dict], status_before: list) -> dict:
    """run_series 한 번에서 상태가 바뀐 편만 세어 run_once 집계 형식으로 돌려줍니다.

    rejected_policy(애드센스 정책 위반)는 단독 글과 같이 실패로 셉니다.
    skipped_duplicate·scheduled 는 시도로 세지 않습니다.
    """
    changed = [
        ep for i, ep in enumerate(episodes)
        if i >= len(status_before) or ep.get("status") != status_before[i]
    ]
    published = sum(1 for ep in changed if ep.get("status") == "done")
    pending = sum(1 for ep in changed if ep.get("status") == "pending_review")
    failed_eps = [ep for ep in changed if ep.get("status") in _SERIES_FAILED]
    reason = {"failed": "생성 실패", "upload_failed": "Blogger 업로드 실패",
              "rejected_policy": "애드센스 정책 위반"}
    return {
        "attempted": published + pending + len(failed_eps),
        "published": published,
        "pending": pending,
        "failed": len(failed_eps),
        "errors": [
            f"시리즈 편 {ep.get('episode')} {reason[ep['status']]}: {ep.get('title', '')}"
            for ep in failed_eps
        ],
    }


# ──────────────────────────────────────────────────────────────────────────────
# 스케줄 모드
# ──────────────────────────────────────────────────────────────────────────────

def run_scheduled() -> None:
    """SCHEDULE_CRON 설정에 따라 주기적으로 실행합니다."""
    try:
        import schedule
    except ImportError:
        logger.error("schedule 패키지가 필요합니다: pip install schedule")
        sys.exit(1)

    parts = SCHEDULE_CRON.strip().split()
    if len(parts) < 2:
        logger.error(f"잘못된 SCHEDULE_CRON 형식: '{SCHEDULE_CRON}'")
        sys.exit(1)

    try:
        minute, hour = int(parts[0]), int(parts[1])
        time_str = f"{hour:02d}:{minute:02d}"
    except (ValueError, IndexError):
        logger.error(f"잘못된 SCHEDULE_CRON 형식: '{SCHEDULE_CRON}'")
        sys.exit(1)
    def _run_all_blogs() -> None:
        for blog_cfg in get_blog_configs():
            run_once(blog_config=blog_cfg)

    schedule.every().day.at(time_str).do(_run_all_blogs)
    logger.info(f"스케줄 등록: 매일 {time_str} 전체 블로그 실행 (cron: {SCHEDULE_CRON})")
    logger.info("Ctrl+C로 종료")

    while True:
        schedule.run_pending()
        time.sleep(30)


# ──────────────────────────────────────────────────────────────────────────────
# 인터랙티브 키워드 입력
# ──────────────────────────────────────────────────────────────────────────────

def _prompt_keywords(preset: list[str] | None = None) -> list[str] | None:
    """
    키워드를 대화형으로 입력받습니다.
    - preset 이 있으면 미리 표시하고 수정 여부를 묻습니다.
    - 빈 입력 시 트렌드 자동 수집으로 진행합니다.
    """
    print("\n" + "=" * 60)
    print("  블로그 자동화 — 키워드 직접 입력")
    print("=" * 60)

    if preset:
        print(f"  현재 키워드: {', '.join(preset)}")
        ans = input("  이대로 사용하시겠습니까? [Y/n] ").strip().lower()
        if ans in ("", "y", "yes"):
            print("=" * 60 + "\n")
            return preset

    print("  여러 키워드는 쉼표(,)로 구분하세요.")
    print("  예) 2026년 ETF 투자 전략, AI 업무 자동화, 건강보험 환급금")
    print("  (비워두면 트렌드 자동 수집)")
    raw = input("\n  키워드 입력: ").strip()
    print("=" * 60 + "\n")

    if not raw:
        logger.info("키워드 미입력 — 트렌드 자동 수집으로 진행")
        return None

    keywords = [k.strip() for k in raw.split(",") if k.strip()]
    if not keywords:
        logger.info("유효한 키워드 없음 — 트렌드 자동 수집으로 진행")
        return None

    logger.info(f"수동 입력 키워드 {len(keywords)}개: {keywords}")
    return keywords


# ──────────────────────────────────────────────────────────────────────────────
# 진입점
# ──────────────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(description="블로그 자동화 시스템")
    parser.add_argument("--once", action="store_true", help="즉시 1회 실행")
    parser.add_argument("--test", action="store_true", help="글 생성만 (업로드 없음)")
    parser.add_argument("--review", action="store_true", help="검토 모드 — 글 생성 후 pending_posts.json에 저장 (업로드 없음)")
    parser.add_argument("--keyword", type=str, help="특정 키워드로 실행 (쉼표로 복수 지정)")
    parser.add_argument("--article-type", default="auto",
                        help="글 구조 템플릿 지정 (auto=키워드로 자동 판정). "
                             "후보는 python template_advisor.py '<키워드>' 로 확인")
    parser.add_argument("--interactive", "-i", action="store_true", help="키워드 직접 입력 후 즉시 실행")
    parser.add_argument("--series", action="store_true", help="시리즈 모드 — 주제를 N편으로 분할 기획·생성·게시 (--keyword 필수)")
    parser.add_argument("--series-count", type=int, default=4, metavar="N", help="시리즈 편수 (2~5, 회차별 리뷰는 1~8, 기본값 4)")
    parser.add_argument("--series-type", default="auto", dest="series_type",
                        choices=["auto", "drama", "drama_episodes"],
                        help="시리즈 유형: auto=블로그별 자동, drama=드라마 테마형 리뷰(첫인상·인물·총평), drama_episodes=드라마 회차별 리뷰(매 화 1편)")
    parser.add_argument("--start-episode", type=int, default=1, dest="start_episode", metavar="N",
                        help="드라마 회차별 리뷰 시작 회차 (drama_episodes 전용, 기본 1화)")
    parser.add_argument("--process-scheduled-series", action="store_true", dest="process_scheduled",
                        help="발행 예약된 시리즈 편 처리 — 예약일이 된 회차를 생성·게시 (매일 스케줄용)")
    parser.add_argument("--setup", action="store_true", help="AdSense 심사 필수 페이지 생성 (개인정보처리방침·블로그 소개)")
    parser.add_argument("--blog", type=str, default="", metavar="BLOG_ID",
                        help="특정 블로그 ID만 실행 (BLOGS_CONFIG의 id 값; 기본값: 모든 블로그)")
    parser.add_argument("--weekly-check", action="store_true",
                        help="주간 시스템 점검 및 학습 실행 (weekly_learning.py)")
    parser.add_argument("--auto-repair", action="store_true",
                        help="자동 진단·수리 실행 (auto_repair.py)")
    parser.add_argument("--dry", action="store_true",
                        help="--auto-repair 와 함께 사용: 진단만 하고 실제 수리는 하지 않음")
    parser.add_argument("--retry", action="store_true",
                        help="실패한 포스트 재시도 (post_registry의 failed/retry_queued 상태 포스트)")
    parser.add_argument("--retry-max", type=int, default=10, metavar="N",
                        help="한 번에 재시도할 최대 포스트 수 (기본값: 10)")
    parser.add_argument("--retry-age", type=int, default=7, metavar="DAYS",
                        help="재시도 대상 포스트 최대 보존 일수 (기본값: 7일)")
    args = parser.parse_args()

    keywords = None
    if args.keyword:
        keywords = [k.strip() for k in args.keyword.split(",") if k.strip()]

    if args.interactive:
        keywords = _prompt_keywords(keywords)

    if args.weekly_check:
        logger.info("=== 주간 학습 및 시스템 점검 모드 ===")
        from weekly_learning import run_weekly_check
        report = run_weekly_check()
        health = report["analysis"].get("health_score")
        issues = report.get("issues", [])
        logger.info(f"점검 완료 | 건강점수: {health} | 이슈: {len(issues)}건")
        return

    if args.retry:
        logger.info("=== 실패 포스트 재시도 모드 ===")
        all_blogs = get_blog_configs()
        if args.blog:
            target_blogs = [b for b in all_blogs if b.get("id") == args.blog] or all_blogs
        else:
            target_blogs = all_blogs
        if not _check_config():
            sys.exit(1)
        total = {"success": 0, "failed": 0, "skipped": 0}
        for blog_cfg in target_blogs:
            blog_label = f"[{blog_cfg.get('name', blog_cfg.get('id', ''))}] "
            logger.info(f"{blog_label}실패 포스트 재시도 시작")
            counts = retry_failed_posts(
                blog_config=blog_cfg,
                max_posts=args.retry_max,
                max_age_days=args.retry_age,
            )
            for k in total:
                total[k] += counts.get(k, 0)
        logger.info(
            f"전체 재시도 완료 — 성공: {total['success']} / 실패: {total['failed']} / 건너뜀: {total['skipped']}"
        )
        try:
            export_dashboard()
        except Exception as _e:
            logger.warning(f"대시보드 업데이트 실패 (무시): {_e}")
        return

    if args.auto_repair:
        dry = getattr(args, "dry", False)
        logger.info(f"=== 자동 수리 모드{'(dry-run)' if dry else ''} ===")
        from auto_repair import run_auto_repair
        report = run_auto_repair(dry_run=dry)
        logger.info(
            f"수리 완료 | 건강점수: {report['health_score']}/100 | "
            f"이슈: {report['issues_found']}개 | 수리: {report['repairs_applied']}개"
        )
        return

    if args.setup:
        logger.info("=== AdSense 셋업 모드: 필수 페이지 생성 + 자동 광고 테마 주입 + ads.txt ===")
        from page_creator import create_required_pages, setup_ads_txt
        from blogger_uploader import inject_adsense_to_theme

        setup_blogs = get_blog_configs()
        if args.blog:
            filtered = [b for b in setup_blogs if b.get("id") == args.blog]
            setup_blogs = filtered if filtered else setup_blogs

        if not setup_blogs:
            logger.error("BLOGS_CONFIG에 블로그가 없습니다 — .env 또는 GitHub Secrets 확인")
            sys.exit(1)

        for blog_cfg in setup_blogs:
            blog_name = blog_cfg.get("name") or blog_cfg.get("id", "")
            logger.info(f"\n── {blog_name} 필수 페이지 생성 ──")
            # 블로그별 맞춤 페이지 생성 (theme 자동 감지)
            results = create_required_pages(blog_cfg)
            for page_key, url in results.items():
                if url:
                    logger.info(f"  ✅ {page_key}: {url}")
                else:
                    logger.error(f"  ❌ {page_key}: 생성 실패")
            # AdSense 자동 광고 스크립트를 블로그 테마에 주입
            logger.info(f"  AdSense 자동 광고 테마 주입 시도: {blog_name}")
            ok = inject_adsense_to_theme(blog_cfg)
            if ok:
                logger.info(f"  ✅ AdSense 자동 광고 활성화: {blog_name}")
            else:
                logger.warning(f"  ⚠️ 테마 주입 실패 — Blogger 관리자에서 수동으로 AdSense 연결 필요: {blog_name}")

        # ads.txt 설정 가이드 출력 (블로그별 1회만)
        first_blog = setup_blogs[0] if setup_blogs else None
        setup_ads_txt(first_blog)
        return

    # 블로그 목록 결정
    all_blogs = get_blog_configs()
    if args.blog:
        target_blogs = [b for b in all_blogs if b.get("id") == args.blog]
        if not target_blogs:
            logger.warning(f"블로그 ID '{args.blog}'를 BLOGS_CONFIG에서 찾을 수 없습니다.")
            logger.warning(f"사용 가능한 블로그: {[b.get('id') for b in all_blogs]} — 전체 블로그로 실행합니다.")
            target_blogs = all_blogs
    else:
        target_blogs = all_blogs

    if len(target_blogs) > 1:
        logger.info(f"다중 블로그 모드: {len(target_blogs)}개 블로그 순차 실행")
        for b in target_blogs:
            logger.info(f"  - [{b.get('id')}] {b.get('name', '')}")

    if getattr(args, "process_scheduled", False):
        if not _check_config():
            sys.exit(1)
        process_scheduled_series()
        return

    if args.series:
        if not keywords:
            logger.error("시리즈 모드는 --keyword 가 필수입니다 (예: --series --keyword '재테크 완전정복')")
            sys.exit(1)
        series_kw = keywords[0]
        series_type = getattr(args, "series_type", "auto")
        # 회차별 리뷰는 최대 8편(8회차)까지 허용, 나머지 유형은 기존 2~5편 유지
        if series_type == "drama_episodes":
            series_count = max(1, min(getattr(args, "series_count", 4), 8))
        else:
            series_count = max(2, min(getattr(args, "series_count", 4), 5))
        skip_blogger = args.test or args.review
        if not _check_config(skip_blogger=skip_blogger):
            sys.exit(1)

        # 시리즈 유형별 사전 기획 (auto는 run_series 내부의 블로그별 기획 사용)
        def _make_pre_plan():
            if series_type == "drama":
                from series_planner import plan_drama_series
                logger.info(f"[드라마 리뷰 시리즈] '{series_kw}' 테마형 기획")
                return plan_drama_series(series_kw, series_count)
            if series_type == "drama_episodes":
                from series_planner import plan_drama_episode_series
                start_ep = max(1, getattr(args, "start_episode", 1))
                logger.info(f"[드라마 회차별 리뷰] '{series_kw}' {start_ep}화부터 {series_count}편")
                return plan_drama_episode_series(series_kw, series_count, start_ep)
            return None

        for blog_cfg in target_blogs:
            pre_plan = _make_pre_plan()
            if series_type != "auto" and not pre_plan:
                logger.error("시리즈 사전 기획 실패 — 종료")
                sys.exit(1)
            if args.test:
                logger.info(f"[시리즈 테스트] '{series_kw}' {series_count}편 — 업로드 없이 생성만")
                run_series(series_kw, series_count, dry_run=True, series_plan=pre_plan, blog_config=blog_cfg)
            elif args.review:
                logger.info(f"[시리즈 검토] '{series_kw}' {series_count}편 — pending에 저장")
                run_series(series_kw, series_count, review=True, series_plan=pre_plan, blog_config=blog_cfg)
            else:
                run_series(series_kw, series_count, series_plan=pre_plan, blog_config=blog_cfg)
        return

    if not _check_config(skip_blogger=(args.test or args.review)):
        sys.exit(1)

    if args.test:
        logger.info("테스트 모드 — 업로드 없이 글만 생성합니다")
        for blog_cfg in target_blogs:
            run_once(keywords=keywords, dry_run=True, blog_config=blog_cfg)
        return

    if args.review:
        logger.info("검토 모드 — pending_posts.json에 저장합니다")
        for blog_cfg in target_blogs:
            run_once(keywords=keywords, review=True, blog_config=blog_cfg)
        return

    if args.once or args.interactive or keywords:
        # 사람이 고른 템플릿은 이 실행 동안만 유지됩니다 (수동 발행 전용)
        from content_generator import article_type_override
        with article_type_override(getattr(args, "article_type", "auto")):
            summaries = [run_once(keywords=keywords, blog_config=blog_cfg)
                         for blog_cfg in target_blogs]
        _exit_on_publish_failure(summaries)
    else:
        run_scheduled()


def _save_publish_summary(attempted: int, published: int, pending: int,
                          failed: int, summaries: list[dict],
                          path: str | None = None,
                          status: str | None = None) -> None:
    """이번 실행의 발행 결과를 워크플로가 읽을 수 있게 남깁니다.

    후속 단계(사이트맵 제출 등)가 "발행이 있었는가"로 갈리는데, 지금까지는
    종료 코드에만 의존해 암묵적으로 건너뛰어졌습니다. 부수효과에 기대면
    단계 순서가 바뀔 때 조용히 어긋나므로 값을 명시적으로 남깁니다.

    status 는 published / partial / held / failed / idle 입니다.
    품질 보류(held)는 종료 코드 0이라, 이 필드가 없으면 성공과 구분이 안 됩니다.
    """
    import json as _json
    import sys as _sys
    from datetime import datetime, timezone
    if status is None:
        status = classify_run_outcome(attempted, published, pending, failed)
    if path is None:
        # 테스트가 실제 logs/를 오염시키지 않도록 — 검증이 필요한 테스트는
        # path를 직접 넘깁니다
        if "pytest" in _sys.modules:
            return
        path = os.path.join(os.path.dirname(__file__), "logs",
                            "last_publish_summary.json")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            _json.dump({
                "ranAt": datetime.now(timezone.utc).isoformat(),
                "status": status,
                "attempted": attempted, "published": published,
                "pending": pending, "failed": failed,
                "blogs": [{"blog": s.get("blog"), "published": s.get("published", 0),
                           "pending": s.get("pending", 0), "failed": s.get("failed", 0)}
                          for s in summaries],
            }, f, ensure_ascii=False, indent=2)
    except OSError as e:
        logger.warning(f"발행 요약 저장 실패 (무시): {e}")


def _github_escape(text: str) -> str:
    """Actions 워크플로 명령어에서 줄바꿈·% 가 깨지지 않게 바꿉니다."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def summarize_pending_reasons(limit: int = 3) -> str:
    """검토 대기 글의 보류 사유를 실제 값으로 집계합니다.

    예전에는 게시 0건일 때 "ADSENSE_MIN_SCORE 미달이거나 글자 수 미달"을
    고정으로 찍었습니다. 2026-12-09·12-10 blog3는 두 기준을 모두 넣고도
    팩트체크 게이트에서 막혔는데, 요약이 점수 문제로 읽혀 원인 파악이
    하루 늦었습니다. 이제 pending 저장소의 사유를 세어 보여 줍니다.
    """
    try:
        import pending_store
        entries = pending_store.load() or []
    except Exception as exc:      # 집계 실패로 발행 판정을 막지는 않습니다
        logger.debug(f"보류 사유 집계 생략: {exc}")
        return "사유 미기록"

    counts: dict[str, int] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if entry.get("status") not in ("pending", "expired"):
            continue
        reason = (entry.get("pendingReason") or entry.get("pending_reason") or "").strip()
        label = reason.split(":", 1)[0].strip() if reason else ""
        label = re.sub(r"\s*\d+\s*건.*$", "", label).strip()[:40] or "사유 미기록"
        counts[label] = counts.get(label, 0) + 1

    if not counts:
        return "사유 미기록"
    ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    shown = [f"{label} {n}건" if n > 1 else label for label, n in ordered[:limit]]
    if len(ordered) > limit:
        shown.append(f"외 {len(ordered) - limit}종")
    return " · ".join(shown)


def _surface_publish_status(status: str, attempted: int, published: int,
                            pending: int, failed: int) -> None:
    """잡 출력·스텝 요약·어노테이션으로 결과를 드러냅니다.

    품질 보류는 종료 코드 0입니다. 로그만 보면 게시 성공과 같아서,
    Actions 화면의 warning 과 잡 요약, GITHUB_OUTPUT(status)으로 구분합니다.
    """
    out = os.getenv("GITHUB_OUTPUT")
    if out:
        try:
            with open(out, "a", encoding="utf-8") as f:
                f.write(
                    f"status={status}\n"
                    f"published={published}\n"
                    f"pending={pending}\n"
                    f"failed={failed}\n"
                )
        except OSError as e:
            logger.warning(f"GITHUB_OUTPUT 기록 실패 (무시): {e}")

    titles = {
        "held": "품질 보류",
        "failed": "게시 실패",
        "partial": "일부 게시",
        "published": "게시 완료",
        "idle": "발행 시도 없음",
    }
    lines = {
        "held": (
            f"품질 보류 (held): 게시 0건, 검토 대기 {pending}건. "
            "품질 게이트가 의도대로 막았고 실행 실패가 아닙니다."
        ),
        "failed": (
            f"게시 실패: 시도 {attempted}건, 오류 {failed}건, 검토 대기 {pending}건"
        ),
        "partial": (
            f"일부 게시: 게시 {published}건, 오류 {failed}건, 검토 대기 {pending}건"
        ),
        "published": f"게시 {published}건 / 검토 대기 {pending}건 / 오류 {failed}건",
        "idle": "발행 시도 없음 — 처리할 키워드가 없었습니다",
    }
    message = lines.get(status, status)
    if status == "held":
        print(f"::warning title={titles[status]}::{_github_escape(message)}", flush=True)
    elif status == "failed":
        print(f"::error title={titles[status]}::{_github_escape(message)}", flush=True)
    elif status == "partial":
        print(f"::warning title={titles[status]}::{_github_escape(message)}", flush=True)

    summary = os.getenv("GITHUB_STEP_SUMMARY")
    if not summary:
        return
    heading = titles.get(status, status)
    body = (
        f"### {heading} ({status})\n\n"
        f"{message}\n\n"
        f"- 시도: {attempted}\n"
        f"- 게시: {published}\n"
        f"- 검토 대기: {pending}\n"
        f"- 오류: {failed}\n"
    )
    try:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(body)
    except OSError as e:
        logger.warning(f"스텝 요약 기록 실패 (무시): {e}")


def _exit_on_publish_failure(summaries: list[dict]) -> None:
    """진짜로 한 편도 못 올린 오류만 0이 아닌 코드로 끝냅니다.

    이게 없어서 2026-08-20~22 이틀 동안 콘텐츠 생성이 100% 실패하는데도
    워크플로가 계속 success로 끝났습니다. 실패 알림도 뜨지 않았고 대시보드
    어디에도 표시되지 않아, 발행이 멈춘 걸 아무도 몰랐습니다.

    시도 자체가 0건인 경우(오늘 처리할 예약이 없음 등)는 실패가 아닙니다 —
    할 일이 없던 것과 하려다 실패한 것은 구분해야 합니다.

    품질 게이트가 검토 대기로 돌린 경우(held)도 실패가 아닙니다. 종료 코드 1로
    두면 워크플로 실패로 집계되고, 뒤 블로그 잡이 스킵됩니다. 상태만 held 로
    남기고 0으로 끝냅니다. 생성 실패·업로드 오류는 그대로 1입니다.
    """
    attempted = sum(s.get("attempted", 0) for s in summaries)
    published = sum(s.get("published", 0) for s in summaries)
    pending = sum(s.get("pending", 0) for s in summaries)
    failed = sum(s.get("failed", 0) for s in summaries)
    status = classify_run_outcome(attempted, published, pending, failed)
    _save_publish_summary(attempted, published, pending, failed, summaries, status=status)
    _surface_publish_status(status, attempted, published, pending, failed)

    if attempted == 0:
        logger.info("발행 시도 없음 — 처리할 키워드가 없었습니다")
        return
    if published > 0:
        logger.info(f"발행 요약: 게시 {published}건 / 검토 대기 {pending}건 / 실패 {failed}건")
        return

    # 여기부터는 블로그에 한 편도 올라가지 않은 경우입니다.
    #
    # 심각도를 나눕니다. 업로드가 실패한 것과, 품질 게이트가 글을 붙잡은
    # 것은 다릅니다. 후자는 설계된 동작입니다 — 기준 미달 글을 내보내지
    # 않고 검토 대기로 돌린 것이므로 고장이 아닙니다.
    #
    # 2026-10-14: 둘 다 logger.error 로 기록하고 있었고, 구분선("=" * 60)
    # 까지 error 로 남겼습니다. code_repair 가 ERROR 줄을 세므로
    # "CRITICAL 7건"으로 집계됐는데, 열어 보니 10-07·10-08 두 번의 같은
    # 상황에서 나온 7줄이고 그중 2줄이 구분선이었습니다. 고칠 코드가 없는
    # 것을 고장으로 세는 쪽이, 정작 진짜 고장을 묻히게 합니다.
    #
    # 2026-10-31: 보류도 실패로 끝내고 있어 워크플로가 failure 로 끝났습니다.
    # blog3 는 blog2 가 성공일 때만 돌아서 금융NEWS 가 통째로 스킵됐고,
    # 색인 점검처럼 실행 결론을 세는 보고가 보류를 실패 일수에 넣었습니다.
    # 보류는 종료 코드 0, 상태 held 입니다. 진짜 오류만 0이 아닌 코드입니다.
    bar = "=" * 60
    if failed or pending <= 0:
        logger.error(bar)
        if failed:
            logger.error(f"❌ 게시 0건 — {attempted}건 시도, 오류 {failed}건")
        if not failed:
            logger.error(
                f"❌ 게시 0건 — {attempted}건을 시도했지만 "
                f"게시·검토 대기·오류가 모두 0입니다"
            )
        for s in summaries:
            for msg in (s.get("errors") or [])[:3]:
                logger.error(f"   [{s.get('blog')}] {msg}")
        logger.error(bar)
    else:
        logger.warning(bar)
        logger.warning(f"⚠️ 게시 0건 — 생성은 됐지만 {pending}건 모두 검토 대기로 빠졌습니다")
        logger.warning(f"   보류 사유: {summarize_pending_reasons()}")
        logger.warning("   품질 게이트가 의도대로 막은 것입니다 — 대시보드 검토 대기에서 확인하세요")
        for s in summaries:
            for msg in (s.get("errors") or [])[:3]:
                logger.warning(f"   [{s.get('blog')}] {msg}")
        logger.warning(bar)
        return
    sys.exit(1)


if __name__ == "__main__":
    main()

