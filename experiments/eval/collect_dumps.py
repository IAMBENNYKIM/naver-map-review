"""단계 1 — 평가용 리뷰 덤프 고정 수집 (docs/quality-eval-plan.md).

같은 입력으로 두 모델을 비교하기 위해 리뷰를 **1회만** 수집해 저장한다.
이후 단계(run_models·score_auto)는 네이버를 다시 호출하지 않는다.

안전 규약:
  - 요청 간 간격을 collector 기본(0.5초)보다 보수적으로 벌린다(_SLEEP_BETWEEN_PLACES).
  - ReviewCollectError(429 포함) 발생 시 **무재시도 즉시 중단**한다 (CLAUDE.md 제약 13).
  - 이미 덤프가 있는 장소는 건너뛴다(중단 후 재실행 가능).
  - 리뷰어 식별 정보는 collector가 애초에 수집하지 않는다 (제약 7).

사용법:
    python experiments/eval/collect_dumps.py --smoke      # 키워드 1개·장소 2곳만
    python experiments/eval/collect_dumps.py              # 전체 수집
"""

import argparse
import json
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT / "src"))

import naver_review_collector as collector  # noqa: E402

_DUMP_DIR = Path(__file__).resolve().parent / "dumps"
# 장소 간 추가 대기(초). collector 내부 0.5초 간격 위에 더 얹는 보수적 여유.
_SLEEP_BETWEEN_PLACES = 1.0
# 카테고리 다양성을 위해 지역·업종을 흩은 검색어. findings.md §6-3에 따라
# "지역+업종" 형태로만 조회한다(자연어 다중개념 질의는 빈 결과).
_KEYWORDS = [
    "강남 양식",
    "홍대 이자카야",
    "성수 브런치",
    "정자 치킨",
    "광화문 국밥",
    "이태원 파스타",
    "부산 해운대 회",
    "전주 한정식",
]
_PLACES_PER_KEYWORD = 5


def _now_kst_iso() -> str:
    return datetime.now(timezone(timedelta(hours=9))).isoformat(timespec="seconds")


def _collect_candidates(keywords: list[str], per_keyword: int) -> list[dict]:
    """검색으로 후보 장소를 모으고 place_id 기준 중복을 제거한다."""
    seen_place_ids: set[str] = set()
    candidates: list[dict] = []
    for keyword in keywords:
        found = collector.search_places(keyword, limit=per_keyword)
        for place in found:
            place_id = str(place.get("place_id") or "")
            if not place_id or place_id in seen_place_ids:
                continue
            seen_place_ids.add(place_id)
            candidates.append({**place, "keyword": keyword})
        print(f"  검색 '{keyword}' → 누적 후보 {len(candidates)}곳")
        time.sleep(_SLEEP_BETWEEN_PLACES)
    return candidates


def _collect_one(candidate: dict) -> dict:
    """장소 1곳의 상세·리뷰를 수집해 덤프 dict를 만든다."""
    place_id = candidate["place_id"]
    detail = collector.fetch_place_detail(place_id)
    time.sleep(_SLEEP_BETWEEN_PLACES)
    reviews = collector.fetch_reviews(place_id, detail["business_type"])
    return {
        "place_id": place_id,
        "search_keyword": candidate.get("keyword", ""),
        "collected_at": _now_kst_iso(),
        "detail": detail,
        "reviews": reviews,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--smoke", action="store_true", help="키워드 1개·장소 2곳만 수집")
    args = parser.parse_args()

    keywords = _KEYWORDS[:1] if args.smoke else _KEYWORDS
    per_keyword = 2 if args.smoke else _PLACES_PER_KEYWORD

    _DUMP_DIR.mkdir(parents=True, exist_ok=True)
    print(f"[1/2] 후보 검색 — 키워드 {len(keywords)}개")
    try:
        candidates = _collect_candidates(keywords, per_keyword)
    except collector.ReviewCollectError as error:
        print(f"검색 중단(무재시도): {error}", file=sys.stderr)
        return 1

    print(f"\n[2/2] 리뷰 수집 — 후보 {len(candidates)}곳")
    collected, skipped = 0, 0
    for index, candidate in enumerate(candidates, start=1):
        dump_path = _DUMP_DIR / f"{candidate['place_id']}.json"
        if dump_path.exists():
            skipped += 1
            continue
        try:
            dump = _collect_one(candidate)
        except collector.ReviewCollectError as error:
            # 429·구조 변경 등 — 즉시 중단하고 지금까지 모은 것은 보존한다.
            print(f"\n수집 중단(무재시도, {index}/{len(candidates)}번째): {error}", file=sys.stderr)
            print(f"수집 완료 {collected}곳 / 건너뜀 {skipped}곳", file=sys.stderr)
            return 1
        dump_path.write_text(json.dumps(dump, ensure_ascii=False, indent=2), encoding="utf-8")
        collected += 1
        print(
            f"  [{index}/{len(candidates)}] {dump['detail']['name']} "
            f"— 리뷰 {len(dump['reviews'])}건, 메뉴 {len(dump['detail']['menu_stats'])}종"
        )
        time.sleep(_SLEEP_BETWEEN_PLACES)

    print(f"\n완료 — 신규 {collected}곳 / 기존 건너뜀 {skipped}곳 → {_DUMP_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
