<script lang="ts">
  export interface ToastItem {
    id: number;
    kind: "ok" | "info" | "error";
    text: string;
    actionLabel?: string;
    onAction?: () => void;
  }

  interface Props {
    toasts: ToastItem[];
    onDismiss: (id: number) => void;
  }

  let { toasts, onDismiss }: Props = $props();
</script>

{#if toasts.length > 0}
  <div class="toast-host" role="region" aria-label="通知" aria-live="polite">
    {#each toasts as t (t.id)}
      <div class="toast" data-kind={t.kind}>
        <span class="toast-text">{t.text}</span>
        {#if t.actionLabel && t.onAction}
          <button
            type="button"
            class="btn-sm btn-secondary"
            onclick={() => {
              t.onAction?.();
              onDismiss(t.id);
            }}
          >
            {t.actionLabel}
          </button>
        {/if}
        <button
          type="button"
          class="btn-ghost btn-sm"
          aria-label="關閉通知"
          onclick={() => onDismiss(t.id)}
        >
          ✕
        </button>
      </div>
    {/each}
  </div>
{/if}

<style>
  .toast-host {
    position: fixed;
    top: 0.75rem;
    right: 1rem;
    z-index: 60;
    display: flex;
    flex-direction: column;
    gap: 0.45rem;
    max-width: min(440px, calc(100vw - 2rem));
  }

  .toast {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    padding: 0.55rem 0.75rem;
    border-radius: 8px;
    border: 1px solid var(--color-border);
    background: var(--surface-1);
    color: var(--color-fg);
    box-shadow: var(--shadow-md);
    font-size: 0.86rem;
  }

  .toast[data-kind="ok"] {
    border-left: 4px solid var(--color-ok);
  }

  .toast[data-kind="error"] {
    border-left: 4px solid var(--color-danger);
  }

  .toast[data-kind="info"] {
    border-left: 4px solid var(--color-accent);
  }

  .toast-text {
    flex: 1 1 auto;
    min-width: 0;
  }
</style>
