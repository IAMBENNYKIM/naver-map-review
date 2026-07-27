"""web_store 단위 테스트 (moto로 DynamoDB mock)."""

from decimal import Decimal
from unittest.mock import patch

import boto3
import pytest
from moto import mock_aws

import config
import web_store


def _create_table(dynamodb, table_name: str, partition_key: str):
    """단일 파티션 키 테이블을 생성하는 헬퍼."""
    return dynamodb.create_table(
        TableName=table_name,
        KeySchema=[{"AttributeName": partition_key, "KeyType": "HASH"}],
        AttributeDefinitions=[
            {"AttributeName": partition_key, "AttributeType": "S"}
        ],
        BillingMode="PAY_PER_REQUEST",
    )


@pytest.fixture()
def web_tables():
    """moto 가상 DynamoDB에 web 4개 테이블 + prod 캐시 테이블을 생성한다."""
    with mock_aws():
        dynamodb = boto3.resource("dynamodb", region_name=config.AWS_REGION)
        jobs = _create_table(dynamodb, config.WEB_JOBS_TABLE, "job_id")
        cache = _create_table(dynamodb, config.WEB_CACHE_TABLE, "place_key")
        usage = _create_table(dynamodb, config.WEB_USAGE_TABLE, "identity")
        prod_cache = _create_table(
            dynamodb, config.PROD_REVIEW_CACHE_TABLE, "place_key"
        )
        # 조회 이력 테이블은 복합 키(PK identity + SK place_id)다.
        history = dynamodb.create_table(
            TableName=config.WEB_HISTORY_TABLE,
            KeySchema=[
                {"AttributeName": "identity", "KeyType": "HASH"},
                {"AttributeName": "place_id", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "identity", "AttributeType": "S"},
                {"AttributeName": "place_id", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        yield {
            "jobs": jobs,
            "cache": cache,
            "usage": usage,
            "prod_cache": prod_cache,
            "history": history,
        }


# ---------------------------------------------------------------------------
# Jobs 생명주기
# ---------------------------------------------------------------------------
class TestJobLifecycle:
    def test_생성_후_조회하면_processing_상태다(self, web_tables):
        web_store.create_job("job-1", "친구A", "https://naver.me/abc")

        job = web_store.get_job("job-1")

        assert job is not None
        assert job["job_id"] == "job-1"
        assert job["status"] == "processing"
        # 생성 직후 단계는 캐시 확인(cache_check)이다.
        assert job["stage"] == "cache_check"
        assert job["identity"] == "친구A"
        assert job["naver_url"] == "https://naver.me/abc"
        assert "+09:00" in job["created_at"]
        assert int(job["ttl"]) > 0

    def test_complete_하면_done_상태와_결과가_기록된다(self, web_tables):
        web_store.create_job("job-2", "친구A", "https://naver.me/abc")

        web_store.complete_job(
            job_id="job-2",
            summary_json='{"overall": "총평"}',
            place_name="돈멜 본점",
            address="경기 성남시",
            review_count=50,
            cache_hit=True,
            updated_at="2026-07-07T12:00:00+09:00",
        )

        job = web_store.get_job("job-2")
        assert job["status"] == "done"
        assert job["summary_json"] == '{"overall": "총평"}'
        assert job["place_name"] == "돈멜 본점"
        assert job["address"] == "경기 성남시"
        assert job["review_count"] == 50
        assert job["cache_hit"] is True
        # updated_at(요약 갱신 시점)이 그대로 기록돼야 한다.
        assert job["updated_at"] == "2026-07-07T12:00:00+09:00"
        assert "+09:00" in job["completed_at"]
        # 생성 시 필드는 보존돼야 한다.
        assert job["identity"] == "친구A"

    def test_fail_하면_error_상태와_메시지가_기록된다(self, web_tables):
        web_store.create_job("job-3", "친구A", "https://naver.me/abc")

        web_store.fail_job("job-3", "수집 실패")

        job = web_store.get_job("job-3")
        assert job["status"] == "error"
        assert job["error_message"] == "수집 실패"
        assert "+09:00" in job["completed_at"]

    def test_없는_job은_none을_반환한다(self, web_tables):
        assert web_store.get_job("no-such-job") is None

    def test_생성_실패는_예외를_전파하지_않는다(self):
        with patch.object(
            web_store, "_jobs_table", side_effect=RuntimeError("연결 실패")
        ):
            web_store.create_job("job-x", "친구A", "https://naver.me/abc")

    def test_조회_실패는_none으로_흡수한다(self):
        with patch.object(
            web_store, "_jobs_table", side_effect=RuntimeError("연결 실패")
        ):
            assert web_store.get_job("job-x") is None


class TestCompleteJobPlaceId:
    """complete_job의 place_id 파라미터 — resolve된 place_id를 잡에 노출."""

    def test_place_id를_전달하면_SET된다(self, web_tables):
        # naver_url 경로처럼 create_job이 place_id 없이 잡을 만든 뒤, 워커가 resolve한
        # place_id를 complete_job에 전달하면 잡에 기록된다.
        web_store.create_job("job-pid", "친구A", "https://naver.me/abc")

        web_store.complete_job(
            job_id="job-pid",
            summary_json="{}",
            place_name="이름",
            address="주소",
            review_count=10,
            cache_hit=False,
            updated_at="2026-07-07T12:00:00+09:00",
            place_id="33099281",
        )

        job = web_store.get_job("job-pid")
        assert job["place_id"] == "33099281"

    def test_기본값_빈문자열이면_기존_place_id를_덮지_않는다(self, web_tables):
        # place_id 경로: create_job이 place_id를 이미 남겼고, complete_job은 기본값("")
        # 이면 그 값을 SET하지 않아 기존 place_id가 보존된다.
        web_store.create_job("job-keep", "친구A", "", "77777")

        web_store.complete_job(
            job_id="job-keep",
            summary_json="{}",
            place_name="이름",
            address="주소",
            review_count=10,
            cache_hit=True,
            updated_at="2026-07-07T12:00:00+09:00",
        )

        job = web_store.get_job("job-keep")
        # 기존 place_id가 빈 문자열로 덮이지 않고 보존돼야 한다.
        assert job["place_id"] == "77777"


# ---------------------------------------------------------------------------
# 진행 단계 갱신 (update_job_stage) — 폴링 노출용
# ---------------------------------------------------------------------------
class TestUpdateJobStage:
    def test_단계를_갱신하면_stage_필드가_바뀐다(self, web_tables):
        web_store.create_job("job-stage", "친구A", "https://naver.me/abc")

        web_store.update_job_stage("job-stage", "collecting")

        job = web_store.get_job("job-stage")
        assert job["stage"] == "collecting"
        # 다른 필드(상태·소유자)는 보존된다.
        assert job["status"] == "processing"
        assert job["identity"] == "친구A"

    def test_연속_전이를_반영한다(self, web_tables):
        web_store.create_job("job-flow", "친구A", "https://naver.me/abc")

        web_store.update_job_stage("job-flow", "collecting")
        web_store.update_job_stage("job-flow", "summarizing")

        job = web_store.get_job("job-flow")
        assert job["stage"] == "summarizing"

    def test_갱신_실패는_예외를_전파하지_않는다(self):
        with patch.object(
            web_store, "_jobs_table", side_effect=RuntimeError("연결 실패")
        ), patch.object(web_store.logger, "warning") as mock_warning:
            web_store.update_job_stage("job-x", "collecting")
        # 단계 표시 실패는 비크리티컬 — 경고 로깅만 하고 흡수한다.
        mock_warning.assert_called_once()


# ---------------------------------------------------------------------------
# 완료 잡 직접 생성 (캐시 히트 직결)
# ---------------------------------------------------------------------------
class TestCreateCompletedJob:
    def test_완료_잡을_바로_생성한다(self, web_tables):
        web_store.create_completed_job(
            "job-c",
            "친구A",
            "33099281",
            summary_json='{"overall": "총평"}',
            place_name="돈멜 본점",
            address="경기 성남시",
            review_count=50,
            updated_at="2026-07-07T12:00:00+09:00",
        )

        job = web_store.get_job("job-c")
        assert job["status"] == "done"
        assert job["cache_hit"] is True
        assert job["summary_json"] == '{"overall": "총평"}'
        assert job["place_name"] == "돈멜 본점"
        assert job["address"] == "경기 성남시"
        assert job["review_count"] == 50
        assert job["updated_at"] == "2026-07-07T12:00:00+09:00"
        assert job["identity"] == "친구A"
        assert job["place_id"] == "33099281"
        assert "+09:00" in job["completed_at"]

    def test_기존_완료_잡과_동일한_아이템_형태다(self, web_tables):
        # create_job(processing)+complete_job(done) 경로
        web_store.create_job("job-legacy", "친구A", "", "33099281")
        web_store.complete_job(
            job_id="job-legacy",
            summary_json="{}",
            place_name="이름",
            address="주소",
            review_count=10,
            cache_hit=True,
            updated_at="2026-07-07T12:00:00+09:00",
        )
        legacy = web_store.get_job("job-legacy")

        # create_completed_job 직결 경로
        web_store.create_completed_job(
            "job-direct",
            "친구A",
            "33099281",
            summary_json="{}",
            place_name="이름",
            address="주소",
            review_count=10,
            updated_at="2026-07-07T12:00:00+09:00",
        )
        direct = web_store.get_job("job-direct")

        # /result가 읽는 필드를 포함해 아이템 필드 집합이 동일해야 한다.
        # stage는 processing 전용 임시 필드다 — 레거시 경로는 create_job이 남긴
        # stage("cache_check")를 done 이후에도 보유하지만(complete_job이 지우지 않음),
        # /result done 응답은 stage를 읽지 않으므로 무해하다. 따라서 키 집합 비교에서
        # stage를 제외해 "동일 아이템 형태" 불변식의 본래 의도(진짜 노출 필드)를 지킨다.
        assert set(direct.keys()) - {"stage"} == set(legacy.keys()) - {"stage"}
        assert direct["cache_hit"] is True
        assert legacy["cache_hit"] is True
        # /result 응답 필드가 두 경로에서 동일한 값이다.
        for key in ("status", "summary_json", "place_name", "address",
                    "review_count", "cache_hit", "updated_at"):
            assert direct[key] == legacy[key]

    def test_생성_실패는_예외를_전파하지_않는다(self):
        with patch.object(
            web_store, "_jobs_table", side_effect=RuntimeError("연결 실패")
        ):
            web_store.create_completed_job(
                "job-x",
                "친구A",
                "33099281",
                summary_json="{}",
                place_name="이름",
                address="주소",
                review_count=1,
                updated_at="2026-07-07T12:00:00+09:00",
            )


# ---------------------------------------------------------------------------
# 웹 캐시
# ---------------------------------------------------------------------------
class TestWebCache:
    def test_저장_후_조회하면_같은_내용이_나온다(self, web_tables):
        web_store.save_web_summary(
            place_id="place-123",
            place_name="돈멜 본점",
            address="경기 성남시",
            summary_json='{"overall": "총평"}',
            review_count=50,
        )

        cached = web_store.get_web_cached_summary("place-123")
        assert cached is not None
        assert cached["place_key"] == "place-123"
        assert cached["place_name"] == "돈멜 본점"
        assert cached["address"] == "경기 성남시"
        assert cached["summary_json"] == '{"overall": "총평"}'
        assert cached["review_count"] == 50
        assert "+09:00" in cached["updated_at"]

    def test_저장하면_갱신시점_문자열을_반환한다(self, web_tables):
        returned_updated_at = web_store.save_web_summary(
            place_id="place-return",
            place_name="돈멜 본점",
            address="경기 성남시",
            summary_json='{"overall": "총평"}',
            review_count=50,
        )

        assert "+09:00" in returned_updated_at
        # 반환값과 실제 저장된 updated_at이 일치해야 한다.
        cached = web_store.get_web_cached_summary("place-return")
        assert cached["updated_at"] == returned_updated_at

    def test_저장_실패해도_갱신시점_문자열은_반환한다(self):
        with patch.object(
            web_store, "_cache_table", side_effect=RuntimeError("연결 실패")
        ):
            returned_updated_at = web_store.save_web_summary(
                place_id="place-x",
                place_name="이름",
                address="주소",
                summary_json="{}",
                review_count=1,
            )

        assert "+09:00" in returned_updated_at

    def test_없는_place_id는_none을_반환한다(self, web_tables):
        assert web_store.get_web_cached_summary("no-such-place") is None

    def test_저장_실패는_예외를_전파하지_않는다(self):
        with patch.object(
            web_store, "_cache_table", side_effect=RuntimeError("연결 실패")
        ):
            web_store.save_web_summary(
                place_id="place-123",
                place_name="이름",
                address="주소",
                summary_json="{}",
                review_count=1,
            )

    def test_float_포함_요약도_저장된다(self, web_tables):
        web_store.save_web_summary(
            place_id="place-float",
            place_name="이름",
            address="주소",
            summary_json='{"avg_rating": 4.5}',
            review_count=10,
        )

        assert web_store.get_web_cached_summary("place-float") is not None


# ---------------------------------------------------------------------------
# Read-through prod 캐시 (읽기 전용)
# ---------------------------------------------------------------------------
class TestProdCacheReadThrough:
    def test_prod에_있으면_조회된다(self, web_tables):
        # prod 캐시 테이블에 직접 항목을 넣어 read-through 조회를 확인한다.
        web_tables["prod_cache"].put_item(
            Item={
                "place_key": "place-prod",
                "place_name": "기존 장소",
                "summary_json": '{"overall": "기존 총평"}',
                "review_count": 30,
            }
        )

        cached = web_store.get_prod_cached_summary("place-prod")
        assert cached is not None
        assert cached["place_name"] == "기존 장소"

    def test_prod에_없으면_none을_반환한다(self, web_tables):
        assert web_store.get_prod_cached_summary("no-such-place") is None

    def test_조회_실패는_none으로_흡수한다(self):
        with patch.object(
            web_store, "_prod_cache_table", side_effect=RuntimeError("연결 실패")
        ):
            assert web_store.get_prod_cached_summary("place-prod") is None


# ---------------------------------------------------------------------------
# lookup_cached_summary (web → prod read-through 공용 진입점)
# ---------------------------------------------------------------------------
class TestLookupCachedSummary:
    def test_web_히트면_web_값을_반환하고_prod를_보지_않는다(self, web_tables):
        web_store.save_web_summary(
            "place-1", "이름", "주소", '{"o": "web"}', 30
        )

        result = web_store.lookup_cached_summary("place-1")

        assert result["summary_json"] == '{"o": "web"}'
        assert result["place_name"] == "이름"
        assert result["address"] == "주소"
        assert result["review_count"] == 30
        assert "+09:00" in result["updated_at"]

    def test_prod_히트면_web에_워밍하고_반환한다(self, web_tables):
        web_tables["prod_cache"].put_item(
            Item={
                "place_key": "place-2",
                "place_name": "기존 장소",
                "address": "기존 주소",
                "summary_json": '{"o": "기존"}',
                "review_count": 7,
                "updated_at": "2026-01-01T00:00:00+09:00",
            }
        )

        result = web_store.lookup_cached_summary("place-2")

        assert result["summary_json"] == '{"o": "기존"}'
        assert result["review_count"] == 7
        # prod 히트가 web 캐시로 워밍돼 다음 조회부터 web이 응답한다.
        warmed = web_store.get_web_cached_summary("place-2")
        assert warmed is not None
        assert warmed["place_name"] == "기존 장소"
        assert warmed["summary_json"] == '{"o": "기존"}'

    def test_양쪽_미스면_none이다(self, web_tables):
        assert web_store.lookup_cached_summary("no-such-place") is None


# ---------------------------------------------------------------------------
# 사용량 통계
# ---------------------------------------------------------------------------
class TestUsage:
    def test_캐시_미스는_llm_count가_증가한다(self, web_tables):
        web_store.log_usage("친구A", cache_hit=False)

        usage = web_tables["usage"].get_item(
            Key={"identity": "친구A"}
        )["Item"]
        assert usage["total_count"] == 1
        assert usage["llm_call_count"] == 1
        assert "+09:00" in usage["last_used_at"]

    def test_캐시_히트는_llm_count가_불변이다(self, web_tables):
        web_store.log_usage("친구A", cache_hit=True)

        usage = web_tables["usage"].get_item(
            Key={"identity": "친구A"}
        )["Item"]
        assert usage["total_count"] == 1
        assert usage["llm_call_count"] == 0

    def test_누적_호출이_원자적으로_합산된다(self, web_tables):
        web_store.log_usage("친구A", cache_hit=False)  # total 1, llm 1
        web_store.log_usage("친구A", cache_hit=True)   # total 2, llm 1
        web_store.log_usage("친구A", cache_hit=False)  # total 3, llm 2

        usage = web_tables["usage"].get_item(
            Key={"identity": "친구A"}
        )["Item"]
        assert usage["total_count"] == 3
        assert usage["llm_call_count"] == 2

    def test_같은_날짜_호출은_일별_카운터에_누적된다(self, web_tables):
        from datetime import datetime, timezone, timedelta

        today = datetime.now(timezone(timedelta(hours=9))).date().isoformat()
        web_store.log_usage("친구A", cache_hit=True)   # req +1, llm +0
        web_store.log_usage("친구A", cache_hit=False)  # req +1, llm +1

        usage = web_tables["usage"].get_item(
            Key={"identity": "친구A"}
        )["Item"]
        # 누적 합계
        assert usage["total_count"] == 2
        assert usage["llm_call_count"] == 1
        # 일별 최상위 카운터
        assert usage[f"req#{today}"] == 2
        assert usage[f"llm#{today}"] == 1

    def test_검색_사용량은_search_count와_일별_카운터를_누적한다(self, web_tables):
        from datetime import datetime, timezone, timedelta

        today = datetime.now(timezone(timedelta(hours=9))).date().isoformat()
        web_store.log_search_usage("친구A")
        web_store.log_search_usage("친구A")

        usage = web_tables["usage"].get_item(Key={"identity": "친구A"})["Item"]
        assert usage["search_count"] == 2
        assert usage[f"search#{today}"] == 2
        assert "+09:00" in usage["last_used_at"]

    def test_검색_사용량은_분석_카운터와_독립적이다(self, web_tables):
        # log_usage(분석)와 log_search_usage(검색)가 서로 다른 속성을 쓴다.
        web_store.log_usage("친구A", cache_hit=False)  # total_count/llm_call_count
        web_store.log_search_usage("친구A")            # search_count

        usage = web_tables["usage"].get_item(Key={"identity": "친구A"})["Item"]
        assert usage["total_count"] == 1
        assert usage["llm_call_count"] == 1
        assert usage["search_count"] == 1

    def test_검색_기록_실패는_예외를_전파하지_않는다(self):
        with patch.object(
            web_store, "_usage_table", side_effect=RuntimeError("연결 실패")
        ):
            web_store.log_search_usage("친구A")

    def test_기록_실패는_예외를_전파하지_않는다(self):
        with patch.object(
            web_store, "_usage_table", side_effect=RuntimeError("연결 실패")
        ):
            web_store.log_usage("친구A", cache_hit=False)

    def test_전체_사용량을_scan으로_조회한다(self, web_tables):
        web_store.log_usage("친구A", cache_hit=False)
        web_store.log_usage("친구B", cache_hit=True)

        all_usage = web_store.get_all_usage()
        identities = {row["identity"] for row in all_usage}
        assert identities == {"친구A", "친구B"}

    def test_scan_실패는_빈_리스트를_반환한다(self):
        with patch.object(
            web_store, "_usage_table", side_effect=RuntimeError("연결 실패")
        ):
            assert web_store.get_all_usage() == []


# ---------------------------------------------------------------------------
# 일일 LLM 카운트 조회 (get_daily_llm_count) — 상한 강제용
# ---------------------------------------------------------------------------
class TestDailyLlmCount:
    def _today(self) -> str:
        from datetime import datetime, timezone, timedelta

        return datetime.now(timezone(timedelta(hours=9))).date().isoformat()

    def test_오늘_llm_카운터가_있으면_그_값을_int로_반환한다(self, web_tables):
        # log_usage(cache_hit=False) 2회 → 오늘 llm 카운터 2
        web_store.log_usage("친구A", cache_hit=False)
        web_store.log_usage("친구A", cache_hit=False)

        count = web_store.get_daily_llm_count("친구A")
        assert count == 2
        assert isinstance(count, int)

    def test_항목이_없으면_0을_반환한다(self, web_tables):
        assert web_store.get_daily_llm_count("존재하지않는사용자") == 0

    def test_오늘_카운터_속성이_없으면_0을_반환한다(self, web_tables):
        # 검색만 한 사용자는 llm# 속성이 없다 → 0
        web_store.log_search_usage("친구A")
        assert web_store.get_daily_llm_count("친구A") == 0

    def test_캐시_히트만_한_사용자는_오늘_llm이_0이다(self, web_tables):
        # ADD로 llm#today가 0으로 초기화되지만 값은 0 → 상한 미달로 취급.
        web_store.log_usage("친구A", cache_hit=True)
        assert web_store.get_daily_llm_count("친구A") == 0

    def test_다른_날짜_카운터는_오늘_집계에_포함되지_않는다(self, web_tables):
        # 어제 날짜 llm 카운터를 직접 심어도 오늘 조회에는 잡히지 않는다.
        web_tables["usage"].put_item(
            Item={"identity": "친구A", "llm#2020-01-01": Decimal(99)}
        )
        assert web_store.get_daily_llm_count("친구A") == 0

    def test_조회_실패는_경고_로그와_함께_0을_반환한다(self):
        with patch.object(
            web_store, "_usage_table", side_effect=RuntimeError("연결 실패")
        ), patch.object(web_store.logger, "warning") as mock_warning:
            assert web_store.get_daily_llm_count("친구A") == 0
        # "실패 시 0"은 상한을 우회시키므로 반드시 경고를 남긴다.
        mock_warning.assert_called_once()


# ---------------------------------------------------------------------------
# 일별 시계열 정돈 (summarize_usage_item)
# ---------------------------------------------------------------------------
class TestSummarizeUsageItem:
    def test_일별_카운터를_날짜별로_묶는다(self):
        item = {
            "identity": "벤",
            "total_count": Decimal(3),
            "llm_call_count": Decimal(1),
            "search_count": Decimal(4),
            "last_used_at": "2026-07-07T12:00:00+09:00",
            "req#2026-07-05": Decimal(1),
            "llm#2026-07-05": Decimal(1),
            "req#2026-07-07": Decimal(2),
            "search#2026-07-07": Decimal(4),
        }

        summary = web_store.summarize_usage_item(item)

        assert summary["identity"] == "벤"
        assert summary["total_count"] == Decimal(3)
        assert summary["llm_call_count"] == Decimal(1)
        assert summary["search_count"] == Decimal(4)
        assert summary["last_used_at"] == "2026-07-07T12:00:00+09:00"
        # 오름차순 정렬 + 없는 지표(2026-07-07의 llm, 2026-07-05의 search)는 0으로 채움
        assert summary["daily"] == [
            {"date": "2026-07-05", "total": Decimal(1), "llm": Decimal(1), "search": 0},
            {"date": "2026-07-07", "total": Decimal(2), "llm": 0, "search": Decimal(4)},
        ]

    def test_일별_키가_없으면_daily는_빈_리스트다(self):
        item = {
            "identity": "벤",
            "total_count": Decimal(0),
            "llm_call_count": Decimal(0),
        }

        summary = web_store.summarize_usage_item(item)

        assert summary["daily"] == []
        # 없는 필드는 기본값으로 채운다
        assert summary["last_used_at"] == ""

    def test_유사하지만_다른_키는_무시한다(self):
        # "req#"·"llm#" 접두라도 날짜 형식이 아니면 매칭하지 않는다
        item = {
            "identity": "벤",
            "req#not-a-date": Decimal(9),
            "requests": Decimal(9),
        }

        summary = web_store.summarize_usage_item(item)

        assert summary["daily"] == []


# ---------------------------------------------------------------------------
# 조회 이력 (record_history / trim_history / get_history / delete_history_entry)
# ---------------------------------------------------------------------------
class TestRecordHistory:
    def test_신규_기록은_view_count가_1이다(self, web_tables):
        web_store.record_history("친구A", "33099281", "돈멜 본점", "경기 성남시")

        item = web_tables["history"].get_item(
            Key={"identity": "친구A", "place_id": "33099281"}
        )["Item"]
        assert item["place_name"] == "돈멜 본점"
        assert item["address"] == "경기 성남시"
        assert item["view_count"] == 1
        assert "+09:00" in item["last_viewed_at"]
        assert "+09:00" in item["first_viewed_at"]

    def test_재조회하면_view_count가_증가하고_first_viewed_at은_보존된다(self, web_tables):
        web_store.record_history("친구A", "33099281", "돈멜 본점", "경기 성남시")
        first = web_tables["history"].get_item(
            Key={"identity": "친구A", "place_id": "33099281"}
        )["Item"]
        first_viewed_at = first["first_viewed_at"]

        # 이름·주소를 바꿔 재조회 — 최신값으로 덮어쓰되 first_viewed_at은 유지돼야 한다.
        web_store.record_history("친구A", "33099281", "돈멜 신관", "서울 강남구")
        second = web_tables["history"].get_item(
            Key={"identity": "친구A", "place_id": "33099281"}
        )["Item"]

        assert second["view_count"] == 2
        assert second["place_name"] == "돈멜 신관"
        assert second["address"] == "서울 강남구"
        assert second["first_viewed_at"] == first_viewed_at

    def test_다른_identity는_독립적으로_기록된다(self, web_tables):
        web_store.record_history("친구A", "33099281", "돈멜 본점", "경기 성남시")
        web_store.record_history("친구B", "33099281", "돈멜 본점", "경기 성남시")

        a_item = web_tables["history"].get_item(
            Key={"identity": "친구A", "place_id": "33099281"}
        )["Item"]
        b_item = web_tables["history"].get_item(
            Key={"identity": "친구B", "place_id": "33099281"}
        )["Item"]
        assert a_item["view_count"] == 1
        assert b_item["view_count"] == 1

    def test_기록_실패는_예외를_전파하지_않는다(self):
        with patch.object(
            web_store, "_history_table", side_effect=RuntimeError("연결 실패")
        ), patch.object(web_store.logger, "warning") as mock_warning:
            web_store.record_history("친구A", "33099281", "이름", "주소")
        mock_warning.assert_called_once()


class TestTrimHistory:
    def _seed(self, web_tables, identity: str, count: int):
        """last_viewed_at이 index와 함께 단조 증가하는 count개의 이력을 심는다.

        index가 클수록 최신(last_viewed_at이 큼)이 되도록 분(minute)을 index로 채운다
        (count ≤ 60 가정 — 테스트 규모에 충분). place-000이 가장 오래됨.
        """
        for index in range(count):
            web_tables["history"].put_item(
                Item={
                    "identity": identity,
                    "place_id": f"place-{index:03d}",
                    "place_name": f"장소{index}",
                    "address": "주소",
                    "last_viewed_at": f"2026-07-01T00:{index:02d}:00+09:00",
                    "view_count": Decimal(1),
                }
            )

    def test_limit_이하면_아무것도_삭제하지_않는다(self, web_tables):
        self._seed(web_tables, "친구A", 5)

        web_store.trim_history("친구A", limit=50)

        remaining = web_tables["history"].scan()["Items"]
        assert len(remaining) == 5

    def test_초과분은_오래된_순으로_삭제된다(self, web_tables):
        # last_viewed_at 오름차순으로 index 0이 가장 오래됨. 52개 중 오래된 2개 삭제.
        self._seed(web_tables, "친구A", 52)

        web_store.trim_history("친구A", limit=50)

        remaining = web_tables["history"].scan()["Items"]
        assert len(remaining) == 50
        remaining_ids = {row["place_id"] for row in remaining}
        # 가장 오래된 place-000, place-001이 제거된다.
        assert "place-000" not in remaining_ids
        assert "place-001" not in remaining_ids
        assert "place-051" in remaining_ids

    def test_정리_실패는_예외를_전파하지_않는다(self):
        with patch.object(
            web_store, "_history_table", side_effect=RuntimeError("연결 실패")
        ), patch.object(web_store.logger, "warning") as mock_warning:
            web_store.trim_history("친구A")
        mock_warning.assert_called_once()


class TestGetHistory:
    def test_최신순으로_정렬해_반환한다(self, web_tables):
        web_tables["history"].put_item(
            Item={
                "identity": "친구A",
                "place_id": "old",
                "place_name": "오래된 곳",
                "address": "주소1",
                "last_viewed_at": "2026-07-01T10:00:00+09:00",
                "view_count": Decimal(1),
            }
        )
        web_tables["history"].put_item(
            Item={
                "identity": "친구A",
                "place_id": "new",
                "place_name": "최근 곳",
                "address": "주소2",
                "last_viewed_at": "2026-07-20T10:00:00+09:00",
                "view_count": Decimal(3),
            }
        )

        history = web_store.get_history("친구A")

        assert [row["place_id"] for row in history] == ["new", "old"]
        assert history[0]["view_count"] == Decimal(3)

    def test_이력이_없으면_빈_리스트다(self, web_tables):
        assert web_store.get_history("없는사용자") == []

    def test_조회_실패는_빈_리스트로_흡수한다(self):
        with patch.object(
            web_store, "_history_table", side_effect=RuntimeError("연결 실패")
        ):
            assert web_store.get_history("친구A") == []


class TestDeleteHistoryEntry:
    def test_지정한_항목만_삭제한다(self, web_tables):
        web_store.record_history("친구A", "111", "가", "주소")
        web_store.record_history("친구A", "222", "나", "주소")

        web_store.delete_history_entry("친구A", "111")

        remaining = web_tables["history"].scan()["Items"]
        remaining_ids = {row["place_id"] for row in remaining}
        assert remaining_ids == {"222"}

    def test_삭제_실패는_예외를_전파하지_않는다(self):
        with patch.object(
            web_store, "_history_table", side_effect=RuntimeError("연결 실패")
        ), patch.object(web_store.logger, "warning") as mock_warning:
            web_store.delete_history_entry("친구A", "111")
        mock_warning.assert_called_once()


# ---------------------------------------------------------------------------
# config.WEB_INVITE_CODES 파싱
# ---------------------------------------------------------------------------
class TestParseInviteCodes:
    def test_정상_json_객체를_파싱한다(self):
        parsed = config._parse_invite_codes('{"c1": "이름1", "c2": "이름2"}')
        assert parsed == {"c1": "이름1", "c2": "이름2"}

    def test_이미_dict면_그대로_정규화한다(self):
        parsed = config._parse_invite_codes({"c1": "이름1"})
        assert parsed == {"c1": "이름1"}

    def test_빈_값은_빈_dict다(self):
        assert config._parse_invite_codes("") == {}
        assert config._parse_invite_codes("{}") == {}
        assert config._parse_invite_codes(None) == {}

    def test_깨진_json은_빈_dict다(self):
        assert config._parse_invite_codes('{"c1": ') == {}

    def test_객체가_아닌_json은_빈_dict다(self):
        # 배열·문자열 등 dict가 아니면 빈 dict로 안전 처리한다.
        assert config._parse_invite_codes('["c1", "c2"]') == {}
        assert config._parse_invite_codes('"just-a-string"') == {}

    def test_conftest_주입값이_로드돼있다(self):
        # conftest가 주입한 초대코드가 config에 반영돼 있어야 한다.
        assert config.WEB_INVITE_CODES == {
            "invite-code-1": "친구A",
            "invite-code-2": "친구B",
        }
