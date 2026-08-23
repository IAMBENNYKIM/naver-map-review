"""웹 진입점 API Lambda 핸들러 (WebApiFunction 진입점).

HttpApi(payload v2)로 들어온 요청을 검증·라우팅해 빠르게(<3초) 응답한다.
무거운 분석 파이프라인은 여기서 실행하지 않고 WebWorkerFunction으로 비동기
invoke(InvocationType="Event")한 뒤 job_id를 즉시 반환한다(비동기 잡+폴링 구조).

핸들러는 동기(`def lambda_handler`) — 이 함수 안에서는 무거운 I/O가 없으므로
asyncio 래퍼를 두지 않는다(webhook_handler와 달리 파이프라인 호출 없음).

라우트:
  - POST /invite          초대코드 검증 → 세션 토큰 발급
  - POST /search          세션 검증 → 검색어 정규화 + 장소 검색 → 후보 리스트 (동기)
  - POST /analyze         세션 검증 → 잡 생성 + WebWorkerFunction 비동기 invoke → 202
  - POST /compare         세션 검증 → 캐시된 후보 요약 비교 + 추천 순위 (동기, LLM 1회)
  - GET  /result/{job_id} 세션 검증 + 소유권 확인 → 잡 상태 반환
  - GET  /admin/stats     관리자 토큰 검증 → 사용량 통계

보안: 토큰·시크릿 원문 값을 로그에 남기지 않는다. 타인 잡 노출을 막기 위해
소유권 불일치는 404(존재를 숨김)로 응답한다. 내부 예외는 흡수해 500만 반환한다.
"""

import json
import logging
import os
import re
import time
import uuid
from decimal import Decimal
from urllib.parse import urlparse

import config
import naver_review_collector
import place_comparator
import search_normalizer
import web_auth
import web_store

logger = logging.getLogger(__name__)

_JSON_HEADERS = {"content-type": "application/json"}

# place_id 형식 검증 — 숫자만 허용 (네이버 place_id 체계)
_PLACE_ID_PATTERN = re.compile(r"^\d+$")


def _is_allowed_naver_url(url: str) -> bool:
    """naver_url이 안전한 네이버 링크인지 검증한다(SSRF 방어).

    통과 조건: (a) 스킴이 정확히 ``https`` 이고 (b) 호스트네임이
    ``config.WEB_ALLOWED_NAVER_HOSTS`` 의 한 호스트와 정확히 일치하거나 그 서브도메인일 때.
    파싱 실패·비 https·비허용 호스트는 모두 False. urlparse는 hostname을 소문자로
    돌려주므로 대소문자 무시가 보장된다.

    보안(제약 7): 이 함수·호출부는 검증 실패 시 URL 원문을 로그에 남기지 않는다.
    """
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme != "https":
        return False
    hostname = parsed.hostname
    if not hostname:
        return False
    return any(
        hostname == allowed or hostname.endswith("." + allowed)
        for allowed in config.WEB_ALLOWED_NAVER_HOSTS
    )


def lambda_handler(event, context):
    """WebApiFunction 진입점(동기). 메서드·경로로 내부 라우팅한다.

    최상위에서 모든 예외를 흡수해 내부 상세를 노출하지 않고 500을 반환한다.
    """
    # 워밍 핑(EventBridge 5분 주기) — 콜드스타트 방지용. 라우팅 없이 즉시 반환한다.
    # 5분마다 INFO 로그를 남기지 않도록 DEBUG로만 기록한다.
    if isinstance(event, dict) and event.get("warmup"):
        logger.debug("워밍 핑 수신 — 즉시 반환")
        return {"statusCode": 200}
    try:
        http_context = (event.get("requestContext") or {}).get("http") or {}
        method = str(http_context.get("method", "")).upper()
        path = str(http_context.get("path", ""))
        return _route(method, path, event)
    except Exception as error:  # noqa: BLE001 — 내부 상세 비노출, 로그만 남기고 500
        logger.error("웹 API 처리 중 예기치 못한 오류: %s", error)
        return _response(500, {"error": "internal error"})


# ---------------------------------------------------------------------------
# 라우팅
# ---------------------------------------------------------------------------
def _route(method: str, path: str, event: dict) -> dict:
    """메서드·경로에 따라 개별 핸들러로 분기한다. 미지원이면 404."""
    if method == "POST" and path == "/invite":
        return _handle_invite(event)
    if method == "POST" and path == "/search":
        return _handle_search(event)
    if method == "POST" and path == "/analyze":
        return _handle_analyze(event)
    if method == "POST" and path == "/compare":
        return _handle_compare(event)
    if method == "GET" and path == "/admin/stats":
        return _handle_admin_stats(event)
    if method == "GET" and path == "/history":
        return _handle_history(event)
    # DELETE /history/{place_id} — path 파라미터로 place_id 확보(prefix 매칭)
    if method == "DELETE" and path.startswith("/history/"):
        return _handle_history_delete(event)
    # /result/{job_id} — path 파라미터로 job_id 확보(prefix 매칭)
    if method == "GET" and path.startswith("/result/"):
        return _handle_result(event)
    return _response(404, {"error": "not found"})


def _handle_invite(event: dict) -> dict:
    """POST /invite — 초대코드 검증 후 세션 토큰을 발급한다."""
    body = _parse_json_body(event)
    if body is None:
        return _response(400, {"error": "invalid json body"})

    code = body.get("code", "")
    identity = web_auth.validate_invite_code(code)
    if not identity:
        # 초대코드 원문은 로그에 남기지 않는다.
        logger.warning("초대코드 검증 실패 — 401")
        return _response(401, {"error": "invalid invite code"})

    token = web_auth.issue_session_token(identity)
    logger.info("세션 토큰 발급 (identity=%s)", identity)
    return _response(200, {"token": token})


def _handle_search(event: dict) -> dict:
    """POST /search — 세션 검증 후 검색어 정규화 + 장소 검색을 동기 처리한다.

    처리 순서: 세션 검증 → normalize_search_query → search_places →
    log_search_usage → 응답. 네이버 검색 실패는 502로, 그 외는 최상위(500)에서 흡수.

    PII 주의: prompt 원문·keyword를 INFO 로그에 남기지 않는다(사용자 입력 텍스트).
    건수·identity만 로깅한다.
    """
    identity = _authenticate_session(event)
    if not identity:
        return _response(401, {"error": "unauthorized"})

    body = _parse_json_body(event)
    if body is None:
        return _response(400, {"error": "invalid json body"})

    prompt = body.get("prompt")
    if not prompt or not str(prompt).strip():
        return _response(400, {"error": "prompt is required"})

    normalize_started = time.monotonic()
    keyword = search_normalizer.normalize_search_query(str(prompt))
    normalize_seconds = time.monotonic() - normalize_started

    search_started = time.monotonic()
    try:
        place_list = naver_review_collector.search_places(keyword)
    except naver_review_collector.ReviewCollectError as error:
        # keyword를 로그에 남기지 않는다(사용자 입력 파생 텍스트).
        logger.warning("장소 검색 실패 (identity=%s): %s", identity, error)
        return _response(502, {"error": "place search failed"})
    search_seconds = time.monotonic() - search_started

    usage_started = time.monotonic()
    web_store.log_search_usage(identity)
    usage_seconds = time.monotonic() - usage_started

    # 단계별 소요를 한 줄로 기록한다. prompt·keyword 내용은 절대 남기지 않는다(PII).
    logger.info(
        "검색 소요(identity=%s, normalize=%.2fs, search=%.2fs, usage=%.2fs, 결과=%d건)",
        identity,
        normalize_seconds,
        search_seconds,
        usage_seconds,
        len(place_list),
    )
    return _response(200, {"keyword": keyword, "places": place_list})


def _handle_analyze(event: dict) -> dict:
    """POST /analyze — 세션 검증 후 잡 생성 + WebWorkerFunction 비동기 invoke.

    입력: body에 ``naver_url`` 또는 ``place_id`` 중 하나 필수(둘 다 있으면 place_id 우선).
    place_id는 정규식 ``^\\d+$`` 로 검증한다(불일치 시 400).
    """
    identity = _authenticate_session(event)
    if not identity:
        return _response(401, {"error": "unauthorized"})

    body = _parse_json_body(event)
    if body is None:
        return _response(400, {"error": "invalid json body"})

    place_id = body.get("place_id")
    naver_url = body.get("naver_url")

    # place_id 우선. 형식 불일치는 400. 둘 다 없으면 400.
    if place_id:
        if not _PLACE_ID_PATTERN.match(str(place_id)):
            return _response(400, {"error": "invalid place_id"})
        place_id = str(place_id)
        naver_url = ""
    elif naver_url:
        naver_url = str(naver_url)
        # SSRF 방어: https + 네이버 허용 호스트(서브도메인 포함)만 통과시킨다.
        # 실패 시 URL 원문은 로그에 남기지 않는다(제약 7).
        if not _is_allowed_naver_url(naver_url):
            logger.warning("잘못된 naver_url — 400")
            return _response(400, {"error": "invalid url"})
        place_id = ""
    else:
        return _response(400, {"error": "naver_url or place_id is required"})

    # force_refresh: 캐시를 무시하고 강제 재분석(Telegram /update와 동일 의미)
    force_refresh = bool(body.get("force_refresh", False))

    job_id = uuid.uuid4().hex

    # 캐시 히트 직결: place_id 경로이고 force_refresh가 아닐 때만 캐시를 먼저 조회한다.
    # 히트면 완료 잡을 즉시 생성하고 워커 invoke 없이 202를 반환한다(콜드스타트·invoke 왕복 절감).
    # naver_url 경로는 place_id를 모르므로 캐시 조회 없이 기존 흐름(워커가 resolve 후 조회)을 탄다.
    if place_id and not force_refresh:
        cached = web_store.lookup_cached_summary(place_id)
        if cached is not None:
            web_store.create_completed_job(
                job_id,
                identity,
                place_id,
                summary_json=cached["summary_json"],
                place_name=cached["place_name"],
                address=cached["address"],
                review_count=cached["review_count"],
                updated_at=cached["updated_at"],
            )
            # 워커의 캐시 히트 경로와 동일하게 사용량을 기록한다(cache_hit=True).
            web_store.log_usage(identity, cache_hit=True)
            # 조회 이력(보관함) 기록 + 초과분 정리(둘 다 비크리티컬).
            web_store.record_history(
                identity, place_id, cached["place_name"], cached["address"]
            )
            web_store.trim_history(identity)
            logger.info(
                "캐시 히트 직결 잡 완료 (job_id=%s, identity=%s)", job_id, identity
            )
            return _response(202, {"job_id": job_id})

    # 여기까지 왔다는 것은 캐시 히트로 끝나지 않았다는 뜻 — 워커가 실제 LLM 분석(비용 발생)을
    # 수행할 경로다(place_id 캐시 미스·force_refresh·naver_url 경로 모두 포함). 캐시 히트 직결
    # (위 return)은 이 검사를 거치지 않으므로 비용 0인 히트는 제한되지 않는다.
    # identity별 오늘(KST) LLM 호출 수가 상한 이상이면 워커를 invoke하지 않고 429로 막는다.
    if web_store.get_daily_llm_count(identity) >= config.WEB_DAILY_LLM_LIMIT:
        logger.warning("일일 LLM 상한 초과 — 429 (identity=%s)", identity)
        return _response(429, {"error": "daily limit exceeded"})

    web_store.create_job(job_id, identity, naver_url, place_id)
    _invoke_web_worker(job_id, identity, naver_url, place_id, force_refresh)
    logger.info("분석 잡 생성·invoke 완료 (job_id=%s, identity=%s)", job_id, identity)
    return _response(202, {"job_id": job_id})


def _handle_compare(event: dict) -> dict:
    """POST /compare — 세션 검증 후 캐시된 후보 요약을 비교해 추천 순위를 반환한다(동기).

    입력: body에 ``place_ids``(2~5개, 각 ``^\\d+$``). 이미 분석(캐시)된 후보만 비교한다 —
    신규 스크래핑은 하지 않고 place_comparator가 LLM 1회로 순위를 산정한다.

    처리 순서(엄수): 세션 검증 → body 파싱 → place_ids 검증(형식·순서보존 중복제거 후
    2~5개) → 캐시 조회(미분석 하나라도 있으면 400) → 일일 LLM 상한 검사 → 사용량 기록
    (호출 시도=카운트) → 비교 호출 → 결과에 place_name 부착.

    PII 주의(제약 7): 식당명·요약 본문·reason을 INFO 로그에 남기지 않는다. identity·
    place_id·후보 수·소요 초만 기록한다.
    """
    identity = _authenticate_session(event)
    if not identity:
        return _response(401, {"error": "unauthorized"})

    body = _parse_json_body(event)
    if body is None:
        return _response(400, {"error": "invalid json body"})

    place_ids = body.get("place_ids")
    if not isinstance(place_ids, list):
        return _response(400, {"error": "place_ids is required"})
    # 형식 검증 — 원소는 모두 숫자만 허용(네이버 place_id 체계).
    for candidate_place_id in place_ids:
        if not _PLACE_ID_PATTERN.match(str(candidate_place_id)):
            return _response(400, {"error": "invalid place_id"})
    # 순서 보존 중복 제거 후 개수 검증(2~5).
    unique_place_ids: list[str] = []
    for candidate_place_id in place_ids:
        normalized = str(candidate_place_id)
        if normalized not in unique_place_ids:
            unique_place_ids.append(normalized)
    if not 2 <= len(unique_place_ids) <= 5:
        return _response(400, {"error": "2 to 5 place_ids required"})

    # 캐시 조회 — 미분석(미스·summary_json 파싱 실패) 후보를 수집한다.
    candidate_list: list[dict] = []
    missing_place_ids: list[str] = []
    for place_id in unique_place_ids:
        cached = web_store.lookup_cached_summary(place_id)
        summary = _parse_cached_summary(cached)
        if summary is None:
            missing_place_ids.append(place_id)
            continue
        candidate_list.append(
            {
                "place_id": place_id,
                "place_name": cached["place_name"],
                "review_count": cached["review_count"],
                "summary": summary,
            }
        )
    if missing_place_ids:
        # 미분석 후보가 있으면 비교하지 않는다(comparator 미호출).
        return _response(
            400,
            {"error": "place not analyzed", "missing_place_ids": missing_place_ids},
        )

    # 일일 LLM 상한 검사 — 비교도 LLM 호출(비용)이므로 /analyze와 동일하게 막는다.
    if web_store.get_daily_llm_count(identity) >= config.WEB_DAILY_LLM_LIMIT:
        logger.warning("일일 LLM 상한 초과 — 429 (identity=%s)", identity)
        return _response(429, {"error": "daily limit exceeded"})

    # 호출 시도 = 카운트(성공·실패 무관 — 워커 관례와 동일).
    web_store.log_usage(identity, cache_hit=False)

    compare_started = time.monotonic()
    comparison = place_comparator.compare_places(candidate_list)
    compare_seconds = time.monotonic() - compare_started
    if comparison is None:
        logger.warning("식당 비교 결과 없음 — 502 (identity=%s)", identity)
        return _response(502, {"error": "comparison unavailable"})

    # ranking 항목에 캐시에서 읽은 place_name을 부착한다(comparator는 place_name 미출력).
    place_name_by_id = {
        candidate["place_id"]: candidate["place_name"] for candidate in candidate_list
    }
    ranking = [
        {
            "rank": entry["rank"],
            "place_id": entry["place_id"],
            "place_name": place_name_by_id.get(entry["place_id"], ""),
            "reason": entry["reason"],
        }
        for entry in comparison["ranking"]
    ]
    # PII 금지 — identity·후보 수·소요 초만 기록(식당명·reason 미로깅).
    logger.info(
        "식당 비교 완료(identity=%s, 후보=%d곳, compare=%.2fs)",
        identity,
        len(candidate_list),
        compare_seconds,
    )
    return _response(
        200,
        {
            "ranking": ranking,
            "overall": comparison["overall"],
            "caution": comparison["caution"],
        },
    )


def _parse_cached_summary(cached: dict | None) -> dict | None:
    """캐시 항목의 summary_json을 dict로 파싱한다. 미스·파싱 실패·비객체는 None(미분석 취급)."""
    if not cached:
        return None
    try:
        summary = json.loads(cached.get("summary_json") or "")
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(summary, dict):
        return None
    return summary


def _handle_result(event: dict) -> dict:
    """GET /result/{job_id} — 세션 검증 + 소유권 확인 후 잡 상태를 반환한다."""
    identity = _authenticate_session(event)
    if not identity:
        return _response(401, {"error": "unauthorized"})

    job_id = (event.get("pathParameters") or {}).get("job_id", "")
    job = web_store.get_job(job_id)
    # 잡이 없거나 소유자가 다르면 동일하게 404 — 타인 잡의 존재를 노출하지 않는다.
    if not job or job.get("identity") != identity:
        return _response(404, {"error": "not found"})

    status = job.get("status")
    if status == "done":
        payload = {
            "status": "done",
            "summary_json": job.get("summary_json"),
            "place_name": job.get("place_name"),
            "address": job.get("address"),
            "review_count": job.get("review_count"),
            "cache_hit": job.get("cache_hit"),
            "updated_at": job.get("updated_at"),
            "place_id": job.get("place_id", ""),
            # [임시 — 응답 지연 대조군 측정용] 이 요약을 생성한 분석 모델을 노출한다.
            # 캐시 히트 요약은 과거에 다른 모델로 생성됐을 수 있어 현재 상수를 찍으면
            # 거짓 표시가 된다. 따라서 신선 분석(cache_hit=False)에만 값을 채운다.
            # 측정 종료 후 이 필드와 프론트 표시(types/api/ResultCard)를 함께 제거한다.
            "analysis_model": "" if job.get("cache_hit") else config.ANTHROPIC_MODEL,
        }
    elif status == "error":
        payload = {"status": "error", "error_message": job.get("error_message")}
    else:
        # 진행 중 잡은 세부 단계(stage)를 함께 노출한다(대기 중 현재 단계 표시).
        # stage 필드가 없는 잡(구버전·전이 전)은 빈 문자열로 폴백한다.
        payload = {"status": "processing", "stage": job.get("stage", "")}

    return _response(200, _to_jsonable(payload))


def _handle_admin_stats(event: dict) -> dict:
    """GET /admin/stats — 관리자 토큰 검증 후 사용량 통계를 반환한다."""
    provided = _extract_bearer_token(event)
    if not web_auth.verify_admin_token(provided):
        logger.warning("관리자 인증 실패 — 401")
        return _response(401, {"error": "unauthorized"})

    usage = [
        web_store.summarize_usage_item(item)
        for item in web_store.get_all_usage()
    ]
    return _response(200, {"usage": _to_jsonable(usage)})


def _handle_history(event: dict) -> dict:
    """GET /history — 세션 검증 후 본인 조회 이력을 최신순으로 반환한다.

    응답 계약: {"history": [{place_id, place_name, address, last_viewed_at, view_count}, ...]}.
    get_history가 last_viewed_at 내림차순으로 정렬해 반환하며, 여기서 계약 필드만
    추려 응답한다(identity·first_viewed_at 등 내부 필드는 노출하지 않는다).
    view_count는 Decimal이므로 _to_jsonable로 int 직렬화한다.
    """
    identity = _authenticate_session(event)
    if not identity:
        return _response(401, {"error": "unauthorized"})

    history = [
        {
            "place_id": item.get("place_id"),
            "place_name": item.get("place_name", ""),
            "address": item.get("address", ""),
            "last_viewed_at": item.get("last_viewed_at", ""),
            "view_count": item.get("view_count", 0),
        }
        for item in web_store.get_history(identity)
    ]
    return _response(200, {"history": _to_jsonable(history)})


def _handle_history_delete(event: dict) -> dict:
    """DELETE /history/{place_id} — 세션 검증 + place_id 형식 검증 후 이력 1건을 삭제한다."""
    identity = _authenticate_session(event)
    if not identity:
        return _response(401, {"error": "unauthorized"})

    place_id = (event.get("pathParameters") or {}).get("place_id", "")
    if not _PLACE_ID_PATTERN.match(str(place_id)):
        return _response(400, {"error": "invalid place_id"})

    web_store.delete_history_entry(identity, str(place_id))
    return _response(200, {"deleted": True})


# ---------------------------------------------------------------------------
# 비동기 invoke
# ---------------------------------------------------------------------------
def _invoke_web_worker(
    job_id: str,
    identity: str,
    naver_url: str,
    place_id: str,
    force_refresh: bool,
) -> None:
    """WebWorkerFunction을 InvocationType="Event"로 비동기 invoke한다.

    이벤트 계약: {"job_id", "identity", "naver_url", "place_id", "force_refresh"}.
    naver_url·place_id는 둘 중 쓰지 않는 쪽이 빈 문자열이다.
    (webhook_handler._invoke_worker 패턴 참고.)
    """
    import boto3

    worker_payload = {
        "job_id": job_id,
        "identity": identity,
        "naver_url": naver_url,
        "place_id": place_id,
        "force_refresh": force_refresh,
    }
    lambda_client = boto3.client("lambda", region_name=config.AWS_REGION)
    lambda_client.invoke(
        FunctionName=os.environ["WEB_WORKER_FUNCTION_NAME"],
        InvocationType="Event",
        Payload=json.dumps(worker_payload).encode("utf-8"),
    )


# ---------------------------------------------------------------------------
# 요청 파싱·인증 헬퍼
# ---------------------------------------------------------------------------
def _authenticate_session(event: dict) -> str | None:
    """Authorization: Bearer 토큰을 세션 검증해 identity를 반환한다. 실패 시 None."""
    token = _extract_bearer_token(event)
    if not token:
        return None
    return web_auth.verify_session_token(token)


def _extract_bearer_token(event: dict) -> str:
    """Authorization 헤더에서 Bearer 토큰을 추출한다(대소문자 무시). 없으면 빈 문자열."""
    authorization = _get_header(event.get("headers"), "authorization")
    if not authorization:
        return ""
    parts = authorization.split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return ""


def _get_header(headers, name: str) -> str:
    """헤더를 대소문자 무시로 조회한다(HttpApi는 보통 소문자 키)."""
    if not headers:
        return ""
    lowered = {str(key).lower(): value for key, value in headers.items()}
    return str(lowered.get(name, ""))


def _parse_json_body(event: dict) -> dict | None:
    """요청 body를 JSON dict로 파싱한다. 파싱 실패·비객체면 None."""
    raw_body = event.get("body")
    try:
        parsed = json.loads(raw_body or "{}")
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None
    return parsed


# ---------------------------------------------------------------------------
# 응답 헬퍼
# ---------------------------------------------------------------------------
def _response(status_code: int, body: object) -> dict:
    """HttpApi 형식의 JSON 응답 dict를 생성한다."""
    return {
        "statusCode": status_code,
        "headers": _JSON_HEADERS,
        "body": json.dumps(body, ensure_ascii=False),
    }


def _to_jsonable(value):
    """DynamoDB Decimal을 JSON 직렬화 가능한 값으로 재귀 변환한다.

    Decimal은 정수면 int, 아니면 float로 변환한다. dict/list는 재귀 처리하며
    그 외 타입은 그대로 반환한다.
    """
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {key: _to_jsonable(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_to_jsonable(item) for item in value]
    return value
