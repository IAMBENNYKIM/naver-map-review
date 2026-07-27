"use client";

import { useRef, useState } from "react";

import { ApiError, requestCompare } from "@/lib/api";
import type { ComparisonResult } from "@/lib/types";

/** 후보 비교 실행 단계. */
export type ComparisonPhase = "idle" | "loading" | "done" | "error";

interface UseComparisonArgs {
  token: string;
  /** 세션 만료(401) 시 호출 — 상위가 토큰을 지우고 게이트로 돌린다. */
  onSessionExpired: () => void;
}

interface UseComparisonApi {
  phase: ComparisonPhase;
  result: ComparisonResult | null;
  errorText: string | null;
  /** 후보 place_id 목록(2~5개)으로 비교를 실행한다. loading 중에는 무시한다. */
  run: (placeIds: string[]) => void;
  /** 상태를 초기화한다(새 검색·새 배치 시작 시 낡은 순위 제거). */
  reset: () => void;
}

/** 한 번에 비교할 수 있는 최대 후보 수. */
const MAX_COMPARE_PLACES = 5;

/**
 * 일일 상한(HTTP 429) 도달 시 안내 문구.
 * useBatchAnalysis의 동명 상수와 문구를 일치시킨다(해당 파일이 상수를 export하지 않아 재정의).
 */
const DAILY_LIMIT_MESSAGE =
  "오늘 분석 가능 횟수를 모두 사용했어요. 내일 다시 시도해 주세요.";

/** 그 밖의 오류(502 포함) 시 안내 문구. */
const COMPARISON_ERROR_MESSAGE =
  "순위를 매기지 못했어요. 잠시 후 다시 시도해 주세요.";

/**
 * 이미 분석된 후보들의 요약을 비교해 추천 순위를 받아오는 훅.
 * 요청 본체는 api.requestCompare에 위임하고, 이 훅은 React 상태 반영과
 * 세대 무효화(useBatchAnalysis의 runIdRef 관례)만 담당한다.
 */
export function useComparison({
  token,
  onSessionExpired,
}: UseComparisonArgs): UseComparisonApi {
  const [phase, setPhase] = useState<ComparisonPhase>("idle");
  const [result, setResult] = useState<ComparisonResult | null>(null);
  const [errorText, setErrorText] = useState<string | null>(null);

  // 실행 세대 번호 — reset·언마운트 시 진행 중 요청의 결과 반영을 무효화한다.
  const runIdRef = useRef(0);
  // loading의 동기 미러 — run 중복 호출을 즉시 막는다.
  const isLoadingRef = useRef(false);

  async function execute(placeIds: string[]) {
    const runId = runIdRef.current + 1;
    runIdRef.current = runId;
    isLoadingRef.current = true;

    setPhase("loading");
    setResult(null);
    setErrorText(null);

    try {
      const comparison = await requestCompare(token, placeIds);
      if (runIdRef.current !== runId) {
        return; // 더 최신 실행이 시작됨(reset 등).
      }
      setResult(comparison);
      setPhase("done");
    } catch (error) {
      if (runIdRef.current !== runId) {
        return;
      }
      if (error instanceof ApiError && error.isUnauthorized) {
        onSessionExpired();
        setPhase("idle");
        return;
      }
      const message =
        error instanceof ApiError && error.status === 429
          ? DAILY_LIMIT_MESSAGE
          : COMPARISON_ERROR_MESSAGE;
      setErrorText(message);
      setPhase("error");
    } finally {
      if (runIdRef.current === runId) {
        isLoadingRef.current = false;
      }
    }
  }

  function run(placeIds: string[]) {
    if (isLoadingRef.current) {
      return; // 진행 중에는 중복 호출을 무시한다.
    }
    const targetPlaceIds = placeIds.slice(0, MAX_COMPARE_PLACES);
    if (targetPlaceIds.length < 2) {
      return; // 비교는 2곳 이상이어야 한다.
    }
    void execute(targetPlaceIds);
  }

  function reset() {
    runIdRef.current += 1; // 진행 중 요청의 결과 반영을 무효화한다.
    isLoadingRef.current = false;
    setPhase("idle");
    setResult(null);
    setErrorText(null);
  }

  return { phase, result, errorText, run, reset };
}
