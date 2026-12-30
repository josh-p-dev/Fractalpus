#![cfg(all(windows, feature = "windows_live"))]

//! Windows 10 2004+ per-process WASAPI loopback audio capture via
//! `ActivateAudioInterfaceAsync` (`VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK`).

use std::ffi::c_void;
use std::mem::size_of;
use std::ptr;
use std::slice;
use std::sync::{Arc, Condvar, Mutex};
use std::time::Duration;

use windows::core::{implement, Interface, HRESULT, IUnknown, PROPVARIANT};
use windows::Win32::Foundation::{
    CloseHandle, HANDLE, RPC_E_CHANGED_MODE, S_FALSE, S_OK, WAIT_OBJECT_0, WAIT_TIMEOUT,
};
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
use windows::Win32::System::Com::{
    CoInitializeEx, CoUninitialize, BLOB, COINIT_MULTITHREADED,
};
use windows::Win32::System::Threading::{CreateEventW, WaitForSingleObject};
use windows::Win32::System::Variant::VT_BLOB;

use crate::platform::PlatformError;

/// IEEE 32-bit floating-point PCM format tag (`WAVE_FORMAT_IEEE_FLOAT`).
const WAVE_FORMAT_IEEE_FLOAT: u16 = 0x0003;

/// Default activation timeout for `ActivateAudioInterfaceAsync`.
const ACTIVATION_TIMEOUT: Duration = Duration::from_secs(5);

/// Default buffer duration in 100-nanosecond units (200 ms).
const BUFFER_DURATION_HNS: i64 = 2_000_000;

/// Default event wait timeout when reading a packet from WASAPI.
const READ_EVENT_WAIT_MS: u32 = 250;

/// ABI-compatible stack representation of a `VT_BLOB` `PROPVARIANT`.
///
/// Passed by const pointer to `ActivateAudioInterfaceAsync`, which reads the
/// blob synchronously without taking ownership or invoking `PropVariantClear`.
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

#[implement(IActivateAudioInterfaceCompletionHandler)]
struct ActivationCompletionHandler {
    signal: Arc<(Mutex<Option<bool>>, Condvar)>,
}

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

pub struct WasapiProcessLoopbackSession {
    config: ProcessLoopbackConfig,
    audio_client: IAudioClient,
    capture_client: IAudioCaptureClient,
    sample_event: HANDLE,
    started: bool,
    com_initialized: bool,
}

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
        unsafe {
            operation.GetActivateResult(&mut activate_hr, &mut activated_unknown)
        }
        .map_err(|e| {
            PlatformError::OsBackendError(format!("GetActivateResult failed: {}", e))
        })?;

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

/// Probes whether Windows 10 2004+ per-process WASAPI loopback is supported.
///
/// Returns `1` when supported, `0` when unavailable/unsupported.
#[no_mangle]
pub extern "C" fn ghost_hands_wasapi_probe_support() -> i32 {
    let pid = std::process::id();
    match WasapiProcessLoopbackSession::open(ProcessLoopbackConfig::for_pid(pid)) {
        Ok(mut session) => {
            session.stop();
            1
        }
        Err(_) => 0,
    }
}

/// Opens a per-process WASAPI loopback session for `pid` (48 kHz stereo f32).
///
/// Returns an opaque heap-allocated handle on success, or null on failure.
#[no_mangle]
pub extern "C" fn ghost_hands_wasapi_open_pid(pid: u32) -> *mut c_void {
    match WasapiProcessLoopbackSession::open(ProcessLoopbackConfig::for_pid(pid)) {
        Ok(session) => Box::into_raw(Box::new(session)).cast::<c_void>(),
        Err(_) => ptr::null_mut(),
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

/// Stops and frees a per-process WASAPI loopback session handle.
#[no_mangle]
pub extern "C" fn ghost_hands_wasapi_close(handle: *mut c_void) {
    if handle.is_null() {
        return;
    }
    let mut session = unsafe { Box::from_raw(handle.cast::<WasapiProcessLoopbackSession>()) };
    session.stop();
}

#[cfg(test)]
mod tests {
    use super::*;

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
}
