"""2026-11-15 GraphQL 리뷰 429 원인 탐사 (httpx 단독).

사용법 (Git Bash, 저장소 루트):
  PYTHONUTF8=1 .venv/Scripts/python.exe experiments/step7_graphql_429_probe.py html
      -> m.place 리뷰 페이지 HTML GET 1회, 덤프 + script src 목록 출력
  PYTHONUTF8=1 .venv/Scripts/python.exe experiments/step7_graphql_429_probe.py bundle <url> [<url> ...]
      -> JS 번들 GET, 덤프 + graphql/헤더 관련 문자열 grep
  PYTHONUTF8=1 .venv/Scripts/python.exe experiments/step7_graphql_429_probe.py graphql <variant>
      -> GraphQL POST 1회 (variant 정의는 VARIANTS 참조)

안전 규칙:
  - 인트로스펙션 금지. 모든 요청 사이 1초 이상(MIN_INTERVAL) 간격.
  - GraphQL POST 누적 횟수는 dumps/step7g_counter.json 에 기록, 10회 초과 시 거부.
  - 429 연속 2회 기록 시 이후 graphql 실행 거부.
  - 리뷰어 닉네임 등 식별정보 저장 금지 (author 필드는 덤프 전에 제거, 본문 30자 절단).
"""

import json
import re
import sys
import time
from pathlib import Path

import httpx

ROOT_DIRECTORY = Path(__file__).resolve().parent
DUMP_DIRECTORY = ROOT_DIRECTORY / "dumps"
DUMP_DIRECTORY.mkdir(exist_ok=True)
COUNTER_PATH = DUMP_DIRECTORY / "step7g_counter.json"
LAST_REQUEST_PATH = DUMP_DIRECTORY / "step7g_last_request.txt"

PLACE_ID = "33099281"
BUSINESS_TYPE = "restaurant"
MIN_INTERVAL = 1.2
GRAPHQL_LIMIT = 10

# 프로덕션 config.NAVER_REQUEST_HEADERS 복제 (src/ 비의존 — 실험 독립성)
PRODUCTION_USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 13; SM-S911N) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36"
)
BASE_HEADERS = {
    "User-Agent": PRODUCTION_USER_AGENT,
    "Referer": "https://map.naver.com/",
    "Accept-Language": "ko-KR,ko;q=0.9",
}

PRODUCTION_QUERY = (
    "query getVisitorReviews($input: VisitorReviewsInput) { "
    "visitorReviews(input: $input) { "
    "items { id reviewId rating author { id nickname } body visited created "
    "visitCount originType votedKeywords { name } representativeVisitDateTime } "
    "total } }"
)
# author 제외 최소 쿼리 (가설 4 검증용)
MINIMAL_QUERY = (
    "query getVisitorReviews($input: VisitorReviewsInput) { "
    "visitorReviews(input: $input) { "
    "items { id body representativeVisitDateTime votedKeywords { name } } "
    "total } }"
)


def build_input(size: int = 50) -> dict:
    return {
        "businessId": PLACE_ID,
        "businessType": BUSINESS_TYPE,
        "item": "0",
        "size": size,
        "includeContent": True,
        "getUserStats": True,
        "includeReceiptPhotos": True,
        "isPhotoUsed": False,
    }


def wait_interval() -> None:
    """프로세스 간에도 1초 이상 간격을 보장한다."""
    if LAST_REQUEST_PATH.exists():
        elapsed = time.time() - float(LAST_REQUEST_PATH.read_text())
        if elapsed < MIN_INTERVAL:
            time.sleep(MIN_INTERVAL - elapsed)
    LAST_REQUEST_PATH.write_text(str(time.time()))


def load_counter() -> dict:
    if COUNTER_PATH.exists():
        return json.loads(COUNTER_PATH.read_text(encoding="utf-8"))
    return {"graphql_total": 0, "graphql_429": 0, "consecutive_429": 0, "log": []}


def save_counter(counter: dict) -> None:
    COUNTER_PATH.write_text(json.dumps(counter, ensure_ascii=False, indent=2), encoding="utf-8")


def command_html() -> None:
    url = f"https://m.place.naver.com/{BUSINESS_TYPE}/{PLACE_ID}/review/visitor"
    wait_interval()
    with httpx.Client(headers=BASE_HEADERS, timeout=15, follow_redirects=True) as client:
        response = client.get(url)
    print("status", response.status_code, "final", response.url, "len", len(response.text))
    (DUMP_DIRECTORY / "step7g_place.html").write_text(response.text, encoding="utf-8")
    for script_url in sorted(set(re.findall(r'<script[^>]+src="([^"]+)"', response.text))):
        print("script:", script_url)
    for pattern in [r"https?://[a-z0-9.-]*place[a-z0-9.-]*\.naver\.com/graphql", r"graphql[^\"']{0,60}"]:
        print("pattern", pattern, sorted(set(re.findall(pattern, response.text)))[:20])


GREP_PATTERNS = [
    r".{0,120}/graphql.{0,160}",
    r".{0,80}x-wtm-graphql.{0,160}",
    r".{0,80}[xX]-[A-Za-z-]*[Gg]raph[A-Za-z-]*.{0,120}",
    r".{0,100}getVisitorReviews.{0,200}",
]


def command_bundle(url_list: list[str]) -> None:
    with httpx.Client(headers=BASE_HEADERS, timeout=20, follow_redirects=True) as client:
        for url in url_list:
            wait_interval()
            response = client.get(url)
            file_name = "step7g_bundle_" + re.sub(r"[^A-Za-z0-9.]+", "_", url.split("/")[-1])[:80]
            (DUMP_DIRECTORY / file_name).write_text(response.text, encoding="utf-8")
            print("==", response.status_code, url, "len", len(response.text), "->", file_name)
            for pattern in GREP_PATTERNS:
                hits = re.findall(pattern, response.text)
                for hit in hits[:6]:
                    print("  [", pattern[:20], "]", hit.replace("\n", " ")[:320])


def sanitize_payload(payload: object) -> object:
    """author 제거 + 본문 30자 절단 (PII 최소화)."""
    if isinstance(payload, dict):
        result = {}
        for key, value in payload.items():
            if key == "author":
                result[key] = "<removed>"
            elif key == "body" and isinstance(value, str):
                result[key] = value[:30]
            else:
                result[key] = sanitize_payload(value)
        return result
    if isinstance(payload, list):
        return [sanitize_payload(item) for item in payload]
    return payload


# variant 이름 -> (endpoint, 추가/대체 헤더, body 생성 함수)
def body_batch(query: str = PRODUCTION_QUERY, size: int = 50) -> list:
    return [{"operationName": "getVisitorReviews", "variables": {"input": build_input(size)}, "query": query}]


MOBILE_USER_AGENT_NEW = (
    "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/142.0.0.0 Mobile Safari/537.36"
)
PLACE_REFERER = f"https://m.place.naver.com/{BUSINESS_TYPE}/{PLACE_ID}/review/visitor"

def build_wtm_graphql_header(place_id: str = PLACE_ID, business_type: str = BUSINESS_TYPE) -> str:
    """프런트 deploy.all 번들 module 605556 + 923878 재현.

    JSON.stringify({arg, type, source:"place"}) -> UTF-8 -> base64 -> base64url(+→-, /→_, = 제거)
    """
    import base64

    raw = json.dumps({"arg": place_id, "type": business_type, "source": "place"},
                     separators=(",", ":"), ensure_ascii=False)
    encoded = base64.b64encode(raw.encode("utf-8")).decode("ascii")
    return encoded.replace("+", "-").replace("/", "_").replace("=", "")


WTM_HEADER = {"X-WTM-GraphQL": build_wtm_graphql_header()}
MPLACE_ORIGIN_HEADERS = {"Origin": "https://m.place.naver.com", "Referer": PLACE_REFERER}

VARIANTS = {
    # 0. 프로덕션 그대로 (재현 확인)
    "baseline": ("https://pcmap-api.place.naver.com/graphql", {}, lambda: body_batch()),
    # 1. m.place 프런트 형태: api.place 엔드포인트 + X-WTM-GraphQL + Origin/Referer m.place
    "api_wtm_origin": ("https://api.place.naver.com/graphql",
                       {**WTM_HEADER, **MPLACE_ORIGIN_HEADERS}, lambda: body_batch()),
    # 2. 엔드포인트만 변경 (헤더 프로덕션 그대로)
    "api_only": ("https://api.place.naver.com/graphql", {}, lambda: body_batch()),
    # 3. 기존 엔드포인트 + X-WTM-GraphQL 만 추가
    "pcmap_wtm": ("https://pcmap-api.place.naver.com/graphql", WTM_HEADER, lambda: body_batch()),
    # 4. api.place + X-WTM-GraphQL (Origin/Referer 프로덕션 그대로)
    "api_wtm": ("https://api.place.naver.com/graphql", WTM_HEADER, lambda: body_batch()),
}


def command_graphql(variant_name: str, extra_headers_json: str | None = None) -> None:
    counter = load_counter()
    if counter["graphql_total"] >= GRAPHQL_LIMIT:
        sys.exit("GraphQL 한도 10회 도달 — 실행 거부")
    if counter["consecutive_429"] >= 2:
        sys.exit("429 연속 2회 — 실행 거부")
    endpoint, header_override, body_factory = VARIANTS[variant_name]
    headers = dict(BASE_HEADERS)
    headers["Content-Type"] = "application/json"
    headers.update(header_override)
    if extra_headers_json:
        headers.update(json.loads(extra_headers_json))
    for key in [key for key, value in headers.items() if value is None]:
        headers.pop(key)
    wait_interval()
    with httpx.Client(timeout=15, follow_redirects=False) as client:
        response = client.post(endpoint, headers=headers, content=json.dumps(body_factory()))
    counter["graphql_total"] += 1
    status_code = response.status_code
    if status_code == 429:
        counter["graphql_429"] += 1
        counter["consecutive_429"] += 1
    else:
        counter["consecutive_429"] = 0
    summary = {"variant": variant_name, "endpoint": endpoint, "status": status_code,
               "headers_sent": {k: v for k, v in headers.items()}, "time": time.strftime("%Y-%m-%dT%H:%M:%S")}
    try:
        payload = response.json()
        sanitized = sanitize_payload(payload)
        root = payload[0] if isinstance(payload, list) else payload
        reviews = (root.get("data") or {}).get("visitorReviews") or {}
        summary["items"] = len(reviews.get("items") or [])
        summary["total"] = reviews.get("total")
        summary["errors"] = root.get("errors")
    except (json.JSONDecodeError, AttributeError, IndexError, TypeError):
        sanitized = response.text[:2000]
    counter["log"].append(summary)
    save_counter(counter)
    (DUMP_DIRECTORY / f"step7g_graphql_{counter['graphql_total']:02d}_{variant_name}.json").write_text(
        json.dumps({"summary": summary, "response_headers": dict(response.headers), "body": sanitized},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print("response headers:", dict(response.headers))
    if not isinstance(sanitized, (dict, list)):
        print("body:", str(sanitized)[:600])


if __name__ == "__main__":
    command = sys.argv[1]
    if command == "html":
        command_html()
    elif command == "bundle":
        command_bundle(sys.argv[2:])
    elif command == "graphql":
        command_graphql(sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else None)
