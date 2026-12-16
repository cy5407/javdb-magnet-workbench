<script lang="ts">
  export type NavId = "workspace" | "p115" | "rd" | "downloads" | "settings";

  interface Props {
    activeNav: NavId;
    collapsed: boolean;
    workspaceBadge: string;
    p115Count: number;
    rdBadge: string;
    downloadsBadge: string;
    onSelect: (id: NavId) => void;
    onToggleCollapse: () => void;
  }

  let {
    activeNav,
    collapsed,
    workspaceBadge,
    p115Count,
    rdBadge,
    downloadsBadge,
    onSelect,
    onToggleCollapse,
  }: Props = $props();

  const NAV_ORDER: readonly NavId[] = ["workspace", "p115", "rd", "downloads", "settings"];

  function onKeydown(e: KeyboardEvent, index: number) {
    let next: number;
    if (e.key === "ArrowDown" || e.key === "ArrowRight") {
      next = (index + 1) % NAV_ORDER.length;
    } else if (e.key === "ArrowUp" || e.key === "ArrowLeft") {
      next = (index - 1 + NAV_ORDER.length) % NAV_ORDER.length;
    } else if (e.key === "Home") {
      next = 0;
    } else if (e.key === "End") {
      next = NAV_ORDER.length - 1;
    } else {
      return;
    }
    e.preventDefault();
    onSelect(NAV_ORDER[next]);
    const nav = (e.currentTarget as HTMLElement).closest("nav");
    const buttons = nav?.querySelectorAll<HTMLButtonElement>("button[data-nav-item]");
    buttons?.[next]?.focus();
  }
</script>

<aside class="sidebar" class:collapsed>
  <div class="sidebar-brand">
    <span class="brand-logo" aria-hidden="true">
      <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2">
        <path d="M12 3v18M5 10l7-7 7 7M5 14l7 7 7-7" />
      </svg>
    </span>
    <span class="brand-name">JavDBMagnet</span>
    <button
      type="button"
      class="btn-ghost btn-sm collapse-btn"
      onclick={onToggleCollapse}
      title={collapsed ? "展開側邊欄" : "收合側邊欄"}
      aria-label={collapsed ? "展開側邊欄" : "收合側邊欄"}
    >
      <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2">
        {#if collapsed}
          <path d="M9 6l6 6-6 6" />
        {:else}
          <path d="M15 6l-6 6 6 6" />
        {/if}
      </svg>
    </button>
  </div>

  <nav class="sidebar-nav" aria-label="主要流程">
    <div class="nav-group">
      <div class="nav-group-label">工作台</div>
      <button
        type="button"
        data-nav-item="workspace"
        class="nav-item"
        class:active={activeNav === "workspace"}
        aria-current={activeNav === "workspace" ? "page" : undefined}
        title="擷取與挑選"
        onclick={() => onSelect("workspace")}
        onkeydown={(e) => onKeydown(e, 0)}
      >
        <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
          <circle cx="11" cy="11" r="7" />
          <path d="M20 20l-3.5-3.5" />
        </svg>
        <span class="nav-label">擷取與挑選</span>
        {#if workspaceBadge}
          <span class="nav-badge">{workspaceBadge}</span>
        {/if}
      </button>

      <button
        type="button"
        data-nav-item="p115"
        class="nav-item"
        class:active={activeNav === "p115"}
        aria-current={activeNav === "p115" ? "page" : undefined}
        title="115 離線"
        onclick={() => onSelect("p115")}
        onkeydown={(e) => onKeydown(e, 1)}
      >
        <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
          <path d="M6.5 19h11a4.5 4.5 0 0 0 .9-8.9A6 6 0 0 0 6.7 8.4 4 4 0 0 0 6.5 19z" />
        </svg>
        <span class="nav-label">115 離線</span>
        {#if p115Count > 0}
          <span class="nav-badge">{p115Count}</span>
        {/if}
      </button>
    </div>

    <div class="nav-group">
      <div class="nav-group-label">任務佇列</div>
      <button
        type="button"
        data-nav-item="rd"
        class="nav-item"
        class:active={activeNav === "rd"}
        aria-current={activeNav === "rd" ? "page" : undefined}
        title="RD 任務"
        onclick={() => onSelect("rd")}
        onkeydown={(e) => onKeydown(e, 2)}
      >
        <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
          <path d="M12 3v12m0 0l-4-4m4 4l4-4M4 19h16" />
        </svg>
        <span class="nav-label">RD 任務</span>
        {#if rdBadge}
          <span class="nav-badge">{rdBadge}</span>
        {/if}
      </button>

      <button
        type="button"
        data-nav-item="downloads"
        class="nav-item"
        class:active={activeNav === "downloads"}
        aria-current={activeNav === "downloads" ? "page" : undefined}
        title="本機下載"
        onclick={() => onSelect("downloads")}
        onkeydown={(e) => onKeydown(e, 3)}
      >
        <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
          <path d="M4 17v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2" />
          <path d="M7 11l5 5 5-5" />
          <path d="M12 4v12" />
        </svg>
        <span class="nav-label">本機下載</span>
        {#if downloadsBadge}
          <span class="nav-badge">{downloadsBadge}</span>
        {/if}
      </button>
    </div>

    <div class="nav-footer">
      <button
        type="button"
        data-nav-item="settings"
        class="nav-item"
        class:active={activeNav === "settings"}
        aria-current={activeNav === "settings" ? "page" : undefined}
        title="設定"
        onclick={() => onSelect("settings")}
        onkeydown={(e) => onKeydown(e, 4)}
      >
        <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
          <circle cx="12" cy="12" r="3" />
          <path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09a1.65 1.65 0 0 0-1-1.51 1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09a1.65 1.65 0 0 0 1.51-1 1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33h.01a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82v.01a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z" />
        </svg>
        <span class="nav-label">設定</span>
      </button>
    </div>
  </nav>
</aside>

<style>
  .sidebar {
    width: 212px;
    background: var(--surface-1);
    border-right: 1px solid var(--color-border);
    display: flex;
    flex-direction: column;
    min-height: 0;
    transition: width 0.15s ease;
  }

  .sidebar.collapsed {
    width: 56px;
  }

  .sidebar-brand {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    padding: 0.65rem 0.6rem;
    border-bottom: 1px solid var(--color-border);
  }

  .brand-logo {
    display: inline-flex;
    color: var(--color-accent);
    flex-shrink: 0;
  }

  .brand-name {
    font-weight: 700;
    font-size: 0.96rem;
    flex: 1 1 auto;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  .collapse-btn {
    padding: 0.2rem;
  }

  .sidebar-nav {
    display: flex;
    flex-direction: column;
    flex: 1 1 auto;
    padding: 0.55rem 0.45rem;
    gap: 0.85rem;
    min-height: 0;
    overflow-y: auto;
  }

  .nav-group {
    display: flex;
    flex-direction: column;
    gap: 0.2rem;
  }

  .nav-group-label {
    font-size: 0.72rem;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    color: var(--color-muted);
    padding: 0.15rem 0.45rem;
  }

  .nav-item {
    width: 100%;
    justify-content: flex-start;
    border: 1px solid transparent;
    background: transparent;
    color: var(--color-fg);
    padding: 0.48rem 0.55rem;
    border-radius: 7px;
    gap: 0.55rem;
  }

  .nav-item:hover:not(:disabled) {
    background: var(--surface-2);
  }

  .nav-item.active {
    background: var(--color-accent-soft);
    border-color: var(--color-accent);
    color: var(--color-accent);
    font-weight: 600;
  }

  .nav-label {
    flex: 1 1 auto;
    text-align: left;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  .nav-badge {
    font-size: 0.74rem;
    padding: 0.05rem 0.4rem;
    border-radius: 999px;
    background: var(--surface-2);
    color: var(--color-muted);
    font-weight: 600;
  }

  .nav-item.active .nav-badge {
    background: var(--color-accent);
    color: #ffffff;
  }

  .nav-footer {
    margin-top: auto;
    padding-top: 0.5rem;
    border-top: 1px solid var(--color-border);
  }

  .sidebar.collapsed .brand-name,
  .sidebar.collapsed .nav-group-label,
  .sidebar.collapsed .nav-label,
  .sidebar.collapsed .nav-badge {
    display: none;
  }

  .sidebar.collapsed .nav-item {
    justify-content: center;
    padding: 0.52rem 0;
  }

  .sidebar.collapsed .sidebar-brand {
    justify-content: center;
    padding: 0.65rem 0.25rem;
  }

  .sidebar.collapsed .brand-logo {
    display: none;
  }

  @media (max-width: 859px) {
    .sidebar {
      width: 56px;
    }
    .brand-name,
    .nav-group-label,
    .nav-label,
    .nav-badge,
    .brand-logo {
      display: none;
    }
    .nav-item {
      justify-content: center;
      padding: 0.52rem 0;
    }
    .sidebar-brand {
      justify-content: center;
      padding: 0.65rem 0.25rem;
    }
  }
</style>
