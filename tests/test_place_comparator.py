"""place_comparator 단위 테스트 (anthropic SDK 전부 mock — 실호출 없음)."""

import json
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import config
import place_comparator

# 비교 입력 후보 2곳 — place_id·place_name·review_count·summary(PRD §4 스키마)
CANDIDATE_LIST = [
    {
        "place_id": "111",
        "place_name": "돈멜 본점",
        "review_count": 42,
        "summary": {
            "overall": "고기 품질이 좋고 친절하다.",
            "pros": ["고기 질이 좋다", "직원이 구워준다"],
            "cons": ["웨이팅이 길다"],
            "menus": [
                {"name": "목살", "sentiment": "추천", "mentions": 12, "note": "두툼함"},
            ],
            "caution": "주말 웨이팅 30분",
        },
    },
    {
        "place_id": "222",
        "place_name": "김가네 식당",
        "review_count": 8,
        "summary": {
            "overall": "가성비는 좋으나 위생 지적이 있다.",
            "pros": ["가성비가 좋다"],
            "cons": ["위생이 아쉽다", "맛이 들쭉날쭉"],
            "menus": [
                {"name": "김치찌개", "sentiment": "호불호", "mentions": 5, "note": "갈림"},
            ],
            "caution": None,
        },
    },
]

VALID_COMPARISON = {
    "ranking": [
        {"rank": 1, "place_id": "111", "reason": "장점 대비 단점이 가볍다"},
        {"rank": 2, "place_id": "222", "reason": "위생 지적이 있고 리뷰 수가 적다"},
    ],
    "overall": "돈멜 본점이 전반적으로 낫다.",
    "caution": "김가네 식당은 리뷰 8건으로 신뢰도가 낮다",
}


def make_anthropic_mock(response_text: str) -> MagicMock:
    """지정한 텍스트를 응답하는 가짜 anthropic 모듈을 생성한다."""
    mock_module = MagicMock()
    text_block = SimpleNamespace(type="text", text=response_text)
    mock_module.Anthropic.return_value.messages.create.return_value = SimpleNamespace(
        content=[text_block]
    )
    return mock_module


def run_with_mock_response(response_text: str) -> dict | None:
    """가짜 anthropic 모듈을 주입한 상태로 compare_places를 실행한다."""
    mock_module = make_anthropic_mock(response_text)
    with patch.dict(sys.modules, {"anthropic": mock_module}):
        return place_comparator.compare_places(CANDIDATE_LIST)


class TestComparePlacesSuccess:
    def test_정상_json_응답이면_정돈된_순위를_반환한다(self):
        result = run_with_mock_response(
            json.dumps(VALID_COMPARISON, ensure_ascii=False)
        )

        assert result is not None
        assert [entry["rank"] for entry in result["ranking"]] == [1, 2]
        assert result["ranking"][0]["place_id"] == "111"
        assert result["ranking"][0]["reason"] == "장점 대비 단점이 가볍다"
        # comparator는 place_name을 출력하지 않는다(핸들러가 부착).
        assert "place_name" not in result["ranking"][0]
        assert result["overall"] == VALID_COMPARISON["overall"]
        assert result["caution"] == VALID_COMPARISON["caution"]

    def test_rank가_역순으로_와도_오름차순으로_정렬한다(self):
        shuffled = {
            "ranking": [
                {"rank": 2, "place_id": "222", "reason": "b"},
                {"rank": 1, "place_id": "111", "reason": "a"},
            ],
            "overall": "총평",
            "caution": None,
        }

        result = run_with_mock_response(json.dumps(shuffled, ensure_ascii=False))

        assert result is not None
        assert [entry["rank"] for entry in result["ranking"]] == [1, 2]
        assert result["ranking"][0]["place_id"] == "111"
        assert result["caution"] is None

    def test_코드펜스로_감싼_응답도_파싱한다(self):
        fenced = "```json\n" + json.dumps(VALID_COMPARISON, ensure_ascii=False) + "\n```"

        result = run_with_mock_response(fenced)

        assert result is not None
        assert result["ranking"][0]["place_id"] == "111"

    def test_호출_파라미터가_config_상수를_사용한다(self):
        mock_module = make_anthropic_mock(
            json.dumps(VALID_COMPARISON, ensure_ascii=False)
        )
        with patch.dict(sys.modules, {"anthropic": mock_module}):
            place_comparator.compare_places(CANDIDATE_LIST)

        create_kwargs = (
            mock_module.Anthropic.return_value.messages.create.call_args.kwargs
        )
        assert create_kwargs["model"] == config.ANTHROPIC_MODEL
        assert create_kwargs["max_tokens"] == config.COMPARE_LLM_MAX_TOKENS
        # 생성자에 timeout=15.0, max_retries=0 전달(폴백 경로가 있으므로 재시도 0).
        ctor_kwargs = mock_module.Anthropic.call_args.kwargs
        assert ctor_kwargs["timeout"] == 15.0
        assert ctor_kwargs["max_retries"] == 0

    def test_사용자_메시지에_place_id_리뷰수_장단점이_포함된다(self):
        mock_module = make_anthropic_mock(
            json.dumps(VALID_COMPARISON, ensure_ascii=False)
        )
        with patch.dict(sys.modules, {"anthropic": mock_module}):
            place_comparator.compare_places(CANDIDATE_LIST)

        create_kwargs = (
            mock_module.Anthropic.return_value.messages.create.call_args.kwargs
        )
        user_content = create_kwargs["messages"][0]["content"]
        # place_id·리뷰 수·pros·cons·menus가 사용자 메시지에 실린다.
        assert "place_id: 111" in user_content
        assert "42건" in user_content
        assert "고기 질이 좋다" in user_content  # pros
        assert "위생이 아쉽다" in user_content  # cons
        assert "목살" in user_content  # menus


class TestComparePlacesFallback:
    def test_킬스위치가_꺼져있으면_none을_반환한다(self, monkeypatch):
        monkeypatch.setattr(config, "LLM_COMMENTARY_ENABLED", False)

        assert place_comparator.compare_places(CANDIDATE_LIST) is None

    def test_api_키_미설정이면_none을_반환한다(self, monkeypatch):
        monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "")

        assert place_comparator.compare_places(CANDIDATE_LIST) is None

    def test_깨진_json이면_none을_반환한다(self):
        assert run_with_mock_response("{ 이건 JSON이 아님") is None

    def test_ranking_place_id_누락이면_none을_반환한다(self):
        # 입력 후보 2곳 중 하나만 순위에 포함 — 누락.
        missing = {
            "ranking": [{"rank": 1, "place_id": "111", "reason": "a"}],
            "overall": "총평",
            "caution": None,
        }

        assert run_with_mock_response(json.dumps(missing, ensure_ascii=False)) is None

    def test_ranking에_입력에_없는_id가_추가되면_none을_반환한다(self):
        extra = {
            "ranking": [
                {"rank": 1, "place_id": "111", "reason": "a"},
                {"rank": 2, "place_id": "999", "reason": "b"},  # 입력에 없는 id
            ],
            "overall": "총평",
            "caution": None,
        }

        assert run_with_mock_response(json.dumps(extra, ensure_ascii=False)) is None

    def test_ranking_place_id가_중복되면_none을_반환한다(self):
        duplicated = {
            "ranking": [
                {"rank": 1, "place_id": "111", "reason": "a"},
                {"rank": 2, "place_id": "111", "reason": "b"},  # 중복
            ],
            "overall": "총평",
            "caution": None,
        }

        assert run_with_mock_response(json.dumps(duplicated, ensure_ascii=False)) is None

    def test_rank가_비연속이면_none을_반환한다(self):
        noncontiguous = {
            "ranking": [
                {"rank": 1, "place_id": "111", "reason": "a"},
                {"rank": 3, "place_id": "222", "reason": "b"},  # 1..N 연속 아님
            ],
            "overall": "총평",
            "caution": None,
        }

        assert run_with_mock_response(
            json.dumps(noncontiguous, ensure_ascii=False)
        ) is None

    def test_reason이_비어있으면_none을_반환한다(self):
        empty_reason = {
            "ranking": [
                {"rank": 1, "place_id": "111", "reason": "a"},
                {"rank": 2, "place_id": "222", "reason": "   "},  # 공백뿐
            ],
            "overall": "총평",
            "caution": None,
        }

        assert run_with_mock_response(
            json.dumps(empty_reason, ensure_ascii=False)
        ) is None

    def test_overall이_비어있으면_none을_반환한다(self):
        empty_overall = dict(VALID_COMPARISON, overall="")

        assert run_with_mock_response(
            json.dumps(empty_overall, ensure_ascii=False)
        ) is None

    def test_caution이_문자열도_null도_아니면_none을_반환한다(self):
        bad_caution = dict(VALID_COMPARISON, caution=123)

        assert run_with_mock_response(
            json.dumps(bad_caution, ensure_ascii=False)
        ) is None

    def test_api_호출_예외면_none을_반환한다(self):
        mock_module = MagicMock()
        mock_module.Anthropic.return_value.messages.create.side_effect = RuntimeError(
            "API 오류"
        )
        with patch.dict(sys.modules, {"anthropic": mock_module}):
            result = place_comparator.compare_places(CANDIDATE_LIST)

        assert result is None
