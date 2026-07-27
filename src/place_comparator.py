"""식당 후보 비교·추천 순위 산정 (Claude LLM, 웹 전용 모듈).

일괄 분석으로 캐시된 후보 식당(2~5곳)의 리뷰 요약을 Claude 1회 호출로 비교해
추천 순위를 매긴다. 신규 스크래핑은 0회 — 이미 분석된 요약만 입력으로 쓴다.

LLM 호출은 **non-critical** — 킬 스위치·키 미설정·호출 실패·파싱 실패·검증 실패
전부 None을 반환하고, 호출자(web_api_handler)가 502로 응답한다(review_analyst 관례).
"""

import json
import logging

import config
# _strip_code_fence는 review_analyst의 것을 재사용한다(동일 패키지 내 재사용 — 복붙 금지).
from review_analyst import _strip_code_fence

logger = logging.getLogger(__name__)

# 비교 호출 클라이언트 타임아웃·재시도(모듈 상수) — 동기 경로라 tail latency를 짧게 잡는다.
# 폴백(502) 경로가 있으므로 재시도 0이 설계 의도다(review_analyst·search_normalizer 관례).
_COMPARE_LLM_TIMEOUT: float = 15.0
_COMPARE_LLM_MAX_RETRIES: int = 0

# 비교 프롬프트 — JSON 강제·순위 산정 기준. 조정은 이 상수만 수정한다.
_SYSTEM_PROMPT = (
    "너는 약속 장소 후보 식당들의 리뷰 요약을 비교해 추천 순위를 정하는 도우미다. "
    "주어진 후보별 요약을 종합 비교해 아래 JSON 스키마로만 응답하라. 코드펜스(```)나 "
    "설명 문장 등 JSON 외의 출력을 절대 포함하지 마라.\n"
    "\n"
    '{"ranking": [{"rank": 1, "place_id": "...", "reason": "한 줄 근거"}], '
    '"overall": "비교 총평 1~2문장", "caution": "유의사항 또는 null"}\n'
    "\n"
    "규칙:\n"
    "- place_name은 출력하지 않는다. ranking 항목에는 rank·place_id·reason만 쓴다.\n"
    "- 순위는 다음을 종합 판단한다: ① 장점 대비 단점의 심각도 ② 메뉴 추천도"
    "(추천 sentiment 메뉴 수와 mentions) ③ caution의 치명도(위생·맛 문제가 "
    "웨이팅·주차보다 치명적) ④ 리뷰 수가 적으면(10건 미만) 신뢰도가 낮음을 감안하고 "
    "그 사실을 caution에 명시한다.\n"
    "- 동순위는 금지한다. 우열이 근소하면 리뷰 수가 많은 쪽을 앞세우고, reason에 "
    "근소한 차이임을 언급한다.\n"
    "- 입력 요약에 없는 사실을 추측해 쓰지 않는다.\n"
    "- 모든 후보의 place_id를 정확히 한 번씩 사용한다(누락·중복·추가 금지).\n"
    "- rank는 1부터 후보 수까지 연속된 정수를 쓴다.\n"
    "- reason·overall은 비어 있지 않게 작성하고, caution은 유의사항이 없으면 null."
)


def compare_places(candidate_list: list[dict]) -> dict | None:
    """후보 식당들의 요약을 Claude로 비교해 추천 순위 dict를 반환한다.

    Args:
        candidate_list: 후보별 dict 리스트. 각 원소는
            ``{"place_id": str, "place_name": str, "review_count": int,
            "summary": dict}`` 형태이며, summary는 PRD §4 스키마
            (overall/pros/cons/menus/caution)다.

    Returns:
        ``{"ranking": [{"rank", "place_id", "reason"}], "overall", "caution"}``
        형태(rank 오름차순 정렬). 킬 스위치·키 미설정·호출/파싱/검증 실패 시 None.
    """
    if not config.LLM_COMMENTARY_ENABLED:
        logger.info("LLM_COMMENTARY_ENABLED=False — 식당 비교 생략")
        return None
    if not config.ANTHROPIC_API_KEY:
        logger.warning("ANTHROPIC_API_KEY 미설정 — 식당 비교 생략")
        return None

    try:
        raw_response_text = _call_claude(candidate_list)
    except Exception as error:  # noqa: BLE001 (non-critical — 502 폴백)
        logger.warning("Claude 비교 호출 실패(폴백): %s", error)
        return None

    input_place_ids = [str(candidate.get("place_id", "")) for candidate in candidate_list]
    return _parse_and_validate(raw_response_text, input_place_ids)


def _call_claude(candidate_list: list[dict]) -> str:
    """anthropic SDK로 비교 결과를 생성한다(lazy import — config 패턴)."""
    import anthropic

    client = anthropic.Anthropic(
        api_key=config.ANTHROPIC_API_KEY,
        timeout=_COMPARE_LLM_TIMEOUT,
        max_retries=_COMPARE_LLM_MAX_RETRIES,
    )
    response = client.messages.create(
        model=config.ANTHROPIC_MODEL,
        max_tokens=config.COMPARE_LLM_MAX_TOKENS,
        system=_SYSTEM_PROMPT,
        messages=[{"role": "user", "content": _build_user_content(candidate_list)}],
    )
    # content 블록에서 텍스트만 이어붙인다.
    return "".join(
        block.text for block in response.content if getattr(block, "type", "") == "text"
    ).strip()


def _build_user_content(candidate_list: list[dict]) -> str:
    """후보별 요약을 비교용 사용자 메시지로 조립한다.

    후보별로 ``[후보 N]`` 헤더 아래 place_id·이름·리뷰 수·overall·pros·cons·
    menus(name·sentiment·mentions)·caution을 나열한다.
    """
    lines: list[str] = []
    lines.append(f"비교할 후보 식당 {len(candidate_list)}곳:")
    for index, candidate in enumerate(candidate_list, start=1):
        summary = candidate.get("summary") or {}
        lines.append("")
        lines.append(f"[후보 {index}]")
        lines.append(f"place_id: {candidate.get('place_id', '')}")
        lines.append(f"이름: {candidate.get('place_name', '')}")
        lines.append(f"리뷰 수: {candidate.get('review_count', 0)}건")

        overall = summary.get("overall")
        if overall:
            lines.append(f"총평: {overall}")

        pros = summary.get("pros") or []
        if pros:
            lines.append("장점: " + " / ".join(str(item) for item in pros))

        cons = summary.get("cons") or []
        if cons:
            lines.append("단점: " + " / ".join(str(item) for item in cons))

        menus = summary.get("menus") or []
        if menus:
            menu_texts = []
            for menu in menus:
                if not isinstance(menu, dict):
                    continue
                menu_texts.append(
                    f"{menu.get('name', '')}"
                    f"({menu.get('sentiment', '')}, {menu.get('mentions', 0)}회)"
                )
            if menu_texts:
                lines.append("메뉴: " + ", ".join(menu_texts))

        caution = summary.get("caution")
        if caution:
            lines.append(f"유의사항: {caution}")

    return "\n".join(lines)


def _parse_and_validate(raw_text: str, input_place_ids: list[str]) -> dict | None:
    """응답 텍스트를 파싱·검증한다. 실패 시 None (사유는 로깅).

    검증: dict → ranking 리스트 → place_id 집합이 입력과 정확히 일치(순열) →
    rank가 1..N 연속 정수 → reason 비어있지 않은 str → overall 비어있지 않은 str →
    caution이 str 또는 None. 통과 시 rank 오름차순으로 정렬해 반환한다.
    """
    cleaned_text = _strip_code_fence(raw_text)
    try:
        result = json.loads(cleaned_text)
    except json.JSONDecodeError as error:
        logger.warning("비교 응답 JSON 파싱 실패(폴백): %s", error)
        return None

    if not isinstance(result, dict):
        logger.warning("비교 응답이 JSON 객체가 아님(폴백)")
        return None

    ranking = result.get("ranking")
    if not isinstance(ranking, list) or not ranking:
        logger.warning("비교 응답 ranking 타입 오류(폴백)")
        return None

    # 각 항목 구조 검증 + place_id·rank 수집
    result_place_ids: list[str] = []
    ranks: list[int] = []
    for entry in ranking:
        if not isinstance(entry, dict):
            logger.warning("비교 응답 ranking 항목 구조 오류(폴백)")
            return None
        place_id = entry.get("place_id")
        if not isinstance(place_id, str) or not place_id:
            logger.warning("비교 응답 ranking place_id 오류(폴백)")
            return None
        reason = entry.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            logger.warning("비교 응답 ranking reason 오류(폴백)")
            return None
        rank = entry.get("rank")
        # bool은 int의 하위형이므로 명시적으로 배제한다.
        if not isinstance(rank, int) or isinstance(rank, bool):
            logger.warning("비교 응답 ranking rank 타입 오류(폴백)")
            return None
        result_place_ids.append(place_id)
        ranks.append(rank)

    # place_id 집합이 입력과 정확히 일치(누락·추가·중복 없는 순열)
    if sorted(result_place_ids) != sorted(input_place_ids):
        logger.warning("비교 응답 place_id 집합 불일치(폴백)")
        return None

    # rank가 1..N 연속 정수
    if sorted(ranks) != list(range(1, len(ranking) + 1)):
        logger.warning("비교 응답 rank가 1..N 연속 정수가 아님(폴백)")
        return None

    overall = result.get("overall")
    if not isinstance(overall, str) or not overall.strip():
        logger.warning("비교 응답 overall 오류(폴백)")
        return None

    caution = result.get("caution")
    if caution is not None and not isinstance(caution, str):
        logger.warning("비교 응답 caution 타입 오류(폴백)")
        return None

    # rank 오름차순 정렬 후 정돈된 dict로 반환한다.
    sorted_ranking = sorted(ranking, key=lambda entry: entry["rank"])
    return {
        "ranking": [
            {
                "rank": entry["rank"],
                "place_id": entry["place_id"],
                "reason": entry["reason"],
            }
            for entry in sorted_ranking
        ],
        "overall": overall,
        "caution": caution,
    }
