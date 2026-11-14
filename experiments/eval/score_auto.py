"""단계 3 — 자동 채점 + 블라인드 채점지 생성 (docs/quality-eval-plan.md).

기계가 판정할 수 있는 항목만 처리한다. 사실 왜곡·핵심 누락·종합 선호는
사람이 블라인드로 채점한다(단계 4) — 이 스크립트는 그 채점지를 만든다.

산출:
    experiments/eval/score_auto.md    자동 채점 결과표
    experiments/eval/blind_sheet.md   블라인드 채점지(모델명 가림·좌우 무작위)
    experiments/eval/blind_key.json   A/B ↔ 모델 대응표 (채점 전 열람 금지)
"""

import json
import random
from pathlib import Path

_EVAL_DIR = Path(__file__).resolve().parent
_DUMP_DIR = _EVAL_DIR / "dumps"
_MODELS = ["claude-sonnet-4-5", "claude-haiku-4-5"]
# 좌우 배치 무작위화 시드 — 고정해 재현 가능하게 한다.
_SHUFFLE_SEED = 20260824
_REQUIRED_KEYS = ("overall", "pros", "cons", "menus", "caution")


def _normalize(text: str) -> str:
    """공백 제거 + 소문자화 — 메뉴명 실재성 부분 문자열 매칭용."""
    return "".join(str(text).split()).lower()


def _menu_tokens(name: str) -> list:
    """메뉴명을 매칭 단위 토큰으로 쪼갠다.

    엄격(전체 문자열) 매칭은 '부산식 돼지국밥'·'야키토리(파닭꼬치)'처럼 모델이 조합한
    합성 메뉴명을 전부 미검출로 잡아, 환각이 아니라 **표기 차이**를 세는 문제가 있었다
    (1차 실행 실측: Sonnet 9건 중 다수가 이 유형). 그래서 괄호·공백으로 분해한 뒤
    2자 이상 토큰이 **모두** 코퍼스에 있으면 실재하는 것으로 본다.
    """
    for symbol in "()[]{},/·":
        name = name.replace(symbol, " ")
    return [token for token in name.split() if len(token) >= 2]


def _parse(summary_json):
    """요약 JSON 문자열을 dict로 파싱한다. 실패·비객체는 None(생성 실패 취급)."""
    if not summary_json:
        return None
    try:
        parsed = json.loads(summary_json)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _build_haystack(dump: dict) -> str:
    """메뉴명 실재성 검사용 코퍼스 — 리뷰 원문 + 장소 메뉴 통계 라벨."""
    review_text = " ".join(review.get("text", "") for review in dump["reviews"])
    menu_labels = " ".join(
        str(menu.get("label", "")) for menu in (dump["detail"].get("menu_stats") or [])
    )
    return _normalize(review_text + " " + menu_labels)


def _score_one(summary, dump: dict) -> dict:
    """덤프 1건의 요약을 자동 채점한다."""
    if summary is None:
        return {
            "schema_ok": False, "menu_total": 0, "menu_missing": 0,
            "menu_missing_strict": 0, "menu_flagged": [],
            "mentions_sorted": False, "fields_ok": False,
            "overall_len": 0, "pros_n": 0, "cons_n": 0, "menus_n": 0,
        }

    pros = summary.get("pros") or []
    cons = summary.get("cons") or []
    menus = summary.get("menus") or []
    schema_ok = (
        all(key in summary for key in _REQUIRED_KEYS)
        and isinstance(pros, list)
        and isinstance(cons, list)
        and isinstance(menus, list)
    )

    haystack = _build_haystack(dump)
    menu_missing_strict = 0
    menu_missing_token = 0
    menu_flagged = []
    mention_values = []
    for menu in menus:
        if not isinstance(menu, dict):
            menu_missing_strict += 1
            menu_missing_token += 1
            continue
        name = str(menu.get("name", ""))
        if _normalize(name) not in haystack:
            menu_missing_strict += 1
            # 토큰 단위 재검사 — 모두 존재하면 표기 차이로 보고 통과시킨다.
            tokens = _menu_tokens(name)
            if not tokens or any(_normalize(t) not in haystack for t in tokens):
                menu_missing_token += 1
                menu_flagged.append(name)
        value = menu.get("mentions")
        mention_values.append(value if isinstance(value, int) else -1)

    overall_text = str(summary.get("overall") or "")
    return {
        "schema_ok": schema_ok,
        "menu_total": len(menus),
        "menu_missing": menu_missing_token,
        "menu_missing_strict": menu_missing_strict,
        "menu_flagged": menu_flagged,
        "mentions_sorted": mention_values == sorted(mention_values, reverse=True),
        "fields_ok": bool(overall_text.strip()) and len(pros) >= 1 and len(cons) >= 1,
        "overall_len": len(overall_text),
        "pros_n": len(pros),
        "cons_n": len(cons),
        "menus_n": len(menus),
    }


def _cell(text) -> str:
    """마크다운 표 셀로 안전하게 만든다 (구분자·줄바꿈 이스케이프)."""
    value = str(text).replace("|", "\\|").replace("\n", " ").strip()
    return value if value else "—"


def _bigrams(text: str) -> set:
    """한국어 문장 유사도용 문자 바이그램 집합."""
    normalized = _normalize(text)
    if len(normalized) < 2:
        return {normalized} if normalized else set()
    return {normalized[i:i + 2] for i in range(len(normalized) - 1)}


def _similarity(left: str, right: str) -> float:
    """바이그램 포함도(containment) — 0.0~1.0.

    자카드 대신 min 기준 포함도를 쓴다. 두 모델의 서술 길이가 달라(총평 135자 vs 103자)
    자카드는 같은 주제도 과소평가한다(실측: 같은 '짠맛' 지적이 자카드 0.24 / 포함도 0.55).
    """
    left_grams, right_grams = _bigrams(left), _bigrams(right)
    if not left_grams or not right_grams:
        return 0.0
    return len(left_grams & right_grams) / min(len(left_grams), len(right_grams))


# 매칭은 **판정이 아니라 읽기 보조**다. 같은 주제라도 어휘가 거의 안 겹치는 쌍이
# 실제로 존재하므로(실측: 장점 4쌍이 모두 0.05 내외인데 주제는 동일) 임계값으로
# 자르지 않고, 겹침이 조금이라도 있으면 후보로 묶되 신뢰도를 함께 보여준다.
_STRONG_MATCH = 0.30


def _match_label(score: float) -> str:
    return "공통" if score >= _STRONG_MATCH else "공통?"


def _align_texts(items_a, items_b):
    """두 문장 리스트를 포함도 최대 기준으로 그리디 매칭한다.

    Returns:
        [(구분, A문장, B문장, 유사도)] — 구분은 "공통" / "공통?" / "A 단독" / "B 단독".
        겹침이 0인 항목만 단독으로 본다.
    """
    texts_a = [str(item) for item in items_a]
    texts_b = [str(item) for item in items_b]
    matched_b = set()
    rows = []
    for text_a in texts_a:
        best_index, best_score = -1, 0.0
        for index, text_b in enumerate(texts_b):
            if index in matched_b:
                continue
            score = _similarity(text_a, text_b)
            if score > best_score:
                best_index, best_score = index, score
        if best_index >= 0 and best_score > 0.0:
            matched_b.add(best_index)
            rows.append((_match_label(best_score), text_a, texts_b[best_index], best_score))
        else:
            rows.append(("A 단독", text_a, "", 0.0))
    for index, text_b in enumerate(texts_b):
        if index not in matched_b:
            rows.append(("B 단독", "", text_b, 0.0))
    return rows


def _menu_cell(menu) -> str:
    """메뉴 항목을 '추천 · 11회' 형태 셀로 만든다."""
    if not isinstance(menu, dict):
        return "—"
    return "{sentiment} · {mentions}회".format(
        sentiment=menu.get("sentiment", ""), mentions=menu.get("mentions", "")
    )


def _align_menus(menus_a, menus_b):
    """메뉴 리스트를 이름 유사도로 매칭한다.

    Returns:
        [(구분, 표시할 메뉴명, A셀, B셀)]
    """
    list_a = [m for m in (menus_a or []) if isinstance(m, dict)]
    list_b = [m for m in (menus_b or []) if isinstance(m, dict)]
    matched_b = set()
    rows = []
    for menu_a in list_a:
        name_a = str(menu_a.get("name", ""))
        best_index, best_score = -1, 0.0
        for index, menu_b in enumerate(list_b):
            if index in matched_b:
                continue
            score = _similarity(name_a, str(menu_b.get("name", "")))
            if score > best_score:
                best_index, best_score = index, score
        # 메뉴명은 짧고 표기 차이(축약·합성)가 잦아 문장보다 높은 기준을 쓴다.
        if best_index >= 0 and best_score >= 0.50:
            matched_b.add(best_index)
            menu_b = list_b[best_index]
            label = name_a
            if _normalize(name_a) != _normalize(str(menu_b.get("name", ""))):
                label = "{a} / {b}".format(a=name_a, b=menu_b.get("name", ""))
            rows.append((_match_label(best_score), label, _menu_cell(menu_a), _menu_cell(menu_b)))
        else:
            rows.append(("A 단독", name_a, _menu_cell(menu_a), "—"))
    for index, menu_b in enumerate(list_b):
        if index not in matched_b:
            rows.append(("B 단독", str(menu_b.get("name", "")), "—", _menu_cell(menu_b)))
    return rows


def _render_comparison(summary_a, summary_b) -> list:
    """A/B 요약을 항목별 대조표(마크다운 라인 리스트)로 렌더한다."""
    if summary_a is None or summary_b is None:
        return ["_(한쪽 이상 생성 실패 — 채점 제외)_", ""]

    lines = []

    lines += ["**총평**", "", "| A | B |", "|---|---|",
              "| {a} | {b} |".format(a=_cell(summary_a.get("overall", "")),
                                     b=_cell(summary_b.get("overall", ""))), ""]

    for label, key in (("장점", "pros"), ("단점", "cons")):
        rows = _align_texts(summary_a.get(key) or [], summary_b.get(key) or [])
        common = sum(1 for kind, _, _, _ in rows if kind.startswith("공통"))
        only_a = sum(1 for kind, _, _, _ in rows if kind == "A 단독")
        only_b = sum(1 for kind, _, _, _ in rows if kind == "B 단독")
        lines += [
            "**{label}** — 공통 후보 {c} · A 단독 {a} · B 단독 {b}".format(
                label=label, c=common, a=only_a, b=only_b),
            "",
            "| 구분 | A | B | 겹침 |",
            "|---|---|---|---|",
        ]
        for kind, text_a, text_b, score in rows:
            lines.append("| {k} | {a} | {b} | {s} |".format(
                k=kind, a=_cell(text_a), b=_cell(text_b),
                s="{:.2f}".format(score) if score else "—"))
        if not rows:
            lines.append("| — | — | — | — |")
        lines.append("")

    menu_rows = _align_menus(summary_a.get("menus"), summary_b.get("menus"))
    common = sum(1 for kind, _, _, _ in menu_rows if kind.startswith("공통"))
    only_a = sum(1 for kind, _, _, _ in menu_rows if kind == "A 단독")
    only_b = sum(1 for kind, _, _, _ in menu_rows if kind == "B 단독")
    lines += [
        "**메뉴** — 공통 후보 {c} · A 단독 {a} · B 단독 {b}".format(c=common, a=only_a, b=only_b),
        "",
        "| 구분 | 메뉴 | A | B |",
        "|---|---|---|---|",
    ]
    for kind, name, cell_a, cell_b in menu_rows:
        lines.append("| {k} | {n} | {a} | {b} |".format(
            k=kind, n=_cell(name), a=_cell(cell_a), b=_cell(cell_b)))
    if not menu_rows:
        lines.append("| — | — | — | — |")
    lines.append("")

    lines += ["**유의사항**", "", "| A | B |", "|---|---|",
              "| {a} | {b} |".format(a=_cell(summary_a.get("caution") or "없음"),
                                     b=_cell(summary_b.get("caution") or "없음")), ""]
    return lines


def _build_auto_report(place_ids, dumps, results, scores) -> list:
    """자동 채점 집계표(마크다운 라인 리스트)를 만든다."""
    report = [
        "# 자동 채점 결과 (단계 3)",
        "",
        "대상 {n}곳. 판정 기준은 `docs/quality-eval-plan.md` 0절.".format(n=len(place_ids)),
        "",
        "| 항목 | " + " | ".join(_MODELS) + " |",
        "|---|---|---|",
    ]

    def column(model, formatter):
        sample = [scores[model][pid] for pid in place_ids]
        return formatter(sample)

    metrics = [
        ("스키마 유효 (하드 게이트)",
         lambda s: "{}/{}".format(sum(x["schema_ok"] for x in s), len(s))),
        ("메뉴명 미검출 — 토큰 매칭 (하드 게이트)",
         lambda s: str(sum(x["menu_missing"] for x in s))),
        ("메뉴명 미검출 — 전체 문자열(참고, 표기차 포함)",
         lambda s: str(sum(x["menu_missing_strict"] for x in s))),
        ("메뉴명 총 개수",
         lambda s: str(sum(x["menu_total"] for x in s))),
        ("mentions 내림차순 준수",
         lambda s: "{}/{}".format(sum(x["mentions_sorted"] for x in s), len(s))),
        ("필수 필드 충실",
         lambda s: "{}/{}".format(sum(x["fields_ok"] for x in s), len(s))),
        ("총평 평균 길이(자)",
         lambda s: "{:.0f}".format(sum(x["overall_len"] for x in s) / len(s))),
        ("장점 평균 개수",
         lambda s: "{:.1f}".format(sum(x["pros_n"] for x in s) / len(s))),
        ("단점 평균 개수",
         lambda s: "{:.1f}".format(sum(x["cons_n"] for x in s) / len(s))),
        ("메뉴 평균 개수",
         lambda s: "{:.1f}".format(sum(x["menus_n"] for x in s) / len(s))),
    ]
    for label, formatter in metrics:
        report.append(
            "| " + label + " | "
            + " | ".join(column(model, formatter) for model in _MODELS) + " |"
        )

    elapsed_cells = []
    for model in _MODELS:
        mean_elapsed = sum(results[model][pid]["elapsed_sec"] for pid in place_ids) / len(place_ids)
        elapsed_cells.append("{:.1f}".format(mean_elapsed))
    report.append("| 평균 소요(초) | " + " | ".join(elapsed_cells) + " |")

    for model in _MODELS:
        offenders = [
            (dumps[pid]["detail"]["name"], scores[model][pid]["menu_flagged"])
            for pid in place_ids
            if scores[model][pid]["menu_flagged"]
        ]
        if offenders:
            report.append("")
            report.append("**" + model + " 토큰 매칭도 실패 — 사람 판정 필요**")
            for name, flagged in offenders:
                report.append("- {}: {}".format(name, ", ".join(flagged)))
    return report


def _build_blind_sheet(place_ids, dumps, results):
    """블라인드 채점지와 A/B 대응표를 만든다."""
    rng = random.Random(_SHUFFLE_SEED)
    key = {}
    sheet = [
        "# 블라인드 채점지 (단계 4)",
        "",
        "각 장소마다 두 요약이 A/B로 제시된다. **어느 쪽이 어느 모델인지 모른 채** 채점한다.",
        "채점을 마친 뒤 `blind_key.json`으로 집계한다 — 채점 전에는 열지 말 것.",
        "",
        "채점 항목 (장소마다 3개):",
        "1. **사실 왜곡** — 리뷰에 없는 사실을 주장하는가 → `A만` / `B만` / `둘다` / `없음`",
        "2. **핵심 누락** — 리뷰에서 반복된 주제를 빠뜨렸는가 → `A만` / `B만` / `둘다` / `없음`",
        "3. **종합 선호** — 어느 쪽이 더 나은가 → `A` / `B` / `동등`",
        "   단, **품질 차이가 실질적일 때만** A/B를 고른다. 문장 길이·어투처럼",
        "   표현 취향 수준의 차이는 `동등`으로 둔다 — 취향 차이를 우열로 기록하면",
        "   품질이 같아도 우열이 갈린 것처럼 집계된다.",
        "",
        "표 읽는 법 — 행 묶음은 **판정이 아니라 읽기 보조**다. `겹침`은 두 서술의 어휘",
        "겹침 정도(0~1)이며, `공통`은 겹침 0.30 이상, `공통?`은 그 미만이라 **같은 주제인지",
        "직접 확인**해야 하는 행이다. 어휘가 거의 안 겹쳐도 주제는 같을 수 있다.",
        "",
        "**단독 행부터 보면 빠르다**: 그 내용이 리뷰에 실제로 있으면 상대 쪽의 *누락*이고,",
        "리뷰에 없으면 쓴 쪽의 *왜곡*이다.",
        "",
        "---",
        "",
    ]
    for index, place_id in enumerate(place_ids, start=1):
        dump = dumps[place_id]
        ordered = list(_MODELS)
        rng.shuffle(ordered)
        key[place_id] = {"A": ordered[0], "B": ordered[1], "name": dump["detail"]["name"]}
        sheet += [
            "## {i}. {name}".format(i=index, name=dump["detail"]["name"]),
            "",
            "리뷰 {n}건 · 평점 {rating} · 메뉴 통계 {menus}종".format(
                n=len(dump["reviews"]),
                rating=dump["detail"].get("avg_rating"),
                menus=len(dump["detail"].get("menu_stats") or []),
            ),
            "",
        ]
        sheet += _render_comparison(
            _parse(results[ordered[0]][place_id]["summary_json"]),
            _parse(results[ordered[1]][place_id]["summary_json"]),
        )
        sheet += [
            "**채점** — 사실 왜곡: ____ / 핵심 누락: ____ / 종합 선호: ____",
            "",
            "---",
            "",
        ]
    return sheet, key


def main() -> int:
    dumps = {}
    for path in sorted(_DUMP_DIR.glob("*.json")):
        dump = json.loads(path.read_text(encoding="utf-8"))
        dumps[dump["place_id"]] = dump

    results = {}
    for model in _MODELS:
        results[model] = json.loads(
            (_EVAL_DIR / ("results_" + model + ".json")).read_text(encoding="utf-8")
        )

    place_ids = [pid for pid in dumps if all(pid in results[m] for m in _MODELS)]
    print("채점 대상 {n}곳 × 모델 {m}종".format(n=len(place_ids), m=len(_MODELS)))

    scores = {model: {} for model in _MODELS}
    for place_id in place_ids:
        for model in _MODELS:
            summary = _parse(results[model][place_id]["summary_json"])
            scores[model][place_id] = _score_one(summary, dumps[place_id])

    report = _build_auto_report(place_ids, dumps, results, scores)
    (_EVAL_DIR / "score_auto.md").write_text("\n".join(report) + "\n", encoding="utf-8")

    sheet, key = _build_blind_sheet(place_ids, dumps, results)
    (_EVAL_DIR / "blind_sheet.md").write_text("\n".join(sheet), encoding="utf-8")
    (_EVAL_DIR / "blind_key.json").write_text(
        json.dumps(key, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print("\n".join(report))
    print("\n생성: score_auto.md / blind_sheet.md / blind_key.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
