"""단계 5 — 블라인드 채점 집계·판정 (docs/quality-eval-plan.md).

`blind_sheet.md`에 기입된 채점을 파싱하고 `blind_key.json`으로 A/B ↔ 모델을 복원해
계획서 0절의 판정 기준을 순서대로 적용한다.

  하드 게이트: 스키마 유효 → 메뉴명 실재성 → 사실 왜곡(Haiku ≤ Sonnet)
  선호도     : Haiku 열세율의 95% 상한 ≤ 마진(20%) 이고, Sonnet이 유의 우세가 아닐 것

판정은 3분류다 — 비열등 / 결론 유보 / 열등. "비열등을 입증하지 못함"은
"열등을 입증함"이 아니므로 구분해서 보고한다.

산출:
    experiments/eval/verdict.md   판정 결과

사용법:
    python experiments/eval/aggregate.py
"""

import json
import re
import sys
from math import comb
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import score_auto  # noqa: E402  (자동 채점 로직 재사용 — 하드 게이트 1·2)

_EVAL_DIR = Path(__file__).resolve().parent
_DUMP_DIR = _EVAL_DIR / "dumps"
_MODELS = score_auto._MODELS
_BASELINE, _CANDIDATE = _MODELS[0], _MODELS[1]  # Sonnet(기준) vs Haiku(후보)
# 비열등성 마진 — 후보(Haiku)가 **명확히 뒤진** 비율의 95% 신뢰구간 상한이
# 이 값을 넘지 않아야 비열등으로 본다.
#
# 초기 설계는 "Sonnet 우세 건수 ≤ 채점수의 10%"였으나 이는 잘못된 기준이었다:
# 40곳이면 두 모델의 품질이 같아도 통상 변동만으로 한쪽이 10건 안팎을 이기므로
# 어떤 결과도 통과할 수 없다(실측 검증에서 Haiku가 14:10으로 앞섰는데도 불합격).
# 그래서 '건수 상한'이 아니라 '열세 비율의 신뢰구간 상한'으로 바꿨다.
_INFERIORITY_MARGIN = 0.20
# 판정을 내리기 위한 최소 채점 건수. 이보다 적으면 **판정 자체를 보류**한다.
# (채점 0건일 때 부호검정 p=1.0으로 '통과'가 나오던 결함 방어 — 검증하지 않은 것을
#  합격으로 읽으면 이 평가 전체가 무의미해진다.)
_MIN_SCORED = 20

_HEADING_PATTERN = re.compile(r"^##\s+(\d+)\.\s+(.*)$")
_FIELD_PATTERNS = {
    "distortion": re.compile(r"사실\s*왜곡\s*:\s*([^/\n]+)"),
    "omission": re.compile(r"핵심\s*누락\s*:\s*([^/\n]+)"),
    "preference": re.compile(r"종합\s*선호\s*:\s*([^/\n]+)"),
}
# 채점 표기 흔들림 흡수 — 미기입(____)은 None으로 본다.
_SIDE_ALIASES = {
    "a만": "A", "a 만": "A", "a": "A",
    "b만": "B", "b 만": "B", "b": "B",
    "둘다": "BOTH", "둘 다": "BOTH", "양쪽": "BOTH",
    "없음": "NONE", "없다": "NONE", "무": "NONE",
}
_PREF_ALIASES = {
    "a": "A", "b": "B",
    "동등": "TIE", "동일": "TIE", "무승부": "TIE", "비김": "TIE", "=": "TIE",
}


def _clean(value: str):
    text = value.strip().strip("_").strip()
    return text if text else None


def _parse_blind_sheet(path: Path) -> list:
    """채점지에서 (순번, 장소명, 채점 dict) 목록을 뽑는다."""
    entries = []
    current = None
    for line in path.read_text(encoding="utf-8").split("\n"):
        heading = _HEADING_PATTERN.match(line)
        if heading:
            current = {"index": int(heading.group(1)), "name": heading.group(2).strip()}
            continue
        if "채점" not in line or current is None:
            continue
        record = dict(current)
        for field, pattern in _FIELD_PATTERNS.items():
            found = pattern.search(line)
            record[field] = _clean(found.group(1)) if found else None
        entries.append(record)
        current = None
    return entries


def _resolve(raw, aliases):
    """채점 표기를 정규화한다. 미기입·미지 표기는 None."""
    if raw is None:
        return None
    return aliases.get(raw.strip().lower())


def _binomial_two_sided(successes: int, trials: int) -> float:
    """p=0.5 이항 정확검정(양측). 관측 확률 이하인 모든 결과의 확률 합."""
    if trials == 0:
        return 1.0
    probabilities = [comb(trials, i) * 0.5 ** trials for i in range(trials + 1)]
    observed = probabilities[successes]
    return min(1.0, sum(p for p in probabilities if p <= observed + 1e-12))


def _wilson_interval(successes: int, trials: int, z: float = 1.96):
    """이항 비율의 Wilson 95% 신뢰구간."""
    if trials == 0:
        return (0.0, 1.0)
    phat = successes / trials
    denominator = 1 + z * z / trials
    center = (phat + z * z / (2 * trials)) / denominator
    margin = z * ((phat * (1 - phat) / trials + z * z / (4 * trials * trials)) ** 0.5) / denominator
    return (max(0.0, center - margin), min(1.0, center + margin))


def _load_auto_gates(place_ids, dumps, results):
    """하드 게이트 1·2 — 스키마 유효성·메뉴명 실재성을 모델별로 집계한다."""
    gates = {}
    for model in _MODELS:
        schema_ok = 0
        menu_missing = 0
        flagged = []
        for place_id in place_ids:
            summary = score_auto._parse(results[model][place_id]["summary_json"])
            score = score_auto._score_one(summary, dumps[place_id])
            schema_ok += 1 if score["schema_ok"] else 0
            menu_missing += score["menu_missing"]
            for name in score["menu_flagged"]:
                flagged.append((dumps[place_id]["detail"]["name"], name))
        gates[model] = {
            "schema_ok": schema_ok,
            "total": len(place_ids),
            "menu_missing": menu_missing,
            "menu_flagged": flagged,
        }
    return gates


def main() -> int:
    key = json.loads((_EVAL_DIR / "blind_key.json").read_text(encoding="utf-8"))
    key_items = list(key.items())  # 삽입 순서 = 채점지 순번

    dumps = {}
    for path in sorted(_DUMP_DIR.glob("*.json")):
        dump = json.loads(path.read_text(encoding="utf-8"))
        dumps[dump["place_id"]] = dump
    results = {
        model: json.loads((_EVAL_DIR / ("results_" + model + ".json")).read_text(encoding="utf-8"))
        for model in _MODELS
    }

    entries = _parse_blind_sheet(_EVAL_DIR / "blind_sheet.md")
    distortion = {model: 0 for model in _MODELS}
    omission = {model: 0 for model in _MODELS}
    preference = {model: 0 for model in _MODELS}
    ties = 0
    scored, unscored, mismatches = [], [], []

    for entry in entries:
        position = entry["index"] - 1
        if position < 0 or position >= len(key_items):
            mismatches.append("{i}번 항목이 대응표 범위를 벗어남".format(i=entry["index"]))
            continue
        place_id, mapping = key_items[position]
        if mapping.get("name") and mapping["name"] != entry["name"]:
            mismatches.append(
                "{i}번 장소명 불일치: 채점지 '{s}' vs 대응표 '{k}'".format(
                    i=entry["index"], s=entry["name"], k=mapping["name"])
            )
            continue

        side_to_model = {"A": mapping["A"], "B": mapping["B"]}
        pref = _resolve(entry.get("preference"), _PREF_ALIASES)
        dist = _resolve(entry.get("distortion"), _SIDE_ALIASES)
        omit = _resolve(entry.get("omission"), _SIDE_ALIASES)

        if pref is None and dist is None and omit is None:
            unscored.append(entry["name"])
            continue
        scored.append(entry["name"])

        for value, counter in ((dist, distortion), (omit, omission)):
            if value in ("A", "B"):
                counter[side_to_model[value]] += 1
            elif value == "BOTH":
                for model in _MODELS:
                    counter[model] += 1

        if pref == "TIE":
            ties += 1
        elif pref in ("A", "B"):
            preference[side_to_model[pref]] += 1

    place_ids = [pid for pid in dumps if all(pid in results[m] for m in _MODELS)]
    gates = _load_auto_gates(place_ids, dumps, results)

    # ---- 판정 ----
    gate_schema = all(gates[m]["schema_ok"] == gates[m]["total"] for m in _MODELS)
    gate_menu = gates[_CANDIDATE]["menu_missing"] <= gates[_BASELINE]["menu_missing"]
    gate_distortion = distortion[_CANDIDATE] <= distortion[_BASELINE]

    decisive = preference[_BASELINE] + preference[_CANDIDATE]
    p_value = _binomial_two_sided(preference[_CANDIDATE], decisive)
    scored_n = len(scored)
    # 비열등성 주 기준 — '후보가 명확히 뒤진 비율'의 95% 상한 (동등 판정은 분모에 포함).
    loss_low, loss_high = _wilson_interval(preference[_BASELINE], scored_n)
    # 채점이 부족하면 어떤 판정도 내리지 않는다(무증거를 합격으로 읽지 않기 위함).
    insufficient = scored_n < _MIN_SCORED or decisive == 0
    # 보조 기준 — 기준 모델이 **유의하게** 우세하면 비열등이 아니다.
    baseline_significantly_better = (
        p_value <= 0.05 and preference[_BASELINE] > preference[_CANDIDATE]
    )
    gate_preference = (
        not insufficient
        and loss_high <= _INFERIORITY_MARGIN
        and not baseline_significantly_better
    )
    verdict_pass = (
        not insufficient and gate_schema and gate_menu and gate_distortion and gate_preference
    )
    # 비열등성 검정은 3분류다 — "비열등 입증 실패"는 "열등 입증"이 아니다.
    #   비열등: 열세율 CI 상한 ≤ 마진
    #   열등  : 기준 모델이 유의하게 우세하거나, 열세율 CI 하한이 마진을 초과
    #   유보  : 그 사이 (검정력·표본 부족으로 어느 쪽도 입증 못 함)
    inferior = (not insufficient) and (
        baseline_significantly_better or loss_low > _INFERIORITY_MARGIN
    )
    if insufficient:
        verdict_kind = "insufficient"
    elif verdict_pass:
        verdict_kind = "non_inferior"
    elif inferior or not (gate_schema and gate_menu and gate_distortion):
        verdict_kind = "inferior"
    else:
        verdict_kind = "inconclusive"

    def mark(ok):
        if insufficient:
            return "판정 보류"
        return "통과" if ok else "**불합격**"

    report = [
        "# 품질 비열등성 판정 결과 (단계 5)",
        "",
        "기준: `docs/quality-eval-plan.md` 0절. 기준 모델 `{b}` vs 후보 `{c}`.".format(
            b=_BASELINE, c=_CANDIDATE),
        "",
        "채점 완료 {done}곳 / 미채점 {todo}곳 (전체 {total}곳)".format(
            done=scored_n, todo=len(unscored), total=len(entries)),
        "",
        "## 하드 게이트",
        "",
        "| 항목 | {b} | {c} | 판정 |".format(b=_BASELINE, c=_CANDIDATE),
        "|---|---|---|---|",
        "| 스키마 유효 | {a}/{n} | {b}/{n} | {v} |".format(
            a=gates[_BASELINE]["schema_ok"], b=gates[_CANDIDATE]["schema_ok"],
            n=gates[_BASELINE]["total"], v=mark(gate_schema)),
        "| 메뉴명 미검출(토큰) | {a} | {b} | {v} |".format(
            a=gates[_BASELINE]["menu_missing"], b=gates[_CANDIDATE]["menu_missing"],
            v=mark(gate_menu)),
        "| 사실 왜곡(블라인드) | {a} | {b} | {v} |".format(
            a=distortion[_BASELINE], b=distortion[_CANDIDATE], v=mark(gate_distortion)),
        "",
        "> 메뉴명 미검출은 자동 지표이며 표기 차이를 포함한다 — 실제 환각 여부는",
        "> `menu_adjudication.md`의 사람 판정이 원천이다.",
        "",
        "## 선호도 (블라인드 pairwise)",
        "",
        "| 항목 | 값 |",
        "|---|---|",
        "| {b} 우세 | {x}건 |".format(b=_BASELINE, x=preference[_BASELINE]),
        "| {c} 우세 | {x}건 |".format(c=_CANDIDATE, x=preference[_CANDIDATE]),
        "| 동등 | {x}건 |".format(x=ties),
        "| 유효 비교(동등 제외) | {x}건 |".format(x=decisive),
        "| {c} 열세율 (= {b} 우세 / 채점수) | {r:.1%} |".format(
            c=_CANDIDATE, b=_BASELINE,
            r=(preference[_BASELINE] / scored_n) if scored_n else 0.0),
        "| 열세율 95% CI | [{lo:.1%}, {hi:.1%}] |".format(lo=loss_low, hi=loss_high),
        "| 비열등성 마진(상한 기준) | {m:.0%} |".format(m=_INFERIORITY_MARGIN),
        "| 부호검정 양측 p | {p:.4f} |".format(p=p_value),
        "| 선호도 판정 | {v} |".format(v=mark(gate_preference)),
        "",
        "## 핵심 누락 (참고 — 판정에 쓰지 않음)",
        "",
        "| {b} | {c} |".format(b=_BASELINE, c=_CANDIDATE),
        "|---|---|",
        "| {a}건 | {b}건 |".format(a=omission[_BASELINE], b=omission[_CANDIDATE]),
        "",
        "## 최종 판정",
        "",
    ]

    if insufficient:
        report += [
            "**판정 보류 — 채점 부족**",
            "",
            "채점 {done}곳(유효 비교 {d}건)으로는 판정하지 않는다. 최소 {need}곳이 필요하다.".format(
                done=scored_n, d=decisive, need=_MIN_SCORED),
            "채점하지 않은 상태를 '합격'으로 읽으면 이 평가 전체가 무의미해지므로,",
            "부호검정이 형식상 p>0.05를 만족하더라도 통과로 처리하지 않는다.",
            "",
            "→ `blind_sheet.md`를 채점한 뒤 다시 실행할 것.",
        ]
    elif verdict_kind == "non_inferior":
        report += [
            "**비열등 — 동등성 주장 가능**",
            "",
            "{c}가 명확히 뒤진 비율의 95% 상한({h:.1%})이 마진 {m:.0%} 이하이고,".format(
                c=_CANDIDATE, h=loss_high, m=_INFERIORITY_MARGIN),
            "{b}가 유의하게 우세하지도 않다.".format(b=_BASELINE),
            "",
            "주의 — 이 결과는 \"차이가 없음\"을 증명하지 않는다. n={n}은 작은 품질 차이를".format(n=scored_n),
            "탐지할 검정력이 없으며, 말할 수 있는 것은 허용 마진을 넘는 명백한 열화가",
            "관측되지 않았다는 것까지다.",
        ]
    elif verdict_kind == "inferior":
        report += [
            "**열등 — 동등성 주장 불가**",
            "",
            "하드 게이트 실패이거나, {b}가 유의하게 우세하거나, 열세율 신뢰구간 하한".format(b=_BASELINE),
            "({lo:.1%})이 마진 {m:.0%}를 넘는다.".format(lo=loss_low, m=_INFERIORITY_MARGIN),
            "",
            "→ 계획서 6절에 따라 모델 복귀·분기·프롬프트 보강 중 택일하고,",
            "   지원서·문서의 \"품질 동등\" 주장을 즉시 수정할 것.",
        ]
    else:
        report += [
            "**결론 유보 — 비열등을 입증하지 못함 (열등 판정도 아님)**",
            "",
            "열세율 {r:.1%} (95% CI [{lo:.1%}, {hi:.1%}])로 상한이 마진 {m:.0%}를 넘지만,".format(
                r=(preference[_BASELINE] / scored_n) if scored_n else 0.0,
                lo=loss_low, hi=loss_high, m=_INFERIORITY_MARGIN),
            "{b}가 유의하게 우세하지도 않다. 표본이 부족하거나, 채점에서 품질 차이와".format(b=_BASELINE),
            "표현 취향이 섞였을 가능성이 크다(취향 차이는 `동등`으로 두어야 한다).",
            "",
            "→ 표본을 늘리거나 채점 기준을 다시 맞춘 뒤 재판정할 것.",
            "   이 상태로 \"품질 동등\"을 주장해서는 안 된다.",
        ]

    if unscored:
        report += ["", "## 미채점 장소", ""] + ["- " + name for name in unscored]
    if mismatches:
        report += ["", "## 대응표 불일치 (확인 필요)", ""] + ["- " + m for m in mismatches]

    (_EVAL_DIR / "verdict.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print("\n".join(report))
    print("\n생성: verdict.md")
    # 종료코드: 0 비열등 / 2 열등 / 3 채점 부족 / 4 결론 유보
    return {"non_inferior": 0, "inferior": 2, "insufficient": 3,
            "inconclusive": 4}[verdict_kind]


if __name__ == "__main__":
    raise SystemExit(main())
