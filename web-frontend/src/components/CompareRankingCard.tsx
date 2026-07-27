"use client";

import { Trophy, AlertTriangle } from "lucide-react";

import { Card, CardContent } from "@/components/ui/card";
import type { ComparisonResult } from "@/lib/types";
import { cn } from "@/lib/utils";

interface CompareRankingCardProps {
  result: ComparisonResult;
}

/**
 * 후보 비교(`POST /compare`) 결과를 순위 카드로 렌더한다.
 * 1위를 강조하고, 각 행에 순위·장소명·근거를 표시한 뒤 총평과 주의를 잇는다.
 */
export function CompareRankingCard({ result }: CompareRankingCardProps) {
  const { ranking, overall, caution } = result;

  return (
    <Card className="w-full">
      <CardContent className="space-y-4">
        <header className="space-y-1">
          <h2 className="flex items-center gap-2 text-lg font-semibold">
            <Trophy className="h-5 w-5 text-accent" aria-hidden="true" />
            추천 순위
          </h2>
          <p className="text-xs text-muted">
            각 식당의 리뷰 요약을 비교해 매긴 순위예요.
          </p>
        </header>

        <ol className="space-y-2">
          {ranking.map((entry) => {
            const isTop = entry.rank === 1;
            return (
              <li
                key={entry.placeId}
                className={cn(
                  "flex gap-3 rounded-xl border px-4 py-3",
                  isTop
                    ? "border-accent/40 bg-accent/10"
                    : "border-border bg-background/40",
                )}
              >
                <span
                  className={cn(
                    "flex h-7 w-7 shrink-0 items-center justify-center rounded-full text-sm font-bold",
                    isTop
                      ? "bg-accent text-white"
                      : "bg-black/5 text-muted dark:bg-white/10",
                  )}
                >
                  {entry.rank}
                </span>
                <div className="min-w-0 flex-1 space-y-0.5">
                  <p
                    className={cn(
                      "font-medium break-words",
                      isTop && "text-accent",
                    )}
                  >
                    {entry.placeName || "이름 미상 장소"}
                  </p>
                  {entry.reason ? (
                    <p className="text-sm leading-relaxed text-muted break-words">
                      {entry.reason}
                    </p>
                  ) : null}
                </div>
              </li>
            );
          })}
        </ol>

        {overall ? (
          <section className="space-y-1 border-t border-border pt-4">
            <h3 className="text-sm font-semibold text-muted">총평</h3>
            <p className="text-sm leading-relaxed">{overall}</p>
          </section>
        ) : null}

        {caution ? (
          <div className="flex gap-2 rounded-xl bg-amber-500/10 px-4 py-3 text-sm text-amber-700 dark:text-amber-300">
            <AlertTriangle
              className="mt-0.5 h-4 w-4 shrink-0"
              aria-hidden="true"
            />
            <span>{caution}</span>
          </div>
        ) : null}
      </CardContent>
    </Card>
  );
}
