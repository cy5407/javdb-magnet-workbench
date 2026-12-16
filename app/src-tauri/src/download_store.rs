use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Mutex;

use chrono::Utc;
use serde::{Deserialize, Serialize};

use crate::download_guard::{redact_download_url, rename_with_retry};

const QUEUE_FILE_NAME: &str = "download_queue.json";
pub const MAX_QUEUE_FILE_BYTES: u64 = 8 * 1024 * 1024;
pub const MAX_COMPLETED_ITEMS: usize = 500;

static TASK_ID_SEQ: AtomicU64 = AtomicU64::new(1);
static TMP_FILE_SEQ: AtomicU64 = AtomicU64::new(1);

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DownloadStatus {
    Ready,
    Queued,
    Downloading,
    Paused,
    Completed,
    Failed,
    Cancelled,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DownloadItem {
    pub task_id: String,
    pub dedupe_key: String,
    #[serde(default)]
    pub torrent_id: String,
    #[serde(default)]
    pub code: String,
    pub filename: String,
    #[serde(default)]
    pub resolved_filename: String,
    #[serde(default)]
    pub target_dir: String,
    #[serde(default)]
    pub total_bytes: u64,
    #[serde(default)]
    pub downloaded_bytes: u64,
    #[serde(default)]
    pub speed_bps: u64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub eta_secs: Option<u64>,
    pub status: DownloadStatus,
    #[serde(default)]
    pub original_url: String,
    #[serde(default)]
    pub download_url: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub etag: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub last_modified: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub error_code: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub error_message: Option<String>,
    pub added_at: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub completed_at: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DownloadEnqueueInput {
    #[serde(default)]
    pub torrent_id: String,
    #[serde(default)]
    pub code: String,
    pub original_url: String,
    pub download_url: String,
    pub filename: String,
    #[serde(default)]
    pub filesize: u64,
    #[serde(default)]
    pub error: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DownloadProgressItem {
    pub task_id: String,
    pub downloaded_bytes: u64,
    pub total_bytes: u64,
    pub speed_bps: u64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub eta_secs: Option<u64>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DownloadProgressEvent {
    pub items: Vec<DownloadProgressItem>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DownloadStateEvent {
    pub items: Vec<DownloadItem>,
    pub reason: String,
}

pub fn compute_dedupe_key(original_url: &str, torrent_id: &str, filename: &str) -> String {
    let trimmed = original_url.trim();
    if !trimmed.is_empty() {
        if let Ok(parsed) = url::Url::parse(trimmed) {
            return parsed.as_str().to_string();
        }
        return trimmed.to_string();
    }
    format!("{}::{}", torrent_id.trim(), filename.trim())
}

fn dirs_match(a: &Path, b: &str) -> bool {
    let b_path = Path::new(b);
    if a == b_path {
        return true;
    }
    #[cfg(windows)]
    {
        a.to_string_lossy().eq_ignore_ascii_case(b)
    }
    #[cfg(not(windows))]
    {
        let _ = b;
        false
    }
}

pub fn resolve_unique_filename(
    target_dir: &Path,
    base_name: &str,
    active_reserved: &[(String, String)],
) -> String {
    let (stem, ext) = match base_name.rsplit_once('.') {
        Some((s, e)) if !s.is_empty() && !e.is_empty() && e.chars().count() < 16 => {
            (s.to_string(), format!(".{e}"))
        }
        _ => (base_name.to_string(), String::new()),
    };

    let is_taken = |candidate: &str| -> bool {
        if target_dir.join(candidate).exists() {
            return true;
        }
        if target_dir.join(format!("{candidate}.part")).exists() {
            return true;
        }
        active_reserved.iter().any(|(dir, name)| {
            dirs_match(target_dir, dir) && name.eq_ignore_ascii_case(candidate)
        })
    };

    if !is_taken(base_name) {
        return base_name.to_string();
    }

    for n in 1..=10_000u32 {
        let candidate = format!("{stem} ({n}){ext}");
        if !is_taken(&candidate) {
            return candidate;
        }
    }

    let seq = TASK_ID_SEQ.fetch_add(1, Ordering::Relaxed);
    format!("{stem} ({seq}){ext}")
}

fn sanitize_error_detail(raw: Option<&str>) -> String {
    let trimmed = raw.unwrap_or("").trim();
    if trimmed.is_empty() {
        return "Real-Debrid 未回傳有效下載連結".to_string();
    }
    trimmed
        .split_whitespace()
        .map(|tok| {
            let lower = tok.to_ascii_lowercase();
            if lower.starts_with("http://") || lower.starts_with("https://") {
                redact_download_url(tok)
            } else {
                tok.to_string()
            }
        })
        .collect::<Vec<_>>()
        .join(" ")
}

fn next_task_id() -> String {
    let ms = Utc::now().timestamp_millis();
    let seq = TASK_ID_SEQ.fetch_add(1, Ordering::Relaxed);
    format!("dl_{ms}_{seq}")
}

fn queue_path(data_dir: &Path) -> PathBuf {
    data_dir.join(QUEUE_FILE_NAME)
}

fn quarantine_corrupt_queue_file(data_dir: &Path, reason: &str) {
    let src = queue_path(data_dir);
    if !src.exists() {
        return;
    }
    let ts = Utc::now().timestamp();
    let mut dst = data_dir.join(format!("download_queue.corrupt-{ts}.json"));
    if dst.exists() {
        let seq = TMP_FILE_SEQ.fetch_add(1, Ordering::Relaxed);
        dst = data_dir.join(format!("download_queue.corrupt-{ts}-{seq}.json"));
    }
    match rename_with_retry(&src, &dst) {
        Ok(()) => {
            let dst_name = dst
                .file_name()
                .and_then(|n| n.to_str())
                .unwrap_or("download_queue.corrupt.json");
            eprintln!("[download_store] quarantined download_queue.json ({reason}) -> {dst_name}");
        }
        Err(e) => {
            eprintln!(
                "[download_store] failed to quarantine download_queue.json ({reason}): {e}"
            );
        }
    }
}

fn load_raw(data_dir: &Path) -> Result<Vec<DownloadItem>, String> {
    let path = queue_path(data_dir);
    let metadata = match fs::metadata(&path) {
        Ok(m) => m,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(Vec::new()),
        Err(e) => return Err(format!("stat {}: {e}", path.display())),
    };
    if metadata.len() > MAX_QUEUE_FILE_BYTES {
        quarantine_corrupt_queue_file(data_dir, "exceeds max size");
        return Ok(Vec::new());
    }
    let raw = match fs::read_to_string(&path) {
        Ok(s) => s,
        Err(_) => {
            quarantine_corrupt_queue_file(data_dir, "unreadable");
            return Ok(Vec::new());
        }
    };
    if raw.trim().is_empty() {
        return Ok(Vec::new());
    }
    match serde_json::from_str::<Vec<DownloadItem>>(&raw) {
        Ok(items) => Ok(items),
        Err(_) => {
            quarantine_corrupt_queue_file(data_dir, "invalid json");
            Ok(Vec::new())
        }
    }
}

fn prune_completed(items: &mut Vec<DownloadItem>) -> bool {
    let mut completed_indices: Vec<(String, usize)> = items
        .iter()
        .enumerate()
        .filter(|(_, item)| item.status == DownloadStatus::Completed)
        .map(|(idx, item)| {
            let key = item
                .completed_at
                .as_deref()
                .unwrap_or(&item.added_at)
                .to_string();
            (key, idx)
        })
        .collect();

    if completed_indices.len() <= MAX_COMPLETED_ITEMS {
        return false;
    }

    let drop_count = completed_indices.len() - MAX_COMPLETED_ITEMS;
    completed_indices.sort_by(|a, b| a.0.cmp(&b.0).then_with(|| a.1.cmp(&b.1)));
    let mut remove_flags = vec![false; items.len()];
    for (_, idx) in completed_indices.into_iter().take(drop_count) {
        remove_flags[idx] = true;
    }

    let mut pos = 0usize;
    items.retain(|_| {
        let keep = !remove_flags[pos];
        pos += 1;
        keep
    });
    true
}

fn save_raw(data_dir: &Path, items: &[DownloadItem]) -> Result<(), String> {
    let body = serde_json::to_string_pretty(items).map_err(|e| format!("serialize: {e}"))?;
    if body.len() as u64 > MAX_QUEUE_FILE_BYTES {
        return Err("download_queue_size_limit_exceeded".to_string());
    }
    fs::create_dir_all(data_dir).map_err(|e| format!("mkdir {}: {e}", data_dir.display()))?;
    let path = queue_path(data_dir);
    let seq = TMP_FILE_SEQ.fetch_add(1, Ordering::Relaxed);
    let tmp = data_dir.join(format!(
        "download_queue.{}.{}.json.tmp",
        std::process::id(),
        seq
    ));
    let write_res = (|| -> Result<(), String> {
        let mut f = fs::File::create(&tmp).map_err(|e| format!("create {}: {e}", tmp.display()))?;
        f.write_all(body.as_bytes())
            .map_err(|e| format!("write {}: {e}", tmp.display()))?;
        f.sync_data().ok();
        Ok(())
    })();
    if let Err(e) = write_res {
        let _ = fs::remove_file(&tmp);
        return Err(e);
    }
    if let Err(e) = rename_with_retry(&tmp, &path) {
        let _ = fs::remove_file(&tmp);
        return Err(format!(
            "rename {} -> {}: {e}",
            tmp.display(),
            path.display()
        ));
    }
    Ok(())
}

fn recover_startup_items(items: &mut Vec<DownloadItem>) -> bool {
    let mut changed = false;
    for item in items.iter_mut() {
        if item.speed_bps != 0 || item.eta_secs.is_some() {
            item.speed_bps = 0;
            item.eta_secs = None;
            changed = true;
        }

        if matches!(
            item.status,
            DownloadStatus::Downloading | DownloadStatus::Queued
        ) {
            item.status = DownloadStatus::Paused;
            let synced_bytes = if !item.target_dir.is_empty() && !item.resolved_filename.is_empty()
            {
                let part_path =
                    Path::new(&item.target_dir).join(format!("{}.part", item.resolved_filename));
                match fs::metadata(&part_path) {
                    Ok(meta) if meta.is_file() => meta.len(),
                    _ => 0,
                }
            } else {
                0
            };
            item.downloaded_bytes = synced_bytes;
            changed = true;
        }
    }
    if prune_completed(items) {
        changed = true;
    }
    changed
}

pub struct DownloadStore {
    data_dir: PathBuf,
    items: Mutex<Vec<DownloadItem>>,
}

impl DownloadStore {
    pub fn open(data_dir: &Path) -> Result<Self, String> {
        let mut items = load_raw(data_dir)?;
        let changed = recover_startup_items(&mut items);
        if changed {
            if let Err(e) = save_raw(data_dir, &items) {
                eprintln!("[download_store] failed to persist startup recovery state: {e}");
            }
        }
        Ok(Self {
            data_dir: data_dir.to_path_buf(),
            items: Mutex::new(items),
        })
    }

    pub fn list(&self) -> Vec<DownloadItem> {
        self.items
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .clone()
    }

    pub fn get(&self, task_id: &str) -> Option<DownloadItem> {
        self.items
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .iter()
            .find(|i| i.task_id == task_id)
            .cloned()
    }

    pub fn mutate<F, R>(&self, f: F) -> Result<(R, Vec<DownloadItem>), String>
    where
        F: FnOnce(&mut Vec<DownloadItem>) -> Result<R, String>,
    {
        let mut guard = self.items.lock().unwrap_or_else(|e| e.into_inner());
        let mut working = guard.clone();
        let res = f(&mut working)?;
        prune_completed(&mut working);
        save_raw(&self.data_dir, &working)?;
        *guard = working.clone();
        Ok((res, working))
    }

    pub fn mutate_in_memory<F, R>(&self, f: F) -> R
    where
        F: FnOnce(&mut Vec<DownloadItem>) -> R,
    {
        let mut guard = self.items.lock().unwrap_or_else(|e| e.into_inner());
        f(&mut guard)
    }

    pub fn save_snapshot(&self) -> Result<Vec<DownloadItem>, String> {
        let mut guard = self.items.lock().unwrap_or_else(|e| e.into_inner());
        prune_completed(&mut guard);
        save_raw(&self.data_dir, &guard)?;
        Ok(guard.clone())
    }

    pub fn upsert_inputs(&self, inputs: &[DownloadEnqueueInput]) -> Result<Vec<DownloadItem>, String> {
        let (_, snapshot) = self.mutate(|items| {
            for input in inputs {
                let dedupe_key =
                    compute_dedupe_key(&input.original_url, &input.torrent_id, &input.filename);
                let has_unrestrict_error =
                    input.error.is_some() || input.download_url.trim().is_empty();

                if let Some(existing) = items.iter_mut().find(|i| i.dedupe_key == dedupe_key) {
                    if existing.code.is_empty() && !input.code.is_empty() {
                        existing.code = input.code.clone();
                    }
                    if existing.torrent_id.is_empty() && !input.torrent_id.is_empty() {
                        existing.torrent_id = input.torrent_id.clone();
                    }
                    if existing.total_bytes == 0 && input.filesize > 0 {
                        existing.total_bytes = input.filesize;
                    }

                    match existing.status {
                        DownloadStatus::Downloading
                        | DownloadStatus::Queued
                        | DownloadStatus::Completed => {}
                        DownloadStatus::Paused => {
                            if !has_unrestrict_error {
                                existing.download_url = input.download_url.clone();
                                if !input.original_url.trim().is_empty() {
                                    existing.original_url = input.original_url.clone();
                                }
                                existing.error_code = None;
                                existing.error_message = None;
                            }
                        }
                        DownloadStatus::Ready
                        | DownloadStatus::Failed
                        | DownloadStatus::Cancelled => {
                            if has_unrestrict_error {
                                existing.status = DownloadStatus::Failed;
                                existing.error_code = Some("unrestrict_failed".to_string());
                                existing.error_message = Some(sanitize_error_detail(input.error.as_deref()));
                            } else {
                                existing.download_url = input.download_url.clone();
                                if !input.original_url.trim().is_empty() {
                                    existing.original_url = input.original_url.clone();
                                }
                                if existing.resolved_filename.is_empty()
                                    && !input.filename.trim().is_empty()
                                {
                                    existing.filename = input.filename.clone();
                                }
                                existing.error_code = None;
                                existing.error_message = None;
                                existing.status = DownloadStatus::Ready;
                            }
                        }
                    }
                } else {
                    let (status, error_code, error_message) = if has_unrestrict_error {
                        (
                            DownloadStatus::Failed,
                            Some("unrestrict_failed".to_string()),
                            Some(sanitize_error_detail(input.error.as_deref())),
                        )
                    } else {
                        (DownloadStatus::Ready, None, None)
                    };

                    items.push(DownloadItem {
                        task_id: next_task_id(),
                        dedupe_key,
                        torrent_id: input.torrent_id.clone(),
                        code: input.code.clone(),
                        filename: input.filename.clone(),
                        resolved_filename: String::new(),
                        target_dir: String::new(),
                        total_bytes: input.filesize,
                        downloaded_bytes: 0,
                        speed_bps: 0,
                        eta_secs: None,
                        status,
                        original_url: input.original_url.clone(),
                        download_url: input.download_url.clone(),
                        etag: None,
                        last_modified: None,
                        error_code,
                        error_message,
                        added_at: Utc::now().to_rfc3339(),
                        completed_at: None,
                    });
                }
            }
            Ok(())
        })?;
        Ok(snapshot)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use std::path::PathBuf;
    use std::sync::atomic::{AtomicU64, Ordering};

    static TEST_DIR_SEQ: AtomicU64 = AtomicU64::new(0);

    fn temp_dir(label: &str) -> PathBuf {
        let id = TEST_DIR_SEQ.fetch_add(1, Ordering::SeqCst);
        let dir = std::env::temp_dir().join(format!(
            "javdbmagnet-dlstore-{}-{}-{}",
            label,
            std::process::id(),
            id
        ));
        let _ = fs::create_dir_all(&dir);
        dir
    }

    fn make_item(task_id: &str, status: DownloadStatus) -> DownloadItem {
        DownloadItem {
            task_id: task_id.to_string(),
            dedupe_key: format!("https://real-debrid.com/d/{task_id}"),
            torrent_id: "T1".to_string(),
            code: "SNOS-192".to_string(),
            filename: format!("{task_id}.mp4"),
            resolved_filename: format!("{task_id}.mp4"),
            target_dir: String::new(),
            total_bytes: 1000,
            downloaded_bytes: 400,
            speed_bps: 1234,
            eta_secs: Some(5),
            status,
            original_url: format!("https://real-debrid.com/d/{task_id}"),
            download_url: format!("https://s12.download.real-debrid.com/d/OLD/{task_id}.mp4"),
            etag: Some("\"etag1\"".to_string()),
            last_modified: None,
            error_code: None,
            error_message: None,
            added_at: "2026-12-16T00:00:00Z".to_string(),
            completed_at: None,
        }
    }

    #[test]
    fn store_dedupe_upsert_preserves_progress_and_updates_url_on_paused_failed() {
        let dir = temp_dir("upsert");
        let target_dir = dir.join("dl");
        fs::create_dir_all(&target_dir).unwrap();

        let mut paused = make_item("paused1", DownloadStatus::Paused);
        paused.target_dir = target_dir.to_string_lossy().to_string();
        paused.downloaded_bytes = 512;

        let mut failed = make_item("failed1", DownloadStatus::Failed);
        failed.target_dir = target_dir.to_string_lossy().to_string();
        failed.downloaded_bytes = 256;
        failed.error_code = Some("link_expired".to_string());
        failed.error_message = Some("連結已過期".to_string());

        fs::write(
            dir.join("download_queue.json"),
            serde_json::to_string_pretty(&vec![paused, failed]).unwrap(),
        )
        .unwrap();

        let store = DownloadStore::open(&dir).unwrap();
        let updated = store
            .upsert_inputs(&[
                DownloadEnqueueInput {
                    torrent_id: "T1".to_string(),
                    code: "SNOS-192".to_string(),
                    original_url: "https://real-debrid.com/d/paused1".to_string(),
                    download_url: "https://s12.download.real-debrid.com/d/NEW1/paused1.mp4"
                        .to_string(),
                    filename: "paused1.mp4".to_string(),
                    filesize: 1000,
                    error: None,
                },
                DownloadEnqueueInput {
                    torrent_id: "T1".to_string(),
                    code: "SNOS-192".to_string(),
                    original_url: "https://real-debrid.com/d/failed1".to_string(),
                    download_url: "https://s12.download.real-debrid.com/d/NEW2/failed1.mp4"
                        .to_string(),
                    filename: "failed1.mp4".to_string(),
                    filesize: 1000,
                    error: None,
                },
            ])
            .unwrap();

        assert_eq!(updated.len(), 2);
        let p = updated.iter().find(|i| i.task_id == "paused1").unwrap();
        assert_eq!(p.status, DownloadStatus::Paused);
        assert_eq!(p.downloaded_bytes, 512);
        assert_eq!(
            p.download_url,
            "https://s12.download.real-debrid.com/d/NEW1/paused1.mp4"
        );
        assert_eq!(p.resolved_filename, "paused1.mp4");

        let f = updated.iter().find(|i| i.task_id == "failed1").unwrap();
        assert_eq!(f.downloaded_bytes, 256);
        assert_eq!(
            f.download_url,
            "https://s12.download.real-debrid.com/d/NEW2/failed1.mp4"
        );
        assert_eq!(f.error_code, None);
        assert_eq!(f.status, DownloadStatus::Ready);
    }

    #[test]
    fn store_startup_recovery_downgrades_active_to_paused_and_syncs_part_size() {
        let dir = temp_dir("recovery");
        let target_dir = dir.join("dl");
        fs::create_dir_all(&target_dir).unwrap();
        fs::write(target_dir.join("active1.mp4.part"), vec![0u8; 777]).unwrap();

        let mut i1 = make_item("active1", DownloadStatus::Downloading);
        i1.target_dir = target_dir.to_string_lossy().to_string();
        i1.downloaded_bytes = 123;

        let mut i2 = make_item("queued2", DownloadStatus::Queued);
        i2.target_dir = target_dir.to_string_lossy().to_string();
        i2.downloaded_bytes = 999;

        fs::write(
            dir.join("download_queue.json"),
            serde_json::to_string_pretty(&vec![i1, i2]).unwrap(),
        )
        .unwrap();

        let store = DownloadStore::open(&dir).unwrap();
        let items = store.list();
        assert_eq!(items.len(), 2);

        let a1 = items.iter().find(|i| i.task_id == "active1").unwrap();
        assert_eq!(a1.status, DownloadStatus::Paused);
        assert_eq!(a1.downloaded_bytes, 777);
        assert_eq!(a1.speed_bps, 0);
        assert_eq!(a1.eta_secs, None);

        let q2 = items.iter().find(|i| i.task_id == "queued2").unwrap();
        assert_eq!(q2.status, DownloadStatus::Paused);
        assert_eq!(q2.downloaded_bytes, 0);
    }

    #[test]
    fn store_resolve_unique_filename_avoids_disk_and_in_flight_collision() {
        let dir = temp_dir("unique");
        fs::write(dir.join("movie.mp4"), b"done").unwrap();
        fs::write(dir.join("movie (1).mp4.part"), b"partial").unwrap();

        let reserved = vec![(
            dir.to_string_lossy().to_string(),
            "MOVIE (2).MP4".to_string(),
        )];

        let chosen = resolve_unique_filename(&dir, "movie.mp4", &reserved);
        assert_eq!(chosen, "movie (3).mp4");
    }

    #[test]
    fn store_rejects_oversized_file_and_prunes_completed_over_cap() {
        let dir = temp_dir("oversized");
        let big = vec![b'x'; (MAX_QUEUE_FILE_BYTES as usize) + 64];
        fs::write(dir.join("download_queue.json"), big).unwrap();

        let store = DownloadStore::open(&dir).expect("oversized file must quarantine and recover");
        assert!(store.list().is_empty());
        assert!(!dir.join("download_queue.json").exists());
        let has_quarantine = fs::read_dir(&dir)
            .unwrap()
            .filter_map(|e| e.ok())
            .any(|e| {
                let name = e.file_name().to_string_lossy().to_string();
                name.starts_with("download_queue.corrupt-") && name.ends_with(".json")
            });
        assert!(has_quarantine, "expected quarantined oversized queue file");

        let dir2 = temp_dir("prune");
        let mut initial = Vec::new();
        for idx in 0..505usize {
            let mut item = make_item(&format!("c_{idx:04}"), DownloadStatus::Completed);
            item.completed_at = Some(format!("2026-12-16T00:{:02}:{:02}Z", idx / 60, idx % 60));
            initial.push(item);
        }
        fs::write(
            dir2.join("download_queue.json"),
            serde_json::to_string(&initial).unwrap(),
        )
        .unwrap();

        let store = DownloadStore::open(&dir2).unwrap();
        store.upsert_inputs(&[]).unwrap();
        let after = store.list();
        let completed: Vec<&DownloadItem> = after
            .iter()
            .filter(|i| i.status == DownloadStatus::Completed)
            .collect();
        assert_eq!(completed.len(), MAX_COMPLETED_ITEMS);
        assert!(completed.iter().all(|i| i.task_id != "c_0000"));
        assert!(completed.iter().all(|i| i.task_id != "c_0004"));
        assert!(completed.iter().any(|i| i.task_id == "c_0005"));
    }

    #[test]
    fn store_corrupt_json_quarantines_file_and_recovers_empty() {
        let dir = temp_dir("corrupt_json");
        let corrupt_payload = "{not valid json at all";
        fs::write(dir.join("download_queue.json"), corrupt_payload).unwrap();

        let store = DownloadStore::open(&dir).expect("corrupt JSON must recover empty");
        assert!(store.list().is_empty());
        assert!(!dir.join("download_queue.json").exists());

        let quarantined: Vec<PathBuf> = fs::read_dir(&dir)
            .unwrap()
            .filter_map(|e| e.ok().map(|entry| entry.path()))
            .filter(|p| {
                p.file_name()
                    .and_then(|n| n.to_str())
                    .map(|n| n.starts_with("download_queue.corrupt-") && n.ends_with(".json"))
                    .unwrap_or(false)
            })
            .collect();
        assert_eq!(quarantined.len(), 1);
        assert_eq!(fs::read_to_string(&quarantined[0]).unwrap(), corrupt_payload);
    }

    #[test]
    fn store_save_rejects_payload_over_8mib_limit() {
        let dir = temp_dir("save_limit");
        let store = DownloadStore::open(&dir).unwrap();
        store
            .mutate(|items| {
                items.push(make_item("keep_one", DownloadStatus::Ready));
                Ok(())
            })
            .unwrap();
        let before_bytes = fs::read(dir.join("download_queue.json")).unwrap();

        let big_name = "a".repeat(256 * 1024);
        let err = store
            .mutate(|items| {
                for idx in 0..40usize {
                    let mut item = make_item(&format!("big_{idx}"), DownloadStatus::Ready);
                    item.filename = big_name.clone();
                    items.push(item);
                }
                Ok(())
            })
            .unwrap_err();
        assert_eq!(err, "download_queue_size_limit_exceeded");
        assert_eq!(store.list().len(), 1);
        assert_eq!(fs::read(dir.join("download_queue.json")).unwrap(), before_bytes);
    }
}
