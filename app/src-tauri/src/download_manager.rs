use std::collections::{HashMap, VecDeque};
use std::io::SeekFrom;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use chrono::Utc;
use futures_util::StreamExt;
use tokio::io::{AsyncSeekExt, AsyncWriteExt, BufWriter};
use tokio::sync::watch;
use tokio::task::JoinHandle;
use tokio_util::sync::CancellationToken;

use crate::commands::RdLink;
use crate::download_guard::{
    allow_loopback_from_env, build_download_client, is_disk_full_error, is_strong_etag,
    parse_content_range, redact_download_url, rename_with_retry_async, sanitize_windows_filename,
    validate_download_url, DiskSpaceProvider, OsDiskSpaceProvider,
};
use crate::download_store::{
    resolve_unique_filename, DownloadEnqueueInput, DownloadItem, DownloadProgressEvent,
    DownloadProgressItem, DownloadStateEvent, DownloadStatus, DownloadStore,
};

const DEFAULT_SAFETY_MARGIN_BYTES: u64 = 512 * 1024 * 1024;
const WRITE_BUF_CAPACITY: usize = 512 * 1024;
const PROGRESS_TICK_MS: u64 = 250;
const SPEED_WINDOW_MS: u64 = 3_000;
static PROBE_SEQ: AtomicU64 = AtomicU64::new(1);

struct SpeedSample {
    start: Instant,
    bytes: u64,
}

pub(crate) struct SpeedEstimator {
    started_at: Instant,
    bucket_start: Instant,
    bucket_bytes: u64,
    samples: VecDeque<SpeedSample>,
    window: Duration,
    bucket_interval: Duration,
    smoothed_speed_bps: u64,
}

impl SpeedEstimator {
    pub(crate) fn new(now: Instant) -> Self {
        Self::with_window(
            now,
            Duration::from_millis(SPEED_WINDOW_MS),
            Duration::from_millis(PROGRESS_TICK_MS),
        )
    }

    pub(crate) fn with_window(now: Instant, window: Duration, bucket_interval: Duration) -> Self {
        Self {
            started_at: now,
            bucket_start: now,
            bucket_bytes: 0,
            samples: VecDeque::new(),
            window,
            bucket_interval,
            smoothed_speed_bps: 0,
        }
    }

    pub(crate) fn record(&mut self, bytes: u64, now: Instant) -> u64 {
        self.bucket_bytes = self.bucket_bytes.saturating_add(bytes);
        let elapsed = now.saturating_duration_since(self.bucket_start);
        if elapsed >= self.bucket_interval {
            self.samples.push_back(SpeedSample {
                start: self.bucket_start,
                bytes: self.bucket_bytes,
            });
            self.bucket_start = now;
            self.bucket_bytes = 0;

            while self.samples.len() > 1 {
                let oldest_start = self.samples.front().unwrap().start;
                if now.saturating_duration_since(oldest_start) > self.window {
                    self.samples.pop_front();
                } else {
                    break;
                }
            }

            let window_start = self
                .samples
                .front()
                .map(|s| s.start)
                .unwrap_or(self.started_at);
            let span_ms = now
                .saturating_duration_since(window_start)
                .as_millis()
                .max(1) as u128;
            let total_bytes: u128 = self
                .samples
                .iter()
                .map(|s| s.bytes as u128)
                .fold(0u128, u128::saturating_add);
            self.smoothed_speed_bps =
                (total_bytes.saturating_mul(1000) / span_ms).min(u64::MAX as u128) as u64;
        } else if self.smoothed_speed_bps == 0 && self.bucket_bytes > 0 {
            let ms = now
                .saturating_duration_since(self.started_at)
                .as_millis()
                .max(1) as u128;
            self.smoothed_speed_bps = ((self.bucket_bytes as u128).saturating_mul(1000) / ms)
                .min(u64::MAX as u128) as u64;
        }
        self.smoothed_speed_bps
    }

    pub(crate) fn eta_secs(&self, remaining_bytes: u64) -> Option<u64> {
        if remaining_bytes > 0 && self.smoothed_speed_bps > 0 {
            Some(remaining_bytes / self.smoothed_speed_bps)
        } else {
            None
        }
    }
}

pub trait DownloadEventSink: Send + Sync {
    fn emit_progress(&self, ev: DownloadProgressEvent);
    fn emit_state(&self, ev: DownloadStateEvent);
}

struct ActiveWorker {
    worker_id: u64,
    token: CancellationToken,
    done_rx: watch::Receiver<bool>,
    handle: Option<JoinHandle<()>>,
}

struct WorkerDropGuard {
    task_id: String,
    worker_id: u64,
    workers: Arc<Mutex<HashMap<String, ActiveWorker>>>,
    done_tx: watch::Sender<bool>,
}

impl Drop for WorkerDropGuard {
    fn drop(&mut self) {
        {
            let mut guard = self.workers.lock().unwrap_or_else(|e| e.into_inner());
            if guard.get(&self.task_id).map(|w| w.worker_id) == Some(self.worker_id) {
                guard.remove(&self.task_id);
            }
        }
        let _ = self.done_tx.send(true);
    }
}

struct PauseAllGuard<'a>(&'a AtomicUsize);

impl Drop for PauseAllGuard<'_> {
    fn drop(&mut self) {
        self.0.fetch_sub(1, Ordering::SeqCst);
    }
}

enum TaskOutcome {
    Completed,
    PausedOrCancelled,
    DiskFull,
    Failed(&'static str, String),
}

pub struct DownloadManager {
    store: Arc<DownloadStore>,
    client: reqwest::Client,
    event_sink: Arc<dyn DownloadEventSink>,
    disk_space: Arc<dyn DiskSpaceProvider>,
    allow_loopback: bool,
    safety_margin_bytes: u64,
    max_concurrency: AtomicUsize,
    next_worker_id: AtomicU64,
    pause_all_depth: AtomicUsize,
    workers: Arc<Mutex<HashMap<String, ActiveWorker>>>,
    shutdown_token: CancellationToken,
}

impl DownloadManager {
    pub fn new(
        data_dir: &Path,
        initial_concurrency: u32,
        event_sink: Arc<dyn DownloadEventSink>,
    ) -> Result<Arc<Self>, String> {
        Self::with_providers(
            data_dir,
            initial_concurrency,
            event_sink,
            Arc::new(OsDiskSpaceProvider),
            allow_loopback_from_env(),
            DEFAULT_SAFETY_MARGIN_BYTES,
        )
    }

    pub fn with_providers(
        data_dir: &Path,
        initial_concurrency: u32,
        event_sink: Arc<dyn DownloadEventSink>,
        disk_space: Arc<dyn DiskSpaceProvider>,
        allow_loopback: bool,
        safety_margin_bytes: u64,
    ) -> Result<Arc<Self>, String> {
        let store = Arc::new(DownloadStore::open(data_dir)?);
        let client = build_download_client(allow_loopback)?;
        let clamped = initial_concurrency.clamp(1, 5) as usize;
        Ok(Arc::new(Self {
            store,
            client,
            event_sink,
            disk_space,
            allow_loopback,
            safety_margin_bytes,
            max_concurrency: AtomicUsize::new(clamped),
            next_worker_id: AtomicU64::new(1),
            pause_all_depth: AtomicUsize::new(0),
            workers: Arc::new(Mutex::new(HashMap::new())),
            shutdown_token: CancellationToken::new(),
        }))
    }

    pub fn spawn_progress_ticker(self: &Arc<Self>) -> JoinHandle<()> {
        let mgr = Arc::clone(self);
        tokio::spawn(async move {
            mgr.run_progress_ticker_loop().await;
        })
    }

    pub async fn run_progress_ticker_loop(self: Arc<Self>) {
        let mut interval = tokio::time::interval(Duration::from_millis(PROGRESS_TICK_MS));
        let mut last_sent: HashMap<String, (u64, u64)> = HashMap::new();

        loop {
            tokio::select! {
                _ = self.shutdown_token.cancelled() => break,
                _ = interval.tick() => {}
            }

            let downloading: Vec<DownloadProgressItem> = self
                .store
                .list()
                .into_iter()
                .filter(|item| item.status == DownloadStatus::Downloading)
                .map(|item| DownloadProgressItem {
                    task_id: item.task_id,
                    downloaded_bytes: item.downloaded_bytes,
                    total_bytes: item.total_bytes,
                    speed_bps: item.speed_bps,
                    eta_secs: item.eta_secs,
                })
                .collect();

            if downloading.is_empty() {
                last_sent.clear();
                continue;
            }

            let changed = downloading.len() != last_sent.len()
                || downloading.iter().any(|item| {
                    last_sent.get(&item.task_id) != Some(&(item.downloaded_bytes, item.speed_bps))
                });

            if changed {
                last_sent.clear();
                for item in &downloading {
                    last_sent.insert(
                        item.task_id.clone(),
                        (item.downloaded_bytes, item.speed_bps),
                    );
                }
                self.event_sink
                    .emit_progress(DownloadProgressEvent { items: downloading });
            }
        }
    }

    pub fn list(&self) -> Vec<DownloadItem> {
        self.store.list()
    }

    pub async fn ingest_rd_links(
        &self,
        torrent_id: &str,
        code: &str,
        links: &[RdLink],
    ) -> Result<Vec<DownloadItem>, String> {
        let inputs: Vec<DownloadEnqueueInput> = links
            .iter()
            .map(|link| DownloadEnqueueInput {
                torrent_id: torrent_id.to_string(),
                code: code.to_string(),
                original_url: link.original.clone(),
                download_url: link.download.clone(),
                filename: link.filename.clone(),
                filesize: u64::try_from(link.filesize).unwrap_or(0),
                error: link.error.clone(),
            })
            .collect();
        self.enqueue(inputs).await
    }

    pub async fn enqueue(
        &self,
        inputs: Vec<DownloadEnqueueInput>,
    ) -> Result<Vec<DownloadItem>, String> {
        let items = self.store.upsert_inputs(&inputs)?;
        self.emit_state(items.clone(), "enqueued");
        Ok(items)
    }

    pub async fn start(
        self: &Arc<Self>,
        task_id: &str,
        download_dir: &str,
    ) -> Result<DownloadItem, String> {
        let validated_dir = validate_writable_dir(download_dir)?;
        let validated_dir_str = validated_dir.to_string_lossy().to_string();

        let (item, snapshot) = self.store.mutate(|items| {
            let item = items
                .iter_mut()
                .find(|i| i.task_id == task_id)
                .ok_or_else(|| format!("找不到下載任務: {task_id}"))?;

            match item.status {
                DownloadStatus::Ready
                | DownloadStatus::Paused
                | DownloadStatus::Failed
                | DownloadStatus::Cancelled => {
                    assign_target_dir_if_needed(item, &validated_dir_str);
                    item.status = DownloadStatus::Queued;
                    item.error_code = None;
                    item.error_message = None;
                    item.speed_bps = 0;
                    item.eta_secs = None;
                }
                DownloadStatus::Queued | DownloadStatus::Downloading | DownloadStatus::Completed => {
                }
            }
            Ok(item.clone())
        })?;

        self.emit_state(snapshot, "started");
        self.try_dispatch_queued();
        Ok(self.store.get(&item.task_id).unwrap_or(item))
    }

    pub async fn start_all(
        self: &Arc<Self>,
        download_dir: &str,
    ) -> Result<Vec<DownloadItem>, String> {
        let validated_dir = validate_writable_dir(download_dir)?;
        let validated_dir_str = validated_dir.to_string_lossy().to_string();

        let (changed, snapshot) = self.store.mutate(|items| {
            let mut any = false;
            for item in items.iter_mut() {
                if matches!(item.status, DownloadStatus::Ready | DownloadStatus::Paused) {
                    assign_target_dir_if_needed(item, &validated_dir_str);
                    item.status = DownloadStatus::Queued;
                    item.error_code = None;
                    item.error_message = None;
                    item.speed_bps = 0;
                    item.eta_secs = None;
                    any = true;
                }
            }
            Ok(any)
        })?;

        if changed {
            self.emit_state(snapshot.clone(), "started");
            self.try_dispatch_queued();
            Ok(self.store.list())
        } else {
            Ok(snapshot)
        }
    }

    pub async fn pause(self: &Arc<Self>, task_id: &str) -> Result<DownloadItem, String> {
        self.cancel_and_wait_worker(task_id).await;

        let (item, snapshot) = self.store.mutate(|items| {
            let item = items
                .iter_mut()
                .find(|i| i.task_id == task_id)
                .ok_or_else(|| format!("找不到下載任務: {task_id}"))?;
            if matches!(
                item.status,
                DownloadStatus::Queued | DownloadStatus::Downloading
            ) {
                item.status = DownloadStatus::Paused;
                item.speed_bps = 0;
                item.eta_secs = None;
            }
            Ok(item.clone())
        })?;

        self.emit_state(snapshot, "paused");
        self.try_dispatch_queued();
        Ok(item)
    }

    pub async fn pause_all(self: &Arc<Self>) -> Result<Vec<DownloadItem>, String> {
        self.pause_all_depth.fetch_add(1, Ordering::SeqCst);
        let _pause_guard = PauseAllGuard(&self.pause_all_depth);

        let (queued_changed, _) = self.store.mutate(|items| {
            let mut any = false;
            for item in items.iter_mut() {
                if item.status == DownloadStatus::Queued {
                    item.status = DownloadStatus::Paused;
                    item.speed_bps = 0;
                    item.eta_secs = None;
                    any = true;
                }
            }
            Ok(any)
        })?;

        loop {
            let active_ids: Vec<String> = {
                let guard = self.workers.lock().unwrap_or_else(|e| e.into_inner());
                guard.keys().cloned().collect()
            };
            if active_ids.is_empty() {
                break;
            }
            for id in active_ids {
                self.cancel_and_wait_worker(&id).await;
            }
        }

        let (active_changed, snapshot) = self.store.mutate(|items| {
            let mut any = false;
            for item in items.iter_mut() {
                if matches!(
                    item.status,
                    DownloadStatus::Queued | DownloadStatus::Downloading
                ) {
                    item.status = DownloadStatus::Paused;
                    item.speed_bps = 0;
                    item.eta_secs = None;
                    any = true;
                }
            }
            Ok(any)
        })?;

        if queued_changed || active_changed {
            self.emit_state(snapshot.clone(), "paused");
        }
        Ok(snapshot)
    }

    pub async fn cancel(
        self: &Arc<Self>,
        task_id: &str,
        delete_part: Option<bool>,
    ) -> Result<DownloadItem, String> {
        self.cancel_and_wait_worker(task_id).await;
        let should_delete_part = delete_part.unwrap_or(false);

        let existing = self
            .store
            .get(task_id)
            .ok_or_else(|| format!("找不到下載任務: {task_id}"))?;

        if should_delete_part && existing.status != DownloadStatus::Completed {
            remove_part_file_if_present(&existing);
        }

        let (item, snapshot) = self.store.mutate(|items| {
            let item = items
                .iter_mut()
                .find(|i| i.task_id == task_id)
                .ok_or_else(|| format!("找不到下載任務: {task_id}"))?;
            if item.status != DownloadStatus::Completed {
                item.status = DownloadStatus::Cancelled;
                item.speed_bps = 0;
                item.eta_secs = None;
                item.error_code = None;
                item.error_message = None;
                if should_delete_part {
                    item.downloaded_bytes = 0;
                    item.etag = None;
                    item.last_modified = None;
                }
            }
            Ok(item.clone())
        })?;

        self.emit_state(snapshot, "cancelled");
        self.try_dispatch_queued();
        Ok(item)
    }

    pub async fn retry(
        self: &Arc<Self>,
        task_id: &str,
        download_dir: &str,
    ) -> Result<DownloadItem, String> {
        let validated_dir = validate_writable_dir(download_dir)?;
        let validated_dir_str = validated_dir.to_string_lossy().to_string();

        let (item, snapshot) = self.store.mutate(|items| {
            let item = items
                .iter_mut()
                .find(|i| i.task_id == task_id)
                .ok_or_else(|| format!("找不到下載任務: {task_id}"))?;
            if matches!(
                item.status,
                DownloadStatus::Failed | DownloadStatus::Cancelled
            ) {
                assign_target_dir_if_needed(item, &validated_dir_str);
                item.status = DownloadStatus::Queued;
                item.error_code = None;
                item.error_message = None;
                item.speed_bps = 0;
                item.eta_secs = None;
            }
            Ok(item.clone())
        })?;

        self.emit_state(snapshot, "started");
        self.try_dispatch_queued();
        Ok(self.store.get(&item.task_id).unwrap_or(item))
    }

    pub async fn retry_failed(
        self: &Arc<Self>,
        download_dir: &str,
    ) -> Result<Vec<DownloadItem>, String> {
        let validated_dir = validate_writable_dir(download_dir)?;
        let validated_dir_str = validated_dir.to_string_lossy().to_string();

        let (changed, snapshot) = self.store.mutate(|items| {
            let mut any = false;
            for item in items.iter_mut() {
                let is_unrecoverable_unrestrict =
                    item.error_code.as_deref() == Some("unrestrict_failed")
                        && item.download_url.trim().is_empty();
                if item.status == DownloadStatus::Failed && !is_unrecoverable_unrestrict {
                    assign_target_dir_if_needed(item, &validated_dir_str);
                    item.status = DownloadStatus::Queued;
                    item.error_code = None;
                    item.error_message = None;
                    item.speed_bps = 0;
                    item.eta_secs = None;
                    any = true;
                }
            }
            Ok(any)
        })?;

        if changed {
            self.emit_state(snapshot, "started");
            self.try_dispatch_queued();
            Ok(self.store.list())
        } else {
            Ok(snapshot)
        }
    }

    pub async fn remove(
        self: &Arc<Self>,
        task_id: &str,
        delete_part: Option<bool>,
    ) -> Result<Vec<DownloadItem>, String> {
        self.cancel_and_wait_worker(task_id).await;
        let should_delete_part = delete_part.unwrap_or(false);

        if let Some(existing) = self.store.get(task_id) {
            if should_delete_part && existing.status != DownloadStatus::Completed {
                remove_part_file_if_present(&existing);
            }
        }

        let (removed, snapshot) = self.store.mutate(|items| {
            let before = items.len();
            items.retain(|i| i.task_id != task_id);
            Ok(items.len() != before)
        })?;

        if removed {
            self.emit_state(snapshot.clone(), "removed");
            self.try_dispatch_queued();
        }
        Ok(snapshot)
    }

    pub async fn clear_completed(&self) -> Result<Vec<DownloadItem>, String> {
        let (removed, snapshot) = self.store.mutate(|items| {
            let before = items.len();
            items.retain(|i| i.status != DownloadStatus::Completed);
            Ok(items.len() != before)
        })?;

        if removed {
            self.emit_state(snapshot.clone(), "cleared");
        }
        Ok(snapshot)
    }

    pub fn set_concurrency(self: &Arc<Self>, max_concurrency: u32) -> u32 {
        let clamped = max_concurrency.clamp(1, 5);
        self.max_concurrency
            .store(clamped as usize, Ordering::SeqCst);
        self.try_dispatch_queued();
        clamped
    }

    pub async fn shutdown_all(&self) {
        self.shutdown_token.cancel();

        let active_ids: Vec<String> = {
            let guard = self.workers.lock().unwrap_or_else(|e| e.into_inner());
            guard.keys().cloned().collect()
        };
        for id in active_ids {
            self.cancel_and_wait_worker(&id).await;
        }

        let _ = self.store.mutate(|items| {
            for item in items.iter_mut() {
                if matches!(
                    item.status,
                    DownloadStatus::Downloading | DownloadStatus::Queued
                ) {
                    item.status = DownloadStatus::Paused;
                    item.speed_bps = 0;
                    item.eta_secs = None;
                }
            }
            Ok(())
        });
    }

    async fn cancel_and_wait_worker(&self, task_id: &str) {
        let taken = {
            let mut guard = self.workers.lock().unwrap_or_else(|e| e.into_inner());
            guard.get_mut(task_id).map(|w| {
                (w.token.clone(), w.handle.take(), w.done_rx.clone())
            })
        };

        if let Some((token, handle, mut done_rx)) = taken {
            token.cancel();
            if let Some(h) = handle {
                let _ = h.await;
            } else {
                let _ = done_rx.wait_for(|&done| done).await;
            }
        }
    }

    fn emit_state(&self, items: Vec<DownloadItem>, reason: &str) {
        self.event_sink.emit_state(DownloadStateEvent {
            items,
            reason: reason.to_string(),
        });
    }

    fn try_dispatch_queued(self: &Arc<Self>) {
        if self.shutdown_token.is_cancelled() || self.pause_all_depth.load(Ordering::SeqCst) > 0 {
            return;
        }

        let mut started_any = false;
        loop {
            let cap = self.max_concurrency.load(Ordering::SeqCst);
            let mut workers_guard = self.workers.lock().unwrap_or_else(|e| e.into_inner());
            if self.shutdown_token.is_cancelled() || self.pause_all_depth.load(Ordering::SeqCst) > 0 {
                break;
            }
            if workers_guard.len() >= cap {
                break;
            }

            let dispatched = self.store.mutate(|items| {
                let reserved: Vec<(String, String)> = items
                    .iter()
                    .filter(|i| !i.target_dir.is_empty() && !i.resolved_filename.is_empty())
                    .map(|i| (i.target_dir.clone(), i.resolved_filename.clone()))
                    .collect();

                let Some(idx) = items
                    .iter()
                    .position(|i| {
                        i.status == DownloadStatus::Queued
                            && !workers_guard.contains_key(&i.task_id)
                    })
                else {
                    return Ok(None);
                };

                let target_dir_str = items[idx].target_dir.clone();
                if target_dir_str.is_empty() {
                    items[idx].status = DownloadStatus::Failed;
                    items[idx].error_code = Some("no_download_dir".to_string());
                    items[idx].error_message = Some("尚未設定下載資料夾".to_string());
                    return Ok(None);
                }
                let target_dir = PathBuf::from(&target_dir_str);

                if items[idx].resolved_filename.is_empty() {
                    let sanitized = sanitize_windows_filename(
                        &items[idx].filename,
                        &items[idx].task_id,
                        &target_dir,
                    );
                    let task_id_cur = items[idx].task_id.clone();
                    let active_reserved: Vec<(String, String)> = items
                        .iter()
                        .filter(|i| {
                            i.task_id != task_id_cur
                                && !i.target_dir.is_empty()
                                && !i.resolved_filename.is_empty()
                        })
                        .map(|i| (i.target_dir.clone(), i.resolved_filename.clone()))
                        .collect();
                    let _ = reserved;
                    items[idx].resolved_filename =
                        resolve_unique_filename(&target_dir, &sanitized, &active_reserved);
                }

                items[idx].status = DownloadStatus::Downloading;
                items[idx].speed_bps = 0;
                items[idx].eta_secs = None;
                items[idx].error_code = None;
                items[idx].error_message = None;

                Ok(Some(items[idx].clone()))
            });

            let Ok((Some(item), _snapshot)) = dispatched else {
                break;
            };

            started_any = true;
            let token = CancellationToken::new();
            let (done_tx, done_rx) = watch::channel(false);
            let mgr = Arc::clone(self);
            let workers_arc = Arc::clone(&self.workers);
            let task_id = item.task_id.clone();
            let worker_token = token.clone();

            let worker_id = self.next_worker_id.fetch_add(1, Ordering::SeqCst);
            let insert_task_id = item.task_id.clone();
            let handle = tokio::spawn(async move {
                let _drop_guard = WorkerDropGuard {
                    task_id: task_id.clone(),
                    worker_id,
                    workers: workers_arc,
                    done_tx,
                };
                mgr.execute_worker(item, worker_token).await;
                drop(_drop_guard);
                mgr.try_dispatch_queued();
            });

            workers_guard.insert(
                insert_task_id,
                ActiveWorker {
                    worker_id,
                    token,
                    done_rx,
                    handle: Some(handle),
                },
            );
        }

        if started_any {
            self.emit_state(self.store.list(), "started");
        }
    }

    async fn execute_worker(self: &Arc<Self>, mut item: DownloadItem, token: CancellationToken) {
        let outcome = self.run_download_task(&mut item, &token).await;

        match outcome {
            TaskOutcome::Completed => {}
            TaskOutcome::PausedOrCancelled => {
                let _ = self.store.save_snapshot();
            }
            TaskOutcome::DiskFull => {
                self.trigger_disk_full_circuit_break(&item.task_id, &item.target_dir);
            }
            TaskOutcome::Failed(code, msg) => {
                if let Ok((_, snapshot)) = self.store.mutate(|items| {
                    if let Some(entry) = items.iter_mut().find(|i| i.task_id == item.task_id) {
                        if entry.status != DownloadStatus::Completed
                            && entry.status != DownloadStatus::Cancelled
                        {
                            entry.status = DownloadStatus::Failed;
                            entry.error_code = Some(code.to_string());
                            entry.error_message = Some(msg);
                            entry.speed_bps = 0;
                            entry.eta_secs = None;
                        }
                    }
                    Ok(())
                }) {
                    self.emit_state(snapshot, "failed");
                }
            }
        }
    }

    fn check_disk_space_for_item(
        &self,
        target_dir: &Path,
        task_id: &str,
        expected_total: u64,
        existing_bytes: u64,
    ) -> Result<(), TaskOutcome> {
        let avail = match self.disk_space.available_bytes(target_dir) {
            Ok(a) => a,
            Err(e) => {
                return Err(TaskOutcome::Failed(
                    "dir_not_writable",
                    format!("無法取得目標磁碟可用空間: {e}"),
                ));
            }
        };

        let target_dir_str = target_dir.to_string_lossy().to_string();
        let in_flight_remaining: u64 = self
            .store
            .list()
            .into_iter()
            .filter(|other| {
                other.task_id != task_id
                    && other.status == DownloadStatus::Downloading
                    && same_volume_or_dir(&other.target_dir, &target_dir_str)
            })
            .map(|other| other.total_bytes.saturating_sub(other.downloaded_bytes))
            .sum();

        let needed = expected_total
            .saturating_sub(existing_bytes)
            .saturating_add(in_flight_remaining)
            .saturating_add(self.safety_margin_bytes);

        if avail < needed {
            Err(TaskOutcome::DiskFull)
        } else {
            Ok(())
        }
    }

    fn trigger_disk_full_circuit_break(&self, failed_task_id: &str, target_dir: &str) {
        if let Ok((_, snapshot)) = self.store.mutate(|items| {
            for entry in items.iter_mut() {
                if entry.task_id == failed_task_id {
                    entry.status = DownloadStatus::Failed;
                    entry.error_code = Some("disk_full".to_string());
                    entry.error_message = Some("磁碟可用空間不足，已中止下載".to_string());
                    entry.speed_bps = 0;
                    entry.eta_secs = None;
                } else if entry.status == DownloadStatus::Queued
                    && (entry.target_dir.is_empty()
                        || same_volume_or_dir(&entry.target_dir, target_dir))
                {
                    entry.status = DownloadStatus::Paused;
                    entry.speed_bps = 0;
                    entry.eta_secs = None;
                }
            }
            Ok(())
        }) {
            self.emit_state(snapshot, "disk_full_circuit_break");
        }
    }

    async fn run_download_task(
        &self,
        item: &mut DownloadItem,
        token: &CancellationToken,
    ) -> TaskOutcome {
        if token.is_cancelled() {
            return TaskOutcome::PausedOrCancelled;
        }
        let validated_url = match validate_download_url(&item.download_url, self.allow_loopback) {
            Ok(u) => u,
            Err(code) => {
                eprintln!(
                    "[download] task {} URL rejected ({}): {}",
                    item.task_id,
                    code,
                    redact_download_url(&item.download_url)
                );
                let msg = if code == "invalid_url" {
                    "下載連結格式無效".to_string()
                } else {
                    "下載連結網域不在允許清單內".to_string()
                };
                return TaskOutcome::Failed(code, msg);
            }
        };

        let target_dir = PathBuf::from(&item.target_dir);
        if let Err(e) = tokio::fs::create_dir_all(&target_dir).await {
            return TaskOutcome::Failed(
                "dir_not_writable",
                format!("無法建立下載資料夾: {e}"),
            );
        }

        let part_path = target_dir.join(format!("{}.part", item.resolved_filename));
        let mut existing_bytes: u64 = match tokio::fs::metadata(&part_path).await {
            Ok(meta) if meta.is_file() => meta.len(),
            Ok(_) => {
                return TaskOutcome::Failed("io_error", "暫存路徑不是一般檔案".to_string());
            }
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => 0,
            Err(e) => {
                return TaskOutcome::Failed("io_error", format!("無法讀取暫存檔資訊: {e}"));
            }
        };

        item.downloaded_bytes = existing_bytes;
        self.store.mutate_in_memory(|items| {
            if let Some(entry) = items.iter_mut().find(|i| i.task_id == item.task_id) {
                entry.downloaded_bytes = existing_bytes;
            }
        });

        if let Err(outcome) =
            self.check_disk_space_for_item(&target_dir, &item.task_id, item.total_bytes, existing_bytes)
        {
            return outcome;
        }

        let mut allow_416_retry = true;
        let mut expected_total = item.total_bytes;
        let final_len: u64;

        loop {
            if token.is_cancelled() {
                return TaskOutcome::PausedOrCancelled;
            }

            let mut req = self.client.get(validated_url.clone());
            if existing_bytes > 0 {
                req = req.header(reqwest::header::RANGE, format!("bytes={existing_bytes}-"));
                if let Some(ref etag) = item.etag {
                    if is_strong_etag(etag) {
                        req = req.header(reqwest::header::IF_RANGE, etag.as_str());
                    } else if let Some(ref lm) = item.last_modified {
                        if !lm.trim().is_empty() {
                            req = req.header(reqwest::header::IF_RANGE, lm.as_str());
                        }
                    }
                } else if let Some(ref lm) = item.last_modified {
                    if !lm.trim().is_empty() {
                        req = req.header(reqwest::header::IF_RANGE, lm.as_str());
                    }
                }
            }

            let resp = tokio::select! {
                biased;
                _ = token.cancelled() => return TaskOutcome::PausedOrCancelled,
                res = req.send() => match res {
                    Ok(r) => r,
                    Err(err) => {
                        let msg_str = err.to_string();
                        eprintln!(
                            "[download] task {} request error for {}: {}",
                            item.task_id,
                            redact_download_url(&item.download_url),
                            if err.is_redirect() || msg_str.contains("redirect_not_allowed") {
                                "redirect_not_allowed"
                            } else {
                                "network_interrupted"
                            }
                        );
                        if err.is_redirect() || msg_str.contains("redirect_not_allowed") {
                            return TaskOutcome::Failed(
                                "redirect_not_allowed",
                                "重導次數過多或重導目標不在允許網域內".to_string(),
                            );
                        }
                        return TaskOutcome::Failed(
                            "network_interrupted",
                            "下載連線中斷或逾時".to_string(),
                        );
                    }
                }
            };

            if let Some(ct) = resp.headers().get(reqwest::header::CONTENT_TYPE) {
                if let Ok(ct_str) = ct.to_str() {
                    if ct_str.trim().to_ascii_lowercase().starts_with("text/html") {
                        return TaskOutcome::Failed(
                            "link_expired",
                            "下載連結已失效（伺服器回傳網頁）".to_string(),
                        );
                    }
                }
            }

            let status_code = resp.status().as_u16();
            match status_code {
                403 | 404 | 410 => {
                    return TaskOutcome::Failed(
                        "link_expired",
                        format!("下載連結已失效或不存在（HTTP {status_code}）"),
                    );
                }
                429 => {
                    return TaskOutcome::Failed(
                        "rate_limited",
                        "Real-Debrid 請求過於頻繁（HTTP 429），請稍後再試".to_string(),
                    );
                }
                416 => {
                    if expected_total > 0 && existing_bytes == expected_total {
                        final_len = existing_bytes;
                        break;
                    }
                    if allow_416_retry {
                        if existing_bytes > 0 {
                            if let Ok(f) = tokio::fs::OpenOptions::new()
                                .write(true)
                                .open(&part_path)
                                .await
                            {
                                let _ = f.set_len(0).await;
                            }
                        }
                        existing_bytes = 0;
                        allow_416_retry = false;
                        self.store.mutate_in_memory(|items| {
                            if let Some(entry) =
                                items.iter_mut().find(|i| i.task_id == item.task_id)
                            {
                                entry.downloaded_bytes = 0;
                            }
                        });
                        continue;
                    }
                    return TaskOutcome::Failed("http_error", "HTTP 416 Range 無效".to_string());
                }
                206 => {
                    let cr_header = resp
                        .headers()
                        .get(reqwest::header::CONTENT_RANGE)
                        .and_then(|v| v.to_str().ok())
                        .unwrap_or("");
                    let Some((start, _end, cr_total)) = parse_content_range(cr_header) else {
                        return TaskOutcome::Failed(
                            "range_mismatch",
                            "伺服器回傳 206 但缺少有效的 Content-Range".to_string(),
                        );
                    };
                    if start != existing_bytes {
                        return TaskOutcome::Failed(
                            "range_mismatch",
                            format!(
                                "續傳位移不符（伺服器起點 {start} != 本機 {existing_bytes}）"
                            ),
                        );
                    }

                    expected_total = cr_total
                        .or_else(|| {
                            resp.content_length()
                                .map(|cl| existing_bytes.saturating_add(cl))
                        })
                        .unwrap_or(expected_total);

                    let new_etag = extract_strong_etag(resp.headers());
                    let new_lm = extract_last_modified(resp.headers());
                    item.total_bytes = expected_total;
                    if new_etag.is_some() {
                        item.etag = new_etag.clone();
                    }
                    if new_lm.is_some() {
                        item.last_modified = new_lm.clone();
                    }
                    self.store.mutate_in_memory(|items| {
                        if let Some(entry) = items.iter_mut().find(|i| i.task_id == item.task_id) {
                            entry.total_bytes = expected_total;
                            if new_etag.is_some() {
                                entry.etag = new_etag;
                            }
                            if new_lm.is_some() {
                                entry.last_modified = new_lm;
                            }
                        }
                    });

                    if expected_total > 0 {
                        if let Err(outcome) = self.check_disk_space_for_item(
                            &target_dir,
                            &item.task_id,
                            expected_total,
                            existing_bytes,
                        ) {
                            return outcome;
                        }
                    }

                    let mut file = match tokio::fs::OpenOptions::new()
                        .write(true)
                        .open(&part_path)
                        .await
                    {
                        Ok(f) => f,
                        Err(e) => {
                            return TaskOutcome::Failed(
                                "io_error",
                                format!("無法開啟暫存檔續傳: {e}"),
                            );
                        }
                    };
                    if let Err(e) = file.seek(SeekFrom::Start(existing_bytes)).await {
                        return TaskOutcome::Failed("io_error", format!("定位暫存檔失敗: {e}"));
                    }

                    match self
                        .stream_to_file(
                            item,
                            token,
                            resp,
                            file,
                            existing_bytes,
                            expected_total,
                            &part_path,
                        )
                        .await
                    {
                        Ok(len) => {
                            final_len = len;
                            break;
                        }
                        Err(outcome) => return outcome,
                    }
                }
                200 => {
                    expected_total = resp.content_length().unwrap_or(expected_total);
                    let new_etag = extract_strong_etag(resp.headers());
                    let new_lm = extract_last_modified(resp.headers());
                    item.total_bytes = expected_total;
                    item.downloaded_bytes = 0;
                    item.etag = new_etag.clone();
                    item.last_modified = new_lm.clone();
                    self.store.mutate_in_memory(|items| {
                        if let Some(entry) = items.iter_mut().find(|i| i.task_id == item.task_id) {
                            entry.total_bytes = expected_total;
                            entry.downloaded_bytes = 0;
                            entry.etag = new_etag;
                            entry.last_modified = new_lm;
                        }
                    });

                    if expected_total > 0 {
                        if let Err(outcome) = self.check_disk_space_for_item(
                            &target_dir,
                            &item.task_id,
                            expected_total,
                            0,
                        ) {
                            return outcome;
                        }
                    }

                    let mut file = match tokio::fs::OpenOptions::new()
                        .create(true)
                        .write(true)
                        .open(&part_path)
                        .await
                    {
                        Ok(f) => f,
                        Err(e) => {
                            return TaskOutcome::Failed(
                                "io_error",
                                format!("無法建立暫存檔: {e}"),
                            );
                        }
                    };
                    if let Err(e) = file.set_len(0).await {
                        return TaskOutcome::Failed("io_error", format!("清空暫存檔失敗: {e}"));
                    }
                    if let Err(e) = file.seek(SeekFrom::Start(0)).await {
                        return TaskOutcome::Failed("io_error", format!("重設暫存檔游標失敗: {e}"));
                    }

                    match self
                        .stream_to_file(item, token, resp, file, 0, expected_total, &part_path)
                        .await
                    {
                        Ok(len) => {
                            final_len = len;
                            break;
                        }
                        Err(outcome) => return outcome,
                    }
                }
                other => {
                    return TaskOutcome::Failed(
                        "http_error",
                        format!("伺服器回應錯誤（HTTP {other}）"),
                    );
                }
            }
        }

        if expected_total > 0 && final_len != expected_total {
            return TaskOutcome::Failed(
                "network_interrupted",
                format!("下載未完成（已寫入 {final_len} / 預期 {expected_total} bytes）"),
            );
        }

        let final_filename = match self.store.mutate(|items| {
            let cur_name = items
                .iter()
                .find(|i| i.task_id == item.task_id)
                .map(|i| i.resolved_filename.clone())
                .unwrap_or_else(|| item.resolved_filename.clone());

            let candidate_path = target_dir.join(&cur_name);
            let chosen = if candidate_path.exists() {
                let active_reserved: Vec<(String, String)> = items
                    .iter()
                    .filter(|i| {
                        i.task_id != item.task_id
                            && !i.target_dir.is_empty()
                            && !i.resolved_filename.is_empty()
                    })
                    .map(|i| (i.target_dir.clone(), i.resolved_filename.clone()))
                    .collect();
                let unique = resolve_unique_filename(&target_dir, &cur_name, &active_reserved);
                if let Some(entry) = items.iter_mut().find(|i| i.task_id == item.task_id) {
                    entry.resolved_filename = unique.clone();
                }
                unique
            } else {
                cur_name
            };
            Ok(chosen)
        }) {
            Ok((name, _)) => name,
            Err(e) => {
                return TaskOutcome::Failed("io_error", format!("鎖定輸出檔名失敗: {e}"));
            }
        };

        let final_path = target_dir.join(&final_filename);
        if let Err(e) = rename_with_retry_async(&part_path, &final_path).await {
            return TaskOutcome::Failed(
                "rename_failed",
                format!("無法更名暫存檔為正式檔: {e}"),
            );
        }

        if let Ok((_, snapshot)) = self.store.mutate(|items| {
            if let Some(entry) = items.iter_mut().find(|i| i.task_id == item.task_id) {
                entry.status = DownloadStatus::Completed;
                entry.downloaded_bytes = final_len;
                if expected_total > 0 {
                    entry.total_bytes = expected_total;
                } else {
                    entry.total_bytes = final_len;
                }
                entry.speed_bps = 0;
                entry.eta_secs = None;
                entry.error_code = None;
                entry.error_message = None;
                entry.completed_at = Some(Utc::now().to_rfc3339());
            }
            Ok(())
        }) {
            self.emit_state(snapshot, "completed");
        }

        TaskOutcome::Completed
    }

    #[allow(clippy::too_many_arguments)]
    async fn stream_to_file(
        &self,
        item: &mut DownloadItem,
        token: &CancellationToken,
        resp: reqwest::Response,
        file: tokio::fs::File,
        initial_bytes: u64,
        expected_total: u64,
        part_path: &Path,
    ) -> Result<u64, TaskOutcome> {
        let mut writer = BufWriter::with_capacity(WRITE_BUF_CAPACITY, file);
        let mut stream = resp.bytes_stream();
        let mut written_total: u64 = initial_bytes;
        let mut speed_estimator = SpeedEstimator::new(Instant::now());

        loop {
            tokio::select! {
                biased;
                _ = token.cancelled() => {
                    let _ = writer.flush().await;
                    drop(writer);
                    let disk_len = tokio::fs::metadata(part_path)
                        .await
                        .map(|m| m.len())
                        .unwrap_or(written_total);
                    self.store.mutate_in_memory(|items| {
                        if let Some(entry) = items.iter_mut().find(|i| i.task_id == item.task_id) {
                            entry.downloaded_bytes = disk_len;
                            entry.speed_bps = 0;
                            entry.eta_secs = None;
                        }
                    });
                    return Err(TaskOutcome::PausedOrCancelled);
                }
                maybe_chunk = stream.next() => {
                    match maybe_chunk {
                        Some(Ok(chunk)) => {
                            if let Err(e) = writer.write_all(&chunk).await {
                                let _ = writer.flush().await;
                                drop(writer);
                                let disk_len = tokio::fs::metadata(part_path)
                                    .await
                                    .map(|m| m.len())
                                    .unwrap_or(written_total);
                                self.store.mutate_in_memory(|items| {
                                    if let Some(entry) = items.iter_mut().find(|i| i.task_id == item.task_id) {
                                        entry.downloaded_bytes = disk_len;
                                        entry.speed_bps = 0;
                                        entry.eta_secs = None;
                                    }
                                });
                                if is_disk_full_error(&e) {
                                    return Err(TaskOutcome::DiskFull);
                                }
                                return Err(TaskOutcome::Failed(
                                    "io_error",
                                    format!("寫入暫存檔失敗: {e}"),
                                ));
                            }

                            let chunk_len = chunk.len() as u64;
                            written_total = written_total.saturating_add(chunk_len);

                            let current_speed = speed_estimator.record(chunk_len, Instant::now());
                            let remaining = expected_total.saturating_sub(written_total);
                            let eta = speed_estimator.eta_secs(remaining);

                            self.store.mutate_in_memory(|items| {
                                if let Some(entry) = items.iter_mut().find(|i| i.task_id == item.task_id) {
                                    entry.downloaded_bytes = written_total;
                                    entry.speed_bps = current_speed;
                                    entry.eta_secs = eta;
                                }
                            });
                        }
                        Some(Err(_e)) => {
                            let _ = writer.flush().await;
                            drop(writer);
                            let disk_len = tokio::fs::metadata(part_path)
                                .await
                                .map(|m| m.len())
                                .unwrap_or(written_total);
                            self.store.mutate_in_memory(|items| {
                                if let Some(entry) = items.iter_mut().find(|i| i.task_id == item.task_id) {
                                    entry.downloaded_bytes = disk_len;
                                    entry.speed_bps = 0;
                                    entry.eta_secs = None;
                                }
                            });
                            return Err(TaskOutcome::Failed(
                                "network_interrupted",
                                "下載串流中斷".to_string(),
                            ));
                        }
                        None => break,
                    }
                }
            }
        }

        if let Err(e) = writer.flush().await {
            drop(writer);
            let disk_len = tokio::fs::metadata(part_path)
                .await
                .map(|m| m.len())
                .unwrap_or(written_total);
            self.store.mutate_in_memory(|items| {
                if let Some(entry) = items.iter_mut().find(|i| i.task_id == item.task_id) {
                    entry.downloaded_bytes = disk_len;
                    entry.speed_bps = 0;
                    entry.eta_secs = None;
                }
            });
            if is_disk_full_error(&e) {
                return Err(TaskOutcome::DiskFull);
            }
            return Err(TaskOutcome::Failed(
                "io_error",
                format!("寫入緩衝區失敗: {e}"),
            ));
        }

        drop(writer);

        let disk_len = tokio::fs::metadata(part_path)
            .await
            .map(|m| m.len())
            .unwrap_or(written_total);
        self.store.mutate_in_memory(|items| {
            if let Some(entry) = items.iter_mut().find(|i| i.task_id == item.task_id) {
                entry.downloaded_bytes = disk_len;
            }
        });

        Ok(disk_len)
    }
}

fn validate_writable_dir(download_dir: &str) -> Result<PathBuf, String> {
    let trimmed = download_dir.trim();
    if trimmed.is_empty() {
        return Err("no_download_dir: 尚未設定下載資料夾".to_string());
    }
    let dir = PathBuf::from(trimmed);
    std::fs::create_dir_all(&dir)
        .map_err(|e| format!("dir_not_writable: 無法建立下載資料夾 ({e})"))?;

    let seq = PROBE_SEQ.fetch_add(1, Ordering::Relaxed);
    let probe = dir.join(format!(".javdb_write_probe.{}.{}.tmp", std::process::id(), seq));
    std::fs::OpenOptions::new()
        .create_new(true)
        .write(true)
        .open(&probe)
        .map_err(|e| format!("dir_not_writable: 下載資料夾無法寫入 ({e})"))?;
    let _ = std::fs::remove_file(&probe);
    Ok(dir)
}

fn assign_target_dir_if_needed(item: &mut DownloadItem, validated_dir: &str) {
    if item.target_dir.is_empty() {
        item.target_dir = validated_dir.to_string();
        return;
    }
    if !item.resolved_filename.is_empty() {
        let part_path = Path::new(&item.target_dir).join(format!("{}.part", item.resolved_filename));
        if part_path.exists() {
            return;
        }
    }
    if item.target_dir != validated_dir {
        item.target_dir = validated_dir.to_string();
        item.resolved_filename.clear();
        item.downloaded_bytes = 0;
        item.etag = None;
        item.last_modified = None;
    }
}

fn remove_part_file_if_present(item: &DownloadItem) {
    if item.target_dir.is_empty() || item.resolved_filename.is_empty() {
        return;
    }
    let part_path = Path::new(&item.target_dir).join(format!("{}.part", item.resolved_filename));
    if let Err(e) = std::fs::remove_file(&part_path) {
        if e.kind() != std::io::ErrorKind::NotFound {
            eprintln!(
                "[download] failed to remove part file for {}: {e}",
                item.task_id
            );
        }
    }
}

fn extract_strong_etag(headers: &reqwest::header::HeaderMap) -> Option<String> {
    headers
        .get(reqwest::header::ETAG)
        .and_then(|v| v.to_str().ok())
        .map(|s| s.trim().to_string())
        .filter(|s| is_strong_etag(s))
}

fn extract_last_modified(headers: &reqwest::header::HeaderMap) -> Option<String> {
    headers
        .get(reqwest::header::LAST_MODIFIED)
        .and_then(|v| v.to_str().ok())
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
}

fn same_volume_or_dir(a: &str, b: &str) -> bool {
    if a == b {
        return true;
    }
    #[cfg(windows)]
    {
        if a.eq_ignore_ascii_case(b) {
            return true;
        }
        let pa = Path::new(a).components().next();
        let pb = Path::new(b).components().next();
        match (pa, pb) {
            (Some(ca), Some(cb)) => ca
                .as_os_str()
                .to_string_lossy()
                .eq_ignore_ascii_case(&cb.as_os_str().to_string_lossy()),
            _ => false,
        }
    }
    #[cfg(not(windows))]
    {
        let _ = (a, b);
        true
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::download_store::DownloadStatus;
    use std::fs;
    use std::path::PathBuf;
    use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};
    use std::sync::Mutex;
    use std::time::Duration;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tokio::net::TcpListener;

    static TEST_DIR_SEQ: AtomicU64 = AtomicU64::new(0);

    fn temp_dir(label: &str) -> PathBuf {
        let id = TEST_DIR_SEQ.fetch_add(1, Ordering::SeqCst);
        let dir = std::env::temp_dir().join(format!(
            "javdbmagnet-dlmgr-{}-{}-{}",
            label,
            std::process::id(),
            id
        ));
        let _ = fs::create_dir_all(&dir);
        dir
    }

    struct RecordingSink {
        states: Mutex<Vec<DownloadStateEvent>>,
        progress: Mutex<Vec<DownloadProgressEvent>>,
    }

    impl RecordingSink {
        fn new() -> Arc<Self> {
            Arc::new(Self {
                states: Mutex::new(Vec::new()),
                progress: Mutex::new(Vec::new()),
            })
        }
    }

    impl DownloadEventSink for RecordingSink {
        fn emit_progress(&self, ev: DownloadProgressEvent) {
            self.progress.lock().unwrap().push(ev);
        }
        fn emit_state(&self, ev: DownloadStateEvent) {
            self.states.lock().unwrap().push(ev);
        }
    }

    struct MockDiskSpace(u64);
    impl DiskSpaceProvider for MockDiskSpace {
        fn available_bytes(&self, _dir: &Path) -> Result<u64, String> {
            Ok(self.0)
        }
    }

    async fn wait_until<F>(timeout_ms: u64, mut pred: F) -> bool
    where
        F: FnMut() -> bool,
    {
        let deadline = tokio::time::Instant::now() + Duration::from_millis(timeout_ms);
        while tokio::time::Instant::now() < deadline {
            if pred() {
                return true;
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        pred()
    }

    async fn read_http_request(socket: &mut tokio::net::TcpStream) -> String {
        let mut buf = Vec::new();
        let mut tmp = [0u8; 2048];
        loop {
            let n = socket.read(&mut tmp).await.unwrap_or(0);
            if n == 0 {
                break;
            }
            buf.extend_from_slice(&tmp[..n]);
            if buf.windows(4).any(|w| w == b"\r\n\r\n") {
                break;
            }
        }
        String::from_utf8_lossy(&buf).to_string()
    }

    fn test_input(url: &str, filename: &str, filesize: u64) -> DownloadEnqueueInput {
        DownloadEnqueueInput {
            torrent_id: "T1".to_string(),
            code: "SNOS-192".to_string(),
            original_url: format!("https://real-debrid.com/d/{filename}"),
            download_url: url.to_string(),
            filename: filename.to_string(),
            filesize,
            error: None,
        }
    }

    #[tokio::test]
    async fn manager_mock_http_full_download_writes_part_then_renames_and_emits_events() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let saw_auth_or_cookie = Arc::new(Mutex::new(false));
        let flag = saw_auth_or_cookie.clone();
        let payload: Vec<u8> = (0..8192u32).map(|i| (i % 251) as u8).collect();
        let payload_srv = payload.clone();

        tokio::spawn(async move {
            if let Ok((mut sock, _)) = listener.accept().await {
                let req = read_http_request(&mut sock).await;
                let lower = req.to_ascii_lowercase();
                if lower.contains("\r\nauthorization:") || lower.contains("\r\ncookie:") {
                    *flag.lock().unwrap() = true;
                }
                let head = format!(
                    "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nContent-Type: video/mp4\r\nETag: \"abc123\"\r\nConnection: close\r\n\r\n",
                    payload_srv.len()
                );
                let _ = sock.write_all(head.as_bytes()).await;
                let mid = payload_srv.len() / 2;
                let _ = sock.write_all(&payload_srv[..mid]).await;
                let _ = sock.flush().await;
                tokio::time::sleep(Duration::from_millis(320)).await;
                let _ = sock.write_all(&payload_srv[mid..]).await;
                let _ = sock.flush().await;
            }
        });

        let data_dir = temp_dir("full_data");
        let dl_dir = temp_dir("full_dl");
        let sink = RecordingSink::new();
        let mgr = DownloadManager::with_providers(
            &data_dir,
            2,
            sink.clone(),
            Arc::new(MockDiskSpace(100_000_000_000)),
            true,
            1024,
        )
        .unwrap();
        let _ticker = mgr.spawn_progress_ticker();

        let items = mgr
            .enqueue(vec![test_input(
                &format!("http://127.0.0.1:{}/d/ABC/movie.mp4", addr.port()),
                "movie.mp4",
                payload.len() as u64,
            )])
            .await
            .unwrap();
        let task_id = items[0].task_id.clone();

        mgr.start(&task_id, dl_dir.to_str().unwrap())
            .await
            .unwrap();

        let done = wait_until(5000, || {
            mgr.list()
                .iter()
                .any(|i| i.task_id == task_id && i.status == DownloadStatus::Completed)
        })
        .await;
        assert!(done, "task did not complete in time");
        assert!(!*saw_auth_or_cookie.lock().unwrap());
        assert_eq!(fs::read(dl_dir.join("movie.mp4")).unwrap(), payload);
        assert!(!dl_dir.join("movie.mp4.part").exists());

        let states = sink.states.lock().unwrap();
        assert!(states.iter().any(|s| s.reason == "enqueued"));
        assert!(states.iter().any(|s| s.reason == "started"));
        assert!(states.iter().any(|s| s.reason == "completed"));
        assert!(!sink.progress.lock().unwrap().is_empty());
        mgr.shutdown_all().await;
    }

    #[tokio::test]
    async fn manager_mock_http_resume_206_appends_with_range_and_if_range() {
        let full: Vec<u8> = (0..1000u32).map(|i| (i % 251) as u8).collect();
        let part_len = 400usize;
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let captured_headers = Arc::new(Mutex::new(String::new()));
        let cap_clone = captured_headers.clone();
        let full_srv = full.clone();

        tokio::spawn(async move {
            if let Ok((mut sock, _)) = listener.accept().await {
                let req = read_http_request(&mut sock).await;
                *cap_clone.lock().unwrap() = req;
                let rest = &full_srv[part_len..];
                let head = format!(
                    "HTTP/1.1 206 Partial Content\r\nContent-Range: bytes {}-{}/{}\r\nContent-Length: {}\r\nETag: \"strong-etag\"\r\nConnection: close\r\n\r\n",
                    part_len,
                    full_srv.len() - 1,
                    full_srv.len(),
                    rest.len()
                );
                let _ = sock.write_all(head.as_bytes()).await;
                let _ = sock.write_all(rest).await;
            }
        });

        let data_dir = temp_dir("r206_data");
        let dl_dir = temp_dir("r206_dl");
        fs::write(dl_dir.join("resume.mp4.part"), &full[..part_len]).unwrap();

        let existing = crate::download_store::DownloadItem {
            task_id: "t_206".to_string(),
            dedupe_key: "https://real-debrid.com/d/r206".to_string(),
            torrent_id: "T1".to_string(),
            code: "SNOS-192".to_string(),
            filename: "resume.mp4".to_string(),
            resolved_filename: "resume.mp4".to_string(),
            target_dir: dl_dir.to_string_lossy().to_string(),
            total_bytes: full.len() as u64,
            downloaded_bytes: part_len as u64,
            speed_bps: 0,
            eta_secs: None,
            status: DownloadStatus::Paused,
            original_url: "https://real-debrid.com/d/r206".to_string(),
            download_url: format!("http://127.0.0.1:{}/d/TOKEN/resume.mp4", addr.port()),
            etag: Some("\"strong-etag\"".to_string()),
            last_modified: None,
            error_code: None,
            error_message: None,
            added_at: "2026-12-16T00:00:00Z".to_string(),
            completed_at: None,
        };
        fs::write(
            data_dir.join("download_queue.json"),
            serde_json::to_string(&vec![existing]).unwrap(),
        )
        .unwrap();

        let sink = RecordingSink::new();
        let mgr = DownloadManager::with_providers(
            &data_dir,
            2,
            sink,
            Arc::new(MockDiskSpace(100_000_000_000)),
            true,
            1024,
        )
        .unwrap();
        mgr.start("t_206", dl_dir.to_str().unwrap()).await.unwrap();

        let done = wait_until(5000, || {
            mgr.list()
                .iter()
                .any(|i| i.task_id == "t_206" && i.status == DownloadStatus::Completed)
        })
        .await;
        assert!(done);
        let headers = captured_headers.lock().unwrap().to_ascii_lowercase();
        assert!(headers.contains("range: bytes=400-"), "headers: {headers}");
        assert!(
            headers.contains("if-range: \"strong-etag\""),
            "headers: {headers}"
        );
        assert_eq!(fs::read(dl_dir.join("resume.mp4")).unwrap(), full);
    }

    #[tokio::test]
    async fn manager_mock_http_resume_200_truncates_part_and_rewrites_from_zero() {
        let full: Vec<u8> = (0..1000u32).map(|i| ((i * 7) % 251) as u8).collect();
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let full_srv = full.clone();

        tokio::spawn(async move {
            if let Ok((mut sock, _)) = listener.accept().await {
                let _ = read_http_request(&mut sock).await;
                let head = format!(
                    "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                    full_srv.len()
                );
                let _ = sock.write_all(head.as_bytes()).await;
                let _ = sock.write_all(&full_srv).await;
            }
        });

        let data_dir = temp_dir("r200_data");
        let dl_dir = temp_dir("r200_dl");
        fs::write(dl_dir.join("r200.mp4.part"), vec![0xAAu8; 1500]).unwrap();
        let existing = crate::download_store::DownloadItem {
            task_id: "t_200".to_string(),
            dedupe_key: "k200".to_string(),
            torrent_id: "T1".to_string(),
            code: String::new(),
            filename: "r200.mp4".to_string(),
            resolved_filename: "r200.mp4".to_string(),
            target_dir: dl_dir.to_string_lossy().to_string(),
            total_bytes: full.len() as u64,
            downloaded_bytes: 1500,
            speed_bps: 0,
            eta_secs: None,
            status: DownloadStatus::Paused,
            original_url: "https://real-debrid.com/d/r200".to_string(),
            download_url: format!("http://127.0.0.1:{}/r200.mp4", addr.port()),
            etag: None,
            last_modified: None,
            error_code: None,
            error_message: None,
            added_at: "2026-12-16T00:00:00Z".to_string(),
            completed_at: None,
        };
        fs::write(
            data_dir.join("download_queue.json"),
            serde_json::to_string(&vec![existing]).unwrap(),
        )
        .unwrap();

        let mgr = DownloadManager::with_providers(
            &data_dir,
            2,
            RecordingSink::new(),
            Arc::new(MockDiskSpace(100_000_000_000)),
            true,
            1024,
        )
        .unwrap();
        mgr.start("t_200", dl_dir.to_str().unwrap()).await.unwrap();

        let done = wait_until(5000, || {
            mgr.list()
                .iter()
                .any(|i| i.task_id == "t_200" && i.status == DownloadStatus::Completed)
        })
        .await;
        assert!(done);
        assert_eq!(fs::read(dl_dir.join("r200.mp4")).unwrap(), full);
    }

    #[tokio::test]
    async fn manager_mock_http_resume_206_mismatched_content_range_aborts_protecting_part() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();

        tokio::spawn(async move {
            if let Ok((mut sock, _)) = listener.accept().await {
                let _ = read_http_request(&mut sock).await;
                let head = "HTTP/1.1 206 Partial Content\r\nContent-Range: bytes 100-999/1000\r\nContent-Length: 900\r\nConnection: close\r\n\r\n";
                let _ = sock.write_all(head.as_bytes()).await;
                let _ = sock.write_all(&vec![0xBBu8; 900]).await;
            }
        });

        let data_dir = temp_dir("mismatch_data");
        let dl_dir = temp_dir("mismatch_dl");
        let original_part = vec![0x11u8; 400];
        fs::write(dl_dir.join("bad206.mp4.part"), &original_part).unwrap();
        let existing = crate::download_store::DownloadItem {
            task_id: "t_bad206".to_string(),
            dedupe_key: "kbad206".to_string(),
            torrent_id: "T1".to_string(),
            code: String::new(),
            filename: "bad206.mp4".to_string(),
            resolved_filename: "bad206.mp4".to_string(),
            target_dir: dl_dir.to_string_lossy().to_string(),
            total_bytes: 1000,
            downloaded_bytes: 400,
            speed_bps: 0,
            eta_secs: None,
            status: DownloadStatus::Paused,
            original_url: "https://real-debrid.com/d/bad206".to_string(),
            download_url: format!("http://127.0.0.1:{}/bad206.mp4", addr.port()),
            etag: None,
            last_modified: None,
            error_code: None,
            error_message: None,
            added_at: "2026-12-16T00:00:00Z".to_string(),
            completed_at: None,
        };
        fs::write(
            data_dir.join("download_queue.json"),
            serde_json::to_string(&vec![existing]).unwrap(),
        )
        .unwrap();

        let mgr = DownloadManager::with_providers(
            &data_dir,
            2,
            RecordingSink::new(),
            Arc::new(MockDiskSpace(100_000_000_000)),
            true,
            1024,
        )
        .unwrap();
        mgr.start("t_bad206", dl_dir.to_str().unwrap())
            .await
            .unwrap();

        let failed = wait_until(5000, || {
            mgr.list()
                .iter()
                .any(|i| i.task_id == "t_bad206" && i.status == DownloadStatus::Failed)
        })
        .await;
        assert!(failed);
        let item = mgr.list().into_iter().next().unwrap();
        assert_eq!(item.error_code.as_deref(), Some("range_mismatch"));
        assert_eq!(
            fs::read(dl_dir.join("bad206.mp4.part")).unwrap(),
            original_part
        );
    }

    #[tokio::test]
    async fn manager_mock_http_resume_416_at_exact_length_finalizes_rename() {
        let full = vec![0x55u8; 512];
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();

        tokio::spawn(async move {
            if let Ok((mut sock, _)) = listener.accept().await {
                let _ = read_http_request(&mut sock).await;
                let head = "HTTP/1.1 416 Range Not Satisfiable\r\nContent-Range: bytes */512\r\nContent-Length: 0\r\nConnection: close\r\n\r\n";
                let _ = sock.write_all(head.as_bytes()).await;
            }
        });

        let data_dir = temp_dir("r416_data");
        let dl_dir = temp_dir("r416_dl");
        fs::write(dl_dir.join("done416.mp4.part"), &full).unwrap();
        let existing = crate::download_store::DownloadItem {
            task_id: "t_416".to_string(),
            dedupe_key: "k416".to_string(),
            torrent_id: "T1".to_string(),
            code: String::new(),
            filename: "done416.mp4".to_string(),
            resolved_filename: "done416.mp4".to_string(),
            target_dir: dl_dir.to_string_lossy().to_string(),
            total_bytes: 512,
            downloaded_bytes: 512,
            speed_bps: 0,
            eta_secs: None,
            status: DownloadStatus::Paused,
            original_url: "https://real-debrid.com/d/416".to_string(),
            download_url: format!("http://127.0.0.1:{}/416.mp4", addr.port()),
            etag: None,
            last_modified: None,
            error_code: None,
            error_message: None,
            added_at: "2026-12-16T00:00:00Z".to_string(),
            completed_at: None,
        };
        fs::write(
            data_dir.join("download_queue.json"),
            serde_json::to_string(&vec![existing]).unwrap(),
        )
        .unwrap();

        let mgr = DownloadManager::with_providers(
            &data_dir,
            2,
            RecordingSink::new(),
            Arc::new(MockDiskSpace(100_000_000_000)),
            true,
            1024,
        )
        .unwrap();
        mgr.start("t_416", dl_dir.to_str().unwrap()).await.unwrap();

        let done = wait_until(5000, || {
            mgr.list()
                .iter()
                .any(|i| i.task_id == "t_416" && i.status == DownloadStatus::Completed)
        })
        .await;
        assert!(done);
        assert_eq!(fs::read(dl_dir.join("done416.mp4")).unwrap(), full);
        assert!(!dl_dir.join("done416.mp4.part").exists());
    }

    #[tokio::test]
    async fn manager_mock_http_early_eof_fails_network_interrupted_and_keeps_part() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();

        tokio::spawn(async move {
            if let Ok((mut sock, _)) = listener.accept().await {
                let _ = read_http_request(&mut sock).await;
                let head = "HTTP/1.1 200 OK\r\nContent-Length: 1000\r\nConnection: close\r\n\r\n";
                let _ = sock.write_all(head.as_bytes()).await;
                let _ = sock.write_all(&vec![0x33u8; 400]).await;
                let _ = sock.shutdown().await;
            }
        });

        let data_dir = temp_dir("eof_data");
        let dl_dir = temp_dir("eof_dl");
        let mgr = DownloadManager::with_providers(
            &data_dir,
            2,
            RecordingSink::new(),
            Arc::new(MockDiskSpace(100_000_000_000)),
            true,
            1024,
        )
        .unwrap();
        let items = mgr
            .enqueue(vec![test_input(
                &format!("http://127.0.0.1:{}/eof.mp4", addr.port()),
                "eof.mp4",
                1000,
            )])
            .await
            .unwrap();
        let tid = items[0].task_id.clone();
        mgr.start(&tid, dl_dir.to_str().unwrap()).await.unwrap();

        let failed = wait_until(5000, || {
            mgr.list()
                .iter()
                .any(|i| i.task_id == tid && i.status == DownloadStatus::Failed)
        })
        .await;
        assert!(failed);
        let item = mgr.list().into_iter().next().unwrap();
        assert_eq!(item.error_code.as_deref(), Some("network_interrupted"));
        assert!(!dl_dir.join("eof.mp4").exists());
        assert_eq!(
            fs::metadata(dl_dir.join("eof.mp4.part")).unwrap().len(),
            400
        );
    }

    #[tokio::test]
    async fn manager_mock_http_html_response_fails_link_expired() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();

        tokio::spawn(async move {
            if let Ok((mut sock, _)) = listener.accept().await {
                let _ = read_http_request(&mut sock).await;
                let body = "<html><body>Expired</body></html>";
                let head = format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                    body.len(),
                    body
                );
                let _ = sock.write_all(head.as_bytes()).await;
            }
        });

        let data_dir = temp_dir("html_data");
        let dl_dir = temp_dir("html_dl");
        let mgr = DownloadManager::with_providers(
            &data_dir,
            2,
            RecordingSink::new(),
            Arc::new(MockDiskSpace(100_000_000_000)),
            true,
            1024,
        )
        .unwrap();
        let items = mgr
            .enqueue(vec![test_input(
                &format!("http://127.0.0.1:{}/html.mp4", addr.port()),
                "html.mp4",
                1000,
            )])
            .await
            .unwrap();
        let tid = items[0].task_id.clone();
        mgr.start(&tid, dl_dir.to_str().unwrap()).await.unwrap();

        let failed = wait_until(5000, || {
            mgr.list()
                .iter()
                .any(|i| i.task_id == tid && i.status == DownloadStatus::Failed)
        })
        .await;
        assert!(failed);
        let item = mgr.list().into_iter().next().unwrap();
        assert_eq!(item.error_code.as_deref(), Some("link_expired"));
        assert!(!dl_dir.join("html.mp4").exists());
    }

    #[tokio::test]
    async fn manager_mock_http_redirect_over_3_hops_or_disallowed_host_fails() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let port = addr.port();
        let saw_referer = Arc::new(Mutex::new(false));
        let saw_referer_srv = saw_referer.clone();
        let ok_payload = vec![0x42u8; 64];
        let ok_payload_srv = ok_payload.clone();

        tokio::spawn(async move {
            while let Ok((mut sock, _)) = listener.accept().await {
                let ref_flag = saw_referer_srv.clone();
                let payload = ok_payload_srv.clone();
                tokio::spawn(async move {
                    let req = read_http_request(&mut sock).await;
                    if req.to_ascii_lowercase().contains("\r\nreferer:") {
                        *ref_flag.lock().unwrap() = true;
                    }
                    let first_line = req.lines().next().unwrap_or("");
                    if first_line.contains("/ok3_final") || first_line.contains("/loop4_final") {
                        let head = format!(
                            "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                            payload.len()
                        );
                        let _ = sock.write_all(head.as_bytes()).await;
                        let _ = sock.write_all(&payload).await;
                        return;
                    }

                    let next = if first_line.contains("/ok3_1") {
                        format!("http://127.0.0.1:{port}/ok3_2")
                    } else if first_line.contains("/ok3_2") {
                        format!("http://127.0.0.1:{port}/ok3_3")
                    } else if first_line.contains("/ok3_3") {
                        format!("http://127.0.0.1:{port}/ok3_final")
                    } else if first_line.contains("/loop4_1") {
                        format!("http://127.0.0.1:{port}/loop4_2")
                    } else if first_line.contains("/loop4_2") {
                        format!("http://127.0.0.1:{port}/loop4_3")
                    } else if first_line.contains("/loop4_3") {
                        format!("http://127.0.0.1:{port}/loop4_4")
                    } else if first_line.contains("/loop4_4") {
                        format!("http://127.0.0.1:{port}/loop4_final")
                    } else {
                        "https://evil.example.com/payload.mp4".to_string()
                    };
                    let resp = format!(
                        "HTTP/1.1 302 Found\r\nLocation: {next}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                    );
                    let _ = sock.write_all(resp.as_bytes()).await;
                });
            }
        });

        let data_dir = temp_dir("redir_data");
        let dl_dir = temp_dir("redir_dl");
        let mgr = DownloadManager::with_providers(
            &data_dir,
            3,
            RecordingSink::new(),
            Arc::new(MockDiskSpace(100_000_000_000)),
            true,
            1024,
        )
        .unwrap();

        let items = mgr
            .enqueue(vec![
                test_input(
                    &format!("http://127.0.0.1:{port}/ok3_1"),
                    "ok_3_hops.mp4",
                    ok_payload.len() as u64,
                ),
                test_input(
                    &format!("http://127.0.0.1:{port}/loop4_1"),
                    "too_many_hops.mp4",
                    ok_payload.len() as u64,
                ),
                test_input(
                    &format!("http://127.0.0.1:{port}/evil_redir"),
                    "evil_redir.mp4",
                    100,
                ),
            ])
            .await
            .unwrap();
        let ok_id = items[0].task_id.clone();
        let over_id = items[1].task_id.clone();
        let evil_id = items[2].task_id.clone();

        mgr.start_all(dl_dir.to_str().unwrap()).await.unwrap();

        let done = wait_until(5000, || {
            let list = mgr.list();
            list.iter().all(|i| {
                matches!(
                    i.status,
                    DownloadStatus::Completed | DownloadStatus::Failed
                )
            })
        })
        .await;
        assert!(done);

        let list = mgr.list();
        let ok_item = list.iter().find(|i| i.task_id == ok_id).unwrap();
        assert_eq!(ok_item.status, DownloadStatus::Completed);
        assert_eq!(fs::read(dl_dir.join("ok_3_hops.mp4")).unwrap(), ok_payload);
        assert!(!*saw_referer.lock().unwrap(), "redirect must not leak Referer header");

        for fail_id in [over_id, evil_id] {
            let item = list.iter().find(|i| i.task_id == fail_id).unwrap();
            assert_eq!(item.status, DownloadStatus::Failed);
            assert_eq!(item.error_code.as_deref(), Some("redirect_not_allowed"));
            if let Some(msg) = &item.error_message {
                assert!(!msg.contains("/loop4_"));
                assert!(!msg.contains("evil.example.com/payload"));
            }
        }
    }

    #[tokio::test]
    async fn manager_concurrency_cap_never_exceeds_limit_and_respects_dynamic_resize() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let in_flight = Arc::new(AtomicUsize::new(0));
        let max_seen = Arc::new(AtomicUsize::new(0));
        let in_flight_srv = in_flight.clone();
        let max_seen_srv = max_seen.clone();

        tokio::spawn(async move {
            while let Ok((mut sock, _)) = listener.accept().await {
                let cur_cnt = in_flight_srv.clone();
                let max_cnt = max_seen_srv.clone();
                tokio::spawn(async move {
                    let cur = cur_cnt.fetch_add(1, Ordering::SeqCst) + 1;
                    max_cnt.fetch_max(cur, Ordering::SeqCst);
                    let _ = read_http_request(&mut sock).await;
                    tokio::time::sleep(Duration::from_millis(220)).await;
                    let body = vec![0x22u8; 256];
                    let head = format!(
                        "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                        body.len()
                    );
                    let _ = sock.write_all(head.as_bytes()).await;
                    let _ = sock.write_all(&body).await;
                    cur_cnt.fetch_sub(1, Ordering::SeqCst);
                });
            }
        });

        let data_dir = temp_dir("conc_data");
        let dl_dir = temp_dir("conc_dl");
        let mgr = DownloadManager::with_providers(
            &data_dir,
            2,
            RecordingSink::new(),
            Arc::new(MockDiskSpace(100_000_000_000)),
            true,
            1024,
        )
        .unwrap();

        let inputs: Vec<_> = (0..5)
            .map(|i| {
                test_input(
                    &format!("http://127.0.0.1:{}/f{i}.mp4", addr.port()),
                    &format!("f{i}.mp4"),
                    256,
                )
            })
            .collect();
        mgr.enqueue(inputs).await.unwrap();
        mgr.start_all(dl_dir.to_str().unwrap()).await.unwrap();

        tokio::time::sleep(Duration::from_millis(100)).await;
        assert!(max_seen.load(Ordering::SeqCst) <= 2);

        assert_eq!(mgr.set_concurrency(4), 4);
        let done = wait_until(5000, || {
            mgr.list()
                .iter()
                .all(|i| i.status == DownloadStatus::Completed)
        })
        .await;
        assert!(done);
        assert!(max_seen.load(Ordering::SeqCst) <= 4);
        assert!(max_seen.load(Ordering::SeqCst) >= 3);
    }

    #[tokio::test]
    async fn manager_cancel_with_delete_part_waits_for_handle_drop_before_removing_file() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();

        tokio::spawn(async move {
            if let Ok((mut sock, _)) = listener.accept().await {
                let _ = read_http_request(&mut sock).await;
                let head = "HTTP/1.1 200 OK\r\nContent-Length: 1048576\r\nConnection: close\r\n\r\n";
                let _ = sock.write_all(head.as_bytes()).await;
                let _ = sock.write_all(&vec![0x77u8; 4096]).await;
                let _ = sock.flush().await;
                tokio::time::sleep(Duration::from_secs(5)).await;
            }
        });

        let data_dir = temp_dir("cancel_data");
        let dl_dir = temp_dir("cancel_dl");
        let mgr = DownloadManager::with_providers(
            &data_dir,
            2,
            RecordingSink::new(),
            Arc::new(MockDiskSpace(100_000_000_000)),
            true,
            1024,
        )
        .unwrap();

        let items = mgr
            .enqueue(vec![test_input(
                &format!("http://127.0.0.1:{}/cancel.mp4", addr.port()),
                "cancel.mp4",
                1_048_576,
            )])
            .await
            .unwrap();
        let tid = items[0].task_id.clone();
        mgr.start(&tid, dl_dir.to_str().unwrap()).await.unwrap();

        let started_writing = wait_until(3000, || dl_dir.join("cancel.mp4.part").exists()).await;
        assert!(started_writing);

        let cancelled = mgr.cancel(&tid, Some(true)).await.unwrap();
        assert!(
            mgr.workers.lock().unwrap().is_empty(),
            "worker must finish and leave workers map before cancel returns"
        );
        let part_path = dl_dir.join("cancel.mp4.part");
        assert!(!part_path.exists());
        // Verify no open file handle remains (on Windows, an unlinked open handle
        // causes create_new on the same path to fail with PermissionDenied).
        let probe = fs::OpenOptions::new()
            .create_new(true)
            .write(true)
            .open(&part_path)
            .expect("part path must be fully released after cancel");
        drop(probe);
        fs::remove_file(&part_path).unwrap();

        tokio::time::sleep(Duration::from_millis(50)).await;
        let final_item = mgr
            .list()
            .into_iter()
            .find(|i| i.task_id == tid)
            .unwrap();
        assert_eq!(cancelled.status, DownloadStatus::Cancelled);
        assert_eq!(final_item.status, DownloadStatus::Cancelled);
        assert_eq!(final_item.downloaded_bytes, 0);
        assert!(!part_path.exists());
    }

    #[tokio::test]
    async fn manager_pause_all_stops_active_and_queued_without_spawning_new_workers() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let req_count = Arc::new(AtomicUsize::new(0));
        let req_count_srv = req_count.clone();
        let (started_tx, started_rx) = tokio::sync::oneshot::channel::<()>();
        let started_tx = Arc::new(Mutex::new(Some(started_tx)));

        tokio::spawn(async move {
            while let Ok((mut sock, _)) = listener.accept().await {
                let count = req_count_srv.clone();
                let tx_holder = started_tx.clone();
                tokio::spawn(async move {
                    count.fetch_add(1, Ordering::SeqCst);
                    let _ = read_http_request(&mut sock).await;
                    let head =
                        "HTTP/1.1 200 OK\r\nContent-Length: 1048576\r\nConnection: close\r\n\r\n";
                    let _ = sock.write_all(head.as_bytes()).await;
                    let _ = sock.write_all(&vec![0x55u8; 4096]).await;
                    let _ = sock.flush().await;
                    if let Some(tx) = tx_holder.lock().unwrap().take() {
                        let _ = tx.send(());
                    }
                    tokio::time::sleep(Duration::from_secs(5)).await;
                });
            }
        });

        let data_dir = temp_dir("pause_all_data");
        let dl_dir = temp_dir("pause_all_dl");
        let mgr = DownloadManager::with_providers(
            &data_dir,
            1,
            RecordingSink::new(),
            Arc::new(MockDiskSpace(100_000_000_000)),
            true,
            1024,
        )
        .unwrap();

        let inputs: Vec<_> = (1..=3)
            .map(|i| {
                test_input(
                    &format!("http://127.0.0.1:{}/p{i}.mp4", addr.port()),
                    &format!("p{i}.mp4"),
                    1_048_576,
                )
            })
            .collect();
        mgr.enqueue(inputs).await.unwrap();
        mgr.start_all(dl_dir.to_str().unwrap()).await.unwrap();

        tokio::time::timeout(Duration::from_secs(3), started_rx)
            .await
            .expect("first download should start")
            .unwrap();

        let paused = mgr.pause_all().await.unwrap();
        assert!(
            mgr.workers.lock().unwrap().is_empty(),
            "workers must be empty when pause_all returns"
        );
        tokio::time::sleep(Duration::from_millis(150)).await;
        assert_eq!(
            req_count.load(Ordering::SeqCst),
            1,
            "pause_all must not spawn queued workers"
        );
        assert_eq!(paused.len(), 3);
        assert!(paused.iter().all(|i| i.status == DownloadStatus::Paused));
        assert!(mgr.list().iter().all(|i| i.status == DownloadStatus::Paused));
    }

    #[test]
    fn worker_drop_guard_only_removes_matching_worker_id() {
        let workers = Arc::new(Mutex::new(HashMap::new()));
        let (tx1, _rx1) = watch::channel(false);
        let (tx2, rx2) = watch::channel(false);

        workers.lock().unwrap().insert(
            "task_1".to_string(),
            ActiveWorker {
                worker_id: 2,
                token: CancellationToken::new(),
                done_rx: rx2,
                handle: None,
            },
        );

        let stale_guard = WorkerDropGuard {
            task_id: "task_1".to_string(),
            worker_id: 1,
            workers: Arc::clone(&workers),
            done_tx: tx1,
        };
        drop(stale_guard);

        assert_eq!(
            workers.lock().unwrap().get("task_1").map(|w| w.worker_id),
            Some(2),
            "stale worker drop guard must not remove newer worker entry"
        );

        let current_guard = WorkerDropGuard {
            task_id: "task_1".to_string(),
            worker_id: 2,
            workers: Arc::clone(&workers),
            done_tx: tx2,
        };
        drop(current_guard);

        assert!(workers.lock().unwrap().is_empty());
    }

    #[tokio::test]
    async fn manager_disk_full_preflight_triggers_circuit_break_and_pauses_queued_items() {
        let data_dir = temp_dir("df_data");
        let dl_dir = temp_dir("df_dl");
        let sink = RecordingSink::new();
        let mgr = DownloadManager::with_providers(
            &data_dir,
            1,
            sink.clone(),
            Arc::new(MockDiskSpace(100)),
            true,
            1024,
        )
        .unwrap();

        let items = mgr
            .enqueue(vec![
                test_input("http://127.0.0.1:19999/a.mp4", "a.mp4", 5000),
                test_input("http://127.0.0.1:19999/b.mp4", "b.mp4", 5000),
            ])
            .await
            .unwrap();
        let first_id = items[0].task_id.clone();
        let second_id = items[1].task_id.clone();

        mgr.start_all(dl_dir.to_str().unwrap()).await.unwrap();

        let broke = wait_until(3000, || {
            let list = mgr.list();
            let first = list.iter().find(|i| i.task_id == first_id);
            let second = list.iter().find(|i| i.task_id == second_id);
            matches!(first, Some(i) if i.status == DownloadStatus::Failed)
                && matches!(second, Some(i) if i.status == DownloadStatus::Paused)
        })
        .await;
        assert!(broke);

        let list = mgr.list();
        let first = list.iter().find(|i| i.task_id == first_id).unwrap();
        assert_eq!(first.error_code.as_deref(), Some("disk_full"));
        assert!(sink
            .states
            .lock()
            .unwrap()
            .iter()
            .any(|s| s.reason == "disk_full_circuit_break"));
    }

    #[tokio::test]
    async fn download_manager_lifecycle_ingest_pause_retry_clear_and_remove() {
        let data_dir = temp_dir("lifecycle_data");
        let dl_dir = temp_dir("lifecycle_dl");
        let sink = RecordingSink::new();
        let mgr = DownloadManager::new(&data_dir, 2, sink).unwrap();

        let links = vec![
            RdLink {
                original: "https://real-debrid.com/d/OK1".to_string(),
                download: "https://s12.download.real-debrid.com/d/SIG1/ok1.mp4".to_string(),
                filename: "ok1.mp4".to_string(),
                filesize: 1024,
                streamable: 1,
                error: None,
            },
            RdLink {
                original: "https://real-debrid.com/d/ERR1".to_string(),
                download: String::new(),
                filename: "err1.mp4".to_string(),
                filesize: 512,
                streamable: 0,
                error: Some("hoster_unavailable https://s12.download.real-debrid.com/d/12345678SECRETTOKEN/secret_movie.mp4".to_string()),
            },
        ];
        let items = mgr.ingest_rd_links("T_99", "SSIS-001", &links).await.unwrap();
        assert_eq!(items.len(), 2);

        let err_item = items.iter().find(|i| i.filename == "err1.mp4").unwrap();
        assert_eq!(err_item.status, DownloadStatus::Failed);
        assert_eq!(err_item.error_code.as_deref(), Some("unrestrict_failed"));
        let err_msg = err_item.error_message.as_deref().unwrap();
        assert!(!err_msg.contains("SECRETTOKEN"));
        assert!(!err_msg.contains("secret_movie.mp4"));

        // retry_failed must exclude unrestrict_failed with empty download_url
        let after_retry_failed = mgr.retry_failed(dl_dir.to_str().unwrap()).await.unwrap();
        let err_after = after_retry_failed
            .iter()
            .find(|i| i.task_id == err_item.task_id)
            .unwrap();
        assert_eq!(err_after.status, DownloadStatus::Failed);

        // pause_all and clear_completed do not error on idle queue
        mgr.pause_all().await.unwrap();
        mgr.clear_completed().await.unwrap();

        // remove deletes queue item
        let ok_id = items
            .iter()
            .find(|i| i.filename == "ok1.mp4")
            .unwrap()
            .task_id
            .clone();
        let after_remove = mgr.remove(&ok_id, Some(false)).await.unwrap();
        assert_eq!(after_remove.len(), 1);

        // pause / retry error on missing task
        assert!(mgr.pause("missing").await.is_err());
        assert!(mgr.retry("missing", dl_dir.to_str().unwrap()).await.is_err());

        mgr.shutdown_all().await;
    }

    #[tokio::test]
    async fn download_manager_416_partial_mismatch_retries_without_range_and_completes() {
        let full: Vec<u8> = (0..600u32).map(|i| (i % 251) as u8).collect();
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let full_srv = full.clone();
        let saw_second_without_range = Arc::new(Mutex::new(false));
        let flag = saw_second_without_range.clone();

        tokio::spawn(async move {
            // Request 1: has Range -> return 416
            if let Ok((mut sock, _)) = listener.accept().await {
                let _ = read_http_request(&mut sock).await;
                let head = "HTTP/1.1 416 Range Not Satisfiable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n";
                let _ = sock.write_all(head.as_bytes()).await;
            }
            // Request 2: must NOT have Range -> return 200 OK
            if let Ok((mut sock, _)) = listener.accept().await {
                let req = read_http_request(&mut sock).await;
                if !req.to_ascii_lowercase().contains("\r\nrange:") {
                    *flag.lock().unwrap() = true;
                }
                let head = format!(
                    "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                    full_srv.len()
                );
                let _ = sock.write_all(head.as_bytes()).await;
                let _ = sock.write_all(&full_srv).await;
            }
        });

        let data_dir = temp_dir("r416_retry_data");
        let dl_dir = temp_dir("r416_retry_dl");
        fs::write(dl_dir.join("retry416.mp4.part"), vec![0x99u8; 200]).unwrap();
        let existing = crate::download_store::DownloadItem {
            task_id: "t_416_retry".to_string(),
            dedupe_key: "k416r".to_string(),
            torrent_id: "T1".to_string(),
            code: String::new(),
            filename: "retry416.mp4".to_string(),
            resolved_filename: "retry416.mp4".to_string(),
            target_dir: dl_dir.to_string_lossy().to_string(),
            total_bytes: full.len() as u64,
            downloaded_bytes: 200,
            speed_bps: 0,
            eta_secs: None,
            status: DownloadStatus::Paused,
            original_url: "https://real-debrid.com/d/416r".to_string(),
            download_url: format!("http://127.0.0.1:{}/416r.mp4", addr.port()),
            etag: None,
            last_modified: None,
            error_code: None,
            error_message: None,
            added_at: "2026-12-16T00:00:00Z".to_string(),
            completed_at: None,
        };
        fs::write(
            data_dir.join("download_queue.json"),
            serde_json::to_string(&vec![existing]).unwrap(),
        )
        .unwrap();

        let mgr = DownloadManager::with_providers(
            &data_dir,
            2,
            RecordingSink::new(),
            Arc::new(MockDiskSpace(100_000_000_000)),
            true,
            1024,
        )
        .unwrap();
        mgr.start("t_416_retry", dl_dir.to_str().unwrap())
            .await
            .unwrap();

        let done = wait_until(5000, || {
            mgr.list()
                .iter()
                .any(|i| i.task_id == "t_416_retry" && i.status == DownloadStatus::Completed)
        })
        .await;
        assert!(done);
        assert!(*saw_second_without_range.lock().unwrap());
        assert_eq!(fs::read(dl_dir.join("retry416.mp4")).unwrap(), full);
    }

    #[test]
    fn speed_estimator_smooths_250ms_spikes_and_stabilizes_eta() {
        let t0 = Instant::now();
        let mut est = SpeedEstimator::new(t0);
        let mb: u64 = 1_000_000;

        // Simulate 4 seconds of alternating 20 MB/s (5 MB/250ms) and 70 MB/s (17.5 MB/250ms).
        // True average is 45 MB/s; raw 250ms sampling swings between 20 and 70 MB/s.
        let mut speeds = Vec::new();
        let mut etas = Vec::new();
        let remaining = 450 * mb; // ~10s at 45 MB/s
        for step in 1..=16u64 {
            let now = t0 + Duration::from_millis(step * 250);
            let chunk = if step % 2 == 1 { 5 * mb } else { 17_500_000 };
            let spd = est.record(chunk, now);
            if step >= 12 {
                speeds.push(spd);
                etas.push(est.eta_secs(remaining).unwrap());
            }
        }

        for spd in &speeds {
            assert!(
                (40 * mb..=50 * mb).contains(spd),
                "expected smoothed speed near 45 MB/s, got {spd}"
            );
        }
        let min_eta = *etas.iter().min().unwrap();
        let max_eta = *etas.iter().max().unwrap();
        assert!(
            max_eta - min_eta <= 2,
            "expected stabilized ETA within 2s band, got {etas:?}"
        );
    }

    #[test]
    fn speed_estimator_converges_after_rate_drop_and_handles_boundaries() {
        let t0 = Instant::now();
        let mut est = SpeedEstimator::new(t0);
        let mb: u64 = 1_000_000;

        // Boundary: zero bytes gives 0 speed and None ETA
        assert_eq!(est.record(0, t0 + Duration::from_millis(50)), 0);
        assert_eq!(est.eta_secs(100 * mb), None);

        // Initial burst before first 250ms tick still reports immediate non-zero speed
        let initial = est.record(2 * mb, t0 + Duration::from_millis(100));
        assert_eq!(initial, 20 * mb);
        assert_eq!(est.eta_secs(0), None);

        // 3 seconds at 60 MB/s (15 MB per 250ms)
        for step in 1..=12u64 {
            let now = t0 + Duration::from_millis(step * 250);
            let bytes = if step == 1 { 13 * mb } else { 15 * mb };
            est.record(bytes, now);
        }
        let high = est.record(0, t0 + Duration::from_millis(12 * 250));
        assert!((58 * mb..=62 * mb).contains(&high), "high={high}");

        // Next 3 seconds drop to 10 MB/s (2.5 MB per 250ms); old 60 MB/s samples must age out
        let mut dropped = 0;
        for step in 13..=24u64 {
            let now = t0 + Duration::from_millis(step * 250);
            dropped = est.record(2_500_000, now);
        }
        assert!(
            (9 * mb..=11 * mb).contains(&dropped),
            "expected speed to converge to ~10 MB/s after window ages out, got {dropped}"
        );
        assert_eq!(est.eta_secs(100 * mb), Some(10));
    }

    #[test]
    fn speed_estimator_handles_stall_and_large_byte_counts_without_overflow() {
        let t0 = Instant::now();
        let mut est = SpeedEstimator::new(t0);
        let mb: u64 = 1_000_000;

        // 2 seconds of 50 MB/s
        for step in 1..=8u64 {
            est.record(12_500_000, t0 + Duration::from_millis(step * 250));
        }
        // 5-second network stall followed by a 1 MB chunk -> old samples pruned, speed drops to ~0.2 MB/s
        let after_stall = est.record(mb, t0 + Duration::from_millis(7_000));
        assert!(
            (180_000..=220_000).contains(&after_stall),
            "expected post-stall speed near 200 KB/s, got {after_stall}"
        );

        // Overflow safety on huge byte counts
        let mut est_big = SpeedEstimator::new(t0);
        let big = est_big.record(u64::MAX / 2, t0 + Duration::from_millis(250));
        assert_eq!(big, u64::MAX);
    }
}
