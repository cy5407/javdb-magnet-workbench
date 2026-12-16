// Pure helpers for parsing/filtering/sorting/grouping magnet rows.
// All input comes from the sidecar (already redacted); these functions never
// touch network or stateful APIs, which makes them trivial to unit-test.

import { isHdRow, pickRdCandidate, type RdCandidate } from "./rdPriority";
import type {
  FilterState,
  GroupPick,
  MagnetRow,
  ScrapedGroup,
  SortColumn,
  SortDirection,
} from "./types";

// Bounded number quantifiers keep these regexes linear: with `+` on
// `[\d.]` the engine can revisit the same bytes O(n) times across
// starting positions, which Sonar flags as super-linear (polynomial)
// backtracking. JavDB never emits sizes wider than a handful of
// digits, so a tight upper bound is both safe and behavior-preserving.
const SIZE_TB_RX = /(\d{1,12}(?:\.\d{1,12})?)\s{0,4}TB/i;
const SIZE_GB_RX = /(\d{1,12}(?:\.\d{1,12})?)\s{0,4}GB/i;
const SIZE_MB_RX = /(\d{1,12}(?:\.\d{1,12})?)\s{0,4}MB/i;
const FILE_COUNT_RX = /(\d{1,9})\s{0,4}個文件/;

/** "1.2TB" → 1228.8. "5.67GB, 5個文件" → 5.67. "512MB, 1個文件" → 0.5. unparseable → 0. */
export function parseSizeGb(size: string): number {
  if (!size) return 0;
  const tb = SIZE_TB_RX.exec(size);
  if (tb) return Number.parseFloat(tb[1]) * 1024;
  const gb = SIZE_GB_RX.exec(size);
  if (gb) return Number.parseFloat(gb[1]);
  const mb = SIZE_MB_RX.exec(size);
  if (mb) return Number.parseFloat(mb[1]) / 1024;
  return 0;
}

/** "5.67GB, 5個文件" → 5. unparseable → 999 (matches the Python tests). */
export function parseFileCount(size: string): number {
  if (!size) return 999;
  const m = FILE_COUNT_RX.exec(size);
  return m ? Number.parseInt(m[1], 10) : 999;
}

/**
 * Synthetic groups created by the paste-magnet path (App.svelte
 * `registerPastedMagnets`) use the `manual://` URL scheme. They carry
 * explicit user instructions rather than scraped candidates, so the
 * processing pipeline treats them specially — see `processGroupRows`.
 */
export function isManualGroup(group: Pick<ScrapedGroup, "url">): boolean {
  return group.url.startsWith("manual://");
}

interface MagnetRowMetrics {
  sizeGb: number;
  fileCount: number;
  searchHaystack: string;
}

const magnetRowMetricsCache = new WeakMap<MagnetRow, MagnetRowMetrics>();

function getMagnetRowMetrics(row: MagnetRow): MagnetRowMetrics {
  let cached = magnetRowMetricsCache.get(row);
  if (cached) return cached;

  const sizeGb = parseSizeGb(row.size);
  const fileCount = parseFileCount(row.size);
  const searchHaystack = `${row.name}\0${row.size}\0${row.date}\0${row.tags.join("\0")}`.toLowerCase();
  cached = { sizeGb, fileCount, searchHaystack };
  magnetRowMetricsCache.set(row, cached);
  return cached;
}

function matchesNormalizedKeyword(row: MagnetRow, needle: string): boolean {
  return getMagnetRowMetrics(row).searchHaystack.includes(needle);
}

/** Case-insensitive haystack search across name / size / tags / date. */
export function matchesKeyword(row: MagnetRow, keyword: string): boolean {
  if (!keyword) return true;
  return matchesNormalizedKeyword(row, keyword.toLowerCase());
}

/**
 * HD test used by the hd_only filter. Widened from "tag only" to
 * "tag OR resolution token in the name": JavDB regularly ships a 1080p/4K
 * release without the 高清 tag, and hd_only used to drop those silently.
 *
 * The rule itself lives in rdPriority.isHdRow so the RD badge, the per-group
 * candidate pick and this filter can never disagree about what "HD" means.
 */
export function isHd(row: MagnetRow): boolean {
  return isHdRow(row);
}

/**
 * Apply non-grouping filters: keyword + HD + size range.
 * Returns a NEW array; never mutates input.
 */
export function filterRows(
  rows: MagnetRow[],
  filter: FilterState,
): MagnetRow[] {
  const needle = filter.keyword ? filter.keyword.toLowerCase() : "";
  const minGb =
    filter.min_size_gb !== null && filter.min_size_gb > 0
      ? filter.min_size_gb
      : null;
  const maxGb =
    filter.max_size_gb !== null && filter.max_size_gb > 0
      ? filter.max_size_gb
      : null;

  return rows.filter((row) => {
    if (needle && !matchesNormalizedKeyword(row, needle)) return false;
    if (filter.hd_only && !isHd(row)) return false;
    if (minGb !== null || maxGb !== null) {
      const sizeGb = getMagnetRowMetrics(row).sizeGb;
      if (minGb !== null && sizeGb < minGb) return false;
      if (maxGb !== null && sizeGb > maxGb) return false;
    }
    return true;
  });
}

/**
 * Per-group "keep N" pick. After the per-row filters above run, this picks
 * a single representative row per group based on the user's strategy.
 *   - all          → pass through (unchanged)
 *   - largest      → row with the largest parseSizeGb
 *   - smallest     → row with the smallest parseSizeGb
 *   - fewest_files → row with the fewest 個文件 (ties broken by larger size)
 *   - rd_ready     → row most likely to be cached on RD (see pickRdReadyRow)
 *
 * Empty input → empty output. Returns a NEW array.
 */
/**
 * Single-best pick via a pre-extracted score. `isBetter` returns true when
 * `cur` is strictly better than `best`, preserving leftmost-on-tie while
 * computing each row's score only once.
 */
function pickByScore<S>(
  rows: MagnetRow[],
  scoreOf: (row: MagnetRow) => S,
  isBetter: (cur: S, best: S) => boolean,
): MagnetRow[] {
  let bestRow = rows[0];
  let bestScore = scoreOf(bestRow);
  for (let i = 1; i < rows.length; i++) {
    const curRow = rows[i];
    const curScore = scoreOf(curRow);
    if (isBetter(curScore, bestScore)) {
      bestRow = curRow;
      bestScore = curScore;
    }
  }
  return [bestRow];
}

/**
 * The group's best RD-cache bet, with the tier that justified it.
 *
 * The size tie-break is injected HERE rather than living inside rdPriority so
 * that module stays a leaf (importing parseSizeGb from this file would close
 * an import cycle). Larger file wins a same-date tie: same release day, the
 * bigger file is usually the higher-bitrate rip rather than a sample.
 */
export function pickRdReadyRow(rows: MagnetRow[]): RdCandidate | null {
  return pickRdCandidate(
    rows,
    (a, b) => getMagnetRowMetrics(b).sizeGb - getMagnetRowMetrics(a).sizeGb,
  );
}

export function applyGroupPick(
  rows: MagnetRow[],
  pick: GroupPick,
): MagnetRow[] {
  if (rows.length === 0) return [];
  if (pick === "all") return rows.slice();

  if (pick === "largest") {
    return pickByScore(rows, (r) => getMagnetRowMetrics(r).sizeGb, (a, b) => a > b);
  }
  if (pick === "smallest") {
    return pickByScore(rows, (r) => getMagnetRowMetrics(r).sizeGb, (a, b) => a < b);
  }
  if (pick === "fewest_files") {
    return pickByScore(
      rows,
      (r) => getMagnetRowMetrics(r),
      (a, b) => (a.fileCount !== b.fileCount ? a.fileCount < b.fileCount : a.sizeGb > b.sizeGb),
    );
  }
  if (pick === "rd_ready") {
    // `rows` is non-empty by the guard above, so pickRdReadyRow always
    // returns a candidate here; the null arm only narrows the type.
    const candidate = pickRdReadyRow(rows);
    return candidate ? [candidate.row] : [];
  }
  // Defensive fallback for runtime-only `pick` values (e.g. older
  // settings file with an unknown enum). Test-only path today.
  return rows.slice();
}

/**
 * Sort rows by column. Stable for equal keys (Array.prototype.sort is not
 * guaranteed stable on every JS engine pre-2019 but Chromium-based WebView2
 * IS stable, which matches our deployment target).
 */
export function sortRows(
  rows: MagnetRow[],
  column: SortColumn | null,
  direction: SortDirection,
): MagnetRow[] {
  if (column === null) return rows.slice();
  const dir = direction === "asc" ? 1 : -1;
  if (column === "size") {
    return rows
      .map((row) => ({ row, key: getMagnetRowMetrics(row).sizeGb }))
      .sort((a, b) => (a.key - b.key) * dir)
      .map((entry) => entry.row);
  }
  if (column === "tags") {
    return rows
      .map((row) => ({ row, key: row.tags.join(",") }))
      .sort((a, b) => a.key.localeCompare(b.key) * dir)
      .map((entry) => entry.row);
  }
  return rows.slice().sort((a, b) => {
    const cmp =
      column === "name"
        ? a.name.localeCompare(b.name)
        : a.date.localeCompare(b.date);
    return cmp * dir;
  });
}

/**
 * Compose filter → group_pick → sort. Returns a fresh array per group;
 * empty groups (after filtering) yield [] so the UI can show "no rows".
 *
 * Manual (pasted) groups skip the filter and group-pick stages entirely:
 * a pasted magnet is an explicit instruction, not a candidate to narrow
 * down — and its rows carry no size/tags/date for the filters to read
 * (group_pick="largest" would otherwise collapse them to one arbitrary
 * row, since every manual row parses to 0 GB). Sorting still applies.
 */
export function processGroupRows(
  group: ScrapedGroup,
  filter: FilterState,
  sortColumn: SortColumn | null,
  sortDirection: SortDirection,
): MagnetRow[] {
  if (!group.result) return [];
  if (isManualGroup(group)) {
    return sortRows(group.result.magnets, sortColumn, sortDirection);
  }
  const filtered = filterRows(group.result.magnets, filter);
  const picked = applyGroupPick(filtered, filter.group_pick);
  return sortRows(picked, sortColumn, sortDirection);
}

/**
 * Order-preserving dedupe by `handle_id`. Used as a second line of
 * defense before sending magnets to RD or writing to the clipboard:
 * the sidecar's BTIH-keyed handle table already prevents a magnet from
 * having two handles, but if the UI somehow renders the same handle in
 * two groups (e.g. user re-fetched the same JavDB URL), we still don't
 * want to invoke RD twice or paste duplicates into the clipboard.
 *
 * Keeps the first occurrence's metadata (code / size / etc).
 */
export function dedupeByHandleId<T extends { handle_id: string }>(rows: T[]): T[] {
  const seen = new Set<string>();
  const out: T[] = [];
  for (const r of rows) {
    if (seen.has(r.handle_id)) continue;
    seen.add(r.handle_id);
    out.push(r);
  }
  return out;
}
