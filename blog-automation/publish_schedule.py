"""블로그별 자동 발행 계획.

왜 파일로 빼는가
────────────────
발행량이 워크플로 YAML 안에 박혀 있었습니다. 당번을 연중일 % 3으로 정해
하루 한 블로그만 돌았고(블로그당 3일에 1편), 이걸 바꾸려면 매번 워크플로를
고쳐 PR을 올려야 했습니다. 조정할 일이 잦은 값은 코드가 아니라 설정이어야
합니다 — 이제 이 JSON 한 곳이 원본이고, 대시보드도 같은 파일을 고칩니다.

읽는 규칙
─────────
· 파일이 없거나 깨졌으면 "블로그별 하루 1편"으로 봅니다. 설정을 못 읽었다고
  발행이 조용히 멈추면, 초록불인데 글이 안 올라오는 상태가 됩니다.
· 모르는 블로그 id는 기본값(켜짐·1편)으로 취급합니다.
· postsPerDay는 0~5로 자릅니다. 0은 "오늘은 쉼"이고 enabled=false와 같습니다.
· days는 "daily"(매일) 또는 요일 번호 목록(0=월 … 6=일)입니다.

적용 범위
─────────
자동 실행(스케줄, 또는 trigger_source=external_schedule인 외부 트리거)에만
씁니다. 사람의 수동 발행(workflow_dispatch의 blog_id·posts_per_run,
manual-publish 워크플로)은 이 계획과 무관하게 그대로 동작합니다 — 급할 때
설정을 건드리지 않고 바로 올릴 수 있어야 하기 때문입니다.
"""

import argparse
import json
import logging
import os
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

SCHEDULE_PATH = os.path.join(os.path.dirname(__file__), "publish_schedule.json")

REGISTRY_PATH = os.path.join(os.path.dirname(__file__), "logs", "post_registry.json")

BLOG_IDS = ("blog1", "blog2", "blog3")
MAX_POSTS_PER_DAY = 5
DEFAULT_ENTRY = {"enabled": True, "postsPerDay": 1, "days": "daily"}

# 발행 시각은 KST 기준으로 판정합니다. 크론이 UTC 22:00(=다음날 07:00 KST)라
# UTC 요일로 보면 하루가 밀립니다.
KST = timezone(timedelta(hours=9))


def load_schedule(path: str = SCHEDULE_PATH) -> dict:
    """설정을 읽습니다. 못 읽으면 기본값 — 조용히 멈추지 않기 위해서입니다."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError) as e:
        logger.warning(f"발행 계획을 읽지 못해 기본값(블로그별 1편/일)으로 진행합니다: {e}")
        return {}
    if not isinstance(data, dict):
        logger.warning("발행 계획 형식이 dict가 아닙니다 — 기본값으로 진행합니다")
        return {}
    return data


def entry_for(blog_id: str, schedule: dict | None = None) -> dict:
    """블로그 하나의 설정을 정규화해 돌려줍니다.

    schedule 을 넘기지 않으면 파일에서 읽습니다.
    2026-10-08: 이 함수가 schedule=None 일 때 파일을 읽지 않고 곧장
    DEFAULT_ENTRY(켜짐·1편/일)로 떨어져서, publish_schedule.json 에
    enabled=false 를 적어도 posts_for_today('blog1') 이 1을 돌려줬습니다.
    즉 '스위치를 내렸는데 안 내려간' 상태였습니다. 읽을 수 없을 때만
    기본값으로 갑니다.
    """
    sched = load_schedule() if schedule is None else schedule
    blogs = (sched or {}).get("blogs")
    raw = blogs.get(blog_id) if isinstance(blogs, dict) else None
    if not isinstance(raw, dict):
        return dict(DEFAULT_ENTRY)

    enabled = raw.get("enabled", True)
    try:
        count = int(raw.get("postsPerDay", 1))
    except (TypeError, ValueError):
        logger.warning(f"{blog_id}의 postsPerDay 값이 숫자가 아닙니다 — 1편으로 봅니다")
        count = 1
    count = max(0, min(MAX_POSTS_PER_DAY, count))

    days = raw.get("days", "daily")
    if isinstance(days, list):
        days = [d for d in days if isinstance(d, int) and 0 <= d <= 6]
    elif days != "daily":
        logger.warning(f"{blog_id}의 days 값을 알 수 없어 매일로 봅니다: {days!r}")
        days = "daily"

    return {"enabled": bool(enabled), "postsPerDay": count, "days": days}


def posts_for_today(blog_id: str, schedule: dict | None = None,
                    now: datetime | None = None) -> int:
    """오늘 이 블로그가 발행할 편수. 0이면 오늘은 돌지 않습니다."""
    e = entry_for(blog_id, schedule)
    if not e["enabled"]:
        return 0
    days = e["days"]
    if days != "daily":
        today = (now or datetime.now(KST)).astimezone(KST).weekday()
        if today not in days:
            return 0
    return e["postsPerDay"]


def plan_for_today(schedule: dict | None = None,
                   now: datetime | None = None) -> dict[str, int]:
    sched = load_schedule() if schedule is None else schedule
    return {b: posts_for_today(b, sched, now) for b in BLOG_IDS}


# ── 중복 발행 가드 (AIOPS-175) ───────────────────────────────────────────────
# 외부 정시 트리거(workflow_dispatch)와 예약 cron을 함께 켜 두면 같은 날 두 번
# 불립니다. 자동 실행은 '계획 편수 − 오늘 이미 발행한 편수'만 발행합니다.

def published_today(blog_id: str, registry_path: str = REGISTRY_PATH,
                    now: datetime | None = None) -> int:
    """오늘(KST) 이 블로그에 자동 발행(source=auto)된 글 수.

    원장을 못 읽으면 예외를 그대로 올립니다. 0으로 보면 이미 올린 글을 또
    올릴 수 있으므로, 설정 파일과 달리 여기서는 멈추는 쪽이 안전합니다.
    publishedAt에 시간대가 없으면 UTC로 봅니다(GitHub 러너 기준).
    """
    with open(registry_path, encoding="utf-8") as f:
        registry = json.load(f)
    if not isinstance(registry, list):
        raise ValueError("발행 원장 형식이 list가 아닙니다")

    today = (now or datetime.now(KST)).astimezone(KST).date()
    count = 0
    for post in registry:
        if (post.get("blogId") != blog_id or post.get("status") != "published"
                or post.get("source") != "auto" or not post.get("publishedAt")):
            continue
        at = datetime.fromisoformat(post["publishedAt"].replace("Z", "+00:00"))
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        if at.astimezone(KST).date() == today:
            count += 1
    return count


def remaining_plan(plan: dict[str, int], registry_path: str = REGISTRY_PATH,
                   now: datetime | None = None) -> dict[str, int]:
    """계획에서 오늘 이미 발행한 편수를 뺍니다 (음수는 0)."""
    return {
        b: max(0, n - published_today(b, registry_path, now)) if n else 0
        for b, n in plan.items()
    }


# ── 1시간 단위 미발행 재확인 (AIOPS-457) ─────────────────────────────────────
# 07:00 예약이 GitHub에서 빠지거나 늦는 날이 잦아, 08·09·10시에 같은 워크플로를
# 다시 부릅니다. 이미 발행한 편수는 위 가드가 빼므로 중복 게시는 없습니다.
# 다만 품질 보류(pending)는 '발행'이 아니라서, 막지 않으면 매시간 새 글을
# 만들며 API 비용을 씁니다. 그래서 오늘 자동으로 시도한 횟수(발행·보류·건너뜀
# 모두)가 '계획 + 재시도 한도'에 닿으면 그 블로그는 더 시도하지 않습니다.

def attempts_today(blog_id: str, registry_path: str = REGISTRY_PATH,
                   now: datetime | None = None) -> int:
    """오늘(KST) 이 블로그에 자동(source=auto)으로 만든 글 수 — 상태 무관."""
    with open(registry_path, encoding="utf-8") as f:
        registry = json.load(f)
    if not isinstance(registry, list):
        raise ValueError("발행 원장 형식이 list가 아닙니다")

    today = (now or datetime.now(KST)).astimezone(KST).date()
    count = 0
    for post in registry:
        if post.get("blogId") != blog_id or post.get("source") != "auto":
            continue
        stamp = post.get("createdAt") or post.get("publishedAt")
        if not stamp:
            continue
        at = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        if at.astimezone(KST).date() == today:
            count += 1
    return count


def cap_retries(remaining: dict[str, int], plan: dict[str, int], retry_cap: int,
                registry_path: str = REGISTRY_PATH,
                now: datetime | None = None) -> dict[str, int]:
    """시도 횟수가 계획 + retry_cap 이상인 블로그는 0편으로 내립니다."""
    out = {}
    for b, n in remaining.items():
        if n and attempts_today(b, registry_path, now) >= plan.get(b, 0) + retry_cap:
            print(f"  {b}: 오늘 시도 한도 도달 — 재시도하지 않습니다 (계획 {plan.get(b, 0)} + 재시도 {retry_cap})")
            n = 0
        out[b] = n
    return out


def main() -> int:
    p = argparse.ArgumentParser(description="오늘의 블로그별 발행 계획을 출력합니다")
    p.add_argument("--github-output", action="store_true",
                   help="GITHUB_OUTPUT 형식으로 기록 (워크플로에서 사용)")
    p.add_argument("--subtract-published", action="store_true",
                   help="오늘(KST) 이미 자동 발행한 편수를 뺍니다 (자동 실행 중복 방지)")
    p.add_argument("--retry-cap", type=int, default=None,
                   help="오늘 자동 시도가 '계획 + N'편에 닿은 블로그는 건너뜁니다 (AIOPS-457)")
    args = p.parse_args()

    plan = plan_for_today()
    if args.subtract_published:
        full = plan
        plan = remaining_plan(plan)
        if args.retry_cap is not None:
            plan = cap_retries(plan, full, args.retry_cap)
    total = sum(plan.values())
    for blog, n in plan.items():
        print(f"  {blog}: {n}편" + (" (오늘 쉼)" if n == 0 else ""))
    print(f"오늘 발행 예정 합계: {total}편")

    if args.github_output:
        out = os.getenv("GITHUB_OUTPUT")
        if not out:
            # 워크플로 밖에서 부른 경우 — 실패시키지 않고 알리기만 합니다
            logger.warning("GITHUB_OUTPUT이 없어 출력만 했습니다")
            return 0
        with open(out, "a", encoding="utf-8") as f:
            for blog, n in plan.items():
                f.write(f"{blog}={n}\n")
            f.write(f"total={total}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
