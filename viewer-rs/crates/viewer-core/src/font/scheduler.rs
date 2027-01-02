//! Asynchronous `rayon` scheduler with monotonic `AtomicU64` generation cancellation for fonts.

use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{mpsc, Arc, Mutex};

use crate::cache::TabId;
use crate::error::Result;
use crate::font::{load_font_document, FontDocument};

/// Completion notification emitted by [`FontScheduler`].
#[derive(Debug)]
pub struct FontEvent {
    pub tab_id: TabId,
    pub revision: u64,
    pub generation: u64,
    pub result: Result<Arc<FontDocument>>,
}

/// Non-blocking font loader with per-tab generation cancellation.
pub struct FontScheduler {
    generations: Arc<Mutex<HashMap<TabId, Arc<AtomicU64>>>>,
    tx: mpsc::Sender<FontEvent>,
    rx: mpsc::Receiver<FontEvent>,
}

impl Default for FontScheduler {
    fn default() -> Self {
        Self::new()
    }
}

impl FontScheduler {
    pub fn new() -> Self {
        let (tx, rx) = mpsc::channel();
        Self {
            generations: Arc::new(Mutex::new(HashMap::new())),
            tx,
            rx,
        }
    }

    fn slot_for(&self, tab_id: TabId) -> Arc<AtomicU64> {
        let mut map = self.generations.lock().unwrap_or_else(|e| e.into_inner());
        Arc::clone(
            map.entry(tab_id)
                .or_insert_with(|| Arc::new(AtomicU64::new(0))),
        )
    }

    /// Returns `true` if `generation` is still the latest scheduled generation for `tab_id`.
    pub fn is_current(&self, tab_id: TabId, generation: u64) -> bool {
        let map = self.generations.lock().unwrap_or_else(|e| e.into_inner());
        map.get(&tab_id)
            .is_some_and(|g| g.load(Ordering::SeqCst) == generation)
    }

    /// Cancel any in-flight font load for `tab_id`.
    pub fn cancel_tab(&self, tab_id: TabId) {
        let slot = self.slot_for(tab_id);
        slot.fetch_add(1, Ordering::SeqCst);
    }

    /// Schedule background loading and parsing of `path` for `tab_id`.
    pub fn schedule_load(&self, tab_id: TabId, revision: u64, path: PathBuf) -> u64 {
        let slot = self.slot_for(tab_id);
        let generation = slot.fetch_add(1, Ordering::SeqCst) + 1;
        let tx = self.tx.clone();
        rayon::spawn(move || {
            if slot.load(Ordering::SeqCst) != generation {
                return;
            }
            let result = load_font_document(&path).map(Arc::new);
            if slot.load(Ordering::SeqCst) != generation {
                return;
            }
            let _ = tx.send(FontEvent {
                tab_id,
                revision,
                generation,
                result,
            });
        });
        generation
    }

    /// Non-blocking drain of all non-stale completed font events.
    pub fn drain_events(&self) -> Vec<FontEvent> {
        let mut out = Vec::new();
        while let Ok(ev) = self.rx.try_recv() {
            if self.is_current(ev.tab_id, ev.generation) {
                out.push(ev);
            }
        }
        out
    }
}
