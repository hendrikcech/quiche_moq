//! Writes received LoC objects to a file or stdout.
//!
//! Objects flow through the shared `LocalTrack::cache` (a `PackedObjectCache`).
//! Each `FileOutputState` keeps a `last_written` cursor into that cache.  On
//! every drain call it pulls the next complete object, encodes it (fMP4 fragment,
//! raw bytes, or line-delimited text), and writes the result non-blocking.  If
//! the fd blocks, encoded bytes are held in `buf` until the next WRITABLE event.
//! If the upstream cache evicts an object before this output has written it, the
//! object is silently skipped — same semantics as the object-cache → subscriber
//! relay path.

use std::fs::File;
use std::io::Write;

use moq_loc::{LocProperties, Timescale, Timestamp};
use moq_object_cache::{count_after, CachedObjectRef, ObjectCache, ObjectState, PackedObjectCache};
use crate::fmp4_write;
use moq_wire::Location;

/// Output format for a subscribed track. Used as both the initial constructor
/// argument and the running state — `Auto` resolves to `FMp4` or `Lines` on
/// the first received object; the other variants are set immediately.
#[derive(Debug, Clone)]
pub enum OutputKind {
    /// Auto-detect from the LOC properties of the first object.
    /// Resolves to `FMp4` if VideoConfig is present, `Lines` otherwise.
    Auto { delimiter: u8 },
    /// Raw concatenated payloads — no framing, no delimiter.
    Raw,
    /// Reconstruct an fMP4 container (ftyp + moov + mdat) from LoC headers.
    FMp4 {
        timescale: u32,
        seq: u32,
        prev_decode_time: Option<u64>,
        output_decode_time: u64,
        moov_written: bool,
    },
    /// Append `delimiter` after each object payload.
    Lines { delimiter: u8 },
}

impl OutputKind {
    pub fn auto(delimiter: u8) -> Self { Self::Auto { delimiter } }
    pub fn raw() -> Self { Self::Raw }
    pub fn fmp4() -> Self {
        Self::FMp4 {
            timescale: 1_000_000, seq: 0, prev_decode_time: None,
            output_decode_time: 0, moov_written: false,
        }
    }
    pub fn lines(delimiter: u8) -> Self { Self::Lines { delimiter } }
}

pub struct FileOutputState {
    file: File,
    kind: OutputKind,
    pace_fmp4: bool,
    track: String,
    metrics: bool,
    written_bytes: u64,
    staged: Option<serde_json::Value>,
    starved: bool,
    /// Cursor: location of the last object successfully written to `file`.
    last_written: Option<Location>,
    /// Encoded bytes of the object currently being written to `file` — a
    /// copy taken at `stage_object()` time, since the upstream cache may
    /// evict the object before a blocking sink finishes draining it. Never holds more
    /// than one object's worth: `drain()` won't pull the next object from
    /// the cache while any of this one is still unwritten, so writes are
    /// atomic (a whole object reaches `file`, or none of it does yet).
    buf: Vec<u8>,
    /// Byte offset into `buf` already written to `file`.
    buf_offset: usize,
}

impl FileOutputState {
    pub fn new(file: File, kind: OutputKind, pace_fmp4: bool) -> Self {
        Self { file, kind, pace_fmp4, track: String::new(), metrics: crate::metrics::enabled(), written_bytes: 0, staged: None, starved: false, last_written: None, buf: Vec::new(), buf_offset: 0 }
    }

    pub(crate) fn set_track(&mut self, track: String) { self.track = track; }

    /// Pull the next object(s) from `cache`, encode, and write non-blocking.
    /// Stops when the fd blocks (remainder stays in `buf`) or the cache is
    /// exhausted.  Call on every WRITABLE event and after every cache push.
    pub fn drain(&mut self, cache: &PackedObjectCache) {
        self.drain_pending();
        if !self.buf.is_empty() { return; }

        loop {
            let (obj, state) = match cache.next_after(self.last_written) {
                Some(o) if o.state() != ObjectState::Progressing => { let s = o.state(); (o, s) }
                _ => {
                    if self.metrics && !self.starved {
                        self.starved = true;
                        crate::metrics::emit(|| serde_json::json!({
                            "event": "buffer", "track": self.track, "stage": "moq_output",
                            "reason": "no_ready_object",
                            "ready_count": cache.objects_after(self.last_written).filter(|o| o.state() == ObjectState::Completed).count(),
                            "pacing_backlog_objects": null, "pacing_factor": null
                        }));
                    }
                    break;
                },
            };
            self.starved = false;
            let loc = obj.location();
            // A canceled object (source stream reset/dropped mid-transfer,
            // e.g. expired past max_cache_duration) never actually received
            // its full payload — see `ObjectMeta::cancel`'s docs. Skip
            // writing anything for it rather than emitting a bare
            // delimiter for content that was never actually received.
            if state != ObjectState::Canceled {
                self.stage_object(obj, cache);
            }
            self.last_written = Some(loc);

            self.drain_pending();
            if !self.buf.is_empty() { return; }
        }
    }

    /// Copies `obj`'s payload out of `cache` (which may evict it before a
    /// blocking sink finishes draining `buf`) and encodes it into `buf`.
    fn stage_object(&mut self, obj: CachedObjectRef<'_>, cache: &PackedObjectCache) {
        let loc = obj.location();
        let payload = obj.readable_from(0);
        let props = LocProperties::from_kvps(obj.properties());

        if let OutputKind::Auto { delimiter } = self.kind {
            self.kind = if props.codec_config().is_some() {
                OutputKind::fmp4()
            } else {
                OutputKind::Lines { delimiter }
            };
        }

        match &mut self.kind {
            OutputKind::Auto { .. } => unreachable!(),
            OutputKind::Raw => self.buf.extend_from_slice(payload),
            OutputKind::Lines { delimiter } => {
                self.buf.extend_from_slice(payload);
                self.buf.push(*delimiter);
            }
            OutputKind::FMp4 { timescale, seq, prev_decode_time, output_decode_time, moov_written } => {
                if let Some(Timescale(ts)) = props.timescale() { *timescale = ts as u32; }
                if let Some(cfg) = props.codec_config()
                    && !*moov_written {
                        self.buf.extend_from_slice(&fmp4_write::ftyp());
                        self.buf.extend_from_slice(&fmp4_write::moov(&[(*timescale, cfg)]));
                        *moov_written = true;
                    }
                if *moov_written {
                    let decode_time = props.timestamp().map(|Timestamp(t)| t).unwrap_or(0);
                    // the gap to the previous sample: its start, and an estimate
                    // of this one's duration (the next sample isn't known yet)
                    let nominal_duration = prev_decode_time.map(|p| decode_time.saturating_sub(p) as u32).unwrap_or(0);
                    let backlog = if self.pace_fmp4 || self.metrics { count_after(cache, Some(loc)) } else { 0 };
                    let factor = self.pace_fmp4.then(|| moq_pacing::PacingThresholds::FRAGMENT_BACKLOG.speed_for(backlog as f32));
                    let (tfdt, duration) = match factor {
                        Some(factor) => {
                            // Only change the container clock, not when writes happen.
                            let duration = (nominal_duration as f32 * factor) as u32;
                            *output_decode_time = if prev_decode_time.is_some() {
                                *output_decode_time + duration as u64
                            } else {
                                decode_time
                            };
                            (*output_decode_time, duration)
                        },
                        None => (decode_time, nominal_duration),
                    };
                    *prev_decode_time = Some(decode_time);
                    *seq += 1;
                    let is_sync = props.video_frame_marking()
                        .map(|m| m.is_independent())
                        .unwrap_or_else(|| props.codec_config().is_some());
                    let fragment = fmp4_write::fragment(*seq, 1, tfdt, duration, is_sync, payload);
                    if self.metrics {
                        let payload_byte_offset = self.written_bytes + self.buf.len() as u64 + (fragment.len() - payload.len()) as u64;
                        let record = serde_json::json!({
                            "event": "output_staged", "track": self.track,
                            "group_id": loc.group, "object_id": loc.object, "fragment_seq": *seq,
                            "payload_byte_offset": payload_byte_offset, "output_dts": tfdt,
                            "output_timescale": *timescale, "declared_duration_ticks": duration
                        });
                        crate::metrics::emit(|| record.clone());
                        self.staged = Some(record);
                        crate::metrics::emit(|| serde_json::json!({
                            "event": "buffer", "track": self.track, "stage": "moq_output",
                            "reason": "fragment_staged", "ready_count": backlog + 1,
                            "pacing_backlog_objects": self.pace_fmp4.then_some(backlog),
                            "pacing_factor": factor
                        }));
                    }
                    self.buf.extend_from_slice(&fragment);
                }
            }
        }
    }
    fn drain_pending(&mut self) {
        while self.buf_offset < self.buf.len() {
            match (&self.file).write(&self.buf[self.buf_offset..]) {
                Ok(n) if n > 0 => { self.buf_offset += n; if self.metrics { self.written_bytes += n as u64; } }
                _ => return,
            }
        }
        if let Some(mut record) = self.staged.take() {
            record["event"] = "fifo_written".into();
            crate::metrics::emit(|| record);
        }
        self.buf.clear();
        self.buf_offset = 0;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::local_track::LocalTrack;

    #[test]
    fn fmp4_timestamps_are_only_rewritten_with_opt_in() {
        use clap::Parser;
        for (args, expected) in [(&["moq"][..], 43_333), (&["moq", "--pace-fmp4-output"], 44_999)] {
            let args = crate::args::Args::try_parse_from(args.iter().copied()).unwrap();
            let mut output = FileOutputState::new(tempfile::tempfile().unwrap(), OutputKind::fmp4(), args.pace_fmp4_output);
            output.metrics = true;
            let mut track = LocalTrack::new(8, 1024, 64, None);
            track.codec_config = Some(b"avc1".to_vec());
            let (first, _) = track.push_sample(b"first", true, 10_000, false);
            output.stage_object(track.cache.find(first).unwrap(), &track.cache);
            assert_eq!(output.staged.as_ref().unwrap()["output_dts"], 10_000);
            output.drain_pending();
            let (second, _) = track.push_sample(b"second", false, 43_333, false);
            output.stage_object(track.cache.find(second).unwrap(), &track.cache);
            assert_eq!(output.staged.as_ref().unwrap()["output_dts"], expected);
        }
    }

    #[test]
    fn staged_payload_offset_includes_init_and_prior_fragments() {
        let file = tempfile::tempfile().unwrap();
        let reader = file.try_clone().unwrap();
        let mut output = FileOutputState::new(file, OutputKind::fmp4(), false);
        output.metrics = true;
        output.set_track("tos--video".into());
        let mut track = LocalTrack::new(8, 1024, 64, None);
        track.codec_config = Some(b"avc1".to_vec());
        let (first, _) = track.push_sample(b"first", true, 0, false);
        output.stage_object(track.cache.find(first).unwrap(), &track.cache);
        let first_offset = output.staged.as_ref().unwrap()["payload_byte_offset"].as_u64().unwrap() as usize;
        output.drain_pending();
        let (second, _) = track.push_sample(b"second", false, 33_333, false);
        output.stage_object(track.cache.find(second).unwrap(), &track.cache);
        let second_offset = output.staged.as_ref().unwrap()["payload_byte_offset"].as_u64().unwrap() as usize;
        output.drain_pending();
        use std::io::{Read, Seek, SeekFrom};
        let mut reader = reader;
        reader.seek(SeekFrom::Start(0)).unwrap();
        let mut bytes = Vec::new();
        reader.read_to_end(&mut bytes).unwrap();
        assert!(first_offset > 8);
        assert_eq!(&bytes[first_offset..first_offset + 5], b"first");
        assert_eq!(&bytes[second_offset..second_offset + 6], b"second");
    }

    #[test]
    fn disabled_metrics_do_not_stage_records_or_count_bytes() {
        let mut output = FileOutputState::new(tempfile::tempfile().unwrap(), OutputKind::fmp4(), false);
        output.metrics = false;
        let mut track = LocalTrack::new(8, 1024, 64, None);
        track.codec_config = Some(b"avc1".to_vec());
        let (loc, _) = track.push_sample(b"frame", true, 0, false);
        output.stage_object(track.cache.find(loc).unwrap(), &track.cache);
        assert!(output.staged.is_none());
        output.drain_pending();
        assert_eq!(output.written_bytes, 0);
    }

    #[test]
    fn starvation_counts_ready_objects_behind_blocked_head() {
        if std::env::var_os("MOQ_METRICS_TEST_CHILD").is_some() {
            use moq_object_cache::{fold, NewObject};
            let mut cache = PackedObjectCache::new(4, 1024, 64);
            let blocked = Location { group: 0, object: 0 };
            let ready = Location { group: 1, object: 0 };
            cache.begin(NewObject::new(blocked, 1)).unwrap();
            cache.begin(NewObject::new(ready, 1)).unwrap();
            fold(&mut cache, ready, 1, b"x");
            FileOutputState::new(tempfile::tempfile().unwrap(), OutputKind::fmp4(), false).drain(&cache);
            return;
        }
        let trace = tempfile::NamedTempFile::new().unwrap();
        let status = std::process::Command::new(std::env::current_exe().unwrap())
            .args(["--exact", "file_output::tests::starvation_counts_ready_objects_behind_blocked_head"])
            .env("MOQ_METRICS_TEST_CHILD", "1")
            .env("MOQ_METRICS", trace.path())
            .status().unwrap();
        assert!(status.success());
        let record: serde_json::Value = serde_json::from_slice(&std::fs::read(trace.path()).unwrap()).unwrap();
        assert_eq!(record["ready_count"], 1);
        assert!(record["pacing_factor"].is_null());
        assert!(record["pacing_backlog_objects"].is_null());
    }
}
