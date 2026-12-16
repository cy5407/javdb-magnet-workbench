<script lang="ts">
  interface Props {
    open: boolean;
    busy: boolean;
    errorText: string;
    onClose: () => void;
    onSubmit: (rawText: string) => Promise<boolean>;
  }

  let { open, busy, errorText, onClose, onSubmit }: Props = $props();
  let inputText = $state("");

  async function handleSubmit() {
    if (busy) return;
    const ok = await onSubmit(inputText);
    if (ok) {
      inputText = "";
      onClose();
    }
  }

  function handleKeydown(e: KeyboardEvent) {
    if (e.key === "Escape" && !busy) {
      onClose();
    }
  }
</script>

{#if open}
  <div
    class="modal-backdrop"
    role="presentation"
    onclick={(e) => {
      if (e.target === e.currentTarget && !busy) onClose();
    }}
  >
    <div
      class="modal"
      role="dialog"
      aria-modal="true"
      aria-labelledby="quick-paste-title"
      tabindex="-1"
      onkeydown={handleKeydown}
    >
      <div class="row between">
        <h2 id="quick-paste-title" class="modal-title">快速貼上連結</h2>
        <button type="button" class="btn-ghost btn-sm" onclick={onClose} disabled={busy} aria-label="關閉">
          ✕
        </button>
      </div>
      <p class="hint">
        可一次混貼 <code>https://javdb.com/v/...</code>、<code>https://www.sehuatang.org/...</code>、<code>magnet:?xt=...</code>、<code>ed2k://</code>，系統將自動分流至對應工作台。
      </p>
      <textarea
        id="quick-paste-textarea"
        class="code-input modal-textarea"
        rows="6"
        bind:value={inputText}
        spellcheck="false"
        placeholder="https://javdb.com/v/...&#10;https://www.sehuatang.org/...&#10;magnet:?xt=urn:btih:...&#10;ed2k://|file|Example.mp4|123456789|0123456789abcdef0123456789abcdef|/"
        disabled={busy}
      ></textarea>
      {#if errorText}
        <p class="err-text">{errorText}</p>
      {/if}
      <div class="row between modal-footer">
        <span class="muted small">以 <code>#</code> 開頭的註解行與空行會自動略過</span>
        <div class="row tight">
          <button type="button" class="btn-secondary" onclick={onClose} disabled={busy}>取消</button>
          <button
            type="button"
            class="btn-primary"
            onclick={handleSubmit}
            disabled={busy || !inputText.trim()}
          >
            {busy ? "分流加入中…" : "加入並自動分流"}
          </button>
        </div>
      </div>
    </div>
  </div>
{/if}

<style>
  .modal-title {
    margin: 0;
    font-size: 1.05rem;
  }

  .modal-textarea {
    margin-top: 0.65rem;
  }

  .modal-footer {
    margin-top: 0.75rem;
  }
</style>
