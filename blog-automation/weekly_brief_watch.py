"""주간 브리프가 오래되면 weekly-brief 워크플로를 회차당 한 번 다시 돌립니다.

2026-12-11 AIOPS-245 — 모치 운영 감시 보고에서 나온 재발 방지.

weekly-brief.yml의 월요일 예약은 GitHub 혼잡 시 아예 생성되지 않습니다
(11/9·11/16·12/7 회차는 실패 기록도 없이 누락, 실제 실행된 11/23·11/30은 성공).
그때 docs/data/weekly_brief.json이 244시간 동안 갱신되지 않은 채 남았고,
운영 감시는 실패 표시만 남기고 멈췄습니다.

이 스크립트는 감시 회차마다 한 번만 재실행을 걸고, 그 결과를
docs/data/weekly_brief_watch.json에 남깁니다. 재실행 후에도 기준(기본 192시간)을
넘으면 경고를 유지합니다 — 같은 실행 안에서 두 번 걸지 않으므로 무한 재실행이
되지 않습니다.

Usage:
  python weekly_brief_watch.py                  # 점검 + 필요하면 재실행
  python weekly_brief_watch.py --dry-run        # 재실행 없이 판단만
  python weekly_brief_watch.py --stale-hours 240
"""

import argparse
import json
import logging
import os
import subprocess
import sys
from datetime import datetime, timezone

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

_BASE_DIR = os.path.dirname(__file__)
_DOCS_DATA = os.path.join(_BASE_DIR, "..", "docs", "data")
BRIEF_PATH = os.path.join(_DOCS_DATA, "weekly_brief.json")
WATCH_PATH = os.path.join(_DOCS_DATA, "weekly_brief_watch.json")
STALE_HOURS = 192          # 8일 — 7일 롤링 집계가 하루 이상 밀린 상태
WORKFLOW = "weekly-brief.yml"
REF = "latest"


def _load(path: str, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return default


def _save(path: str, data) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def brief_age_hours(path: str = BRIEF_PATH, now: datetime | None = None) -> float | None:
    """weekly_brief.json의 generated_at 기준 경과 시간. 읽을 수 없으면 None."""
    data = _load(path, {}) or {}
    raw = str(data.get("generated_at") or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    return (now - dt).total_seconds() / 3600


def run_workflow(workflow: str = WORKFLOW, ref: str = REF) -> tuple[bool, str]:
    """gh로 주간 브리프 워크플로를 다시 돌립니다. (성공 여부, 메시지)"""
    try:
        proc = subprocess.run(
            ["gh", "workflow", "run", workflow, "--ref", ref],
            capture_output=True, text=True, timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"재실행 요청 실패: {exc}"
    if proc.returncode == 0:
        return True, f"{workflow} 재실행 요청 완료 ({ref})"
    detail = (proc.stderr or proc.stdout or "").strip().splitlines()
    return False, f"재실행 요청 실패 (exit {proc.returncode}): {detail[-1] if detail else ''}"


def check(stale_hours: float = STALE_HOURS, brief_path: str = BRIEF_PATH,
          watch_path: str = WATCH_PATH, dispatch=run_workflow,
          now: datetime | None = None, dry_run: bool = False) -> dict:
    """정체 여부를 보고, 필요하면 한 번 재실행한 뒤 결과를 기록합니다."""
    now = now or datetime.now(timezone.utc)
    age = brief_age_hours(brief_path, now)
    stale = age is None or age >= stale_hours
    record = {
        "checked_at": now.isoformat(),
        "brief_generated_at": ((_load(brief_path, {}) or {}).get("generated_at") or ""),
        "age_hours": None if age is None else round(age, 1),
        "stale_hours": stale_hours,
        "stale": stale,
        "dispatched": False,
        "dispatch_ok": None,
        "message": "",
    }

    if not stale:
        record["message"] = f"최신 ({record['age_hours']}시간, 기준 {stale_hours}시간)"
        logger.info(f"[WeeklyBriefWatch] {record['message']} — 조치 없음")
        _save(watch_path, record)
        return record

    if age is None:
        record["message"] = "weekly_brief.json 없음 또는 generated_at 판독 불가 — 재실행 필요"
    else:
        record["message"] = f"{record['age_hours']}시간 경과 (기준 {stale_hours}시간) — 재실행 필요"
    logger.warning(f"[WeeklyBriefWatch] {record['message']}")

    if dry_run:
        record["message"] += " / dry-run: 재실행하지 않음"
        _save(watch_path, record)
        return record

    ok, detail = dispatch()
    record["dispatched"] = True
    record["dispatch_ok"] = ok
    record["message"] = f"{record['message']} / {detail}"
    if ok:
        logger.info(f"[WeeklyBriefWatch] {detail}")
    else:
        logger.error(f"[WeeklyBriefWatch] {detail} — 경고를 유지합니다")
    _save(watch_path, record)
    return record


def main() -> int:
    parser = argparse.ArgumentParser(description="주간 브리프 정체 감시·자동 복구")
    parser.add_argument("--stale-hours", type=float, default=STALE_HOURS,
                        help=f"이 시간 이상 갱신이 없으면 재실행 (기본 {STALE_HOURS})")
    parser.add_argument("--dry-run", action="store_true", help="재실행 없이 판단만")
    args = parser.parse_args()

    record = check(stale_hours=args.stale_hours, dry_run=args.dry_run)
    if record["stale"]:
        print(f"::warning title=주간 브리프 정체::{record['message']}")
        if record["dispatch_ok"] is False:
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
