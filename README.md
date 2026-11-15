# 네이버 지도 기반 식당 리뷰 분석 봇

네이버 지도 링크나 자연어 검색어를 보내면, 실제 방문자 리뷰를 수집·분석해 **장단점 요약, 메뉴별 추천도, 후보 식당 간 추천 순위**를 돌려주는 서버리스 서비스입니다. Telegram 봇과 웹, 두 가지 진입점으로 운영합니다.

| 항목 | 내용 |
|---|---|
| 구분 | 개인 프로젝트 (1인 기획·구현·배포·운영) |
| 기간 | 2026-06 기획 → 2026-07 구현·배포 → 이후 운영하며 개선 |
| 개발 | 김병욱 ([IAMBENNYKIM](https://github.com/IAMBENNYKIM)) |
| 웹 | [benny-naver-review.vercel.app](https://benny-naver-review.vercel.app) (초대코드제) |

## 주요 기능

| 기능 | 설명 |
|---|---|
| 링크 분석 | 네이버 지도 공유 링크(naver.me) → 최신순·추천순 리뷰 최대 20건 수집 → 총평·장점·단점·메뉴별 추천도·주의사항 |
| 자연어 검색 | 문장으로 찾고 싶은 식당을 설명 → 검색어로 변환 → 네이버 실제 검색 결과 후보 → 상위 5곳 일괄 분석 |
| 추천 순위 | 분석이 끝난 후보 2~5곳의 요약을 비교해 순위와 근거 제시 |
| 다중 링크 | 공유 텍스트에 섞인 링크 최대 5개를 순차 분석 |
| 보관함 | 사용자별 조회 식당 이력(최신 50건)과 보관함 내 검색 |
| 관리자 통계 | 사용자별 일별 요청·LLM 호출·검색 횟수 |

## 아키텍처

```
Telegram 사용자 ─▶ [Telegram 스택]  Webhook Lambda ─(비동기)─▶ Worker Lambda ─┐
웹 브라우저 ─▶ Vercel(Next.js) ─▶ [웹 스택]  Web API Lambda ─(비동기)─▶ Web Worker Lambda ─┤
                                                                               ▼
                                     네이버 지도(리뷰 수집·검색) · Claude API(요약·검색어 변환·순위) · DynamoDB(캐시)
```

- 요청을 받는 함수는 즉시 응답하고, 10~30초 걸리는 수집·요약은 별도 함수가 비동기로 처리합니다 (Telegram 3초·API Gateway 30초 제한 회피). 웹은 작업 생성 후 결과를 폴링합니다.
- 웹은 봇과 **별도 AWS 스택**으로 배포해 서로 영향을 주지 않으며, 봇의 분석 캐시는 읽기 전용으로만 공유합니다.

## 핵심 설계

**존재하지 않는 식당 추천의 구조적 차단** — LLM은 자연어를 검색어로 바꾸는 일만 하고, 후보 식당은 네이버 실제 검색 결과에서만 나옵니다. 요약은 실제 수집한 리뷰만 입력으로 쓰며, 추천 순위에서도 식당명은 LLM이 아니라 서버가 붙이고 순위 목록이 입력 후보와 정확히 일치하지 않으면 폐기합니다.

**비용·차단 방어**

| 위협 | 방어 |
|---|---|
| 네이버 차단(429) | 모바일 UA, 요청 간 0.5초 간격, 429 시 재시도 없이 즉시 중단, 일괄 분석은 한 곳씩 순차 실행 |
| LLM 비용 폭주 | 분석 결과 캐시, 사용자별 1일 신규 분석 100회 상한, AWS 월 예산 알림, API Gateway 스로틀 |
| SSRF | 서버에서 `naver.me`·`naver.com` HTTPS 주소만 허용 |
| 개인정보 | 리뷰어 닉네임 등 식별 정보는 수집하지 않음, 로그에 리뷰 본문 미기록 |

**응답 지연 단축 (실측, 2026-07-17)** — 캐시에 없는 식당의 분석 시간 26.9초 → 11.0초(59% 단축). 단계별 소요 시간 계측으로 병목을 찾아 분석 모델 경량화(Claude Sonnet 4.5 → Haiku 4.5), 캐시 히트 즉시 응답, 5분 간격 워밍으로 콜드스타트(14.6초) 회피를 적용했습니다. 모델 경량화의 품질 비열등성은 40곳 블라인드 평가로 검증 중입니다 ([평가 계획](docs/quality-eval-plan.md)).

## 기술 스택

- **백엔드**: Python 3.12, AWS Lambda · API Gateway · DynamoDB · Secrets Manager · EventBridge (AWS SAM), httpx
- **프론트엔드**: Next.js 15 (App Router), TypeScript, Tailwind CSS, shadcn/ui — Vercel 배포
- **AI**: Claude API (리뷰 요약, 검색어 변환, 후보 비교)
- **테스트**: pytest + moto, 단위 테스트 283개 (외부 API 전부 mock)

## 개발 방식

Claude Code를 활용해 설계·검증은 직접 맡고 구현은 서브에이전트에 위임했습니다. 위임 결과는 diff와 테스트로 확인한 뒤에만 커밋했습니다.

- [`CLAUDE.md`](CLAUDE.md): 하드 제약 20개와 함정 등록부(한 번 겪은 배포·운영 사고 11건과 처방)
- `.claude/agents/`: 구현 담당(worker-dev), 네이버 API 탐사 담당(worker-scraper)
- `.claude/skills/`: 위임(`/delegate`), 커밋 전 검증(`/verify`), 스택별 배포(`/deploy-telegram`, `/deploy-web`)

## 문서

| 문서 | 내용 |
|---|---|
| [REQUIREMENTS.md](REQUIREMENTS.md) · [PRD.md](PRD.md) | 요구사항, 기능 명세·JSON 계약 |
| [ARCHITECTURE.md](ARCHITECTURE.md) | 코드 구조·인프라·테이블 스키마 |
| [ROADMAP.md](ROADMAP.md) | 진행 상태 |
| [docs/web-design.md](docs/web-design.md) | 웹 설계 결정과 근거 |
| [experiments/findings.md](experiments/findings.md) | 네이버 스크래핑 실측 결과 |

## 로컬 실행 (PowerShell)

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements-dev.txt
pytest tests/                 # 단위 테스트 (네트워크 불필요)
```

시크릿은 `.env.example`을 참고해 `.env`에 넣습니다. 배포 절차는 [docs/setup-guide.md](docs/setup-guide.md)에 있습니다.
