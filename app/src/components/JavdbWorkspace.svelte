<script lang="ts">
  import { isManualGroup } from "../lib/magnetUtils";
  import { classifyRow, rdBadge, type RdCandidate, type RdPickTier, type RdRowClass } from "../lib/rdPriority";
  import type {
    FilterState,
    GroupPick,
    MagnetRow,
    ScrapedGroup,
    SortColumn,
    SortDirection,
  } from "../lib/types";
  import type { RdSendItem } from "../lib/rdSender";

  interface Props {
    urlBatch: string;
    isScraping: boolean;
    scrapeProgress: { done: number; total: number };
    groups: ScrapedGroup[];
    webGroups: ScrapedGroup[];
    okCount: number;
    errCount: number;
    webVisibleMagnets: number;
    totalRawMagnets: number;
    allVisibleRows: MagnetRow[];
    selectableMagnets: number;
    selectedMagnets: number;
    webHandleIds: Set<string>;
    filter: FilterState;
    minSizeInput: string;
    maxSizeInput: string;
    sortColumn: SortColumn | null;
    sortDirection: SortDirection;
    collapsed: Record<string, boolean>;
    selectedHandles: Record<string, boolean>;
    rdPickByGroup: Map<string, RdCandidate>;
    rowClassByHandle: Map<string, RdRowClass>;
    rdHasToken: boolean;
    isRdSending: boolean;
    isRetryingPending: boolean;
    sendPlanOpen: boolean;
    sendButtonLabel: string;
    rdSendTriage: {
      items: RdSendItem[];
      highItems: RdSendItem[];
      low: number;
      unrated: number;
    };
    flashKeys: Set<string>;
    processedRows: (g: ScrapedGroup) => MagnetRow[];
    selectedInRows: (rows: MagnetRow[]) => number;
    rdPickTitle: (tier: RdPickTier) => string;
    onUrlBatchChange: (v: string) => void;
    onStartScrape: () => void;
    onCancelScrape: () => void;
    onClearResults: () => void;
    onOpenQuickPaste: () => void;
    onCommitMinSize: (v: string) => void;
    onCommitMaxSize: (v: string) => void;
    onSetGroupPick: (p: GroupPick) => void;
    onResetFilter: () => void;
    onToggleSort: (col: SortColumn) => void;
    onToggleCollapsed: (url: string) => void;
    onSetRowSelected: (handleId: string, selected: boolean) => void;
    onSetRowsSelected: (rows: MagnetRow[], selected: boolean) => void;
    onSelectOnlyRows: (rows: MagnetRow[]) => void;
    onSelectRdCandidatesOnly: () => void;
    onClearSelection: () => void;
    onCopyOne: (handleId: string, label: string) => void;
    onCopySelected: () => void;
    onSendSelectedToRd: () => void;
    onConfirmSend: (scope: "all" | "high") => void;
    onCancelSendPlan: () => void;
    onGoToSettings: () => void;
  }

  let {
    urlBatch,
    isScraping,
    scrapeProgress,
    groups,
    webGroups,
    okCount,
    errCount,
    webVisibleMagnets,
    totalRawMagnets,
    allVisibleRows,
    selectableMagnets,
    selectedMagnets,
    webHandleIds,
    filter = $bindable(),
    minSizeInput,
    maxSizeInput,
    sortColumn,
    sortDirection,
    collapsed,
    selectedHandles,
    rdPickByGroup,
    rowClassByHandle,
    rdHasToken,
    isRdSending,
    isRetryingPending,
    sendPlanOpen,
    sendButtonLabel,
    rdSendTriage,
    flashKeys,
    processedRows,
    selectedInRows,
    rdPickTitle,
    onUrlBatchChange,
    onStartScrape,
    onCancelScrape,
    onClearResults,
    onOpenQuickPaste,
    onCommitMinSize,
    onCommitMaxSize,
    onSetGroupPick,
    onResetFilter,
    onToggleSort,
    onToggleCollapsed,
    onSetRowSelected,
    onSetRowsSelected,
    onSelectOnlyRows,
    onSelectRdCandidatesOnly,
    onClearSelection,
    onCopyOne,
    onCopySelected,
    onSendSelectedToRd,
    onConfirmSend,
    onCancelSendPlan,
    onGoToSettings,
  }: Props = $props();

  let scrapeInputOpen = $state(true);

  let showUrlTextarea = $derived(!isScraping && scrapeInputOpen);
  let scrapePercent = $derived(
    scrapeProgress.total > 0 ? Math.round((scrapeProgress.done / scrapeProgress.total) * 100) : 0,
  );

  function sortIndicator(col: SortColumn): string {
    if (sortColumn !== col) return "";
    return sortDirection === "asc" ? " ▲" : " ▼";
  }
</script>

<div class="workspace-stack">
  <section class="card">
    <div class="row between">
      <div class="row tight">
        <h2>批次擷取</h2>
        {#if scrapeProgress.total > 0}
          <span class="badge" data-tone={isScraping ? "info" : "ok"}>
            {scrapeProgress.done}/{scrapeProgress.total}
          </span>
          <span class="muted small">✓ {okCount}</span>
          {#if errCount > 0}
            <span class="err-inline small">✗ {errCount}</span>
          {/if}
          <span class="muted small">磁力：{webVisibleMagnets} / {totalRawMagnets}</span>
        {/if}
      </div>
      <div class="row tight">
        {#if !isScraping}
          <button
            type="button"
            class="btn-ghost btn-sm"
            onclick={() => (scrapeInputOpen = !scrapeInputOpen)}
          >
            {scrapeInputOpen ? "▴ 收合輸入" : "▾ 展開輸入"}
          </button>
        {/if}
        {#if groups.length > 0}
          <button
            type="button"
            class="btn-secondary btn-sm"
            onclick={onClearResults}
            disabled={isRdSending || isRetryingPending}
            class:flash-ok={flashKeys.has("scrape-clear")}
          >
            {flashKeys.has("scrape-clear") ? "已清空 ✓" : "清空全部結果（含手貼）"}
          </button>
        {/if}
      </div>
    </div>

    {#if isScraping}
      <div class="scrape-compact">
        <div class="progress-track">
          <div class="progress-fill" style:width={`${scrapePercent}%`}></div>
        </div>
        <div class="row between">
          <span class="muted small">擷取中 {scrapeProgress.done} / {scrapeProgress.total}…</span>
          <button type="button" class="btn-danger btn-sm" onclick={onCancelScrape}>取消</button>
        </div>
      </div>
    {:else if showUrlTextarea}
      <p class="hint">
        貼上 JavDB 或色花堂網址，每行一個。以 <code>#</code> 開頭或非 <code>https://javdb.com</code> / <code>https://sehuatang.org</code> 的行會被自動忽略；要貼 <code>magnet:</code> 或 <code>ed2k://</code> 請用右上角「+ 快速貼上」。
      </p>
      <textarea
        class="code-input url-input"
        value={urlBatch}
        oninput={(e) => onUrlBatchChange((e.currentTarget as HTMLTextAreaElement).value)}
        rows="4"
        spellcheck="false"
        placeholder="https://javdb.com/v/...&#10;https://www.sehuatang.org/forum.php?mod=viewthread&tid=..."
      ></textarea>
      <div class="row actions-row">
        <button type="button" class="btn-primary" onclick={onStartScrape} disabled={isScraping}>
          開始擷取
        </button>
        <button type="button" class="btn-secondary" onclick={onOpenQuickPaste}>
          + 貼上 magnet / ed2k
        </button>
      </div>
    {/if}

    {#if webGroups.length > 0}
      <ul class="outcomes">
        {#each webGroups as g, i (g.url)}
          <li class="outcome" data-status={g.status}>
            <span class="dot"></span>
            <strong>{g.result ? g.result.code || "（無番號）" : `#${i + 1}`}</strong>
            <span class="muted small url-text">{g.url}</span>
            {#if g.status === "error"}
              <span class="err-inline small">錯誤：{g.error}</span>
            {:else if g.result}
              <span class="muted small">{g.result.magnet_count} 個磁力</span>
            {:else}
              <span class="muted small">{g.status === "fetching" ? "擷取中…" : "等待中…"}</span>
            {/if}
          </li>
        {/each}
      </ul>
    {/if}
  </section>

  <section class="selection-area">
    {#if groups.length > 0}
      <div class="sticky-filter card">
        <div class="row between filter-top">
          <div class="row tight">
            <strong>每個番號選取 Magnet</strong>
            <span class="muted small">已勾選 {selectedMagnets} / {selectableMagnets}</span>
          </div>
          <div class="row tight">
            <button type="button" class="btn-secondary btn-sm" onclick={() => onSetRowsSelected(allVisibleRows, true)}>
              勾選目前顯示
            </button>
            <button type="button" class="btn-secondary btn-sm" onclick={() => onSelectOnlyRows(allVisibleRows)}>
              只勾選目前顯示
            </button>
            <button type="button" class="btn-secondary btn-sm" onclick={onSelectRdCandidatesOnly}>
              只勾選 RD 優先候選
            </button>
            <button type="button" class="btn-ghost btn-sm" onclick={() => onSetRowsSelected(allVisibleRows, false)}>
              取消目前顯示
            </button>
          </div>
        </div>

        <div class="filter-controls">
          <label class="filter-field">
            <span class="muted small">關鍵字</span>
            <input type="text" bind:value={filter.keyword} placeholder="番號 / 大小 / 標籤 / 日期" />
          </label>
          <label class="check-field small">
            <input type="checkbox" bind:checked={filter.hd_only} />
            只顯示高清
          </label>
          <label class="filter-field num-field">
            <span class="muted small">最小 GB</span>
            <input
              type="number"
              min="0"
              step="0.1"
              value={minSizeInput}
              onchange={(e) => onCommitMinSize((e.currentTarget as HTMLInputElement).value)}
            />
          </label>
          <label class="filter-field num-field">
            <span class="muted small">最大 GB</span>
            <input
              type="number"
              min="0"
              step="0.1"
              value={maxSizeInput}
              onchange={(e) => onCommitMaxSize((e.currentTarget as HTMLInputElement).value)}
            />
          </label>
          <label class="filter-field">
            <span class="muted small">每組只留</span>
            <select
              value={filter.group_pick}
              onchange={(e) => onSetGroupPick((e.currentTarget as HTMLSelectElement).value as GroupPick)}
            >
              <option value="all">全部</option>
              <option value="rd_ready">RD 命中優先</option>
              <option value="largest">最大檔</option>
              <option value="smallest">最小檔</option>
              <option value="fewest_files">檔案最少</option>
            </select>
          </label>
          <button type="button" class="btn-ghost btn-sm" onclick={onResetFilter}>重置</button>
        </div>
      </div>

      <ul class="groups-list">
        {#each groups as g, i (g.url)}
          {@const rows = processedRows(g)}
          {@const isCollapsed = collapsed[g.url] === true}
          {@const rdPick = isManualGroup(g) ? undefined : rdPickByGroup.get(g.url)}
          <li class="card group-card" data-status={g.status}>
            <header class="group-header">
              <div class="row tight">
                <button
                  type="button"
                  class="btn-ghost btn-sm"
                  onclick={() => onToggleCollapsed(g.url)}
                  aria-label={isCollapsed ? "展開" : "收合"}
                  disabled={!g.result}
                >
                  {isCollapsed ? "▶" : "▼"}
                </button>
                <strong>{g.result ? g.result.code || "（無番號）" : `#${i + 1}`}</strong>
                <span class="muted small url-text">{g.url}</span>
                {#if g.result}
                  <span class="muted small">
                    — 顯示 {rows.length} / 共 {g.result.magnet_count} 個磁力；已勾 {selectedInRows(g.result.magnets)}
                  </span>
                {/if}
              </div>
              {#if g.result}
                <div class="row tight">
                  <button type="button" class="btn-secondary btn-sm" onclick={() => onSetRowsSelected(rows, true)}>
                    勾選本組顯示
                  </button>
                  <button type="button" class="btn-ghost btn-sm" onclick={() => onSetRowsSelected(rows, false)}>
                    取消本組顯示
                  </button>
                </div>
              {/if}
            </header>

            {#if g.status === "fetching"}
              <p class="muted small">擷取中…</p>
            {:else if g.status === "error"}
              <p class="err-text">錯誤：{g.error}</p>
            {:else if g.result && !isCollapsed}
              {#if g.result.title}
                <p class="muted small group-title">{g.result.title}</p>
              {/if}
              {#if g.result.magnets.length === 0}
                <p class="muted small">（此組沒有磁力）</p>
              {:else if rows.length === 0}
                <p class="muted small">（沒有符合篩選條件的磁力）</p>
              {:else}
                <div class="table-wrap">
                  <table class="data-table javdb-table">
                    <colgroup>
                      <col class="col-check" />
                      <col class="col-name" />
                      <col class="col-size" />
                      <col class="col-tags" />
                      <col class="col-date" />
                      <col class="col-magnet" />
                      <col class="col-action" />
                    </colgroup>
                    <thead>
                      <tr>
                        <th>送 RD</th>
                        <th>
                          <button type="button" class="th-sort" onclick={() => onToggleSort("name")}>
                            番號{sortIndicator("name")}
                          </button>
                        </th>
                        <th>
                          <button type="button" class="th-sort" onclick={() => onToggleSort("size")}>
                            大小{sortIndicator("size")}
                          </button>
                        </th>
                        <th>
                          <button type="button" class="th-sort" onclick={() => onToggleSort("tags")}>
                            標籤{sortIndicator("tags")}
                          </button>
                        </th>
                        <th>
                          <button type="button" class="th-sort" onclick={() => onToggleSort("date")}>
                            日期{sortIndicator("date")}
                          </button>
                        </th>
                        <th>遮蔽磁力</th>
                        <th>動作</th>
                      </tr>
                    </thead>
                    <tbody>
                      {#each rows as m (m.handle_id)}
                        {@const rdCls = rowClassByHandle.get(m.handle_id) ?? classifyRow(m)}
                        {@const rdMark = rdBadge(rdCls)}
                        <tr
                          title="雙擊複製磁力連結"
                          ondblclick={() => onCopyOne(m.handle_id, m.name || g.result!.code)}
                        >
                          <td>
                            <input
                              type="checkbox"
                              checked={selectedHandles[m.handle_id] === true}
                              onclick={(e) => e.stopPropagation()}
                              ondblclick={(e) => e.stopPropagation()}
                              onchange={(e) =>
                                onSetRowSelected(
                                  m.handle_id,
                                  (e.currentTarget as HTMLInputElement).checked,
                                )}
                              aria-label={`選取 ${m.name || g.result!.code}`}
                            />
                          </td>
                          <td class="wrap-cell">
                            {m.name}
                            {#if isManualGroup(g) && webHandleIds.has(m.handle_id)}
                              <span
                                class="badge"
                                title="這個手貼 magnet 的 BTIH 已存在於網頁擷取結果；勾選狀態共用，RD 只會送一次。"
                              >＝網頁同筆</span>
                            {/if}
                            {#if rdMark}
                              <span class="badge" data-rd={rdCls} title={rdMark.title}>{rdMark.text}</span>
                            {/if}
                            {#if rdPick && rdPick.row.handle_id === m.handle_id}
                              <span class="badge" data-tone="warn" title={rdPickTitle(rdPick.tier)}>★</span>
                            {/if}
                          </td>
                          <td class="wrap-cell">{m.size}</td>
                          <td class="wrap-cell">{m.tags.join(", ")}</td>
                          <td>{m.date}</td>
                          <td class="mono small wrap-cell">{m.magnet_redacted}</td>
                          <td>
                            <button
                              type="button"
                              class="btn-secondary btn-sm"
                              onclick={() => onCopyOne(m.handle_id, m.name || g.result!.code)}
                              class:flash-ok={flashKeys.has(`magnet-copy-${m.handle_id}`)}
                            >
                              {flashKeys.has(`magnet-copy-${m.handle_id}`) ? "已複製 ✓" : "複製"}
                            </button>
                          </td>
                        </tr>
                      {/each}
                    </tbody>
                  </table>
                </div>
              {/if}
            {/if}
          </li>
        {/each}
      </ul>
    {:else if !isScraping}
      <p class="empty-state">
        尚無磁力結果 — 在上方貼上 JavDB 網址後按<strong>開始擷取</strong>，或點右上角<strong>+ 快速貼上</strong>直接匯入 <code>magnet:</code> / <code>ed2k://</code>。
      </p>
    {/if}
  </section>

  {#if selectedMagnets > 0 || sendPlanOpen}
    <div class="bulk-bar-wrap" role="region" aria-label="批次送出操作列">
      {#if sendPlanOpen}
        <div class="bulk-popover">
          <div class="row between">
            <div>
              <strong>送出前確認：{rdSendTriage.items.length} 筆</strong>
              <p class="hint">
                高機率 {rdSendTriage.highItems.length}／低機率 {rdSendTriage.low}／未判定 {rdSendTriage.unrated}。機率由本機推測，低機率仍可能命中。
              </p>
            </div>
            <div class="row tight">
              <button type="button" class="btn-primary btn-sm" onclick={() => onConfirmSend("all")}>
                全部送出（{rdSendTriage.items.length}）
              </button>
              <button
                type="button"
                class="btn-secondary btn-sm"
                onclick={() => onConfirmSend("high")}
                disabled={rdSendTriage.highItems.length === 0}
                title={rdSendTriage.highItems.length === 0 ? "這批沒有高機率候選" : ""}
              >
                只送高機率（{rdSendTriage.highItems.length}）
              </button>
              <button type="button" class="btn-ghost btn-sm" onclick={onCancelSendPlan}>取消送出</button>
            </div>
          </div>
        </div>
      {/if}

      <div class="bulk-bar">
        <div class="row tight">
          <strong>已勾選 {selectedMagnets} 筆</strong>
          {#if !rdHasToken}
            <span class="muted small">尚未設定 RD Token</span>
            <button type="button" class="btn-ghost btn-sm" onclick={onGoToSettings}>
              前往設定 Token
            </button>
          {/if}
        </div>
        <div class="row tight">
          <button
            type="button"
            class="btn-secondary btn-sm"
            onclick={onCopySelected}
            disabled={selectedMagnets === 0}
            class:flash-ok={flashKeys.has("magnet-copy-selected")}
          >
            {flashKeys.has("magnet-copy-selected") ? "已複製 ✓" : `複製已勾選（${selectedMagnets}）`}
          </button>
          <button
            type="button"
            class="btn-primary btn-sm"
            onclick={onSendSelectedToRd}
            disabled={isRdSending || isRetryingPending || selectedMagnets === 0 || !rdHasToken || sendPlanOpen}
            title={rdHasToken ? "" : "請先設定 RD Token"}
          >
            {isRdSending ? "送出中…" : sendButtonLabel}
          </button>
          <button
            type="button"
            class="btn-ghost btn-sm"
            onclick={onClearSelection}
            title="取消所有勾選"
            aria-label="取消所有勾選"
          >
            ✕
          </button>
        </div>
      </div>
    </div>
  {/if}
</div>

<style>
  .workspace-stack {
    display: flex;
    flex-direction: column;
    gap: 0.9rem;
    min-width: 0;
  }

  .javdb-table {
    min-width: 42rem;
  }

  .javdb-table .col-check {
    width: 3.4rem;
  }

  .javdb-table .col-name {
    width: 22%;
  }

  .javdb-table .col-size {
    width: 7.5rem;
  }

  .javdb-table .col-tags {
    width: 6rem;
  }

  .javdb-table .col-date {
    width: 6.5rem;
  }

  .javdb-table .col-magnet {
    width: auto;
  }

  .javdb-table .col-action {
    width: 5.2rem;
  }

  .url-input {
    margin-top: 0.55rem;
  }

  .actions-row {
    margin-top: 0.55rem;
  }

  .scrape-compact {
    display: flex;
    flex-direction: column;
    gap: 0.4rem;
    margin-top: 0.55rem;
  }

  .outcomes {
    list-style: none;
    margin: 0.65rem 0 0;
    padding: 0;
    display: flex;
    flex-direction: column;
    gap: 0.3rem;
  }

  .outcome {
    display: flex;
    align-items: center;
    gap: 0.45rem;
    flex-wrap: wrap;
    font-size: 0.85rem;
  }

  .outcome .dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: var(--color-muted);
  }

  .outcome[data-status="ok"] .dot {
    background: var(--color-ok);
  }

  .outcome[data-status="error"] .dot {
    background: var(--color-danger);
  }

  .outcome[data-status="fetching"] .dot {
    background: var(--color-accent);
  }

  .err-inline {
    color: var(--color-danger);
  }

  .url-text {
    word-break: break-all;
  }

  .sticky-filter {
    position: sticky;
    top: 0;
    z-index: 10;
    display: flex;
    flex-direction: column;
    gap: 0.55rem;
  }

  .filter-controls {
    display: flex;
    flex-wrap: wrap;
    gap: 0.6rem;
    align-items: flex-end;
  }

  .filter-field {
    display: flex;
    flex-direction: column;
    gap: 0.2rem;
  }

  .num-field input {
    width: 5.5rem;
  }

  .check-field {
    display: inline-flex;
    align-items: center;
    gap: 0.35rem;
    padding-bottom: 0.35rem;
  }

  .groups-list {
    list-style: none;
    margin: 0.75rem 0 0;
    padding: 0;
    display: flex;
    flex-direction: column;
    gap: 0.75rem;
  }

  .group-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.5rem;
    flex-wrap: wrap;
    margin-bottom: 0.5rem;
  }

  .group-title {
    margin: 0 0 0.5rem;
  }
</style>
