"""2026-11-15 후속 탐사: WTM/captcha를 거치지 않는 정상 경로(SSR HTML)로 리뷰 50건·최신순 가능 여부.

사용법 (Git Bash, 저장소 루트):
  PYTHONUTF8=1 .venv/Scripts/python.exe experiments/step8_ssr_review_paths.py get <label> <url> [mobile|desktop] [referer]
      -> HTML/번들 GET 1회. dumps/step8_<label>.* 저장. HTML이면 SSR visitorReviews 요약 출력.
  PYTHONUTF8=1 .venv/Scripts/python.exe experiments/step8_ssr_review_paths.py analyze <dump_file>
      -> 저장된 HTML의 SSR visitorReviews 키·건수·정렬 요약 (네트워크 없음)
  PYTHONUTF8=1 .venv/Scripts/python.exe experiments/step8_ssr_review_paths.py graphql_baseline
      -> 원형 pcmap-api GraphQL size 50 딱 1회 (step7 카운터 공유, 1회 초과 거부)

안전 규칙: GET 15회 한도(dumps/step8_counter.json), 요청 간 1.2초+, 429 연속 2회/405 captcha 시 거부.
PII: 닉네임 출력·저장 안 함 (요약은 본문 30자, 날짜만).
"""

import json
import re
import sys
import time
from pathlib import Path

import httpx

EXPERIMENT_DIRECTORY = Path(__file__).resolve().parent
sys.path.insert(0, str(EXPERIMENT_DIRECTORY))
from step3_parse_apollo import extract_apollo  # noqa: E402

DUMP_DIRECTORY = EXPERIMENT_DIRECTORY / "dumps"
COUNTER_PATH = DUMP_DIRECTORY / "step8_counter.json"
LAST_REQUEST_PATH = DUMP_DIRECTORY / "step7g_last_request.txt"  # step7과 간격 공유
GET_LIMIT = 15
MIN_INTERVAL = 1.3
PLACE_ID = "33099281"

MOBILE_USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 13; SM-S911N) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36"
)
DESKTOP_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


def wait_interval() -> None:
    if LAST_REQUEST_PATH.exists():
        elapsed = time.time() - float(LAST_REQUEST_PATH.read_text())
        if elapsed < MIN_INTERVAL:
            time.sleep(MIN_INTERVAL - elapsed)
    LAST_REQUEST_PATH.write_text(str(time.time()))


def load_counter() -> dict:
    if COUNTER_PATH.exists():
        return json.loads(COUNTER_PATH.read_text(encoding="utf-8"))
    return {"get_total": 0, "consecutive_429": 0, "captcha_hit": False, "graphql_total": 0, "log": []}


def save_counter(counter: dict) -> None:
    COUNTER_PATH.write_text(json.dumps(counter, ensure_ascii=False, indent=2), encoding="utf-8")


def summarize_ssr(html: str) -> dict:
    """SSR Apollo state의 visitorReviews 키·건수·정렬 요약."""
    raw_state = extract_apollo(html)
    if not raw_state:
        return {"apollo": False}
    state = json.loads(raw_state)
    summary = {"apollo": True, "visitor_review_objects": sum(1 for key in state if key.startswith("VisitorReview:")),
               "queries": []}
    for key, value in (state.get("ROOT_QUERY") or {}).items():
        if not key.startswith("visitorReviews("):
            continue
        input_json = json.loads(key[len("visitorReviews("):-1]).get("input", {})
        input_json.pop("cidList", None)
        refs = [item.get("__ref") for item in (value or {}).get("items") or [] if isinstance(item, dict)]
        dates = [(state.get(ref, {}).get("representativeVisitDateTime") or "")[:10] for ref in refs]
        non_empty_dates = [date for date in dates if date]
        summary["queries"].append({
            "input": input_json,
            "items": len(refs),
            "with_body": sum(1 for ref in refs if (state.get(ref, {}).get("body") or "").strip()),
            "total": (value or {}).get("total"),
            "dates": dates,
            "is_desc_by_visit_date": bool(non_empty_dates) and non_empty_dates == sorted(non_empty_dates, reverse=True),
            "first_body_30": ((state.get(refs[0], {}).get("body") or "")[:30] if refs else ""),
        })
    return summary


def command_get(label: str, url: str, user_agent_kind: str = "mobile", referer: str = "https://map.naver.com/") -> None:
    counter = load_counter()
    if counter["get_total"] >= GET_LIMIT:
        sys.exit("GET 한도 15회 도달 — 실행 거부")
    if counter["consecutive_429"] >= 2:
        sys.exit("429 연속 2회 — 실행 거부")
    headers = {
        "User-Agent": MOBILE_USER_AGENT if user_agent_kind == "mobile" else DESKTOP_USER_AGENT,
        "Accept-Language": "ko-KR,ko;q=0.9",
    }
    if referer and referer != "none":
        headers["Referer"] = referer
    wait_interval()
    with httpx.Client(headers=headers, timeout=20, follow_redirects=True) as client:
        response = client.get(url)
    counter["get_total"] += 1
    counter["consecutive_429"] = counter["consecutive_429"] + 1 if response.status_code == 429 else 0
    is_captcha = response.status_code == 405 or 'title="captcha"' in response.text[:2000]
    if is_captcha:
        counter["captcha_hit"] = True
    extension = ".js" if url.split("?")[0].endswith(".js") else ".html"
    dump_path = DUMP_DIRECTORY / f"step8_{label}{extension}"
    dump_path.write_bytes(response.content)
    entry = {"label": label, "url": url, "final_url": str(response.url), "status": response.status_code,
             "ua": user_agent_kind, "referer": headers.get("Referer"), "length": len(response.content),
             "content_type": response.headers.get("content-type"), "captcha": is_captcha,
             "redirects": [f"{item.status_code} {item.url}" for item in response.history]}
    if extension == ".html" and response.status_code == 200:
        entry["ssr"] = summarize_ssr(response.text)
    counter["log"].append(entry)
    save_counter(counter)
    print(json.dumps(entry, ensure_ascii=False, indent=2))


def command_analyze(dump_file: str) -> None:
    html = Path(dump_file).read_text(encoding="utf-8")
    print(json.dumps(summarize_ssr(html), ensure_ascii=False, indent=2))


def command_graphql_baseline() -> None:
    """원형 프로덕션 요청(§1 단계 C) 딱 1회 재확인."""
    counter = load_counter()
    if counter["graphql_total"] >= 1:
        sys.exit("원형 GraphQL 재확인은 1회만 허용 — 실행 거부")
    body = [{
        "operationName": "getVisitorReviews",
        "variables": {"input": {"businessId": PLACE_ID, "businessType": "restaurant", "item": "0", "size": 50,
                                "includeContent": True, "getUserStats": True, "includeReceiptPhotos": True,
                                "isPhotoUsed": False}},
        "query": ("query getVisitorReviews($input: VisitorReviewsInput) { visitorReviews(input: $input) { "
                  "items { id reviewId rating author { id nickname } body visited created visitCount originType "
                  "votedKeywords { name } representativeVisitDateTime } total } }"),
    }]
    headers = {"User-Agent": MOBILE_USER_AGENT, "Referer": "https://map.naver.com/",
               "Accept-Language": "ko-KR,ko;q=0.9", "Content-Type": "application/json"}
    wait_interval()
    with httpx.Client(timeout=15) as client:
        response = client.post("https://pcmap-api.place.naver.com/graphql", headers=headers, content=json.dumps(body))
    counter["graphql_total"] += 1
    entry = {"label": "graphql_baseline", "status": response.status_code,
             "content_type": response.headers.get("content-type"),
             "x_user_ip_present": "x-user-ip" in {key.lower() for key in response.headers},
             "time": time.strftime("%Y-%m-%dT%H:%M:%S")}
    try:
        payload = response.json()
        reviews = payload[0]["data"]["visitorReviews"]
        entry["items"] = len(reviews["items"])
        entry["total"] = reviews["total"]
    except Exception:  # noqa: BLE001 — 실험 요약용
        entry["body_head"] = response.text[:300]
    response_headers = {key: value for key, value in response.headers.items() if key.lower() != "x-user-ip"}
    (DUMP_DIRECTORY / "step8_graphql_baseline.json").write_text(
        json.dumps({"summary": entry, "response_headers": response_headers}, ensure_ascii=False, indent=2),
        encoding="utf-8")
    counter["log"].append(entry)
    save_counter(counter)
    print(json.dumps(entry, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    command = sys.argv[1]
    if command == "get":
        command_get(*sys.argv[2:])
    elif command == "analyze":
        command_analyze(sys.argv[2])
    elif command == "graphql_baseline":
        command_graphql_baseline()
