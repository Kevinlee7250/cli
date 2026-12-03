"""AIOPS-123 교체 원고 5편 — 공식 AdSense 채점기(adsense_validator.py) 재채점.

GitHub Actions에서 ANTHROPIC_API_KEY(저장소 시크릿)로 실행한다.
결과는 표준출력에 RESULT_JSON 한 줄로 찍혀 워크플로 로그에서 확인할 수 있다.
"""
import json
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

from adsense_validator import validate_adsense  # noqa: E402


def usage_snapshot():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "ai_usage.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data.get("total", {})
    except Exception:
        return {}


def main() -> int:
    posts_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "aiops123_posts.json")
    posts = json.load(open(posts_path, encoding="utf-8"))

    before = usage_snapshot()
    results = []
    for post in posts:
        payload = {
            "title": post["title"],
            "keyword": post.get("keyword", ""),
            "labels": post.get("labels", []),
            "content": post.get("content", ""),
            "faq": post.get("faq", []),
            "sources": post.get("sources", []),
            "word_count": post.get("word_count", 0),
            "meta_description": post.get("meta_description", ""),
            "experience_mode": post.get("experience_mode", "research"),
        }
        res = validate_adsense(payload)
        results.append({
            "no": post["no"],
            "title": post["title"],
            "word_count": post.get("word_count", 0),
            "score": res.get("score"),
            "recommendation": res.get("recommendation"),
            "pass": res.get("pass"),
            "checks": {k: {"status": v["status"], "note": v["note"]} for k, v in (res.get("checks") or {}).items()},
            "issues": res.get("issues", []),
            "warnings": res.get("warnings", []),
        })
    after = usage_snapshot()

    print("RESULT_JSON=" + json.dumps({
        "posts": results,
        "usage_before": before,
        "usage_after": after,
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
