"""naver_review_collector 단위 테스트 (httpx.MockTransport — 네트워크 완전 차단)."""

import json
import os
import re

import httpx
import pytest

import config
import naver_review_collector

PLACE_ID = "33099281"
FIXTURES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")


def load_fixture_text(filename: str) -> str:
    with open(os.path.join(FIXTURES_DIR, filename), encoding="utf-8") as file:
        return file.read()


@pytest.fixture(autouse=True)
def no_rate_limit_delay(monkeypatch):
    """테스트에서는 Rate Limit 대기를 생략한다."""
    monkeypatch.setattr(config, "RATE_LIMIT_DELAY", 0)


@pytest.fixture()
def install_transport(monkeypatch):
    """MockTransport를 collector에 주입하는 헬퍼를 반환한다."""

    def _install(handler):
        monkeypatch.setattr(
            naver_review_collector, "_transport", httpx.MockTransport(handler)
        )

    return _install


# ---------------------------------------------------------------------------
# resolve_place
# ---------------------------------------------------------------------------

class TestResolvePlace:
    def test_히스토리_중간_url의_pinId를_추출한다(self, install_transport):
        # pinId는 중간 리다이렉트 URL에만 있고 최종 URL에는 없다 (실측 체인 재현)
        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url.startswith("https://naver.me/"):
                return httpx.Response(
                    307,
                    headers={
                        "Location": (
                            "https://map.naver.com/p/entry/place"
                            f"?pinType=site&pinId={PLACE_ID}&c=15.00"
                        )
                    },
                )
            if url.startswith("https://map.naver.com/"):
                return httpx.Response(
                    302, headers={"Location": "https://m.map.naver.com/app-landing"}
                )
            return httpx.Response(200, text="app landing page")

        install_transport(handler)

        result = naver_review_collector.resolve_place("https://naver.me/GB3423bX")

        assert result == {"place_id": PLACE_ID}

    def test_최종_url의_pinId도_추출한다(self, install_transport):
        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url.startswith("https://naver.me/"):
                return httpx.Response(
                    302,
                    headers={
                        "Location": f"https://m.map.naver.com/?pinId={PLACE_ID}"
                    },
                )
            return httpx.Response(200, text="final")

        install_transport(handler)

        result = naver_review_collector.resolve_place("https://naver.me/xyz")

        assert result == {"place_id": PLACE_ID}

    def test_pinId가_없으면_ReviewCollectError(self, install_transport):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="no redirect, no pin")

        install_transport(handler)

        with pytest.raises(naver_review_collector.ReviewCollectError):
            naver_review_collector.resolve_place("https://naver.me/nopin")

    def test_429면_즉시_ReviewCollectError_재시도_없음(self, install_transport):
        call_counter = {"count": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            call_counter["count"] += 1
            return httpx.Response(429, text="rate limited")

        install_transport(handler)

        with pytest.raises(naver_review_collector.ReviewCollectError, match="429"):
            naver_review_collector.resolve_place("https://naver.me/blocked")

        assert call_counter["count"] == 1  # 재시도 금지 확인


# ---------------------------------------------------------------------------
# fetch_place_detail
# ---------------------------------------------------------------------------

def place_detail_handler(request: httpx.Request) -> httpx.Response:
    """/place/... → 302 → /restaurant/... → 200 픽스처 HTML (실측 체인 재현)."""
    path = request.url.path
    if path.startswith("/place/"):
        return httpx.Response(
            302,
            headers={
                "Location": f"https://m.place.naver.com/restaurant/{PLACE_ID}/review/visitor"
            },
        )
    if path.startswith("/restaurant/"):
        return httpx.Response(200, text=load_fixture_text("place_detail.html"))
    return httpx.Response(404, text="not found")


class TestFetchPlaceDetail:
    def test_apollo_state에서_장소_상세를_파싱한다(self, install_transport):
        install_transport(place_detail_handler)

        detail = naver_review_collector.fetch_place_detail(PLACE_ID)

        assert detail["place_id"] == PLACE_ID
        assert detail["name"] == "돈멜 본점"
        # roadAddress 우선
        assert detail["address"] == "경기 성남시 분당구 느티로63번길 6 1층 돈멜"
        assert detail["business_type"] == "restaurant"  # 최종 URL 첫 세그먼트
        assert detail["avg_rating"] == 4.7
        assert detail["total_reviews"] == 1256

    def test_menu_stats를_label_count로_추출한다(self, install_transport):
        install_transport(place_detail_handler)

        detail = naver_review_collector.fetch_place_detail(PLACE_ID)

        assert detail["menu_stats"] == [
            {"label": "고기", "count": 325},
            {"label": "근고기", "count": 86},
            {"label": "목살", "count": 84},
        ]

    def test_roadAddress_없으면_지번_주소로_폴백한다(self, install_transport):
        html = load_fixture_text("place_detail.html").replace(
            '"roadAddress":"경기 성남시 분당구 느티로63번길 6 1층 돈멜",', ""
        )

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.startswith("/place/"):
                return httpx.Response(
                    302,
                    headers={
                        "Location": f"https://m.place.naver.com/restaurant/{PLACE_ID}/review/visitor"
                    },
                )
            return httpx.Response(200, text=html)

        install_transport(handler)

        detail = naver_review_collector.fetch_place_detail(PLACE_ID)

        assert detail["address"] == "경기 성남시 분당구 정자동 66-16"

    def test_menus_없으면_빈_리스트다(self, install_transport):
        html = load_fixture_text("place_detail.html").replace(
            f'"VisitorReviewStatsResult:{PLACE_ID}"', '"VisitorReviewStatsResult:0"'
        )

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.startswith("/place/"):
                return httpx.Response(
                    302,
                    headers={
                        "Location": f"https://m.place.naver.com/restaurant/{PLACE_ID}/review/visitor"
                    },
                )
            return httpx.Response(200, text=html)

        install_transport(handler)

        detail = naver_review_collector.fetch_place_detail(PLACE_ID)

        assert detail["menu_stats"] == []

    def test_apollo_state가_없으면_ReviewCollectError(self, install_transport):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="<html><body>no apollo</body></html>")

        install_transport(handler)

        with pytest.raises(naver_review_collector.ReviewCollectError):
            naver_review_collector.fetch_place_detail(PLACE_ID)

    def test_429면_즉시_ReviewCollectError(self, install_transport):
        call_counter = {"count": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            call_counter["count"] += 1
            return httpx.Response(429, text="rate limited")

        install_transport(handler)

        with pytest.raises(naver_review_collector.ReviewCollectError, match="429"):
            naver_review_collector.fetch_place_detail(PLACE_ID)

        assert call_counter["count"] == 1


# ---------------------------------------------------------------------------
# fetch_reviews (리뷰 페이지 SSR HTML — findings.md §7)
# ---------------------------------------------------------------------------

# 픽스처는 실측 덤프(step8_m_sort_recent.html / step7g_place.html)의 Apollo state에서
# 리뷰 목록 키·리뷰 id·방문일·키워드만 남기고 본문은 합성 문자열, 작성자는 더미로 치환했다.
# 최신순 10 + 추천순 10, 중복 5 → 병합 15건 (실측 돈멜 본점과 동일).
RECENT_REVIEW_URL = (
    f"https://m.place.naver.com/restaurant/{PLACE_ID}/review/visitor?reviewSort=recent"
)
RECOMMENDED_REVIEW_URL = (
    f"https://m.place.naver.com/restaurant/{PLACE_ID}/review/visitor"
)
FIXTURE_NICKNAME = "테스트닉네임"


def build_review_page_html(item_ref_list, entry_map: dict) -> str:
    """최소 리뷰 페이지 HTML을 만든다 (실측 키 형태 모사 — includeContent=true)."""
    review_list_key = (
        'visitorReviews({"input":{"businessId":"' + PLACE_ID + '",'
        '"businessType":"restaurant","includeContent":true,"item":"0","size":10}})'
    )
    apollo_state = {
        "ROOT_QUERY": {
            "__typename": "Query",
            review_list_key: {"__typename": "VisitorReviewsResult", "items": item_ref_list},
        },
        **entry_map,
    }
    return (
        "<html><body><script>window.__APOLLO_STATE__ = "
        + json.dumps(apollo_state, ensure_ascii=False)
        + ";</script></body></html>"
    )


class TestFetchReviews:
    def review_page_handler(
        self,
        captured_requests: list,
        recent_html: str | None = None,
        recommended_html: str | None = None,
    ):
        recent_html = recent_html or load_fixture_text("review_page_recent.html")
        recommended_html = recommended_html or load_fixture_text(
            "review_page_recommended.html"
        )

        def handler(request: httpx.Request) -> httpx.Response:
            captured_requests.append(request)
            url = str(request.url)
            if url == RECENT_REVIEW_URL:
                return httpx.Response(200, text=recent_html)
            if url == RECOMMENDED_REVIEW_URL:
                return httpx.Response(200, text=recommended_html)
            return httpx.Response(404, text="not found")

        return handler

    def test_최신순_먼저_추천순_새_id만_병합한다(self, install_transport):
        captured: list = []
        install_transport(self.review_page_handler(captured))

        review_list = naver_review_collector.fetch_reviews(
            PLACE_ID, "restaurant", limit=20
        )

        # 최신순 10 + 추천순 10 − 중복 5 = 15
        assert len(review_list) == 15
        # 픽스처 본문 번호는 "최신순 → 추천순 새 id" 첫 등장 순서로 매겨져 있다
        for index, review in enumerate(review_list, start=1):
            assert review["text"].startswith(f"테스트 리뷰 본문 {index:02d}")
        # 사진 스트립(includeContent=false) 목록은 섞이지 않는다
        assert all("사진 스트립" not in review["text"] for review in review_list)

    def test_리뷰를_계약_dict로_매핑한다(self, install_transport):
        captured: list = []
        install_transport(self.review_page_handler(captured))

        review_list = naver_review_collector.fetch_reviews(PLACE_ID, "restaurant", 20)

        first_review = review_list[0]
        assert first_review["rating"] is None
        assert first_review["date"] == "2026-11-01T08:22:03.000Z"
        assert first_review["keywords"] == ["음식이 맛있어요", "직접 잘 구워줘요"]

    def test_최신순_추천순_순서로_두_번_GET한다(self, install_transport):
        captured: list = []
        install_transport(self.review_page_handler(captured))

        naver_review_collector.fetch_reviews(PLACE_ID, "restaurant", 20)

        assert [str(request.url) for request in captured] == [
            RECENT_REVIEW_URL,
            RECOMMENDED_REVIEW_URL,
        ]
        for request in captured:
            assert request.method == "GET"
            assert "Mobile" in request.headers["User-Agent"]  # 모바일 UA 필수

    def test_빈_본문_리뷰를_제외한다(self, install_transport):
        # 최신순 전용 리뷰(01)와 추천순 전용 리뷰(11)의 본문을 공백으로 바꾼다
        recent_html = re.sub(
            r'"body":"테스트 리뷰 본문 01[^"]*"',
            '"body":"   "',
            load_fixture_text("review_page_recent.html"),
        )
        recommended_html = re.sub(
            r'"body":"테스트 리뷰 본문 11[^"]*"',
            '"body":""',
            load_fixture_text("review_page_recommended.html"),
        )
        captured: list = []
        install_transport(
            self.review_page_handler(captured, recent_html, recommended_html)
        )

        review_list = naver_review_collector.fetch_reviews(PLACE_ID, "restaurant", 20)

        assert len(review_list) == 13
        assert all(review["text"].strip() for review in review_list)

    def test_본문_앞뒤_공백을_strip하고_같은_id는_한_번만_남긴다(self, install_transport):
        entry_map = {
            "VisitorReview:a1:true": {
                "id": "a1",
                "body": "  목살이 두툼해서 만족.\n",
                "votedKeywords": None,
                "representativeVisitDateTime": "2026-06-28T09:19:36.000Z",
            }
        }
        html = build_review_page_html([{"__ref": "VisitorReview:a1:true"}], entry_map)
        captured: list = []
        install_transport(self.review_page_handler(captured, html, html))

        review_list = naver_review_collector.fetch_reviews(PLACE_ID, "restaurant", 20)

        # votedKeywords null → 빈 리스트
        assert review_list == [
            {
                "text": "목살이 두툼해서 만족.",
                "rating": None,
                "date": "2026-06-28T09:19:36.000Z",
                "keywords": [],
            }
        ]

    def test_limit으로_절단한다(self, install_transport):
        captured: list = []
        install_transport(self.review_page_handler(captured))

        review_list = naver_review_collector.fetch_reviews(
            PLACE_ID, "restaurant", limit=3
        )

        assert len(review_list) == 3
        assert review_list[0]["text"].startswith("테스트 리뷰 본문 01")

    def test_기본_limit은_config_값이다(self, install_transport):
        captured: list = []
        install_transport(self.review_page_handler(captured))

        review_list = naver_review_collector.fetch_reviews(PLACE_ID, "restaurant")

        assert config.REVIEW_FETCH_LIMIT == 20
        assert len(review_list) == 15  # 병합 15건 < 20

    def test_리뷰_dict에_닉네임_등_식별_정보가_없다(self, install_transport):
        captured: list = []
        install_transport(self.review_page_handler(captured))

        review_list = naver_review_collector.fetch_reviews(PLACE_ID, "restaurant", 20)

        for review in review_list:
            assert set(review.keys()) == {"text", "rating", "date", "keywords"}
            assert FIXTURE_NICKNAME not in json.dumps(review, ensure_ascii=False)

    def test_리뷰가_0건인_정상_장소는_빈_리스트다(self, install_transport):
        empty_html = build_review_page_html([], {})
        captured: list = []
        install_transport(self.review_page_handler(captured, empty_html, empty_html))

        assert naver_review_collector.fetch_reviews(PLACE_ID, "restaurant", 20) == []

    def test_최신순_429면_즉시_ReviewCollectError_재시도_없음(self, install_transport):
        call_counter = {"count": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            call_counter["count"] += 1
            return httpx.Response(429, text="rate limited")

        install_transport(handler)

        with pytest.raises(naver_review_collector.ReviewCollectError, match="429"):
            naver_review_collector.fetch_reviews(PLACE_ID, "restaurant", 20)

        assert call_counter["count"] == 1  # 추천순 요청도 보내지 않는다

    def test_추천순_429면_즉시_ReviewCollectError(self, install_transport):
        captured: list = []
        recent_html = load_fixture_text("review_page_recent.html")

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            if str(request.url) == RECENT_REVIEW_URL:
                return httpx.Response(200, text=recent_html)
            return httpx.Response(429, text="rate limited")

        install_transport(handler)

        with pytest.raises(naver_review_collector.ReviewCollectError, match="429"):
            naver_review_collector.fetch_reviews(PLACE_ID, "restaurant", 20)

        assert len(captured) == 2

    def test_HTTP_오류면_ReviewCollectError(self, install_transport):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, text="internal error")

        install_transport(handler)

        with pytest.raises(naver_review_collector.ReviewCollectError, match="500"):
            naver_review_collector.fetch_reviews(PLACE_ID, "restaurant", 20)

    def test_apollo_state가_없으면_ReviewCollectError(self, install_transport):
        captured: list = []
        install_transport(
            self.review_page_handler(captured, "<html><body>captcha</body></html>")
        )

        with pytest.raises(naver_review_collector.ReviewCollectError):
            naver_review_collector.fetch_reviews(PLACE_ID, "restaurant", 20)

    def test_리뷰_목록_키가_없으면_ReviewCollectError(self, install_transport):
        # 본문 포함 목록(includeContent=true)이 사라지고 사진 스트립 키만 남은 구조 변경
        recommended_html = load_fixture_text("review_page_recommended.html").replace(
            '\\"includeContent\\":true', '\\"includeContent\\":false'
        )  # 픽스처의 Apollo 키는 JSON 문자열 안에 있어 따옴표가 이스케이프돼 있다
        captured: list = []
        install_transport(
            self.review_page_handler(captured, recommended_html=recommended_html)
        )

        with pytest.raises(
            naver_review_collector.ReviewCollectError, match="visitorReviews"
        ):
            naver_review_collector.fetch_reviews(PLACE_ID, "restaurant", 20)

    def test_리뷰_참조_엔트리가_없으면_ReviewCollectError(self, install_transport):
        html = build_review_page_html([{"__ref": "VisitorReview:missing:true"}], {})
        captured: list = []
        install_transport(self.review_page_handler(captured, html, html))

        with pytest.raises(naver_review_collector.ReviewCollectError):
            naver_review_collector.fetch_reviews(PLACE_ID, "restaurant", 20)

    def test_items가_배열이_아니면_ReviewCollectError(self, install_transport):
        html = build_review_page_html(None, {})
        captured: list = []
        install_transport(self.review_page_handler(captured, html, html))

        with pytest.raises(naver_review_collector.ReviewCollectError):
            naver_review_collector.fetch_reviews(PLACE_ID, "restaurant", 20)


# ---------------------------------------------------------------------------
# search_places (findings.md §6 instant-search)
# ---------------------------------------------------------------------------

# §6-2 실측 스키마 모사 — 루트 dict의 place[] 배열
_INSTANT_SEARCH_RESPONSE = {
    "meta": {},
    "place": [
        {
            "id": "33099281",
            "sid": "33099281",
            "title": "돈멜 본점",
            "ctg": "돼지고기구이",
            "roadAddress": "경기 성남시 분당구 느티로63번길 6",
            "jibunAddress": "경기 성남시 분당구 정자동 66-16",
            "review": {"count": "1258"},
            "x": "127.1",
            "y": "37.4",
        },
        {
            "id": "12345678",
            "title": "돈멜 서현 직영점",
            "ctg": "돼지고기구이",
            "roadAddress": "경기 성남시 분당구 서현로",
            "review": {"count": "640"},
        },
    ],
}


class TestSearchPlaces:
    def _handler(self, response_json):
        def handler(request: httpx.Request) -> httpx.Response:
            # instant-search 엔드포인트로만 요청되는지 확인 + Referer 헤더 존재 확인
            assert "map.naver.com/p/api/search/instant-search" in str(request.url)
            assert request.headers.get("Referer") == "https://map.naver.com/"
            # coords 파라미터가 반드시 포함돼야 한다 (생략 시 HTTP 500 — findings.md §6-1)
            assert request.url.params.get("coords") == "37.4979,127.0276"
            return httpx.Response(
                200, json=response_json, headers={"Content-Type": "application/json"}
            )

        return handler

    def test_coords_파라미터를_함께_보낸다(self, install_transport):
        captured: list = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return httpx.Response(200, json=_INSTANT_SEARCH_RESPONSE)

        install_transport(handler)

        naver_review_collector.search_places("강남 양식")

        assert captured[0].url.params.get("query") == "강남 양식"
        assert captured[0].url.params.get("coords") == "37.4979,127.0276"

    def test_HTTP_오류_메시지에_keyword가_없다(self, install_transport):
        # coords 생략 시 재현되던 HTTP 500 등 — 예외 메시지에 URL·keyword가 새면 안 된다.
        secret_keyword = "강남비밀검색어"

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, text="internal error")

        install_transport(handler)

        with pytest.raises(naver_review_collector.ReviewCollectError) as excinfo:
            naver_review_collector.search_places(secret_keyword)

        message = str(excinfo.value)
        assert "500" in message  # 상태코드는 남긴다
        assert secret_keyword not in message  # keyword는 새지 않는다
        assert "instant-search" not in message  # URL도 새지 않는다

    def test_place_배열을_계약_dict로_매핑한다(self, install_transport):
        install_transport(self._handler(_INSTANT_SEARCH_RESPONSE))

        place_list = naver_review_collector.search_places("강남 양식")

        assert len(place_list) == 2
        first = place_list[0]
        assert first == {
            "place_id": "33099281",
            "name": "돈멜 본점",
            "category": "돼지고기구이",
            "road_address": "경기 성남시 분당구 느티로63번길 6",
            "review_count": 1258,  # 문자열 "1258" → int
        }

    def test_place_키_부재면_빈_리스트다(self, install_transport):
        install_transport(self._handler({"meta": {}, "address": []}))

        assert naver_review_collector.search_places("없는곳") == []

    def test_place_null이면_빈_리스트다(self, install_transport):
        install_transport(self._handler({"place": None}))

        assert naver_review_collector.search_places("없는곳") == []

    def test_review_count가_비숫자면_None이다(self, install_transport):
        response = {
            "place": [
                {"id": "1", "title": "가게", "ctg": "카페", "roadAddress": "주소",
                 "review": {"count": "리뷰없음"}},
                {"id": "2", "title": "가게2", "ctg": "카페", "roadAddress": "주소2"},
            ]
        }
        install_transport(self._handler(response))

        place_list = naver_review_collector.search_places("카페")

        assert place_list[0]["review_count"] is None  # 비숫자 → None
        assert place_list[1]["review_count"] is None  # review 부재 → None

    def test_limit으로_절단한다(self, install_transport):
        install_transport(self._handler(_INSTANT_SEARCH_RESPONSE))

        place_list = naver_review_collector.search_places("강남 양식", limit=1)

        assert len(place_list) == 1

    def test_429면_즉시_ReviewCollectError(self, install_transport):
        call_counter = {"count": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            call_counter["count"] += 1
            return httpx.Response(429, text="rate limited")

        install_transport(handler)

        with pytest.raises(naver_review_collector.ReviewCollectError, match="429"):
            naver_review_collector.search_places("강남 양식")

        assert call_counter["count"] == 1  # 재시도 금지


# ---------------------------------------------------------------------------
# _respect_rate_limit — 간격 보장 방식 rate limit (하드 제약 13)
# ---------------------------------------------------------------------------
class TestRespectRateLimit:
    def test_첫_요청은_대기하지_않는다(self, monkeypatch):
        # _last_naver_request_monotonic이 None이면 sleep 없이 타임스탬프만 갱신한다.
        monkeypatch.setattr(config, "RATE_LIMIT_DELAY", 0.5)
        monkeypatch.setattr(
            naver_review_collector, "_last_naver_request_monotonic", None
        )
        monkeypatch.setattr(
            naver_review_collector.time, "monotonic", lambda: 100.0
        )
        sleeps: list = []
        monkeypatch.setattr(
            naver_review_collector.time, "sleep", lambda seconds: sleeps.append(seconds)
        )

        naver_review_collector._respect_rate_limit()

        assert sleeps == []
        # 첫 요청 후 타임스탬프가 갱신된다.
        assert naver_review_collector._last_naver_request_monotonic == 100.0

    def test_간격_미달이면_잔여분만_대기한다(self, monkeypatch):
        # 직전 요청 100.0, 현재 100.2 → 경과 0.2 → 잔여 0.3초만 sleep.
        monkeypatch.setattr(config, "RATE_LIMIT_DELAY", 0.5)
        monkeypatch.setattr(
            naver_review_collector, "_last_naver_request_monotonic", 100.0
        )
        times = iter([100.2, 100.5])  # now, 갱신용 monotonic
        monkeypatch.setattr(
            naver_review_collector.time, "monotonic", lambda: next(times)
        )
        sleeps: list = []
        monkeypatch.setattr(
            naver_review_collector.time, "sleep", lambda seconds: sleeps.append(seconds)
        )

        naver_review_collector._respect_rate_limit()

        assert len(sleeps) == 1
        assert abs(sleeps[0] - 0.3) < 1e-9

    def test_간격_초과면_대기하지_않는다(self, monkeypatch):
        # 직전 요청 100.0, 현재 101.0 → 경과 1.0 > 0.5 → sleep 없음.
        monkeypatch.setattr(config, "RATE_LIMIT_DELAY", 0.5)
        monkeypatch.setattr(
            naver_review_collector, "_last_naver_request_monotonic", 100.0
        )
        monkeypatch.setattr(
            naver_review_collector.time, "monotonic", lambda: 101.0
        )
        sleeps: list = []
        monkeypatch.setattr(
            naver_review_collector.time, "sleep", lambda seconds: sleeps.append(seconds)
        )

        naver_review_collector._respect_rate_limit()

        assert sleeps == []

    def test_연속_http_요청은_첫_요청_무sleep_이후_잔여_sleep한다(
        self, install_transport, monkeypatch
    ):
        # _http_get 경로를 통해 첫 요청은 sleep 0, 두 번째는 간격만큼 대기하는지 확인한다.
        monkeypatch.setattr(config, "RATE_LIMIT_DELAY", 0.5)
        monkeypatch.setattr(
            naver_review_collector, "_last_naver_request_monotonic", None
        )
        # monotonic: 첫 요청(now, 갱신) → 100.0, 100.0 / 두 번째(now, 갱신) → 100.1, 100.1
        times = iter([100.0, 100.0, 100.1, 100.1])
        monkeypatch.setattr(
            naver_review_collector.time, "monotonic", lambda: next(times)
        )
        sleeps: list = []
        monkeypatch.setattr(
            naver_review_collector.time, "sleep", lambda seconds: sleeps.append(seconds)
        )

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="ok")

        install_transport(handler)

        naver_review_collector._http_get("https://example.com/1", context="테스트")
        naver_review_collector._http_get("https://example.com/2", context="테스트")

        # 첫 요청: sleep 없음. 두 번째: 경과 0.1 → 잔여 0.4초 sleep.
        assert len(sleeps) == 1
        assert abs(sleeps[0] - 0.4) < 1e-9
