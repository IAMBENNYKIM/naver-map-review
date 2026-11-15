# 네이버 지도 리뷰 스크래핑 탐사 보고서 (실측 기반)

- 탐사일: 2026-07-04 / 대상: https://naver.me/GB3423bX → 돈멜 본점 (place_id `33099281`)
- 도구: Python + httpx 단독, 총 12회 요청. 원본 덤프: `experiments/dumps/` (gitignore)
- **최종 판정: httpx 단독 구현 가능. Playwright 불필요.** 전 구간 UTF-8 (CP949 함정 미발견), 로그인·JS·captcha 없음.

## 1. 확정된 요청 시퀀스 (프로덕션 조회당 총 3회)

### 단계 A — naver.me → place_id
`GET https://naver.me/{code}` (follow_redirects=True). 리다이렉트 체인의 URL 쿼리에서 추출:

```
307 naver.me/... → map.naver.com?...pinType=site&pinId=33099281...
302 → m.map.naver.com/?...pinId=33099281... → (최종 200은 앱 유도 페이지, 본문 무용)
```

**추출 규칙: 정규식 `[?&]pinId=(\d+)`** 를 리다이렉트 히스토리 URL들에 적용.

### 단계 B — 장소 상세 HTML (장소명·주소·통계·businessType)
`GET https://m.place.naver.com/restaurant/{place_id}/review/visitor` → 200, UTF-8.

- `/place/{id}/review/visitor` 로 요청하면 302로 `/restaurant/{id}/...` 도착 → **최종 URL 첫 세그먼트가 businessType** (restaurant/cafe 등, GraphQL input에 필요).
- HTML 내 `window.__APOLLO_STATE__` SSR JSON. **비탐욕 정규식으로는 추출 실패** — 문자열 이스케이프 고려한 중괄호 균형 매칭 필요 (`experiments/step3_parse_apollo.py`의 `extract_apollo()` 재사용).
- 리뷰 20건도 함께 포함되나 50건 수집은 단계 C 사용.

### 단계 C — GraphQL 리뷰 50건 (1회 호출)

> ⚠️ **2026-11-15 무효화**: 이 단계는 현재 httpx 단독으로 동작하지 않는다 (pcmap-api 429 / api.place 405 captcha). 네이버가 GraphQL에 WTM(ncaptcha 토큰) 검증을 도입함 — **§7 참조**. 단계 A·B는 여전히 유효(200).

`POST https://pcmap-api.place.naver.com/graphql` — 바디는 **JSON 배열(배치 형식)**:

```json
[{"operationName":"getVisitorReviews",
  "variables":{"input":{"businessId":"33099281","businessType":"restaurant","item":"0","size":50,"includeContent":true,"getUserStats":true,"includeReceiptPhotos":true,"isPhotoUsed":false}},
  "query":"query getVisitorReviews($input: VisitorReviewsInput) { visitorReviews(input: $input) { items { id reviewId rating author { id nickname } body visited created visitCount originType votedKeywords { name } representativeVisitDateTime } total } }"}]
```

- 실측: 200, 50건 전부 고유 id, total 895. input 원형은 Apollo `ROOT_QUERY."visitorReviews({...})"`의 실서비스 파라미터.
- **기본 정렬 = 최신순(방문일 내림차순).** 요청에 정렬 파라미터를 넣지 않고 `item:"0"`만 보내면 네이버 서버 기본 정렬을 받는데, 이것이 **최신순**이다. 근거: `dumps/step5_B_full_p1s50.json`의 `representativeVisitDateTime`가 50건 완전 내림차순 + 라이브 재확인(2026-07-07, `naver.me/G58TjgA7`). ⚠️ **네이버 리뷰 탭 UI 기본값은 "추천순"이라 서로 다르다** — 사용자에게 "우리가 읽는 순서"를 안내할 땐 UI에서 정렬을 '최신순'으로 바꿔야 같아진다고 설명해야 한다.
- 헤더: `Content-Type: application/json` + 모바일 Chrome UA. **Referer는 제거해도 정상 동작** (비용 없으니 유지 권장).

## 2. 응답 스키마 (근거: `dumps/step5_B_full_p1s50.json`)

루트 `[0].data.visitorReviews`:

| 항목 | 경로 | 실측 비고 |
|---|---|---|
| 총 리뷰 수 | `.total` | 895 |
| 본문 | `.items[].body` | 48/50 존재, **2건 빈 문자열 → 필터 필요** |
| 별점 | `.items[].rating` | **50/50 전부 null** — 개별 리뷰 별점 없음. 통계 avgRating(4.7)만 존재 |
| 방문일 | `.items[].representativeVisitDateTime` | ISO 형식 50/50 — 날짜는 이 필드 사용 (`visited`는 "6.2.화" 혼재) |
| 키워드 태그 | `.items[].votedKeywords[].name` | 50/50 ("음식이 맛있어요" 등) |

개별 리뷰에 방문 메뉴 태그 없음(`tags: null`). **메뉴 언급 통계는 장소 레벨** — HTML Apollo state의 `VisitorReviewStatsResult:{id}.analysis.menus[]{label,count}`.

HTML Apollo state (근거: `dumps/step3_apollo.json`, `dumps/step4_fields.txt`):
- 장소명 `PlaceDetailBase:{id}.name`, 도로명 `.roadAddress`, 지번 `.address`, 카테고리 `.category`
- 평균 별점 `.visitorReviewsScore`(4.7), 리뷰 총계 `.visitorReviewsTotal`(1256)
- 별점 분포 `VisitorReviewStatsResult:{id}.review.starDistribution[]`, 키워드 통계 `.analysis.votedKeyword.details[]`

## 3. 페이지네이션

- **`size=50` 1회 호출로 50건 확보 (실측 완료).** `page` 파라미터는 조용히 무시됨 (step5_A vs step5_D 완전 동일).
- 50건 초과는 커서 방식 추정이나 미확정 — 본 프로젝트(50건)에는 불필요.

## 4. 실패한 시도 (반복 금지)

1. **GraphQL 인트로스펙션(`__type`) → 즉시 429 + 지속 차단** (4.5분+ 쿨다운 미회복). **인트로스펙션 절대 금지.** 일반 쿼리는 0.6초 간격 4연속까지 무사.
2. `__APOLLO_STATE__` 비탐욕 정규식 추출 실패 → 중괄호 균형 매칭으로 해결.
3. `page` 파라미터 페이지네이션 — 에러 없이 무시됨. size 확대가 정답.
4. 개별 리뷰 `rating` 기대 — 전부 null. 별점은 통계 레벨에서만.
5. 429 중 재시도 2회 모두 429 — **차단 시 무재시도 즉시 중단**하고 에러 처리할 것.

## 5. 구현 가이드

- 조회당 요청 3회 (단축URL 1 + HTML 1 + GraphQL 1), 요청 간 `RATE_LIMIT_DELAY` 0.5초.
- 429 응답 시 재시도 금지, `ReviewCollectError`로 즉시 실패 처리.
- 캐시 정책은 프로젝트 결정(만료 없음 + /update)을 따른다.

실험 스크립트: `step1_redirect.py`(리다이렉트) / `step2_place_html.py`(HTML) / `step3_parse_apollo.py`(Apollo 추출 — 프로덕션 재사용 대상) / `step4_fields.py`(필드 덤프) / `step5_graphql.py`(GraphQL 검증) / `step6_pagination.py`(인트로스펙션 — **재실행 금지**).

## 6. 장소 텍스트 검색 (키워드 → place_id 후보 리스트)

- 탐사일: 2026-07-16 / 도구: Python + httpx 단독, 총 약 16회 요청, **429 0건**. 원본 덤프: `experiments/dumps/step7_*.json`.
- 목적: 웹 진입점의 "자연어 프롬프트 → 장소 후보 리스트 → 클릭 시 리뷰 분석" 흐름. §1~5의 "place_id → 리뷰"와 반대 방향(텍스트 → place_id).
- **판정: go — httpx 단독으로 텍스트 검색 → place_id 리스트 구현 가능.** 로그인·JS·captcha 없음, 전 구간 UTF-8.

### 6-1. 확정 엔드포인트

```
GET https://map.naver.com/p/api/search/instant-search?query={검색어}&coords={lat,lng}
```

- **필수 파라미터**: `query` (검색어) + `coords`("37.4979,127.0276" = lat,lng). ⚠️ **정정(2026-07-17)**: `coords`는 **사실상 필수** — 생략 시 쿼리·인코딩과 무관하게 **HTTP 500** (프로덕션 이식 중 로컬·Lambda 동일 재현). 2026-07-16 "선택 — 없어도 200" 기록은 **오판**이었다(당시 탐사 스크립트 `step7_place_search.py`가 항상 coords를 함께 보냈던 탓). coords 값은 근접도(`dist`)·정렬 기준일 뿐이라 지역명이 query에 포함되면 결과 자체엔 영향이 작으므로, 고정 좌표(강남역 근방)를 상수로 붙인다.
- **필수 헤더**: `Referer: https://map.naver.com/` — **없으면 403 Forbidden (nginx)** (근거: 실측, no-referer 요청이 403 text/html 548바이트 반환). §1~5의 pcmap-api GraphQL은 Referer 선택이었으나 **instant-search는 Referer 필수**로 정책이 다르다. `Accept-Language`도 유지.
- **User-Agent**: 데스크톱/모바일 **둘 다 200 허용** (근거: 데스크톱 UA로 `돈멜` 조회 시 200 + place 6건 + first id 33099281). m.place.naver.com(§1 데스크톱 UA 429 차단)과 정책이 다르다. 단 프로젝트 일관성상 `config.NAVER_REQUEST_HEADERS`(모바일 UA) 재사용 권장.
- 응답 최대 후보 수: place 섹션 6~10건 (autocomplete 성격 — 페이지네이션 없음). 후보 브라우징엔 충분.

### 6-2. 응답 스키마 (근거: `dumps/step7_instant_donmel.json`, `dumps/step7_instant_gangnam_yangsik.json`)

루트는 dict, 섹션 키: `meta, ac, bookingKeyword, place, address, bus, menu, menuForWeb, all`. 장소 후보는 `place[]` 배열.

| 항목 | JSON 경로 | 실측 비고 |
|---|---|---|
| place_id | `place[].id` (== `.sid`) | 문자열 숫자 "33099281". 프로덕션 조회 place_id와 동일 체계 |
| 장소명 | `place[].title` | 하이라이트 마크업 없이 순수 텍스트 (`<b>` 등 없음 — 실측) |
| 카테고리 | `place[].ctg` | "돼지고기구이", "양식", "스페인음식" 등 |
| 도로명 주소 | `place[].roadAddress` | 전체 도로명 |
| 지번 주소 | `place[].jibunAddress` | 전체 지번 |
| 축약 주소 | `place[].shortAddress[]` | 배열, 1건 |
| 리뷰 수 | `place[].review.count` | 문자열 "1258" (방문자+블로그 합산 추정, §2 `.total`과 정확히 일치하진 않음) |
| 좌표 | `place[].x`(경도), `place[].y`(위도) | 문자열 |
| 기타 | `.cid`(카테고리 코드), `.totalScore`(랭킹 점수), `.dist`(coords 거리), `.hasBooking`, `.type`("place") | — |

- **평점·대표 이미지 URL 없음** — instant-search 응답에 별점/썸네일 필드 부재(선택 요구사항이라 미충족 무방). 필요 시 각 place_id로 §1 단계 B(HTML Apollo `visitorReviewsScore`) 재사용 또는 대표 이미지는 별도 조회 필요.

### 6-3. 자연어 질의 소화 수준 (LLM 정규화 필요성 근거 데이터)

| 키워드 | 결과 | 상위 3건 |
|---|---|---|
| `강남 양식` (지역+업종) | **10건** | 치스타리에 강남역점 / 을지다락 강남역 / 트라가 강남역점 |
| `돈멜` (상호 직접) | **6건**, **place_id 33099281 포함 확인(교차검증 통과)** | 돈멜 본점(33099281) / 돈멜 서현 직영점 / 돈멜 미금 직영점 |
| `강남 데이트 양식집` (자연어) | **0건** (place=[], all=[], len=194) | — |

- **핵심**: instant-search는 autocomplete 성격이라 "지역+업종" 또는 "상호명"은 잘 소화하나, **"데이트" 같은 상황어가 섞인 자연어 다중개념 질의는 빈 결과**. → **LLM으로 자연어를 "지역+업종/상호" 형태로 정규화하는 전처리가 필수**. (`강남 데이트 양식집` → `강남 양식` 수준으로 축약해야 결과가 나옴.)

### 6-4. 실패한 시도 (반복 금지)

1. **allSearch 엔드포인트 `GET https://map.naver.com/p/api/search/allSearch?query=...&type=all`** — 정상 질의(`강남 양식`)에도 `result.place: null` + `result.metaInfo.pageId: "ncaptcha-all-search-no-result"` + `ncaptcha`(`confirmRules: "CE_EMPTY_TOKEN"`) 반환. 별도 captcha/토큰을 요구해 **httpx 단독 불가**. captcha 유발 방지 위해 더 밀지 않음 (근거: `dumps/step7_allsearch_gangnam.json`, `dumps/step7_allsearch_nl.json`). → **instant-search로 충분하므로 allSearch 불필요.**
2. **Referer 생략** → 403 Forbidden. instant-search엔 Referer 필수.
3. 자연어 다중개념 질의 → 빈 결과 (위 6-3). 엔드포인트 문제 아님, 질의 형태 문제 → LLM 정규화로 해결.
4. **`coords` 생략 → HTTP 500** (2026-07-17 실측, 로컬·Lambda 동일). 6-1 정정 참조 — 반드시 coords를 함께 보낸다.

### 6-5. rate limit 실측

- Referer 포함 0.5초 간격 **4연속 호출 전부 200** (429 0건). instant-search도 §4의 pcmap-api와 동일하게 0.5초 간격이면 안전.
- 미탐사(불필요): allSearch 토큰 획득 경로, 후보 6~10건 초과 페이지네이션, 평점/이미지 보강 엔드포인트.

실험 스크립트: `step7_place_search.py`(확정 산출물 — 3종 키워드 후보 리스트 출력 + 돈멜 교차검증) / `step7_probe.py`(엔드포인트·헤더 대조 탐사 도구).

## 7. GraphQL 리뷰 429 원인 탐사 (2026-11-15)

- 탐사일: 2026-11-15 / 대상: place_id `33099281` (restaurant) / 도구: httpx 단독. 스크립트 `experiments/step7_graphql_429_probe.py`.
- 요청 수: HTML GET 1 + JS 번들 GET 2 + **GraphQL POST 1회** (429 0회, **405 captcha 1회 → 규칙에 따라 즉시 중단**). 요청 간 1.2초 간격.
- **판정: httpx 단독으로 GraphQL 리뷰 수집 불가 (현재).** 원인은 헤더 누락이 아니라 **네이버 WTM(Web Traffic Management) + ncaptcha 봇 검증 도입**. 유효 토큰은 브라우저에서 네이버 ncaptcha JS를 실행해야 발급되므로 이를 우회·위조하는 것은 금지 범위(captcha 우회)다.

### 7-1. 증상
- 프로덕션 WebWorker(2026-11-15 01:39Z) 및 로컬(다른 IP) 모두 §1 단계 C 원형 요청에 **429**. 단계 A(naver.me)·B(m.place HTML)는 **200 정상** — IP 차단 아님 (Advisor 실측).

### 7-2. 현행 프런트 요청 형태 (근거: 번들 정적 분석, 네트워크 추가 호출 없음)
근거 덤프: `dumps/step7g_place.html`, `dumps/step7g_bundle_deploy.all.aca8affe6f38a184e0f4.js`

| 항목 | 값 | 근거 위치 |
|---|---|---|
| 엔드포인트 | `${config.api.origin}${graphqlPathPrefix}/graphql` = **`https://api.place.naver.com/graphql`** (m.place 기준, prefix "") | HTML `"api":{"origin":"https://api.place.naver.com"}`, 번들 `const P=(L="")=>\`${E.default.api.origin}${L}/graphql\`` |
| 바디 | Apollo BatchHttpLink (`batchInterval:10, batchMax:50`) → **배열 배치 형식 유지** | 번들 module 570954 |
| credentials | `include` (쿠키 동봉) | 동일 |
| `X-WTM-GraphQL` | base64url(무패딩)(`JSON.stringify({arg:businessId, type:businessType, source:"place"})`) — 33099281이면 `eyJhcmciOiIzMzA5OTI4MSIsInR5cGUiOiJyZXN0YXVyYW50Iiwic291cmNlIjoicGxhY2UifQ`. 비밀값 아님(평문 메타데이터) | module 605556 + 923878 |
| `X-Wtm-NCaptcha-Token` | `window.ncaptcha.f(cb)`가 발급하는 토큰 (ncpt.naver.com JS 실행 필요). 실패 시 프런트는 `NCAPTCHA_FALLBACK_NO_OBJECT`/`NCAPTCHA_FALLBACK_NO_TOKEN` 문자열을 보냄 | module 210896, 909382. 루트 앱이 `applyWtm:!0`로 모든 쿼리에 적용 |
| 응답 상태 의미 | **429 = "WTM error"**(응답 헤더 `X-USER-IP` 읽어 차단 화면), **405 = "WTM captcha"** | module 772265 |

- HTML에 `<div id="wtm-captcha-root">`, ncaptcha sitekey(`nmap`/`pcmap`/`mobile`) 설정 존재. (ncaptcha 설정 자체는 2026-07 덤프 `step2_cand*.html`에도 있었음 → 도입 시점은 그 이후 서버측 강제화로 추정, 미확정.)

### 7-3. 시도한 변형별 결과

| # | 엔드포인트 | 헤더 (프로덕션 대비 추가/변경) | 결과 | 덤프 |
|---|---|---|---|---|
| (Advisor) | pcmap-api | 프로덕션 그대로 | **429** | 프로덕션 로그 |
| 1 | `api.place.naver.com/graphql` | `X-WTM-GraphQL` + `Origin: https://m.place.naver.com` + `Referer: https://m.place.naver.com/restaurant/33099281/review/visitor` (UA Chrome/124 유지, NCaptcha 토큰 없음) | **405** `text/html` captcha 페이지(`ncpt.naver.com/v1/wcpt/m/challenge/wtm_captcha_v2.js`) + `Set-Cookie: X-Wtm-Cpt-Tk=...; domain=.place.naver.com; Max-Age=300` | `dumps/step7g_graphql_01_api_wtm_origin.json` |

- captcha 응답 수신 → 차단 신호 규칙에 따라 **이후 변형(api_only, pcmap_wtm, api_wtm, UA 갱신, 쿼리 축소) 미실행**. 가설 3(UA)·4(쿼리 필드)는 미검증이나, 서버가 요구하는 것이 captcha 토큰임이 번들·응답으로 확인되어 원인 후보에서 우선순위가 낮다.

### 7-4. 가설 판정
1. 추가 헤더 요구 — **부분 확정**: `X-WTM-GraphQL`은 프런트가 보내지만, 이것만으로는 부족하고 **`X-Wtm-NCaptcha-Token`(ncaptcha 발급 토큰)이 실질 관문**. 토큰 미보유 시 405 captcha.
2. 엔드포인트 변경 — **확정(부분)**: m.place 프런트는 `api.place.naver.com/graphql` 사용. 단 엔드포인트만 바꿔도 WTM 관문은 동일하게 적용될 것으로 판단(405 수신).
3. UA(Chrome/124) 차단 — 미검증. 단계 B HTML은 같은 UA로 200이므로 UA 단독 원인 가능성 낮음.
4. 쿼리 필드 변경 — 미검증. SSR Apollo 키에 보이는 실서비스 input은 확장됨: `bookingBusinessId`, `cidList`, `getReactions`, `getTrailer` 추가(아래 7-5). 429/405는 GraphQL 검증 이전 단계(nfront)에서 나오므로 원인 아님으로 판단.

### 7-5. 대안 경로 — 단계 B HTML SSR (추가 요청 없이 덤프 분석)
근거: `dumps/step7g_place.html` (`GET https://m.place.naver.com/restaurant/33099281/review/visitor` → 200, 2026-11-15)
- `ROOT_QUERY."visitorReviews({"input":{"bookingBusinessId":"289017","businessId":"33099281","businessType":"restaurant","cidList":[...],"getReactions":true,"getTrailer":true,"getUserStats":true,"includeContent":true,"includeReceiptPhotos":true,"isPhotoUsed":false,"item":"0","size":10}})"` → **items 10건, 본문 10/10 존재**, total 905. 정렬은 **추천순**(방문일 비단조: 10-07, 07-25, 07-10, 08-15 …), `showRecommendationSort: true`.
- 동일 키의 `includeContent:false` 버전 10건은 본문 없음(무용).
- `VisitorReview:*` 필드: `body`, `representativeVisitDateTime`, `votedKeywords[].name`, `cursor`(커서 페이지네이션 존재 시사) 등. 기존 파서(`PlaceDetailBase`, `VisitorReviewStatsResult.analysis.menus`) 그대로 유효 (name 돈멜 본점 / 4.7 / 1267 확인).
- **한계**: 10건·추천순 고정. 50건·최신순 요구(제약 14)와 불일치 → 제품 결정 필요.

### 7-6. 실패·중단 기록 (반복 금지)
1. **api.place GraphQL에 WTM 토큰 없이 요청 → 405 captcha.** 같은 형태로 재시도하지 말 것 (captcha 쿠키 `X-Wtm-Cpt-Tk` 발급 = 감시 대상 진입).
2. `NCAPTCHA_FALLBACK_*` 문자열을 토큰으로 위조 전송하는 시도는 **captcha 우회에 해당 — 금지 (미시도)**.
3. 대용량 번들에 `grep -o '.\{0,N\}패턴.\{0,M\}'` 사용 시 120초 타임아웃 → 파이썬 `str.find` 슬라이스로 문맥 추출.

### 7-7. 후속: WTM 미경유 정상 경로 탐사 (2026-11-15, `experiments/step8_ssr_review_paths.py`)

요청: HTML/번들 GET 4회 (번들 1 + HTML 3), 요청 간 1.3초+, 429·405 0회. 나머지 분석은 기존 덤프 오프라인.

**URL 파라미터 근거**: 리뷰 탭 번들(`dumps/step7g_bundle_place.detailReviewTab...js`, module 59482)이 URL 쿼리 파서(`deploy.all` module 67556 → `location.search` 파싱)에서 `reviewSort`, `reviewItem`, `selectedBlogGdid`를 읽음. HTML의 정렬 버튼은 `href="#"` + nlog `plc_rrv.sortbest`/`plc_rrv.sortrecent`.

| # | URL (GET, Referer `https://map.naver.com/`) | UA | 상태 | SSR `visitorReviews` input | 본문 있는 리뷰 | 정렬 | 덤프 |
|---|---|---|---|---|---|---|---|
| 기준 | `m.place.naver.com/restaurant/33099281/review/visitor` | 모바일 | 200 | `size:10`, sort 없음 | 10 | 추천순 (방문일 비단조) | `dumps/step7g_place.html` |
| 1 | 위 + `?reviewSort=recent` | 모바일 | 200 | `size:10, sort:"recent"` | 10 | **최신순** (방문일 11-01 → 07-25 완전 내림차순) | `dumps/step8_m_sort_recent.html` |
| 2 | 위 + `?reviewSort=recent&size=50&display=50` | 모바일 | 200 | `size:10, sort:"recent"` (**size·display 무시**) | 10 | 최신순 (1과 동일) | `dumps/step8_m_sort_size50.html` |
| 3 | `pcmap.place.naver.com/restaurant/33099281/review/visitor?reviewSort=recent` | 데스크톱 | 200 | `size:10, sort:"recent"` | 10 | 최신순 (1과 동일 10건) | `dumps/step8_pc_sort_recent.html` |

- **확정**: SSR HTML은 `reviewSort=recent`로 **최신순 전환 가능**. 하지만 **size는 서버 고정 10건**이다(URL로 바꿀 수 없음, 모바일·PC 동일). 함께 실린 `includeContent:false` 쿼리 10건은 본문이 없어 쓸 데가 없다.
- PC HTML: `"api":{"origin":"https://pcmap-api.place.naver.com"}` + `wtm-captcha-root`·ncaptcha 존재 → PC 클라이언트도 WTM이 적용된 pcmap-api GraphQL을 쓴다고 판단(PC 번들 미취득, 정황 근거). 데스크톱 UA로도 pcmap HTML은 200.
- **GraphQL이 아닌 리뷰 목록 엔드포인트**: 취득한 번들 3종(deploy.all, detailReviewTab, restaurantDetail)과 HTML에서 리뷰 REST/JSON URL을 찾지 못함. 리뷰 데이터는 Apollo GraphQL(WTM 적용)만으로 로드된다. 단, 미취득 번호 청크(place.NNNN.bundle)는 검사하지 않았다.
- 각 리뷰에 `cursor` 필드가 있음(커서 페이지네이션). SSR 페이지에 커서·페이지를 넘기는 URL 파라미터는 확인하지 못함(미시도).
- **판정**: WTM 없이 정상 경로로 받을 수 있는 건 **최신순 10건**(`?reviewSort=recent`)이 상한. 추천순 10건과 합치면 중복 제외 **15건**(실측: 리뷰 ID 5건 중복, 모바일·PC 최신순 10건은 동일). 50건은 불가.
- **원형 GraphQL 재확인 (1회)**: 2026-11-15T11:24:04 (직전 GraphQL 10:51:57에서 32분 경과), §1 단계 C 원형 그대로 pcmap-api에 `size:50` → **429 `text/html`(네이버 플레이스 차단 페이지) + `X-USER-IP` 헤더**. 프런트 module 772265가 "WTM error"로 처리하는 응답 형태와 일치 → 일시 차단이 아니라 **WTM 정책이 계속 적용 중**. 근거: `dumps/step8_graphql_baseline.json` (X-USER-IP 값은 덤프에서 제외).
