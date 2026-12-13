<script lang="ts">
  import { p115ErrorMessage } from "../lib/p115Sender";
  import type {
    Ed2kRow,
    P115CircuitBreakCode,
    P115OfflineItemResult,
    P115TaskListResult,
    P115TaskStatus,
  } from "../lib/types";

  interface Props {
    p115HasCookies: boolean;
    ed2kRows: Ed2kRow[];
    ed2kSelectedCount: number;
    selectedEd2kHandles: Record<string, boolean>;
    p115ItemStatus: Record<string, P115OfflineItemResult | { status: "unknown" }>;
    isP115Sending: boolean;
    isCancelingP15Send: boolean;
    p115SendMessage: { kind: "ok" | "info" | "error"; text: string } | null;
    p115CircuitBreak: P115CircuitBreakCode | null;
    p115WpPathIdInput: string;
    p115WpPathIdError: string | null;
    p115WpPathIdMessage: { kind: "ok" | "info" | "error"; text: string } | null;
    settingsWriteBusy: boolean;
    p115TaskList: P115TaskListResult | null;
    p115TaskPage: number;
    p115TasksLoading: boolean;
    p115TasksMessage: { kind: "ok" | "info" | "error"; text: string } | null;
    flashKeys: Set<string>;
    formatBytes: (n: number) => string;
    onWpPathIdChange: (v: string) => void;
    onSaveDefaultWpPathId: () => void;
    onOpenQuickPaste: () => void;
    onToggleSelectAll: (checked: boolean) => void;
    onSetRowSelected: (handleId: string, checked: boolean) => void;
    onRemoveRow: (handleId: string) => void;
    onSendSelected: () => void;
    onCancelSend: () => void;
    onClearQueue: () => void;
    onLoadTasks: (page?: number) => void;
    onGoToSettings: () => void;
  }

  let {
    p115HasCookies,
    ed2kRows,
    ed2kSelectedCount,
    selectedEd2kHandles,
    p115ItemStatus,
    isP115Sending,
    isCancelingP15Send,
    p115SendMessage,
    p115CircuitBreak,
    p115WpPathIdInput,
    p115WpPathIdError,
    p115WpPathIdMessage,
    settingsWriteBusy,
    p115TaskList,
    p115TaskPage,
    p115TasksLoading,
    p115TasksMessage,
    flashKeys,
    formatBytes,
    onWpPathIdChange,
    onSaveDefaultWpPathId,
    onOpenQuickPaste,
    onToggleSelectAll,
    onSetRowSelected,
    onRemoveRow,
    onSendSelected,
    onCancelSend,
    onClearQueue,
    onLoadTasks,
    onGoToSettings,
  }: Props = $props();

  let subTab = $state<"queue" | "cloud">("queue");

  let allSelected = $derived(ed2kRows.length > 0 && ed2kSelectedCount === ed2kRows.length);

  function taskStatusMeta(status: P115TaskStatus): { label: string; tone: string } {
    switch (status) {
      case "completed":
        return { label: "已完成", tone: "ok" };
      case "downloading":
        return { label: "下載中", tone: "info" };
      case "parsing":
        return { label: "解析中", tone: "warn" };
      case "queued":
        return { label: "排隊中", tone: "muted" };
      case "failed":
        return { label: "失敗", tone: "danger" };
      default:
        return { label: "未知", tone: "muted" };
    }
  }
</script>

<div class="p115-stack">
  <section class="card">
    <div class="row between toolbar-row">
      <div class="row tight grow wp-group">
        <label class="small" for="p115-wp-path-id-input">
          目標資料夾 ID（<code>wp_path_id</code>）
        </label>
        <input
          id="p115-wp-path-id-input"
          type="text"
          class="grow wp-input"
          value={p115WpPathIdInput}
          oninput={(e) => onWpPathIdChange((e.currentTarget as HTMLInputElement).value)}
          placeholder="留空＝預設雲下載；填 115 網址 cid= 後的純數字"
          spellcheck="false"
          disabled={isP115Sending}
        />
        <button
          type="button"
          class="btn-secondary btn-sm"
          onclick={onSaveDefaultWpPathId}
          disabled={settingsWriteBusy || isP115Sending || p115WpPathIdError !== null}
          class:flash-ok={flashKeys.has("p115-wp-save")}
        >
          {flashKeys.has("p115-wp-save") ? "已存為預設 ✓" : "存為預設"}
        </button>
      </div>
      <button type="button" class="btn-primary btn-sm" onclick={onOpenQuickPaste}>
        + 貼上 ed2k
      </button>
    </div>

    {#if p115WpPathIdError}
      <p class="err-text">{p115WpPathIdError}</p>
    {/if}
    {#if p115WpPathIdMessage}
      <p class="inline-msg" data-kind={p115WpPathIdMessage.kind}>{p115WpPathIdMessage.text}</p>
    {/if}

    {#if !p115HasCookies}
      <div class="inline-msg" data-kind="error">
        <div class="row between">
          <span>尚未登入 115 帳號，無法送出離線任務或查詢雲端進度。</span>
          <button type="button" class="btn-secondary btn-sm" onclick={onGoToSettings}>
            前往設定登入 115
          </button>
        </div>
      </div>
    {/if}

    {#if p115CircuitBreak}
      <div class="inline-msg" data-kind="error">
        <strong>熔斷中止（{p115CircuitBreak}）：</strong>{p115ErrorMessage(p115CircuitBreak)}
        {#if p115CircuitBreak === "p115_auth_expired"}
          <div class="row circuit-action">
            <button type="button" class="btn-secondary btn-sm" onclick={onGoToSettings}>
              前往設定重新登入
            </button>
          </div>
        {/if}
      </div>
    {/if}

    {#if p115SendMessage}
      <p class="inline-msg" data-kind={p115SendMessage.kind}>{p115SendMessage.text}</p>
    {/if}
  </section>

  <div class="subtabs" role="tablist" aria-label="115 離線視圖">
    <button
      type="button"
      role="tab"
      aria-selected={subTab === "queue"}
      class:active={subTab === "queue"}
      onclick={() => (subTab = "queue")}
    >
      待送清單（{ed2kRows.length}）
    </button>
    <button
      type="button"
      role="tab"
      aria-selected={subTab === "cloud"}
      class:active={subTab === "cloud"}
      onclick={() => (subTab = "cloud")}
    >
      雲端離線進度
    </button>
  </div>

  {#if subTab === "queue"}
    {#if ed2kRows.length > 0}
      <section class="card">
        <div class="row between table-top">
          <span class="muted small">
            採嚴格循序（併發 1）、每批 ≤ 20 筆並間隔 2–3.5 秒送出；遇風控或登入失效立即熔斷保留剩餘清單。
          </span>
          <button
            type="button"
            class="btn-ghost btn-sm"
            onclick={onClearQueue}
            disabled={isP115Sending}
          >
            清空清單
          </button>
        </div>
        <div class="table-wrap">
          <table class="data-table p115-queue-table">
            <colgroup>
              <col class="col-check" />
              <col class="col-name" />
              <col class="col-size" />
              <col class="col-uri" />
              <col class="col-status" />
              <col class="col-action" />
            </colgroup>
            <thead>
              <tr>
                <th>
                  <input
                    type="checkbox"
                    checked={allSelected}
                    disabled={isP115Sending}
                    onchange={(e) => onToggleSelectAll((e.currentTarget as HTMLInputElement).checked)}
                    aria-label="全選或取消全選 ed2k"
                  />
                </th>
                <th>檔名</th>
                <th>大小</th>
                <th>遮蔽連結</th>
                <th>狀態</th>
                <th>動作</th>
              </tr>
            </thead>
            <tbody>
              {#each ed2kRows as row (row.handle_id)}
                {@const st = p115ItemStatus[row.handle_id]}
                <tr>
                  <td>
                    <input
                      type="checkbox"
                      checked={selectedEd2kHandles[row.handle_id] === true}
                      disabled={isP115Sending}
                      onchange={(e) =>
                        onSetRowSelected(row.handle_id, (e.currentTarget as HTMLInputElement).checked)}
                      aria-label={`選取 ed2k ${row.name}`}
                    />
                  </td>
                  <td class="wrap-cell">
                    {row.name}
                    {#if row.deduped}
                      <span class="badge">去重</span>
                    {/if}
                  </td>
                  <td>{formatBytes(row.size_bytes)}</td>
                  <td class="mono small wrap-cell">{row.ed2k_redacted}</td>
                  <td class="wrap-cell">
                    {#if !st}
                      <span class="badge">待送出</span>
                    {:else if st.status === "added"}
                      <span class="badge" data-tone="ok">已加入</span>
                    {:else if st.status === "already_exists"}
                      <span class="badge" data-tone="ok">已存在</span>
                    {:else if st.status === "unknown"}
                      <span class="badge" data-tone="danger">handle 過期</span>
                    {:else}
                      <span class="badge" data-tone="danger">
                        失敗{st.message ? `：${st.message}` : ""}
                      </span>
                    {/if}
                  </td>
                  <td>
                    <button
                      type="button"
                      class="btn-ghost btn-sm"
                      onclick={() => onRemoveRow(row.handle_id)}
                      disabled={isP115Sending}
                      aria-label={`移除 ${row.name}`}
                    >
                      移除
                    </button>
                  </td>
                </tr>
              {/each}
            </tbody>
          </table>
        </div>
      </section>

      {#if ed2kSelectedCount > 0 || isP115Sending}
        <div class="bulk-bar-wrap" role="region" aria-label="115 批次送出操作列">
          <div class="bulk-bar">
            <strong>已勾選 {ed2kSelectedCount} / {ed2kRows.length} 筆</strong>
            <div class="row tight">
              {#if isP115Sending}
                <button
                  type="button"
                  class="btn-danger btn-sm"
                  onclick={onCancelSend}
                  disabled={isCancelingP15Send}
                >
                  {isCancelingP15Send ? "取消中…" : "取消送出"}
                </button>
              {/if}
              <button
                type="button"
                class="btn-primary btn-sm"
                onclick={onSendSelected}
                disabled={!p115HasCookies || isP115Sending || ed2kSelectedCount === 0}
                title={p115HasCookies ? "" : "請先登入 115 帳號"}
              >
                {isP115Sending ? "送出中…" : `批次送至 115 離線（${ed2kSelectedCount}）`}
              </button>
            </div>
          </div>
        </div>
      {/if}
    {:else}
      <div class="empty-state">
        <p>尚無 ed2k 待送項目。</p>
        <button type="button" class="btn-primary" onclick={onOpenQuickPaste}>+ 貼上 ed2k</button>
      </div>
    {/if}
  {:else}
    <section class="card">
      <div class="row between table-top">
        <div class="row tight">
          <h3>115 雲端離線進度</h3>
          {#if p115TaskList}
            <span class="muted small">共 {p115TaskList.count} 筆任務</span>
          {/if}
        </div>
        <div class="row tight">
          <button
            type="button"
            class="btn-primary btn-sm"
            onclick={() => onLoadTasks(1)}
            disabled={!p115HasCookies || p115TasksLoading}
            class:flash-ok={flashKeys.has("p115-tasks")}
          >
            {p115TasksLoading
              ? "查詢中…"
              : flashKeys.has("p115-tasks")
                ? "已更新 ✓"
                : "查詢 115 離線進度"}
          </button>
          {#if p115TaskList && p115TaskList.page_count > 1}
            <button
              type="button"
              class="btn-secondary btn-sm"
              onclick={() => onLoadTasks(Math.max(1, p115TaskPage - 1))}
              disabled={p115TasksLoading || p115TaskPage <= 1}
            >
              上一頁
            </button>
            <span class="muted small">
              第 {p115TaskList.page} / {p115TaskList.page_count} 頁
            </span>
            <button
              type="button"
              class="btn-secondary btn-sm"
              onclick={() => onLoadTasks(Math.min(p115TaskList!.page_count, p115TaskPage + 1))}
              disabled={p115TasksLoading || p115TaskPage >= p115TaskList.page_count}
            >
              下一頁
            </button>
          {/if}
        </div>
      </div>

      {#if p115TasksMessage}
        <p class="inline-msg" data-kind={p115TasksMessage.kind}>{p115TasksMessage.text}</p>
      {/if}

      {#if p115TaskList && p115TaskList.tasks.length > 0}
        <div class="table-wrap cloud-table">
          <table class="data-table p115-cloud-table">
            <colgroup>
              <col class="col-name" />
              <col class="col-size" />
              <col class="col-status" />
              <col class="col-progress" />
            </colgroup>
            <thead>
              <tr>
                <th>名稱</th>
                <th>大小</th>
                <th>狀態</th>
                <th>進度</th>
              </tr>
            </thead>
            <tbody>
              {#each p115TaskList.tasks as task, idx (`${task.info_hash}:${task.file_id}:${idx}`)}
                {@const meta = taskStatusMeta(task.status)}
                <tr>
                  <td class="wrap-cell">{task.name}</td>
                  <td>{formatBytes(task.size_bytes)}</td>
                  <td>
                    <span class="badge" data-tone={meta.tone}>{meta.label}</span>
                  </td>
                  <td>
                    <div class="progress-cell">
                      <div class="progress-track">
                        <div
                          class="progress-fill"
                          style:width={`${Math.max(0, Math.min(100, task.percent_done))}%`}
                        ></div>
                      </div>
                      <span class="small muted">{task.percent_done.toFixed(0)}%</span>
                    </div>
                  </td>
                </tr>
              {/each}
            </tbody>
          </table>
        </div>
      {:else if !p115TasksLoading}
        <p class="empty-state">按下上方「查詢 115 離線進度」以載入雲端任務列表。</p>
      {/if}
    </section>
  {/if}
</div>

<style>
  .p115-stack {
    display: flex;
    flex-direction: column;
    gap: 0.75rem;
    min-width: 0;
  }

  .toolbar-row {
    gap: 0.65rem;
  }

  .circuit-action {
    margin-top: 0.4rem;
  }

  .wp-group {
    min-width: 0;
    max-width: 100%;
  }

  .wp-input {
    flex: 1 1 180px;
    min-width: 0;
    max-width: 100%;
  }

  .table-top {
    margin-bottom: 0.65rem;
  }

  .cloud-table {
    margin-top: 0.65rem;
  }

  .p115-queue-table {
    min-width: 34rem;
  }

  .p115-queue-table .col-check {
    width: 2.4rem;
  }

  .p115-queue-table .col-name {
    width: 28%;
  }

  .p115-queue-table .col-size {
    width: 5.5rem;
  }

  .p115-queue-table .col-uri {
    width: auto;
  }

  .p115-queue-table .col-status {
    width: 6.5rem;
  }

  .p115-queue-table .col-action {
    width: 4.5rem;
  }

  .p115-cloud-table {
    min-width: 30rem;
  }

  .p115-cloud-table .col-name {
    width: auto;
  }

  .p115-cloud-table .col-size {
    width: 6rem;
  }

  .p115-cloud-table .col-status {
    width: 5.5rem;
  }

  .p115-cloud-table .col-progress {
    width: 9.5rem;
  }

  .progress-cell {
    min-width: 0;
    width: 100%;
    display: flex;
    align-items: center;
    gap: 0.5rem;
  }
</style>
