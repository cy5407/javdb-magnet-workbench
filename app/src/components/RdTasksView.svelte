<script lang="ts">
  import {
    collectDownloadLinksFromRow,
    formatCompletedAt,
    rdErrorMessage,
  } from "../lib/rdSender";
  import type { PendingEntry, RdSendProgress } from "../lib/types";

  interface Props {
    rdHasToken: boolean;
    isRdSending: boolean;
    isCancelingSend: boolean;
    rdSendDone: { done: number; total: number };
    rdCompletedCount: number;
    rdPendingCount: number;
    rdErrorCount: number;
    rdRetryableErrorCount: number;
    rdDownloadLinkCount: number;
    rdDisplayRows: RdSendProgress[];
    pendingEntries: PendingEntry[];
    isRetryingPending: boolean;
    isMutatingPending: boolean;
    pendingMessage: { kind: "ok" | "info" | "error"; text: string } | null;
    flashKeys: Set<string>;
    downloadCount: number;
    onCancelRdSend: () => void;
    onCopyRdDownloads: () => void;
    onCopyRdRow: (row: RdSendProgress) => void;
    onCopyRdSingleLink: (rowKey: string, link: string, linkIndex: number) => void;
    onRetryFailedRd: () => void;
    onRetryRdRow: (handleId: string) => void;
    onRetryAllPending: () => void;
    onCancelRetry: () => void;
    onRefreshPending: () => void;
    onRetrySinglePending: (entry: PendingEntry) => void;
    onRemovePending: (torrentId: string) => void;
    onClearErrorPending: () => void;
    onClearAllPending: () => void;
    onGoToWorkspace: () => void;
    onGoToSettings: () => void;
    onGoToDownloads: () => void;
  }

  let {
    rdHasToken,
    isRdSending,
    isCancelingSend,
    rdSendDone,
    rdCompletedCount,
    rdPendingCount,
    rdErrorCount,
    rdRetryableErrorCount,
    rdDownloadLinkCount,
    rdDisplayRows,
    pendingEntries,
    isRetryingPending,
    isMutatingPending,
    pendingMessage,
    flashKeys,
    downloadCount,
    onCancelRdSend,
    onCopyRdDownloads,
    onCopyRdRow,
    onCopyRdSingleLink,
    onRetryFailedRd,
    onRetryRdRow,
    onRetryAllPending,
    onCancelRetry,
    onRefreshPending,
    onRetrySinglePending,
    onRemovePending,
    onClearErrorPending,
    onClearAllPending,
    onGoToWorkspace,
    onGoToSettings,
    onGoToDownloads,
  }: Props = $props();

  let subTab = $state<"progress" | "pending">("progress");
  let pendingErrorCount = $derived(
    pendingEntries.filter((e) => e.last_rd_status === "error").length,
  );
</script>

<div class="rd-stack">
  <section class="card rd-summary-bar">
    <div class="row between">
      <div class="row tight">
        <h2>Real-Debrid 任務佇列</h2>
        {#if rdSendDone.total > 0}
          <span class="badge" data-tone="info">{rdSendDone.done}/{rdSendDone.total}</span>
          <span class="badge" data-tone="ok">✓ 完成 {rdCompletedCount}</span>
          <span class="badge" data-tone="warn">⏳ 待處理 {rdPendingCount}</span>
          {#if rdErrorCount > 0}
            <span class="badge" data-tone="danger">✗ 錯誤 {rdErrorCount}</span>
          {/if}
        {/if}
      </div>
      <div class="row tight">
        <button type="button" class="btn-secondary btn-sm" onclick={onGoToDownloads}>
          前往本機下載（{downloadCount}）
        </button>
        {#if !rdHasToken}
          <button type="button" class="btn-secondary btn-sm" onclick={onGoToSettings}>
            設定 RD Token
          </button>
        {/if}
        {#if isRdSending}
          <button type="button" class="btn-danger btn-sm" onclick={onCancelRdSend} disabled={isCancelingSend}>
            {isCancelingSend ? "取消中…" : "取消"}
          </button>
        {/if}
        {#if rdRetryableErrorCount > 0}
          <button
            type="button"
            class="btn-secondary btn-sm btn-batch-retry"
            onclick={onRetryFailedRd}
            disabled={isRdSending || isRetryingPending || isMutatingPending || !rdHasToken}
            title={isRdSending ? "等待本次送出完成後可批次重試" : undefined}
          >
            批次重試失敗項（{rdRetryableErrorCount}）
          </button>
        {/if}
        <button
          type="button"
          class="btn-primary"
          class:flash-ok={flashKeys.has("rd-bulk")}
          onclick={onCopyRdDownloads}
          disabled={isRdSending || rdDownloadLinkCount === 0}
        >
          {flashKeys.has("rd-bulk") ? "已複製 ✓" : `複製 ${rdDownloadLinkCount} 條下載連結`}
        </button>
      </div>
    </div>
  </section>

  <div class="subtabs" role="tablist" aria-label="RD 任務分類">
    <button
      type="button"
      role="tab"
      aria-selected={subTab === "progress"}
      class:active={subTab === "progress"}
      onclick={() => (subTab = "progress")}
    >
      本次下載連結（{rdDisplayRows.length}）
    </button>
    <button
      type="button"
      role="tab"
      aria-selected={subTab === "pending"}
      class:active={subTab === "pending"}
      onclick={() => (subTab = "pending")}
    >
      待處理佇列（{pendingEntries.length}）
    </button>
  </div>

  {#if subTab === "progress"}
    {#if rdDisplayRows.length > 0}
      <section class="card">
        <div class="row between table-top">
          <h3>送至 Real-Debrid 進度</h3>
          <span class="muted small">下載連結：{rdDownloadLinkCount}（可貼到下載器，每行一個 URL）</span>
        </div>
        <div class="table-wrap">
          <table class="data-table rd-progress-table">
            <colgroup>
              <col class="col-code" />
              <col class="col-size" />
              <col class="col-status" />
              <col class="col-time" />
              <col class="col-links" />
            </colgroup>
            <thead>
              <tr>
                <th>番號</th>
                <th>大小</th>
                <th>狀態</th>
                <th title="本程式確認該項目完成的時間，非 Real-Debrid 伺服器實際完成下載的時刻">
                  完成時間（本程式確認）
                </th>
                <th>連結 / 訊息</th>
              </tr>
            </thead>
            <tbody>
              {#each rdDisplayRows as row (row.handle_id)}
                {@const completedText =
                  row.status === "completed" ? formatCompletedAt(row.completed_at) : "—"}
                <tr>
                  <td class="wrap-cell">{row.code}</td>
                  <td>{row.size_label || "—"}</td>
                  <td>
                    {#if row.status === "pending"}
                      <span class="badge">待送出</span>
                    {:else if row.status === "sending"}
                      <span class="badge" data-tone="info">送出中…</span>
                    {:else if row.status === "completed"}
                      <span class="badge" data-tone="ok">已完成</span>
                    {:else if row.status === "in_pending"}
                      <span class="badge" data-tone="warn">RD 處理中</span>
                    {:else if row.status === "error"}
                      <span class="badge" data-tone="danger">失敗</span>
                    {/if}
                  </td>
                  <td class="small" title={completedText === "—" ? undefined : row.completed_at}>
                    {completedText}
                  </td>
                  <td class="wrap-cell">
                    {#if row.status === "completed"}
                      {@const rowLinks = collectDownloadLinksFromRow(row)}
                      {#if rowLinks.length > 1}
                        <div class="row-bulk-copy">
                          <button
                            type="button"
                            class="btn-secondary btn-sm"
                            class:flash-ok={flashKeys.has(`rd-row-${row.handle_id}`)}
                            onclick={() => onCopyRdRow(row)}
                          >
                            {flashKeys.has(`rd-row-${row.handle_id}`)
                              ? "已複製 ✓"
                              : `複製此筆 ${rowLinks.length} 條`}
                          </button>
                        </div>
                      {/if}
                      <ul class="links-list">
                        {#each row.links as link, i}
                          <li class="link-item">
                            <div class="mono small link-filename">
                              {link.filename}
                              {#if link.filesize > 0}
                                <span class="muted">
                                  （{(link.filesize / 1024 / 1024 / 1024).toFixed(2)} GB）
                                </span>
                              {/if}
                            </div>
                            {#if link.download}
                              <div class="link-row">
                                <input
                                  type="text"
                                  class="mono small grow"
                                  readonly
                                  value={link.download}
                                  onfocus={(e) => (e.currentTarget as HTMLInputElement).select()}
                                  onclick={(e) => (e.currentTarget as HTMLInputElement).select()}
                                />
                                <button
                                  type="button"
                                  class="btn-secondary btn-sm"
                                  class:flash-ok={flashKeys.has(`rd-link-${row.handle_id}-${i}`)}
                                  onclick={() => onCopyRdSingleLink(row.handle_id, link.download, i)}
                                  aria-label={`複製 ${link.filename} 的下載連結`}
                                >
                                  {flashKeys.has(`rd-link-${row.handle_id}-${i}`) ? "已複製 ✓" : "複製"}
                                </button>
                              </div>
                            {/if}
                          </li>
                        {/each}
                      </ul>
                    {:else if row.status === "in_pending"}
                      <span class="muted small">已加入待處理佇列，可切換至「待處理佇列」重試</span>
                    {:else if row.status === "error"}
                      <div class="row tight error-cell">
                        <span class="small">{rdErrorMessage(row.error_code ?? "")}</span>
                        <button
                          type="button"
                          class="btn-secondary btn-sm"
                          onclick={() => onRetryRdRow(row.handle_id)}
                          disabled={isRdSending ||
                            isRetryingPending ||
                            isMutatingPending ||
                            !rdHasToken ||
                            row.error_code === "unknown_handle"}
                        >
                          重試
                        </button>
                      </div>
                    {/if}
                  </td>
                </tr>
              {/each}
            </tbody>
          </table>
        </div>
      </section>
    {:else}
      <div class="empty-state">
        <p>本次尚未送出任何 RD 任務。</p>
        <button type="button" class="btn-secondary" onclick={onGoToWorkspace}>前往「擷取與挑選」</button>
      </div>
    {/if}
  {:else}
    <section class="card">
      <div class="row between table-top">
        <div>
          <h3>待處理（Real-Debrid）</h3>
          <p class="hint">
            「全部重試（查 RD）」會逐筆查 RD 最新狀態；「重讀本機紀錄」只重讀 pending_torrents.json。
          </p>
        </div>
        <div class="row tight">
          <button
            type="button"
            class="btn-primary btn-sm"
            onclick={onRetryAllPending}
            disabled={isRdSending || isRetryingPending || isMutatingPending || pendingEntries.length === 0 || !rdHasToken}
          >
            {isRetryingPending ? "重試中…" : "全部重試（查 RD）"}
          </button>
          {#if isRetryingPending}
            <button type="button" class="btn-danger btn-sm" onclick={onCancelRetry}>取消</button>
          {/if}
          <button
            type="button"
            class="btn-secondary btn-sm"
            onclick={onRefreshPending}
            disabled={isRdSending || isRetryingPending || isMutatingPending}
            class:flash-ok={flashKeys.has("pending-refresh")}
          >
            {flashKeys.has("pending-refresh") ? "已重讀 ✓" : "重讀本機紀錄"}
          </button>
          {#if pendingErrorCount > 0}
            <button
              type="button"
              class="btn-secondary btn-sm"
              onclick={onClearErrorPending}
              disabled={isRdSending || isRetryingPending || isMutatingPending}
            >
              清除錯誤項（{pendingErrorCount}）
            </button>
          {/if}
          <button
            type="button"
            class="btn-danger btn-sm"
            onclick={onClearAllPending}
            disabled={isRdSending || isRetryingPending || isMutatingPending || pendingEntries.length === 0}
            class:flash-ok={flashKeys.has("pending-clear")}
          >
            {flashKeys.has("pending-clear") ? "已清空 ✓" : "全部清空"}
          </button>
        </div>
      </div>

      {#if pendingMessage}
        <p class="inline-msg pre-line" data-kind={pendingMessage.kind}>{pendingMessage.text}</p>
      {/if}

      {#if pendingEntries.length > 0}
        <div class="table-wrap pending-table">
          <table class="data-table rd-pending-table">
            <colgroup>
              <col class="col-code" />
              <col class="col-size" />
              <col class="col-rd-status" />
              <col class="col-progress" />
              <col class="col-strategy" />
              <col class="col-added" />
              <col class="col-action" />
            </colgroup>
            <thead>
              <tr>
                <th>番號</th>
                <th>大小</th>
                <th>RD 狀態</th>
                <th>進度</th>
                <th>策略</th>
                <th>新增</th>
                <th>動作</th>
              </tr>
            </thead>
            <tbody>
              {#each pendingEntries as p (p.torrent_id)}
                <tr>
                  <td class="wrap-cell">{p.code || "（無）"}</td>
                  <td>{p.size_label}</td>
                  <td class="wrap-cell">{p.last_rd_status || "—"}</td>
                  <td>{p.last_progress.toFixed(0)}%</td>
                  <td>{p.strategy}</td>
                  <td class="small muted">{p.added_at.slice(0, 10)}</td>
                  <td>
                    <div class="row tight">
                      <button
                        type="button"
                        class="btn-secondary btn-sm"
                        onclick={() => onRetrySinglePending(p)}
                        disabled={isRdSending || isRetryingPending || isMutatingPending || !rdHasToken}
                      >
                        重查
                      </button>
                      <button
                        type="button"
                        class="btn-ghost btn-sm"
                        onclick={() => onRemovePending(p.torrent_id)}
                        disabled={isRdSending || isRetryingPending || isMutatingPending}
                      >
                        移除
                      </button>
                    </div>
                  </td>
                </tr>
              {/each}
            </tbody>
          </table>
        </div>
      {:else}
        <p class="empty-state">目前沒有待處理的 Real-Debrid 項目。</p>
      {/if}
    </section>
  {/if}
</div>

<style>
  .rd-stack {
    display: flex;
    flex-direction: column;
    gap: 0.75rem;
    min-width: 0;
  }

  .rd-summary-bar {
    position: sticky;
    top: 0;
    z-index: 5;
    background: var(--surface-1);
    box-shadow: var(--shadow-md);
  }

  .btn-batch-retry {
    border-color: var(--color-accent);
    color: var(--color-accent);
  }

  .btn-batch-retry:hover:not(:disabled) {
    background: var(--color-accent-soft);
  }

  .table-top {
    margin-bottom: 0.65rem;
  }

  .pre-line {
    white-space: pre-line;
    margin-bottom: 0.65rem;
  }

  .pending-table {
    margin-top: 0.65rem;
  }

  .rd-progress-table {
    min-width: 36rem;
  }

  .rd-progress-table .col-code {
    width: 7.5rem;
  }

  .rd-progress-table .col-size {
    width: 6rem;
  }

  .rd-progress-table .col-status {
    width: 5.5rem;
  }

  .rd-progress-table .col-time {
    width: 9.5rem;
  }

  .rd-progress-table .col-links {
    width: auto;
  }

  .rd-pending-table {
    min-width: 34rem;
  }

  .rd-pending-table .col-code {
    width: auto;
  }

  .rd-pending-table .col-size {
    width: 6rem;
  }

  .rd-pending-table .col-rd-status {
    width: 7rem;
  }

  .rd-pending-table .col-progress {
    width: 4rem;
  }

  .rd-pending-table .col-strategy {
    width: 5.5rem;
  }

  .rd-pending-table .col-added {
    width: 6.5rem;
  }

  .rd-pending-table .col-action {
    width: 7.5rem;
  }

  .error-cell {
    align-items: center;
    justify-content: space-between;
  }

  .row-bulk-copy {
    margin-bottom: 0.35rem;
  }

  .links-list {
    list-style: none;
    margin: 0;
    padding: 0;
    display: flex;
    flex-direction: column;
    gap: 0.35rem;
  }

  .link-filename {
    overflow-wrap: anywhere;
    word-break: break-all;
  }

  .link-row {
    display: flex;
    gap: 0.35rem;
    align-items: center;
    margin-top: 0.15rem;
    min-width: 0;
  }

  .link-row input {
    min-width: 0;
    width: 100%;
  }
</style>
