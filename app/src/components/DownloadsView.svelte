<script lang="ts">
  import {
    MAX_DOWNLOAD_CONCURRENCY,
    MIN_DOWNLOAD_CONCURRENCY,
    type DownloadItem,
    type DownloadStatus,
  } from "../lib/downloadTypes";
  import {
    calcProgressPercent,
    collectAllDownloadUrls,
    downloadErrorMessage,
    downloadStatusLabel,
    formatEta,
    formatFileSize,
    formatSpeed,
    summarizeDownloads,
  } from "../lib/downloadUtils";

  interface Props {
    items: DownloadItem[];
    downloadDir: string;
    maxConcurrency: number;
    busyAction: boolean;
    statusMessage: { kind: "ok" | "info" | "error"; text: string } | null;
    flashKeys: Set<string>;
    onPickDir: () => void;
    onOpenDir: () => void;
    onChangeConcurrency: (n: number) => void;
    onStartAll: () => void;
    onPauseAll: () => void;
    onRetryFailed: () => void;
    onCopyAllLinks: () => void;
    onClearCompleted: () => void;
    onStartOne: (taskId: string) => void;
    onPauseOne: (taskId: string) => void;
    onCancelOne: (taskId: string, deletePart: boolean) => void;
    onRetryOne: (taskId: string) => void;
    onRemoveOne: (taskId: string) => void;
    onCopyOneLink: (taskId: string, url: string) => void;
    onGoToRdTasks: () => void;
  }

  let {
    items,
    downloadDir,
    maxConcurrency,
    busyAction,
    statusMessage,
    flashKeys,
    onPickDir,
    onOpenDir,
    onChangeConcurrency,
    onStartAll,
    onPauseAll,
    onRetryFailed,
    onCopyAllLinks,
    onClearCompleted,
    onStartOne,
    onPauseOne,
    onCancelOne,
    onRetryOne,
    onRemoveOne,
    onCopyOneLink,
    onGoToRdTasks,
  }: Props = $props();

  const concurrencyOptions = Array.from(
    { length: MAX_DOWNLOAD_CONCURRENCY - MIN_DOWNLOAD_CONCURRENCY + 1 },
    (_, idx) => MIN_DOWNLOAD_CONCURRENCY + idx,
  );

  let hasDownloadDir = $derived(downloadDir.trim().length > 0);
  let summary = $derived(summarizeDownloads(items));
  let allUrls = $derived(collectAllDownloadUrls(items));
  let startableCount = $derived(
    items.filter(
      (it) =>
        (it.status === "ready" || it.status === "paused") && it.download_url.trim().length > 0,
    ).length,
  );
  let retryableFailedCount = $derived(
    items.filter(
      (it) =>
        it.status === "failed" &&
        !(it.error_code === "unrestrict_failed" && it.download_url.trim().length === 0),
    ).length,
  );

  function statusTone(status: DownloadStatus): string | undefined {
    switch (status) {
      case "completed":
        return "ok";
      case "downloading":
      case "queued":
        return "info";
      case "paused":
        return "warn";
      case "failed":
        return "danger";
      default:
        return undefined;
    }
  }

  function displayFilename(item: DownloadItem): string {
    if (item.resolved_filename.trim().length > 0) return item.resolved_filename;
    if (item.filename.trim().length > 0) return item.filename;
    return "(未知檔名)";
  }

  function canStartItem(item: DownloadItem): boolean {
    return !busyAction && hasDownloadDir && item.download_url.trim().length > 0;
  }

  function canRetryItem(item: DownloadItem): boolean {
    return (
      !busyAction &&
      hasDownloadDir &&
      !(item.error_code === "unrestrict_failed" && item.download_url.trim().length === 0) &&
      item.download_url.trim().length > 0
    );
  }
</script>

<div class="downloads-stack">
  <section class="card">
    <div class="row between toolbar-top">
      <div class="row tight">
        <h2>本機下載佇列</h2>
        {#if summary.total > 0}
          <span class="badge" data-tone={summary.active > 0 ? "info" : undefined}>
            進行中 {summary.active}
          </span>
          <span class="badge" data-tone={summary.completed > 0 ? "ok" : undefined}>
            已完成 {summary.completed}
          </span>
          {#if summary.failed > 0}
            <span class="badge" data-tone="danger">失敗 {summary.failed}</span>
          {/if}
          {#if summary.totalSpeedBps > 0}
            <span class="badge" data-tone="info">{formatSpeed(summary.totalSpeedBps)}</span>
          {/if}
        {/if}
      </div>

      <div class="row tight">
        <label class="small muted" for="download-concurrency-select">最大並行數</label>
        <select
          id="download-concurrency-select"
          value={String(maxConcurrency)}
          disabled={busyAction}
          onchange={(e) => onChangeConcurrency(Number((e.currentTarget as HTMLSelectElement).value))}
        >
          {#each concurrencyOptions as n (n)}
            <option value={String(n)}>{n}</option>
          {/each}
        </select>
      </div>
    </div>

    <div class="row between dir-bar">
      <div class="row tight grow dir-display">
        <span class="small muted">下載資料夾：</span>
        {#if hasDownloadDir}
          <span class="mono small dir-path" title={downloadDir}>{downloadDir}</span>
          <button type="button" class="btn-secondary btn-sm" onclick={onPickDir} disabled={busyAction}>
            變更…
          </button>
          <button type="button" class="btn-secondary btn-sm" onclick={onOpenDir} disabled={busyAction}>
            開啟資料夾
          </button>
        {:else}
          <span class="badge" data-tone="warn">尚未選擇下載資料夾</span>
          <button type="button" class="btn-primary btn-sm" onclick={onPickDir} disabled={busyAction}>
            選擇資料夾…
          </button>
        {/if}
      </div>
    </div>

    <div class="row tight bulk-actions">
      <button
        type="button"
        class="btn-primary btn-sm"
        onclick={onStartAll}
        disabled={busyAction || !hasDownloadDir || startableCount === 0}
      >
        全部開始
      </button>
      <button
        type="button"
        class="btn-secondary btn-sm"
        onclick={onPauseAll}
        disabled={busyAction || summary.active === 0}
      >
        全部暫停
      </button>
      <button
        type="button"
        class="btn-secondary btn-sm"
        onclick={onRetryFailed}
        disabled={busyAction || !hasDownloadDir || retryableFailedCount === 0}
      >
        重試失敗項（{retryableFailedCount}）
      </button>
      <button
        type="button"
        class="btn-secondary btn-sm"
        class:flash-ok={flashKeys.has("dl-copy-all")}
        onclick={onCopyAllLinks}
        disabled={allUrls.length === 0}
      >
        {flashKeys.has("dl-copy-all") ? "已複製 ✓" : "複製全部連結"}
      </button>
      <button
        type="button"
        class="btn-ghost btn-sm"
        onclick={onClearCompleted}
        disabled={busyAction || summary.completed === 0}
      >
        清除已完成
      </button>
    </div>

    {#if statusMessage}
      <p class="inline-msg" data-kind={statusMessage.kind}>{statusMessage.text}</p>
    {/if}
  </section>

  {#if items.length === 0}
    <div class="empty-state">
      <p>尚無可下載的檔案</p>
      <button type="button" class="btn-secondary" onclick={onGoToRdTasks}>前往 RD 任務</button>
    </div>
  {:else}
    <section class="card">
      <div class="table-wrap">
        <table class="data-table downloads-table">
          <colgroup>
            <col class="col-code" />
            <col class="col-filename" />
            <col class="col-size" />
            <col class="col-progress" />
            <col class="col-actions" />
          </colgroup>
          <thead>
            <tr>
              <th>番號</th>
              <th>檔名</th>
              <th>大小</th>
              <th>狀態與進度</th>
              <th>動作</th>
            </tr>
          </thead>
          <tbody>
            {#each items as item (item.task_id)}
              {@const nameText = displayFilename(item)}
              {@const percent = calcProgressPercent(item.downloaded_bytes, item.total_bytes)}
              {@const hasUrl = item.download_url.trim().length > 0}
              <tr>
                <td class="wrap-cell">{item.code || "—"}</td>
                <td>
                  <span class="mono small filename-ellipsis" title={nameText}>{nameText}</span>
                </td>
                <td class="small">
                  {item.total_bytes > 0 ? formatFileSize(item.total_bytes) : "未知"}
                </td>
                <td>
                  <div class="progress-stack">
                    <div class="row tight status-line">
                      <span class="badge" data-tone={statusTone(item.status)}>
                        {downloadStatusLabel(item.status)}
                      </span>
                      <span class="small muted">
                        {formatFileSize(item.downloaded_bytes)}
                        / {item.total_bytes > 0 ? formatFileSize(item.total_bytes) : "—"}
                        {#if item.total_bytes > 0}
                          （{percent.toFixed(1)}%）
                        {/if}
                      </span>
                      {#if item.status === "downloading"}
                        <span class="small mono">{formatSpeed(item.speed_bps)}</span>
                        <span class="small muted">剩餘 {formatEta(item.eta_secs)}</span>
                      {/if}
                    </div>
                    <div
                      class="progress-track"
                      role="progressbar"
                      aria-label={`${nameText} 下載進度`}
                      aria-valuenow={Math.round(percent)}
                      aria-valuemin={0}
                      aria-valuemax={100}
                    >
                      <div class="progress-fill" style:width={`${percent}%`}></div>
                    </div>
                    {#if item.status === "failed" || item.error_code}
                      <p class="err-text">
                        {downloadErrorMessage(item.error_code, item.error_message)}
                      </p>
                    {/if}
                  </div>
                </td>
                <td>
                  <div class="row tight action-group">
                    {#if item.status === "ready"}
                      <button
                        type="button"
                        class="btn-primary btn-sm"
                        onclick={() => onStartOne(item.task_id)}
                        disabled={!canStartItem(item)}
                      >
                        下載
                      </button>
                    {:else if item.status === "paused"}
                      <button
                        type="button"
                        class="btn-primary btn-sm"
                        onclick={() => onStartOne(item.task_id)}
                        disabled={!canStartItem(item)}
                      >
                        繼續
                      </button>
                      <button
                        type="button"
                        class="btn-danger btn-sm"
                        onclick={() => onCancelOne(item.task_id, false)}
                        disabled={busyAction}
                      >
                        取消
                      </button>
                      {#if item.downloaded_bytes > 0}
                        <button
                          type="button"
                          class="btn-danger btn-sm"
                          title="取消下載並刪除 .part 暫存檔"
                          onclick={() => onCancelOne(item.task_id, true)}
                          disabled={busyAction}
                        >
                          清除暫存
                        </button>
                      {/if}
                    {:else if item.status === "queued" || item.status === "downloading"}
                      <button
                        type="button"
                        class="btn-secondary btn-sm"
                        onclick={() => onPauseOne(item.task_id)}
                        disabled={busyAction}
                      >
                        暫停
                      </button>
                      <button
                        type="button"
                        class="btn-danger btn-sm"
                        onclick={() => onCancelOne(item.task_id, false)}
                        disabled={busyAction}
                      >
                        取消
                      </button>
                      <button
                        type="button"
                        class="btn-danger btn-sm"
                        title="取消下載並刪除 .part 暫存檔"
                        onclick={() => onCancelOne(item.task_id, true)}
                        disabled={busyAction}
                      >
                        清除暫存
                      </button>
                    {:else if item.status === "failed" || item.status === "cancelled"}
                      <button
                        type="button"
                        class="btn-primary btn-sm"
                        onclick={() => onRetryOne(item.task_id)}
                        disabled={!canRetryItem(item)}
                      >
                        重試
                      </button>
                    {/if}

                    {#if hasUrl}
                      <button
                        type="button"
                        class="btn-secondary btn-sm"
                        class:flash-ok={flashKeys.has(`dl-link-${item.task_id}`)}
                        onclick={() => onCopyOneLink(item.task_id, item.download_url)}
                      >
                        {flashKeys.has(`dl-link-${item.task_id}`) ? "已複製 ✓" : "複製連結"}
                      </button>
                    {/if}

                    {#if item.status !== "queued" && item.status !== "downloading"}
                      <button
                        type="button"
                        class="btn-ghost btn-sm"
                        onclick={() => onRemoveOne(item.task_id)}
                        disabled={busyAction}
                      >
                        移除
                      </button>
                    {/if}
                  </div>
                </td>
              </tr>
            {/each}
          </tbody>
        </table>
      </div>
    </section>
  {/if}
</div>

<style>
  .downloads-stack {
    display: flex;
    flex-direction: column;
    gap: 0.75rem;
    min-width: 0;
  }

  .toolbar-top {
    margin-bottom: 0.6rem;
  }

  .dir-bar {
    margin-bottom: 0.65rem;
  }

  .dir-display {
    min-width: 0;
  }

  .dir-path {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    max-width: 34rem;
  }

  .bulk-actions {
    padding-top: 0.2rem;
  }

  .downloads-table {
    min-width: 44rem;
  }

  .downloads-table .col-code {
    width: 6.5rem;
  }

  .downloads-table .col-filename {
    width: 26%;
  }

  .downloads-table .col-size {
    width: 5.5rem;
  }

  .downloads-table .col-progress {
    width: auto;
  }

  .downloads-table .col-actions {
    width: 14rem;
  }

  .filename-ellipsis {
    display: block;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .progress-stack {
    display: flex;
    flex-direction: column;
    gap: 0.3rem;
    min-width: 0;
  }

  .status-line {
    gap: 0.4rem;
  }

  .action-group {
    gap: 0.3rem;
  }
</style>
