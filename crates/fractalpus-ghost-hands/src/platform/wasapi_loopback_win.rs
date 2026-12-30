//! Windows 10 2004+ per-process WASAPI loopback audio capture via
//! `ActivateAudioInterfaceAsync` (`VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK`),
//! plus cross-platform rolling PCM ring buffer (`WasapiAudioRingBuffer`) and
//! background loopback recorder (`WasapiProcessLoopbackRecorder`).

use std::collections::VecDeque;
use std::ffi::c_void;
use std::mem::size_of;
use std::ptr;
use std::sync::{Arc, Mutex};

#[cfg(all(windows, feature = "windows_live"))]
use std::slice;
#[cfg(all(windows, feature = "windows_live"))]
use std::sync::atomic::{AtomicBool, Ordering};
#[cfg(all(windows, feature = "windows_live"))]
use std::sync::Condvar;
#[cfg(all(windows, feature = "windows_live"))]
use std::time::{Duration, Instant};

#[cfg(all(windows, feature = "windows_live"))]
use windows::core::{implement, IUnknown, Interface, HRESULT, PROPVARIANT};
#[cfg(all(windows, feature = "windows_live"))]
use windows::Win32::Foundation::{
    CloseHandle, HANDLE, RPC_E_CHANGED_MODE, S_FALSE, S_OK, WAIT_OBJECT_0, WAIT_TIMEOUT,
};
#[cfg(all(windows, feature = "windows_live"))]
use windows::Win32::Media::Audio::{
    ActivateAudioInterfaceAsync, IActivateAudioInterfaceAsyncOperation,
    IActivateAudioInterfaceCompletionHandler, IActivateAudioInterfaceCompletionHandler_Impl,
    IAudioCaptureClient, IAudioClient, AUDCLNT_BUFFERFLAGS_SILENT, AUDCLNT_SHAREMODE_SHARED,
    AUDCLNT_STREAMFLAGS_EVENTCALLBACK, AUDCLNT_STREAMFLAGS_LOOPBACK,
    AUDIOCLIENT_ACTIVATION_PARAMS, AUDIOCLIENT_ACTIVATION_PARAMS_0,
    AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK, AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS,
    PROCESS_LOOPBACK_MODE_EXCLUDE_TARGET_PROCESS_TREE,
    PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE, VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK,
    WAVEFORMATEX,
};
#[cfg(all(windows, feature = "windows_live"))]
use windows::Win32::System::Com::{CoInitializeEx, CoUninitialize, BLOB, COINIT_MULTITHREADED};
#[cfg(all(windows, feature = "windows_live"))]
use windows::Win32::System::Threading::{CreateEventW, WaitForSingleObject};
#[cfg(all(windows, feature = "windows_live"))]
use windows::Win32::System::Variant::VT_BLOB;

use crate::platform::PlatformError;

/// IEEE 32-bit floating-point PCM format tag (`WAVE_FORMAT_IEEE_FLOAT`).
#[cfg(all(windows, feature = "windows_live"))]
const WAVE_FORMAT_IEEE_FLOAT: u16 = 0x0003;

/// Default activation timeout for `ActivateAudioInterfaceAsync`.
#[cfg(all(windows, feature = "windows_live"))]
const ACTIVATION_TIMEOUT: Duration = Duration::from_secs(5);

/// Default buffer duration in 100-nanosecond units (200 ms).
#[cfg(all(windows, feature = "windows_live"))]
const BUFFER_DURATION_HNS: i64 = 2_000_000;

/// Default event wait timeout when reading a packet from WASAPI.
#[cfg(all(windows, feature = "windows_live"))]
const READ_EVENT_WAIT_MS: u32 = 250;

/// ABI-compatible stack representation of a `VT_BLOB` `PROPVARIANT`.
///
/// Passed by const pointer to `ActivateAudioInterfaceAsync`, which reads the
/// blob synchronously without taking ownership or invoking `PropVariantClear`.
#[cfg(all(windows, feature = "windows_live"))]
#[repr(C)]
struct RawBlobPropVariant {
    vt: u16,
    w_reserved1: u16,
    w_reserved2: u16,
    w_reserved3: u16,
    blob: BLOB,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ProcessLoopbackConfig {
    pub target_pid: u32,
    pub sample_rate_hz: u32,
    pub channels: u16,
    pub include_process_tree: bool,
}

impl ProcessLoopbackConfig {
    pub fn for_pid(target_pid: u32) -> Self {
        Self {
            target_pid,
            sample_rate_hz: 48_000,
            channels: 2,
            include_process_tree: true,
        }
    }

    pub fn validate(&self) -> Result<(), PlatformError> {
        if self.target_pid == 0 {
            return Err(PlatformError::OsBackendError(
                "wasapi process loopback requires a non-zero target_pid".to_string(),
            ));
        }
        if self.sample_rate_hz == 0 {
            return Err(PlatformError::OsBackendError(
                "wasapi process loopback requires a non-zero sample_rate_hz".to_string(),
            ));
        }
        if self.channels == 0 || self.channels > 8 {
            return Err(PlatformError::OsBackendError(format!(
                "wasapi process loopback unsupported channel count: {}",
                self.channels
            )));
        }
        Ok(())
    }
}

/// Timestamped interleaved f32 PCM audio chunk.
#[derive(Clone, Debug)]
pub struct WasapiPcmChunk {
    pub timestamp_us: u64,
    pub sample_rate_hz: u32,
    pub channels: u16,
    pub samples: Vec<f32>,
}

#[inline]
fn chunk_ram_bytes(chunk: &WasapiPcmChunk) -> usize {
    chunk.samples.len().saturating_mul(size_of::<f32>())
}

#[inline]
fn chunk_frames(chunk: &WasapiPcmChunk) -> usize {
    let ch = chunk.channels.max(1) as usize;
    chunk.samples.len() / ch
}

struct RingState {
    chunks: VecDeque<WasapiPcmChunk>,
    ram_bytes: usize,
    total_frames: usize,
}

/// Thread-safe rolling PCM ring buffer governed strictly by `max_ram_bytes` and
/// `window_seconds`. Zero disk writes on the hot path and zero invented
/// FPS/concurrency caps.
pub struct WasapiAudioRingBuffer {
    max_ram_bytes: usize,
    window_us: u64,
    sample_rate_hz: u32,
    channels: u16,
    state: Mutex<RingState>,
}

impl WasapiAudioRingBuffer {
    pub fn new(
        max_ram_bytes: usize,
        window_seconds: f64,
        sample_rate_hz: u32,
        channels: u16,
    ) -> Self {
        let window_us = if window_seconds.is_finite() && window_seconds > 0.0 {
            (window_seconds * 1_000_000.0).round() as u64
        } else {
            0
        };
        Self {
            max_ram_bytes,
            window_us,
            sample_rate_hz,
            channels,
            state: Mutex::new(RingState {
                chunks: VecDeque::new(),
                ram_bytes: 0,
                total_frames: 0,
            }),
        }
    }

    pub fn push_chunk(&self, chunk: WasapiPcmChunk) {
        let mut state = self.state.lock().unwrap_or_else(|e| e.into_inner());
        let added_bytes = chunk_ram_bytes(&chunk);
        let added_frames = chunk_frames(&chunk);
        state.ram_bytes = state.ram_bytes.saturating_add(added_bytes);
        state.total_frames = state.total_frames.saturating_add(added_frames);
        state.chunks.push_back(chunk);

        if self.window_us > 0 {
            if let Some(newest_ts) = state.chunks.back().map(|c| c.timestamp_us) {
                while let Some(oldest) = state.chunks.front() {
                    if newest_ts.saturating_sub(oldest.timestamp_us) > self.window_us {
                        if let Some(evicted) = state.chunks.pop_front() {
                            state.ram_bytes =
                                state.ram_bytes.saturating_sub(chunk_ram_bytes(&evicted));
                            state.total_frames =
                                state.total_frames.saturating_sub(chunk_frames(&evicted));
                        }
                    } else {
                        break;
                    }
                }
            }
        }

        while state.ram_bytes > self.max_ram_bytes {
            if let Some(evicted) = state.chunks.pop_front() {
                state.ram_bytes = state.ram_bytes.saturating_sub(chunk_ram_bytes(&evicted));
                state.total_frames = state.total_frames.saturating_sub(chunk_frames(&evicted));
            } else {
                break;
            }
        }
    }

    pub fn push_samples(&self, timestamp_us: u64, samples: Vec<f32>) {
        self.push_chunk(WasapiPcmChunk {
            timestamp_us,
            sample_rate_hz: self.sample_rate_hz,
            channels: self.channels,
            samples,
        });
    }

    pub fn snapshot_trailing(&self, seconds: f64) -> Vec<WasapiPcmChunk> {
        if !seconds.is_finite() || seconds <= 0.0 {
            return Vec::new();
        }
        let state = self.state.lock().unwrap_or_else(|e| e.into_inner());
        let Some(newest_ts) = state.chunks.back().map(|c| c.timestamp_us) else {
            return Vec::new();
        };
        let span_us = (seconds * 1_000_000.0).round() as u64;
        let cutoff_us = newest_ts.saturating_sub(span_us);
        state
            .chunks
            .iter()
            .filter(|c| c.timestamp_us >= cutoff_us)
            .cloned()
            .collect()
    }

    pub fn drain_all_interleaved(&self) -> Vec<f32> {
        let mut state = self.state.lock().unwrap_or_else(|e| e.into_inner());
        let total_samples: usize = state.chunks.iter().map(|c| c.samples.len()).sum();
        let mut out = Vec::with_capacity(total_samples);
        while let Some(chunk) = state.chunks.pop_front() {
            out.extend_from_slice(&chunk.samples);
        }
        state.ram_bytes = 0;
        state.total_frames = 0;
        out
    }

    pub fn ram_bytes(&self) -> usize {
        self.state
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .ram_bytes
    }

    pub fn chunk_count(&self) -> usize {
        self.state
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .chunks
            .len()
    }

    pub fn total_frames(&self) -> usize {
        self.state
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .total_frames
    }
}

#[cfg(all(windows, feature = "windows_live"))]
#[implement(IActivateAudioInterfaceCompletionHandler)]
struct ActivationCompletionHandler {
    signal: Arc<(Mutex<Option<bool>>, Condvar)>,
}

#[cfg(all(windows, feature = "windows_live"))]
impl IActivateAudioInterfaceCompletionHandler_Impl for ActivationCompletionHandler_Impl {
    fn ActivateCompleted(
        &self,
        _activateoperation: Option<&IActivateAudioInterfaceAsyncOperation>,
    ) -> windows::core::Result<()> {
        let (lock, cvar) = &*self.signal;
        if let Ok(mut guard) = lock.lock() {
            *guard = Some(true);
            cvar.notify_all();
        }
        Ok(())
    }
}

#[cfg(all(windows, feature = "windows_live"))]
pub struct WasapiProcessLoopbackSession {
    config: ProcessLoopbackConfig,
    audio_client: IAudioClient,
    capture_client: IAudioCaptureClient,
    sample_event: HANDLE,
    started: bool,
    com_initialized: bool,
}

#[cfg(all(windows, feature = "windows_live"))]
impl WasapiProcessLoopbackSession {
    pub fn open(config: ProcessLoopbackConfig) -> Result<Self, PlatformError> {
        config.validate()?;

        let com_hr = unsafe { CoInitializeEx(None, COINIT_MULTITHREADED) };
        let com_initialized = if com_hr == S_OK || com_hr == S_FALSE {
            true
        } else if com_hr == RPC_E_CHANGED_MODE {
            false
        } else {
            return Err(PlatformError::OsBackendError(format!(
                "CoInitializeEx failed: {:?}",
                com_hr
            )));
        };

        let result = Self::open_inner(config, com_initialized);
        if result.is_err() && com_initialized {
            unsafe {
                CoUninitialize();
            }
        }
        result
    }

    fn open_inner(
        config: ProcessLoopbackConfig,
        com_initialized: bool,
    ) -> Result<Self, PlatformError> {
        let mode = if config.include_process_tree {
            PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE
        } else {
            PROCESS_LOOPBACK_MODE_EXCLUDE_TARGET_PROCESS_TREE
        };

        let mut activation_params = AUDIOCLIENT_ACTIVATION_PARAMS {
            ActivationType: AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK,
            Anonymous: AUDIOCLIENT_ACTIVATION_PARAMS_0 {
                ProcessLoopbackParams: AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS {
                    TargetProcessId: config.target_pid,
                    ProcessLoopbackMode: mode,
                },
            },
        };

        let raw_pv = RawBlobPropVariant {
            vt: VT_BLOB.0,
            w_reserved1: 0,
            w_reserved2: 0,
            w_reserved3: 0,
            blob: BLOB {
                cbSize: size_of::<AUDIOCLIENT_ACTIVATION_PARAMS>() as u32,
                pBlobData: (&mut activation_params as *mut AUDIOCLIENT_ACTIVATION_PARAMS).cast(),
            },
        };

        let signal = Arc::new((Mutex::new(None::<bool>), Condvar::new()));
        let handler: IActivateAudioInterfaceCompletionHandler = ActivationCompletionHandler {
            signal: Arc::clone(&signal),
        }
        .into();

        let operation = unsafe {
            ActivateAudioInterfaceAsync(
                VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK,
                &IAudioClient::IID,
                Some((&raw_pv as *const RawBlobPropVariant).cast::<PROPVARIANT>()),
                &handler,
            )
        }
        .map_err(|e| {
            PlatformError::OsBackendError(format!("ActivateAudioInterfaceAsync failed: {}", e))
        })?;

        // Wait on Condvar for ActivateCompleted (zero blind sleeps).
        {
            let (lock, cvar) = &*signal;
            let guard = lock.lock().map_err(|_| {
                PlatformError::OsBackendError("activation signal mutex poisoned".to_string())
            })?;
            let (guard, timeout_res) = cvar
                .wait_timeout_while(guard, ACTIVATION_TIMEOUT, |completed| completed.is_none())
                .map_err(|_| {
                    PlatformError::OsBackendError("activation condvar wait failed".to_string())
                })?;
            if guard.is_none() || timeout_res.timed_out() {
                return Err(PlatformError::OsBackendError(
                    "ActivateAudioInterfaceAsync timed out waiting for completion".to_string(),
                ));
            }
        }

        let mut activate_hr = HRESULT(0);
        let mut activated_unknown: Option<IUnknown> = None;
        unsafe { operation.GetActivateResult(&mut activate_hr, &mut activated_unknown) }.map_err(
            |e| PlatformError::OsBackendError(format!("GetActivateResult failed: {}", e)),
        )?;

        if activate_hr.is_err() {
            return Err(PlatformError::OsBackendError(format!(
                "WASAPI process loopback activation returned HRESULT 0x{:08x}",
                activate_hr.0 as u32
            )));
        }

        let audio_client: IAudioClient = activated_unknown
            .ok_or_else(|| {
                PlatformError::OsBackendError(
                    "GetActivateResult succeeded but returned null interface".to_string(),
                )
            })?
            .cast()
            .map_err(|e| {
                PlatformError::OsBackendError(format!("cast to IAudioClient failed: {}", e))
            })?;

        let bits_per_sample: u16 = 32;
        let block_align: u16 = config.channels * (bits_per_sample / 8);
        let avg_bytes_per_sec: u32 = config.sample_rate_hz * (block_align as u32);
        let wave_format = WAVEFORMATEX {
            wFormatTag: WAVE_FORMAT_IEEE_FLOAT,
            nChannels: config.channels,
            nSamplesPerSec: config.sample_rate_hz,
            nAvgBytesPerSec: avg_bytes_per_sec,
            nBlockAlign: block_align,
            wBitsPerSample: bits_per_sample,
            cbSize: 0,
        };

        let stream_flags = AUDCLNT_STREAMFLAGS_LOOPBACK | AUDCLNT_STREAMFLAGS_EVENTCALLBACK;
        unsafe {
            audio_client.Initialize(
                AUDCLNT_SHAREMODE_SHARED,
                stream_flags,
                BUFFER_DURATION_HNS,
                0,
                &wave_format,
                None,
            )
        }
        .map_err(|e| {
            PlatformError::OsBackendError(format!("IAudioClient::Initialize failed: {}", e))
        })?;

        let sample_event = unsafe { CreateEventW(None, false, false, None) }.map_err(|e| {
            PlatformError::OsBackendError(format!("CreateEventW failed: {}", e))
        })?;

        if let Err(e) = unsafe { audio_client.SetEventHandle(sample_event) } {
            let _ = unsafe { CloseHandle(sample_event) };
            return Err(PlatformError::OsBackendError(format!(
                "IAudioClient::SetEventHandle failed: {}",
                e
            )));
        }

        let capture_client: IAudioCaptureClient = match unsafe { audio_client.GetService() } {
            Ok(client) => client,
            Err(e) => {
                let _ = unsafe { CloseHandle(sample_event) };
                return Err(PlatformError::OsBackendError(format!(
                    "IAudioClient::GetService<IAudioCaptureClient> failed: {}",
                    e
                )));
            }
        };

        if let Err(e) = unsafe { audio_client.Start() } {
            let _ = unsafe { CloseHandle(sample_event) };
            return Err(PlatformError::OsBackendError(format!(
                "IAudioClient::Start failed: {}",
                e
            )));
        }

        Ok(Self {
            config,
            audio_client,
            capture_client,
            sample_event,
            started: true,
            com_initialized,
        })
    }

    pub fn config(&self) -> &ProcessLoopbackConfig {
        &self.config
    }

    pub fn read_pcm_f32(&mut self, max_frames: usize) -> Result<Vec<f32>, PlatformError> {
        if !self.started || max_frames == 0 {
            return Ok(Vec::new());
        }

        let channels = self.config.channels as usize;
        let mut out = Vec::new();
        let mut frames_collected = 0usize;

        let mut next_packet_frames = unsafe { self.capture_client.GetNextPacketSize() }
            .map_err(|e| {
                PlatformError::OsBackendError(format!("GetNextPacketSize failed: {}", e))
            })?;

        if next_packet_frames == 0 {
            let wait_res = unsafe { WaitForSingleObject(self.sample_event, READ_EVENT_WAIT_MS) };
            if wait_res == WAIT_TIMEOUT {
                return Ok(out);
            }
            if wait_res != WAIT_OBJECT_0 {
                return Err(PlatformError::OsBackendError(format!(
                    "WaitForSingleObject failed: {:?}",
                    wait_res
                )));
            }
            next_packet_frames = unsafe { self.capture_client.GetNextPacketSize() }.map_err(
                |e| PlatformError::OsBackendError(format!("GetNextPacketSize failed: {}", e)),
            )?;
        }

        while next_packet_frames > 0 && frames_collected < max_frames {
            let mut data_ptr: *mut u8 = ptr::null_mut();
            let mut num_frames_available: u32 = 0;
            let mut flags: u32 = 0;

            unsafe {
                self.capture_client.GetBuffer(
                    &mut data_ptr,
                    &mut num_frames_available,
                    &mut flags,
                    None,
                    None,
                )
            }
            .map_err(|e| PlatformError::OsBackendError(format!("GetBuffer failed: {}", e)))?;

            let frames_to_take = (num_frames_available as usize).min(max_frames - frames_collected);
            let samples_to_take = frames_to_take * channels;

            if (flags & (AUDCLNT_BUFFERFLAGS_SILENT.0 as u32)) != 0 || data_ptr.is_null() {
                out.resize(out.len() + samples_to_take, 0.0f32);
            } else {
                let float_slice =
                    unsafe { slice::from_raw_parts(data_ptr.cast::<f32>(), samples_to_take) };
                out.extend_from_slice(float_slice);
            }

            frames_collected += frames_to_take;

            unsafe { self.capture_client.ReleaseBuffer(num_frames_available) }.map_err(|e| {
                PlatformError::OsBackendError(format!("ReleaseBuffer failed: {}", e))
            })?;

            next_packet_frames = unsafe { self.capture_client.GetNextPacketSize() }.map_err(
                |e| PlatformError::OsBackendError(format!("GetNextPacketSize failed: {}", e)),
            )?;
        }

        Ok(out)
    }

    pub fn stop(&mut self) {
        if self.started {
            let _ = unsafe { self.audio_client.Stop() };
            self.started = false;
        }
    }
}

#[cfg(all(windows, feature = "windows_live"))]
impl Drop for WasapiProcessLoopbackSession {
    fn drop(&mut self) {
        self.stop();
        if !self.sample_event.is_invalid() {
            let _ = unsafe { CloseHandle(self.sample_event) };
            self.sample_event = HANDLE::default();
        }
        if self.com_initialized {
            unsafe {
                CoUninitialize();
            }
            self.com_initialized = false;
        }
    }
}

#[cfg(not(all(windows, feature = "windows_live")))]
pub struct WasapiProcessLoopbackSession {
    config: ProcessLoopbackConfig,
}

#[cfg(not(all(windows, feature = "windows_live")))]
impl WasapiProcessLoopbackSession {
    pub fn open(config: ProcessLoopbackConfig) -> Result<Self, PlatformError> {
        config.validate()?;
        Err(PlatformError::BackendUnavailable(
            "wasapi_process_loopback_windows_live_only",
        ))
    }

    pub fn config(&self) -> &ProcessLoopbackConfig {
        &self.config
    }

    pub fn read_pcm_f32(&mut self, _max_frames: usize) -> Result<Vec<f32>, PlatformError> {
        Err(PlatformError::BackendUnavailable(
            "wasapi_process_loopback_windows_live_only",
        ))
    }

    pub fn stop(&mut self) {}
}

/// Dedicated background WASAPI process-loopback recorder that feeds a
/// `WasapiAudioRingBuffer` with monotonic microsecond timestamps.
#[cfg(all(windows, feature = "windows_live"))]
pub struct WasapiProcessLoopbackRecorder {
    target_pid: u32,
    stop_flag: Arc<AtomicBool>,
    worker: Option<std::thread::JoinHandle<()>>,
}

#[cfg(all(windows, feature = "windows_live"))]
impl WasapiProcessLoopbackRecorder {
    pub fn start(
        config: ProcessLoopbackConfig,
        ring: Arc<WasapiAudioRingBuffer>,
    ) -> Result<Self, PlatformError> {
        config.validate()?;
        let target_pid = config.target_pid;
        let stop_flag = Arc::new(AtomicBool::new(false));
        let stop_flag_thread = Arc::clone(&stop_flag);
        let open_signal: Arc<(Mutex<Option<Result<(), PlatformError>>>, Condvar)> =
            Arc::new((Mutex::new(None), Condvar::new()));
        let open_signal_thread = Arc::clone(&open_signal);

        let worker = std::thread::Builder::new()
            .name(format!("wasapi-loopback-{}", target_pid))
            .spawn(move || {
                let session_res = WasapiProcessLoopbackSession::open(config);
                let mut session = match session_res {
                    Ok(s) => {
                        let (lock, cvar) = &*open_signal_thread;
                        if let Ok(mut guard) = lock.lock() {
                            *guard = Some(Ok(()));
                            cvar.notify_all();
                        }
                        s
                    }
                    Err(e) => {
                        let (lock, cvar) = &*open_signal_thread;
                        if let Ok(mut guard) = lock.lock() {
                            *guard = Some(Err(e));
                            cvar.notify_all();
                        }
                        return;
                    }
                };

                let start_instant = Instant::now();
                let max_frames_per_read = (session.config().sample_rate_hz / 10).max(480) as usize;
                while !stop_flag_thread.load(Ordering::Relaxed) {
                    match session.read_pcm_f32(max_frames_per_read) {
                        Ok(samples) if !samples.is_empty() => {
                            let ts_us = start_instant.elapsed().as_micros() as u64;
                            ring.push_samples(ts_us, samples);
                        }
                        Ok(_) => {}
                        Err(_) => break,
                    }
                }
                session.stop();
            })
            .map_err(|e| {
                PlatformError::OsBackendError(format!(
                    "failed to spawn wasapi loopback recorder thread: {}",
                    e
                ))
            })?;

        let open_result = {
            let (lock, cvar) = &*open_signal;
            let mut guard = lock.lock().map_err(|_| {
                PlatformError::OsBackendError("recorder open signal mutex poisoned".to_string())
            })?;
            while guard.is_none() {
                guard = cvar.wait(guard).map_err(|_| {
                    PlatformError::OsBackendError("recorder open condvar wait failed".to_string())
                })?;
            }
            guard.take().unwrap_or(Ok(()))
        };

        if let Err(e) = open_result {
            stop_flag.store(true, Ordering::Relaxed);
            let _ = worker.join();
            return Err(e);
        }

        Ok(Self {
            target_pid,
            stop_flag,
            worker: Some(worker),
        })
    }

    pub fn target_pid(&self) -> u32 {
        self.target_pid
    }

    pub fn stop(&mut self) {
        self.stop_flag.store(true, Ordering::Relaxed);
        if let Some(handle) = self.worker.take() {
            let _ = handle.join();
        }
    }
}

#[cfg(all(windows, feature = "windows_live"))]
impl Drop for WasapiProcessLoopbackRecorder {
    fn drop(&mut self) {
        self.stop();
    }
}

#[cfg(not(all(windows, feature = "windows_live")))]
pub struct WasapiProcessLoopbackRecorder {
    target_pid: u32,
}

#[cfg(not(all(windows, feature = "windows_live")))]
impl WasapiProcessLoopbackRecorder {
    pub fn start(
        config: ProcessLoopbackConfig,
        _ring: Arc<WasapiAudioRingBuffer>,
    ) -> Result<Self, PlatformError> {
        config.validate()?;
        Err(PlatformError::BackendUnavailable(
            "wasapi_process_loopback_windows_live_only",
        ))
    }

    pub fn target_pid(&self) -> u32 {
        self.target_pid
    }

    pub fn stop(&mut self) {}
}

#[cfg(not(all(windows, feature = "windows_live")))]
impl Drop for WasapiProcessLoopbackRecorder {
    fn drop(&mut self) {
        self.stop();
    }
}

/// Probes whether Windows 10 2004+ per-process WASAPI loopback is supported.
///
/// Returns `1` when supported, `0` when unavailable/unsupported.
#[no_mangle]
pub extern "C" fn ghost_hands_wasapi_probe_support() -> i32 {
    #[cfg(all(windows, feature = "windows_live"))]
    {
        let pid = std::process::id();
        match WasapiProcessLoopbackSession::open(ProcessLoopbackConfig::for_pid(pid)) {
            Ok(mut session) => {
                session.stop();
                1
            }
            Err(_) => 0,
        }
    }
    #[cfg(not(all(windows, feature = "windows_live")))]
    {
        0
    }
}

/// Opens a per-process WASAPI loopback session for `pid` (48 kHz stereo f32).
///
/// Returns an opaque heap-allocated handle on success, or null on failure.
#[no_mangle]
pub extern "C" fn ghost_hands_wasapi_open_pid(pid: u32) -> *mut c_void {
    #[cfg(all(windows, feature = "windows_live"))]
    {
        match WasapiProcessLoopbackSession::open(ProcessLoopbackConfig::for_pid(pid)) {
            Ok(session) => Box::into_raw(Box::new(session)).cast::<c_void>(),
            Err(_) => ptr::null_mut(),
        }
    }
    #[cfg(not(all(windows, feature = "windows_live")))]
    {
        let _ = pid;
        ptr::null_mut()
    }
}

/// Reads up to `max_samples` interleaved f32 PCM samples into `out_buf`.
///
/// Returns the number of samples written (`>= 0`), or `-1` on invalid handle/error.
#[no_mangle]
pub extern "C" fn ghost_hands_wasapi_read_f32(
    handle: *mut c_void,
    out_buf: *mut f32,
    max_samples: usize,
) -> isize {
    #[cfg(all(windows, feature = "windows_live"))]
    {
        if handle.is_null() || (max_samples > 0 && out_buf.is_null()) {
            return -1;
        }
        if max_samples == 0 {
            return 0;
        }
        let session = unsafe { &mut *handle.cast::<WasapiProcessLoopbackSession>() };
        let channels = session.config().channels.max(1) as usize;
        let max_frames = max_samples / channels;
        if max_frames == 0 {
            return 0;
        }
        match session.read_pcm_f32(max_frames) {
            Ok(samples) => {
                let count = samples.len().min(max_samples);
                unsafe {
                    ptr::copy_nonoverlapping(samples.as_ptr(), out_buf, count);
                }
                count as isize
            }
            Err(_) => -1,
        }
    }
    #[cfg(not(all(windows, feature = "windows_live")))]
    {
        let _ = (handle, out_buf, max_samples);
        -1
    }
}

/// Stops and frees a per-process WASAPI loopback session handle.
#[no_mangle]
pub extern "C" fn ghost_hands_wasapi_close(handle: *mut c_void) {
    #[cfg(all(windows, feature = "windows_live"))]
    {
        if handle.is_null() {
            return;
        }
        let mut session = unsafe { Box::from_raw(handle.cast::<WasapiProcessLoopbackSession>()) };
        session.stop();
    }
    #[cfg(not(all(windows, feature = "windows_live")))]
    {
        let _ = handle;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[cfg(all(windows, feature = "windows_live"))]
    #[test]
    fn audioclient_activation_params_layout_and_size() {
        assert_eq!(
            size_of::<AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS>(),
            size_of::<u32>() * 2
        );
        assert!(
            size_of::<AUDIOCLIENT_ACTIVATION_PARAMS>()
                >= size_of::<u32>() + size_of::<AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS>()
        );
        assert!(size_of::<RawBlobPropVariant>() <= size_of::<PROPVARIANT>());

        let params = AUDIOCLIENT_ACTIVATION_PARAMS {
            ActivationType: AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK,
            Anonymous: AUDIOCLIENT_ACTIVATION_PARAMS_0 {
                ProcessLoopbackParams: AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS {
                    TargetProcessId: 4242,
                    ProcessLoopbackMode: PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE,
                },
            },
        };
        assert_eq!(
            params.ActivationType,
            AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK
        );
        unsafe {
            assert_eq!(params.Anonymous.ProcessLoopbackParams.TargetProcessId, 4242);
            assert_eq!(
                params.Anonymous.ProcessLoopbackParams.ProcessLoopbackMode,
                PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE
            );
        }
        let _zeroed: AUDIOCLIENT_ACTIVATION_PARAMS = unsafe { std::mem::zeroed() };
    }

    #[test]
    fn process_loopback_config_rejects_zero_pid() {
        let cfg = ProcessLoopbackConfig {
            target_pid: 0,
            sample_rate_hz: 48_000,
            channels: 2,
            include_process_tree: true,
        };
        assert!(cfg.validate().is_err());
        assert!(WasapiProcessLoopbackSession::open(cfg).is_err());
    }

    #[test]
    fn probe_support_returns_non_negative() {
        assert!(ghost_hands_wasapi_probe_support() >= 0);
    }

    #[test]
    fn ring_buffer_evicts_oldest_on_ram_budget() {
        // 4 samples * 4 bytes = 16 bytes per chunk; budget 32 bytes => max 2 chunks.
        let ring = WasapiAudioRingBuffer::new(32, 60.0, 48_000, 2);
        ring.push_samples(1_000, vec![1.0, 1.0, 1.0, 1.0]);
        ring.push_samples(2_000, vec![2.0, 2.0, 2.0, 2.0]);
        assert_eq!(ring.chunk_count(), 2);
        assert_eq!(ring.ram_bytes(), 32);
        assert_eq!(ring.total_frames(), 4);

        ring.push_samples(3_000, vec![3.0, 3.0, 3.0, 3.0]);
        assert_eq!(ring.chunk_count(), 2);
        assert_eq!(ring.ram_bytes(), 32);
        assert_eq!(ring.total_frames(), 4);

        let drained = ring.drain_all_interleaved();
        assert_eq!(drained, vec![2.0, 2.0, 2.0, 2.0, 3.0, 3.0, 3.0, 3.0]);
        assert_eq!(ring.chunk_count(), 0);
        assert_eq!(ring.ram_bytes(), 0);
        assert_eq!(ring.total_frames(), 0);
    }

    #[test]
    fn ring_buffer_evicts_oldest_on_time_window() {
        // 2-second window (2_000_000 us).
        let ring = WasapiAudioRingBuffer::new(1024 * 1024, 2.0, 48_000, 2);
        ring.push_samples(1_000_000, vec![1.0, 1.0]);
        ring.push_samples(2_000_000, vec![2.0, 2.0]);
        ring.push_samples(3_500_000, vec![3.0, 3.0]);
        // 3_500_000 - 1_000_000 = 2_500_000 > 2_000_000 => first chunk evicted.
        assert_eq!(ring.chunk_count(), 2);
        let drained = ring.drain_all_interleaved();
        assert_eq!(drained, vec![2.0, 2.0, 3.0, 3.0]);
    }

    #[test]
    fn ring_buffer_snapshot_trailing_returns_recent_chunks() {
        let ring = WasapiAudioRingBuffer::new(1024 * 1024, 10.0, 48_000, 2);
        ring.push_samples(1_000_000, vec![1.0, 1.0]);
        ring.push_samples(2_500_000, vec![2.0, 2.0]);
        ring.push_samples(3_000_000, vec![3.0, 3.0]);

        let snap = ring.snapshot_trailing(0.6);
        assert_eq!(snap.len(), 2);
        assert_eq!(snap[0].timestamp_us, 2_500_000);
        assert_eq!(snap[1].timestamp_us, 3_000_000);
        // Snapshot is non-destructive.
        assert_eq!(ring.chunk_count(), 3);
    }
}
