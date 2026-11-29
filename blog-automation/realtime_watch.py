"""실시간 감시 2단계 — 04 업무 DB 변화와 예약 워크플로 무실행을 30분마다 감지합니다.

AIOPS-106 설계안 v1(2026-11-29 오너 승인 #32684). 지금은 2-1단계 DRY-RUN입니다:
사건을 감지해 실행 로그·실행 요약에만 남기고 알림(Issue)은 보내지 않습니다.

하는 일
────────
  1. Notion 04 AI 공용 업무 DB에서 미처리 업무(완료·취소 제외)를 한 번 읽습니다.
  2. 직전 스냅숏(Actions 캐시에 보관)과 비교해 새 사건을 찾습니다.
       · 새로 '확인 필요'가 된 업무
       · 새 [긴급]·[예외]·[승인 대기]·[한도 경고] 줄 (03 실시간 보고체계 1단계 서식)
       · 이번 회차에 새로 마감을 넘긴 업무
  3. 예약 워크플로마다 마지막 성공 실행 시각을 보고, 기준보다 오래 멈춘 것을 찾습니다
     (2026-11-06~07 오류 없는 정지, 11/29 예약 4.5시간 지연 사례).
  4. 같은 사건은 한 번만, 같은 업무는 2시간에 한 번만 알립니다(중복 방지).

지키는 것
──────────
  · 읽기 전용입니다. 04 DB·저장소·예약을 바꾸지 않습니다. LLM을 부르지 않습니다.
  · 토큰은 환경변수로만 받고 출력하지 않습니다(NOTION_WATCH_TOKEN, GITHUB_TOKEN).
  · 표준 라이브러리만 씁니다(pip 설치 없이 실행 → 실행 시간·비용 최소).
  · Notion 토큰이 아직 없으면 Notion 부분은 건너뛰고 '미설정'으로 기록합니다
    (워크플로 무실행 감시는 GITHUB_TOKEN만으로 돕니다).

종료 코드: API 호출이 재시도 3회 끝에 실패하면 1(실행 화면에 빨간 표시).
사건을 찾은 것 자체는 실패가 아닙니다(0).

Usage (Actions):  python realtime_watch.py --state watch_state/snapshot.json
Usage (로컬 점검): python realtime_watch.py --state /tmp/s.json --skip-github
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))
H = 3600

#: 04 AI 공용 업무 DB(데이터베이스 ID). 2022-06-28 버전 API의 databases/{id}/query를 씁니다.
NOTION_DB = os.getenv("WATCH_NOTION_DB", "41ff5be9f28f81c4adb5e238dac17ef7")
NOTION_VERSION = os.getenv("WATCH_NOTION_VERSION", "2022-06-28")
REPO = os.getenv("GITHUB_REPOSITORY", "Kevinlee7250/cli")

#: 감시할 예약 워크플로와 예약 주기(시간). 기준 = 주기 + max(주기, 6시간).
#: 6시간은 11/29 실측 지연(4.5시간)에 여유를 둔 값입니다. 예약을 바꾸면 여기도 고칩니다.
WORKFLOWS = [
    ("blog-run.yml", 24), ("gsc-indexing.yml", 24), ("series-schedule.yml", 24),
    ("inbound-links.yml", 24), ("alert-watchdog.yml", 24), ("backup.yml", 24),
    ("ops-watch.yml", 24), ("collect-keywords.yml", 3), ("trend-preempt.yml", 3),
    ("blog-comment-automation.yml", 4), ("blog-season-trend.yml", 168),
    ("weekly-brief.yml", 168), ("adsense-audit.yml", 168), ("auto-repair.yml", 168),
]
MIN_SLACK_H = 6

GRADES = ("긴급", "예외", "승인 대기", "한도 경고")
GRADE_RE = re.compile(r"\[(긴급|예외|승인 대기|한도 경고)\][^\n\[]{0,200}")
COOLDOWN = 2 * H
RETRIES = 3


class WatchError(RuntimeError):
    """재시도 끝에 실패한 외부 호출."""


# ───────────────────────── HTTP (재시도 포함) ─────────────────────────
def http_json(url: str, headers: dict, body: dict | None = None, method: str = "GET"):
    data = json.dumps(body).encode() if body is not None else None
    last = ""
    for attempt in range(RETRIES):
        req = urllib.request.Request(url, data=data, method=method, headers={**headers, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code}"
            if e.code == 429 or e.code >= 500:
                wait = int(e.headers.get("Retry-After") or 0) or 2 ** (attempt + 1)
                time.sleep(min(wait, 30))
                continue
            raise WatchError(f"{last} {url.split('?')[0]}") from None
        except (urllib.error.URLError, TimeoutError) as e:
            last = type(e).__name__
            time.sleep(2 ** (attempt + 1))
    raise WatchError(f"{last} (재시도 {RETRIES}회) {url.split('?')[0]}")


# ───────────────────────── Notion 04 미처리 업무 ─────────────────────────
def _text(prop: dict) -> str:
    arr = prop.get("rich_text") or prop.get("title") or []
    return "".join(x.get("plain_text", "") for x in arr)


def parse_row(page: dict) -> dict:
    p = page.get("properties", {})
    uid = (p.get("업무 ID", {}) or {}).get("unique_id") or {}
    st = (p.get("상태", {}) or {}).get("status") or {}
    ai = (p.get("담당 AI", {}) or {}).get("select") or {}
    due = ((p.get("마감", {}) or {}).get("date") or {}).get("start") or ""
    return {
        "id": f"{uid.get('prefix') or 'AIOPS'}-{uid.get('number')}" if uid.get("number") is not None else page.get("id", ""),
        "title": _text(p.get("업무명", {}))[:80],
        "status": st.get("name", ""),
        "ai": ai.get("name", ""),
        "due": due,
        "next": _text(p.get("결과 및 다음 행동", {})),
        "edited": page.get("last_edited_time", ""),
        "url": page.get("url", ""),
    }


def fetch_open_rows(token: str) -> list[dict]:
    """상태가 완료·취소가 아닌 업무 전부(페이지 넘김 포함, 최대 5쪽)."""
    hdr = {"Authorization": f"Bearer {token}", "Notion-Version": NOTION_VERSION}
    body = {"page_size": 100, "filter": {"and": [
        {"property": "상태", "status": {"does_not_equal": "완료"}},
        {"property": "상태", "status": {"does_not_equal": "취소"}}]}}
    rows, cursor = [], None
    for _ in range(5):
        if cursor:
            body["start_cursor"] = cursor
        res = http_json(f"https://api.notion.com/v1/databases/{NOTION_DB}/query", hdr, body, "POST")
        rows += [parse_row(x) for x in res.get("results", [])]
        if not res.get("has_more"):
            break
        cursor = res.get("next_cursor")
    return rows


def _due_ts(due: str) -> float:
    if not due:
        return 0.0
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", due):
            return datetime.fromisoformat(due + "T23:59:59+09:00").timestamp()
        return datetime.fromisoformat(due.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def last_grade_line(text: str) -> str:
    m = list(GRADE_RE.finditer(text or ""))
    return m[-1].group(0).strip() if m else ""


def row_digest(r: dict) -> dict:
    g = last_grade_line(r["next"])
    return {"status": r["status"], "grade": g[:200], "gh": hashlib.sha1(g.encode()).hexdigest()[:12] if g else "",
            "due": r["due"], "title": r["title"], "ai": r["ai"], "url": r["url"]}


def diff_rows(prev: dict, rows: list[dict], now: float) -> list[dict]:
    """직전 스냅숏 대비 새 사건. 첫 실행(prev 비어 있음)은 기준만 저장하고 사건 0건."""
    if not prev:
        return []
    events = []
    for r in rows:
        cur, old = row_digest(r), prev.get(r["id"])
        if cur["status"] == "확인 필요" and (not old or old.get("status") != "확인 필요"):
            events.append({"kind": "확인 필요", "id": r["id"], "key": f"{r['id']}|확인 필요", **cur})
        if cur["gh"] and (not old or old.get("gh") != cur["gh"]):
            grade = GRADE_RE.match(cur["grade"]).group(1) if GRADE_RE.match(cur["grade"]) else "등급"
            events.append({"kind": grade, "id": r["id"], "key": f"{r['id']}|{cur['gh']}", **cur})
        d = _due_ts(r["due"])
        if d and d < now and (not old or not old.get("_over")):
            events.append({"kind": "마감 초과", "id": r["id"], "key": f"{r['id']}|over|{r['due']}", **cur})
    return events


# ───────────────────────── 워크플로 무실행 ─────────────────────────
def limit_hours(interval_h: int) -> int:
    return interval_h + max(interval_h, MIN_SLACK_H)


def check_workflows(token: str, now: float) -> list[dict]:
    hdr = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    out = []
    for wf, every in WORKFLOWS:
        res = http_json(f"https://api.github.com/repos/{REPO}/actions/workflows/{wf}/runs?status=success&per_page=1", hdr)
        runs = res.get("workflow_runs") or []
        last = runs[0].get("updated_at", "") if runs else ""
        age_h = (now - datetime.fromisoformat(last.replace("Z", "+00:00")).timestamp()) / H if last else None
        lim = limit_hours(every)
        out.append({"workflow": wf, "lastSuccess": last, "ageHours": round(age_h, 1) if age_h is not None else None,
                    "limitHours": lim, "stale": age_h is None or age_h > lim})
    return out


# ───────────────────────── 중복 방지·기록 ─────────────────────────
def dedupe(events: list[dict], sent: dict, now: float) -> tuple[list[dict], dict]:
    """같은 키는 1회, 같은 업무 ID는 지난 회차 알림 뒤 COOLDOWN 동안 쉼.

    같은 회차에 한 업무의 사건이 여럿이면(예: 확인 필요 + [긴급]) 모두 남깁니다.
    [긴급]은 쿨다운을 적용하지 않습니다 — 긴급이 묻히면 1단계 5분 규칙이 무의미해집니다.
    sent = {key: ts, 'id:<업무>': ts}
    """
    before = dict(sent)
    keep = []
    for e in events:
        if e["key"] in sent:
            continue
        idk = f"id:{e['id']}"
        if e["kind"] != "긴급" and now - before.get(idk, 0) < COOLDOWN:
            continue
        keep.append(e)
        sent[e["key"]] = now
        sent[idk] = now
    week = now - 7 * 24 * H
    return keep, {k: v for k, v in sent.items() if v >= week}


def load_state(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(path: str, state: dict) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)


def summary(lines: list[str]) -> None:
    print("\n".join(lines))
    p = os.getenv("GITHUB_STEP_SUMMARY")
    if p:
        with open(p, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")


def main() -> int:
    ap = argparse.ArgumentParser(description="실시간 감시(읽기 전용)")
    ap.add_argument("--state", default="watch_state/snapshot.json")
    ap.add_argument("--skip-github", action="store_true")
    args = ap.parse_args()
    mode = os.getenv("WATCH_MODE", "dry-run")
    now = time.time()
    state = load_state(args.state)
    errors: list[str] = []
    lines = [f"## 실시간 감시 · {datetime.now(KST):%Y-%m-%d %H:%M} KST · 모드 {mode}"]

    events: list[dict] = []
    ntoken = os.getenv("NOTION_WATCH_TOKEN", "")
    if not ntoken:
        lines.append("- Notion: 토큰 미설정 — 04 변화 감지 건너뜀(오너 등록 대기)")
    else:
        try:
            rows = fetch_open_rows(ntoken)
            events = diff_rows(state.get("rows", {}), rows, now)
            snap = {}
            for r in rows:
                d = row_digest(r)
                d["_over"] = bool(_due_ts(r["due"]) and _due_ts(r["due"]) < now)
                snap[r["id"]] = d
            state["rows"] = snap
            lines.append(f"- Notion: 미처리 {len(rows)}건 읽음{' (첫 실행: 기준만 저장)' if not state.get('rowsSeen') else ''}")
            state["rowsSeen"] = True
        except WatchError as e:
            errors.append(f"Notion {e}")

    stale: list[dict] = []
    gtoken = os.getenv("GITHUB_TOKEN", "")
    if not args.skip_github and gtoken:
        try:
            wf = check_workflows(gtoken, now)
            stale = [w for w in wf if w["stale"]]
            for w in stale:
                events.append({"kind": "무실행", "id": w["workflow"], "key": f"stale|{w['workflow']}|{w['lastSuccess']}",
                               "title": f"마지막 성공 {w['lastSuccess'] or '없음'} · {w['ageHours']}h > {w['limitHours']}h"})
            lines.append(f"- 워크플로: {len(wf)}개 확인 · 멈춤 의심 {len(stale)}개")
        except WatchError as e:
            errors.append(f"GitHub {e}")

    new, state["sent"] = dedupe(events, state.get("sent", {}), now)
    for e in new:
        lines.append(f"  - [{e['kind']}] {e['id']} {e.get('title', '')} {e.get('grade', '')}".rstrip())
    lines.append(f"- 새 사건 {len(new)}건 (중복·쿨다운 제외 전 {len(events)}건) · 알림: "
                 + ("보내지 않음(DRY-RUN)" if mode != "alert" else "Issue 발행 단계(2-2)에서 연결"))
    state["lastRun"] = datetime.now(timezone.utc).isoformat()
    state["lastErrors"] = errors
    save_state(args.state, state)
    for e in errors:
        lines.append(f"- ⚠️ {e}")
    summary(lines)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
