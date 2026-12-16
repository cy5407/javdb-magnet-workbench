import { describe, expect, it } from "vitest";
import { pickRdReadyRow, processGroupRows } from "./magnetUtils";
import { classifyRow } from "./rdPriority";
import {
  defaultFilterState,
  type MagnetRow,
  type ScrapedGroup,
} from "./types";

function makeGroups(groupCount: number, rowsPerGroup: number): ScrapedGroup[] {
  const prefixes = ["hhd800.com@", "489155.com@", "[javdb.com]", ""];
  const sizes = [
    "5.67GB, 5個文件",
    "8.12GB, 2個文件",
    "1.45GB, 1個文件",
    "12.3GB, 8個文件",
  ];
  const groups: ScrapedGroup[] = [];
  for (let g = 0; g < groupCount; g++) {
    const code = `SNOS-${String(g + 100).padStart(3, "0")}`;
    const magnets: MagnetRow[] = [];
    for (let r = 0; r < rowsPerGroup; r++) {
      const pref = prefixes[(g + r) % prefixes.length];
      const res = r % 5 === 0 ? "4K" : r % 2 === 0 ? "1080p" : "";
      const tags = r % 3 === 0 ? ["高清", "字幕"] : r % 2 === 0 ? ["高清"] : ["無碼"];
      magnets.push({
        handle_id: `h_${g}_${r}`,
        name: `${pref}${code}-${res}-part${r}`,
        size: sizes[(g + r) % sizes.length],
        tags,
        date: `2026-05-${String((r % 28) + 1).padStart(2, "0")}`,
        magnet_redacted: `magnet:?xt=urn:btih:${g.toString(16).padStart(4, "0")}${r.toString(16).padStart(4, "0")}...`,
      });
    }
    groups.push({
      url: `https://javdb.com/v/${code}`,
      status: "ok",
      result: {
        engine: "curl_cffi",
        url: `https://javdb.com/v/${code}`,
        code,
        title: `${code} 測試作品`,
        magnet_count: rowsPerGroup,
        magnets,
      },
      error: null,
      finished_at: "2026-05-09T00:00:00.000Z",
    });
  }
  return groups;
}

describe("Bench D: frontend batch processing", () => {
  it("processes 200 groups x 20 rows across incremental onProgress updates", () => {
    const allGroups = makeGroups(200, 20);
    const filter = defaultFilterState();

    // Warmup single pass
    processGroupRows(allGroups[0], filter, "size", "desc");
    pickRdReadyRow(allGroups[0].result!.magnets);
    classifyRow(allGroups[0].result!.magnets[0]);

    let finalProcessedCount = 0;
    let finalRdCandidateCount = 0;
    let finalClassifiedCount = 0;

    const t0 = performance.now();
    // Simulate App.svelte recomputing all existing groups on each onProgress arrival
    for (let k = 1; k <= allGroups.length; k++) {
      const currentGroups = allGroups.slice(0, k);
      let processedRowsTotal = 0;
      let rdCandidatesTotal = 0;
      let classifiedTotal = 0;

      for (const g of currentGroups) {
        const processed = processGroupRows(g, filter, "size", "desc");
        processedRowsTotal += processed.length;
        const candidate = pickRdReadyRow(processed);
        if (candidate) rdCandidatesTotal += 1;
        for (const m of g.result?.magnets ?? []) {
          classifyRow(m);
          classifiedTotal += 1;
        }
      }

      if (k === allGroups.length) {
        finalProcessedCount = processedRowsTotal;
        finalRdCandidateCount = rdCandidatesTotal;
        finalClassifiedCount = classifiedTotal;
      }
    }
    const elapsedMs = performance.now() - t0;

    console.log(
      `[Bench D] Frontend incremental batch (200 groups x 20 rows = 4,000 rows, 200 onProgress steps): ${elapsedMs.toFixed(1)} ms`,
    );

    expect(finalProcessedCount).toBe(4000);
    expect(finalRdCandidateCount).toBe(200);
    expect(finalClassifiedCount).toBe(4000);
  });
});
