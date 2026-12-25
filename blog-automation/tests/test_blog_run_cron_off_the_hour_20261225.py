"""2026-12-25 blog-run 예약을 정각에서 옮김.

정각(:00) 예약 4개가 GitHub 혼잡으로 3~6시간씩 늦게 돌았습니다
(12/22~24 실제 실행 02:16·02:59·03:45·07:15 UTC). weekly-brief(AIOPS-245)처럼
정각을 피해 :47로 옮기고, 감시 설정(schedule_config.json)도 같이 맞춥니다.
"""
import json
import os
import re

_ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))


def _crons():
    text = open(os.path.join(_ROOT, ".github", "workflows", "blog-run.yml"), encoding="utf-8").read()
    return [m.group(1) for line in text.splitlines() if not line.lstrip().startswith("#")
            for m in [re.search(r"cron:\s*'([^']+)'", line)] if m]


def test_blog_run_crons_are_off_the_hour():
    crons = _crons()
    assert crons == ["47 21 * * *", "47 22 * * *", "47 23 * * *", "47 0 * * *"]
    assert all(c.split()[0] != "0" for c in crons)


def test_schedule_config_follows_the_first_cron():
    cfg = json.load(open(os.path.join(_ROOT, "docs", "data", "schedule_config.json"), encoding="utf-8"))
    entry = next(s for s in cfg["schedules"] if s["id"] == "blog-run-morning")
    assert entry["cron_utc"] == "47 21 * * *"
    assert entry["cron_count"] == len(_crons())
