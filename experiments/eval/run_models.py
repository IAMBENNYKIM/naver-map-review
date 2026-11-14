"""단계 2 — 고정 덤프에 두 모델을 각각 실행 (docs/quality-eval-plan.md).

네이버를 재호출하지 않는다. 같은 덤프·같은 프롬프트·같은 max_tokens로
`ANTHROPIC_MODEL` 상수만 바꿔 실행해 교란 변수를 제거한다.

모델별로 순차 실행하고(전역 상수 monkeypatch가 스레드 안전하지 않으므로
한 모델 구간 안에서만 병렬화), 구간 내에서는 스레드 풀로 동시 호출한다.

이미 결과가 있는 (모델, place_id)는 건너뛴다 — 중단 후 재실행 가능.

사용법:
    python experiments/eval/run_models.py --smoke   # 장소 2곳만
    python experiments/eval/run_models.py
"""

import argparse
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT / "src"))

import config  # noqa: E402
import review_analyst  # noqa: E402

_EVAL_DIR = Path(__file__).resolve().parent
_DUMP_DIR = _EVAL_DIR / "dumps"
# 비교 대상 — 하향 전(Sonnet 4.5) vs 현행(Haiku 4.5)
_MODELS = ["claude-sonnet-4-5", "claude-haiku-4-5"]
_MAX_WORKERS = 3


def _result_path(model: str) -> Path:
    return _EVAL_DIR / f"results_{model}.json"


def _load_results(model: str) -> dict:
    path = _result_path(model)
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {}


def _run_one(dump: dict) -> dict:
    """덤프 1건에 대해 analyze_reviews를 1회 호출하고 소요 시간을 잰다."""
    started = time.monotonic()
    summary_json = review_analyst.analyze_reviews(dump["detail"], dump["reviews"])
    elapsed = round(time.monotonic() - started, 2)
    return {
        "place_id": dump["place_id"],
        "place_name": dump["detail"]["name"],
        "elapsed_sec": elapsed,
        # analyze_reviews는 실패 시 None을 반환한다(비크리티컬 폴백) — 그대로 기록한다.
        "summary_json": summary_json,
        "ok": summary_json is not None,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--smoke", action="store_true", help="장소 2곳만 실행")
    args = parser.parse_args()

    dump_paths = sorted(_DUMP_DIR.glob("*.json"))
    if args.smoke:
        dump_paths = dump_paths[:2]
    dumps = [json.loads(p.read_text(encoding="utf-8")) for p in dump_paths]
    print(f"덤프 {len(dumps)}건 × 모델 {len(_MODELS)}종\n")

    for model in _MODELS:
        # 전역 상수 교체 — 이 구간 동안 모든 호출이 이 모델을 쓴다.
        config.ANTHROPIC_MODEL = model
        results = _load_results(model)
        pending = [d for d in dumps if d["place_id"] not in results]
        print(f"[{model}] 대기 {len(pending)}건 (기존 {len(results)}건 건너뜀)")
        if not pending:
            continue

        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=_MAX_WORKERS) as pool:
            for done, record in enumerate(pool.map(_run_one, pending), start=1):
                results[record["place_id"]] = record
                flag = "OK " if record["ok"] else "실패"
                print(f"  [{done}/{len(pending)}] {flag} {record['elapsed_sec']:5.1f}s  {record['place_name']}")

        _result_path(model).write_text(
            json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        ok_count = sum(1 for r in results.values() if r["ok"])
        mean_elapsed = sum(r["elapsed_sec"] for r in results.values()) / len(results)
        print(
            f"[{model}] 완료 — 성공 {ok_count}/{len(results)}, "
            f"평균 {mean_elapsed:.1f}s, 구간 소요 {time.monotonic() - started:.0f}s\n"
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
