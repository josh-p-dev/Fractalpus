//! Shared-memory lock-free SPSC ring buffer and compact binary `input_batch` framing.

use std::io;

pub const HEADER_SIZE: usize = 16;
pub const INPUT_BATCH_MAGIC: &[u8; 4] = b"GHIB";
pub const INPUT_BATCH_VERSION: u8 = 1;

const TAG_POST_MESSAGE: u8 = 1;
const TAG_MOVE: u8 = 2;
const TAG_CLICK: u8 = 3;
const TAG_KEY: u8 = 4;
const TAG_SCROLL: u8 = 5;
const TAG_UIA_INVOKE: u8 = 6;

/// Header layout placed at the start of the shared memory mapping (16 bytes):
/// `[write_pos: AtomicU32, read_pos: AtomicU32, capacity: u32, reserved: u32]`
#[repr(C)]
#[cfg(windows)]
struct RingHeader {
    write_pos: std::sync::atomic::AtomicU32,
    read_pos: std::sync::atomic::AtomicU32,
    capacity: u32,
    reserved: u32,
}

/// Lock-free single-producer / single-consumer shared-memory ring buffer.
#[cfg(windows)]
pub struct ShmRingBuffer {
    handle: *mut core::ffi::c_void,
    base: *mut u8,
    capacity: usize,
}

#[cfg(windows)]
unsafe impl Send for ShmRingBuffer {}
#[cfg(windows)]
unsafe impl Sync for ShmRingBuffer {}

#[cfg(windows)]
mod win_shm {
    use core::ffi::c_void;

    pub const INVALID_HANDLE_VALUE: *mut c_void = -1isize as *mut c_void;
    pub const PAGE_READWRITE: u32 = 0x04;
    pub const FILE_MAP_ALL_ACCESS: u32 = 0x000F_001F;

    #[link(name = "kernel32")]
    extern "system" {
        pub fn CreateFileMappingW(
            h_file: *mut c_void,
            lp_file_mapping_attributes: *const c_void,
            fl_protect: u32,
            dw_maximum_size_high: u32,
            dw_maximum_size_low: u32,
            lp_name: *const u16,
        ) -> *mut c_void;

        pub fn OpenFileMappingW(
            dw_desired_access: u32,
            b_inherit_handle: i32,
            lp_name: *const u16,
        ) -> *mut c_void;

        pub fn MapViewOfFile(
            h_file_mapping_object: *mut c_void,
            dw_desired_access: u32,
            dw_file_offset_high: u32,
            dw_file_offset_low: u32,
            dw_number_of_bytes_to_map: usize,
        ) -> *mut c_void;

        pub fn UnmapViewOfFile(lp_base_address: *const c_void) -> i32;

        pub fn CloseHandle(h_object: *mut c_void) -> i32;
    }
}

#[cfg(windows)]
impl ShmRingBuffer {
    fn encode_name(name: &str) -> Vec<u16> {
        name.encode_utf16().chain(std::iter::once(0)).collect()
    }

    pub fn create(name: &str, capacity: usize) -> io::Result<Self> {
        if capacity < 8 || capacity > u32::MAX as usize {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "ring buffer capacity must be in 8..=u32::MAX",
            ));
        }
        let total = HEADER_SIZE
            .checked_add(capacity)
            .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "capacity overflow"))?;
        let wide = Self::encode_name(name);
        let size_hi = (total as u64 >> 32) as u32;
        let size_lo = (total as u64 & 0xFFFF_FFFF) as u32;

        let handle = unsafe {
            win_shm::CreateFileMappingW(
                win_shm::INVALID_HANDLE_VALUE,
                std::ptr::null(),
                win_shm::PAGE_READWRITE,
                size_hi,
                size_lo,
                wide.as_ptr(),
            )
        };
        if handle.is_null() {
            return Err(io::Error::last_os_error());
        }

        let base = unsafe {
            win_shm::MapViewOfFile(handle, win_shm::FILE_MAP_ALL_ACCESS, 0, 0, total)
        } as *mut u8;
        if base.is_null() {
            let err = io::Error::last_os_error();
            unsafe {
                let _ = win_shm::CloseHandle(handle);
            }
            return Err(err);
        }

        unsafe {
            let hdr = base as *mut RingHeader;
            (*hdr).write_pos.store(0, std::sync::atomic::Ordering::Release);
            (*hdr).read_pos.store(0, std::sync::atomic::Ordering::Release);
            (*hdr).capacity = capacity as u32;
            (*hdr).reserved = 0;
        }

        Ok(Self {
            handle,
            base,
            capacity,
        })
    }

    pub fn open(name: &str, capacity: usize) -> io::Result<Self> {
        if capacity < 8 || capacity > u32::MAX as usize {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "ring buffer capacity must be in 8..=u32::MAX",
            ));
        }
        let total = HEADER_SIZE
            .checked_add(capacity)
            .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "capacity overflow"))?;
        let wide = Self::encode_name(name);

        let handle = unsafe {
            win_shm::OpenFileMappingW(win_shm::FILE_MAP_ALL_ACCESS, 0, wide.as_ptr())
        };
        if handle.is_null() {
            return Err(io::Error::last_os_error());
        }

        let base = unsafe {
            win_shm::MapViewOfFile(handle, win_shm::FILE_MAP_ALL_ACCESS, 0, 0, total)
        } as *mut u8;
        if base.is_null() {
            let err = io::Error::last_os_error();
            unsafe {
                let _ = win_shm::CloseHandle(handle);
            }
            return Err(err);
        }

        let mapped_cap = unsafe { (*(base as *const RingHeader)).capacity as usize };
        if mapped_cap == 0 || mapped_cap > capacity {
            unsafe {
                let _ = win_shm::UnmapViewOfFile(base as *const core::ffi::c_void);
                let _ = win_shm::CloseHandle(handle);
            }
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "shared memory ring capacity mismatch",
            ));
        }

        Ok(Self {
            handle,
            base,
            capacity: mapped_cap,
        })
    }

    #[inline]
    fn header(&self) -> &RingHeader {
        unsafe { &*(self.base as *const RingHeader) }
    }

    #[inline]
    fn data_ptr(&self) -> *mut u8 {
        unsafe { self.base.add(HEADER_SIZE) }
    }

    #[inline]
    pub fn capacity(&self) -> usize {
        self.capacity
    }

    pub fn try_write(&self, data: &[u8]) -> io::Result<bool> {
        let len = data.len();
        if len > u32::MAX as usize {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "frame too large",
            ));
        }
        let frame_len = 4usize
            .checked_add(len)
            .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "frame size overflow"))?;
        if frame_len >= self.capacity {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "frame exceeds ring buffer capacity",
            ));
        }

        let hdr = self.header();
        let write_pos = hdr.write_pos.load(std::sync::atomic::Ordering::Relaxed) as usize;
        let read_pos = hdr.read_pos.load(std::sync::atomic::Ordering::Acquire) as usize;

        let used = (write_pos + self.capacity - read_pos) % self.capacity;
        let free = self.capacity - used - 1;
        if frame_len > free {
            return Ok(false);
        }

        let len_bytes = (len as u32).to_le_bytes();
        let mut cursor = write_pos;
        unsafe {
            let buf = self.data_ptr();
            for &b in &len_bytes {
                *buf.add(cursor) = b;
                cursor += 1;
                if cursor == self.capacity {
                    cursor = 0;
                }
            }
            let first = (self.capacity - cursor).min(len);
            std::ptr::copy_nonoverlapping(data.as_ptr(), buf.add(cursor), first);
            let rem = len - first;
            if rem > 0 {
                std::ptr::copy_nonoverlapping(data.as_ptr().add(first), buf, rem);
                cursor = rem;
            } else {
                cursor += first;
                if cursor == self.capacity {
                    cursor = 0;
                }
            }
        }

        hdr.write_pos
            .store(cursor as u32, std::sync::atomic::Ordering::Release);
        Ok(true)
    }

    pub fn try_read(&self, out: &mut Vec<u8>) -> io::Result<bool> {
        out.clear();
        let hdr = self.header();
        let read_pos = hdr.read_pos.load(std::sync::atomic::Ordering::Relaxed) as usize;
        let write_pos = hdr.write_pos.load(std::sync::atomic::Ordering::Acquire) as usize;

        let used = (write_pos + self.capacity - read_pos) % self.capacity;
        if used < 4 {
            return Ok(false);
        }

        let mut len_bytes = [0u8; 4];
        let mut cursor = read_pos;
        unsafe {
            let buf = self.data_ptr();
            for b in &mut len_bytes {
                *b = *buf.add(cursor);
                cursor += 1;
                if cursor == self.capacity {
                    cursor = 0;
                }
            }
        }
        let len = u32::from_le_bytes(len_bytes) as usize;
        if 4 + len > used {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "corrupted ring buffer frame length",
            ));
        }

        out.reserve(len);
        unsafe {
            out.set_len(len);
            let buf = self.data_ptr();
            let first = (self.capacity - cursor).min(len);
            std::ptr::copy_nonoverlapping(buf.add(cursor), out.as_mut_ptr(), first);
            let rem = len - first;
            if rem > 0 {
                std::ptr::copy_nonoverlapping(buf, out.as_mut_ptr().add(first), rem);
                cursor = rem;
            } else {
                cursor += first;
                if cursor == self.capacity {
                    cursor = 0;
                }
            }
        }

        hdr.read_pos
            .store(cursor as u32, std::sync::atomic::Ordering::Release);
        Ok(true)
    }
}

#[cfg(windows)]
impl Drop for ShmRingBuffer {
    fn drop(&mut self) {
        unsafe {
            if !self.base.is_null() {
                let _ = win_shm::UnmapViewOfFile(self.base as *const core::ffi::c_void);
            }
            if !self.handle.is_null() {
                let _ = win_shm::CloseHandle(self.handle);
            }
        }
    }
}

#[cfg(not(windows))]
mod fallback {
    use std::collections::HashMap;
    use std::io;
    use std::sync::{Arc, Mutex, OnceLock};

    struct FallbackRing {
        buf: Vec<u8>,
        write_pos: usize,
        read_pos: usize,
        capacity: usize,
    }

    fn registry() -> &'static Mutex<HashMap<String, Arc<Mutex<FallbackRing>>>> {
        static REG: OnceLock<Mutex<HashMap<String, Arc<Mutex<FallbackRing>>>>> = OnceLock::new();
        REG.get_or_init(|| Mutex::new(HashMap::new()))
    }

    /// Portable in-memory fallback ring buffer for non-Windows targets.
    pub struct ShmRingBuffer {
        inner: Arc<Mutex<FallbackRing>>,
        capacity: usize,
    }

    impl ShmRingBuffer {
        pub fn create(name: &str, capacity: usize) -> io::Result<Self> {
            if capacity < 8 || capacity > u32::MAX as usize {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidInput,
                    "ring buffer capacity must be in 8..=u32::MAX",
                ));
            }
            let inner = Arc::new(Mutex::new(FallbackRing {
                buf: vec![0u8; capacity],
                write_pos: 0,
                read_pos: 0,
                capacity,
            }));
            registry()
                .lock()
                .map_err(|_| io::Error::new(io::ErrorKind::Other, "registry poisoned"))?
                .insert(name.to_string(), Arc::clone(&inner));
            Ok(Self { inner, capacity })
        }

        pub fn open(name: &str, _capacity: usize) -> io::Result<Self> {
            let inner = registry()
                .lock()
                .map_err(|_| io::Error::new(io::ErrorKind::Other, "registry poisoned"))?
                .get(name)
                .cloned()
                .ok_or_else(|| io::Error::new(io::ErrorKind::NotFound, "ring buffer not found"))?;
            let capacity = inner
                .lock()
                .map_err(|_| io::Error::new(io::ErrorKind::Other, "ring poisoned"))?
                .capacity;
            Ok(Self { inner, capacity })
        }

        #[inline]
        pub fn capacity(&self) -> usize {
            self.capacity
        }

        pub fn try_write(&self, data: &[u8]) -> io::Result<bool> {
            let len = data.len();
            let frame_len = 4usize
                .checked_add(len)
                .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "frame size overflow"))?;
            if frame_len >= self.capacity {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidInput,
                    "frame exceeds ring buffer capacity",
                ));
            }
            let mut ring = self
                .inner
                .lock()
                .map_err(|_| io::Error::new(io::ErrorKind::Other, "ring poisoned"))?;
            let cap = ring.capacity;
            let used = (ring.write_pos + cap - ring.read_pos) % cap;
            let free = cap - used - 1;
            if frame_len > free {
                return Ok(false);
            }
            let mut cursor = ring.write_pos;
            for b in (len as u32).to_le_bytes() {
                ring.buf[cursor] = b;
                cursor = (cursor + 1) % cap;
            }
            for &b in data {
                ring.buf[cursor] = b;
                cursor = (cursor + 1) % cap;
            }
            ring.write_pos = cursor;
            Ok(true)
        }

        pub fn try_read(&self, out: &mut Vec<u8>) -> io::Result<bool> {
            out.clear();
            let mut ring = self
                .inner
                .lock()
                .map_err(|_| io::Error::new(io::ErrorKind::Other, "ring poisoned"))?;
            let cap = ring.capacity;
            let used = (ring.write_pos + cap - ring.read_pos) % cap;
            if used < 4 {
                return Ok(false);
            }
            let mut cursor = ring.read_pos;
            let mut len_bytes = [0u8; 4];
            for b in &mut len_bytes {
                *b = ring.buf[cursor];
                cursor = (cursor + 1) % cap;
            }
            let len = u32::from_le_bytes(len_bytes) as usize;
            if 4 + len > used {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    "corrupted ring buffer frame length",
                ));
            }
            out.reserve(len);
            for _ in 0..len {
                out.push(ring.buf[cursor]);
                cursor = (cursor + 1) % cap;
            }
            ring.read_pos = cursor;
            Ok(true)
        }
    }
}

#[cfg(not(windows))]
pub use fallback::ShmRingBuffer;

/// Compact binary record for batched Ghost Hands input injection.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum InputBatchRecord {
    PostMessage {
        hwnd: u64,
        msg: u32,
        wparam: usize,
        lparam: isize,
    },
    Move {
        hwnd: u64,
        x: i32,
        y: i32,
    },
    Click {
        hwnd: u64,
        x: i32,
        y: i32,
        button: u8,
    },
    Key {
        hwnd: u64,
        vk: u16,
        flags: u8,
    },
    Scroll {
        hwnd: u64,
        x: i32,
        y: i32,
        delta_x: i32,
        delta_y: i32,
    },
    UiaInvoke {
        hwnd: u64,
        action_hash: u64,
    },
}

/// Encode `records` into `out` using compact little-endian binary framing.
pub fn encode_input_batch(records: &[InputBatchRecord], out: &mut Vec<u8>) -> Result<(), String> {
    if records.len() > u16::MAX as usize {
        return Err("input_batch record count exceeds u16::MAX".to_string());
    }
    out.clear();
    out.extend_from_slice(INPUT_BATCH_MAGIC);
    out.push(INPUT_BATCH_VERSION);
    out.extend_from_slice(&(records.len() as u16).to_le_bytes());

    for rec in records {
        match *rec {
            InputBatchRecord::PostMessage {
                hwnd,
                msg,
                wparam,
                lparam,
            } => {
                out.push(TAG_POST_MESSAGE);
                out.extend_from_slice(&hwnd.to_le_bytes());
                out.extend_from_slice(&msg.to_le_bytes());
                out.extend_from_slice(&(wparam as u64).to_le_bytes());
                out.extend_from_slice(&(lparam as i64).to_le_bytes());
            }
            InputBatchRecord::Move { hwnd, x, y } => {
                out.push(TAG_MOVE);
                out.extend_from_slice(&hwnd.to_le_bytes());
                out.extend_from_slice(&x.to_le_bytes());
                out.extend_from_slice(&y.to_le_bytes());
            }
            InputBatchRecord::Click { hwnd, x, y, button } => {
                out.push(TAG_CLICK);
                out.extend_from_slice(&hwnd.to_le_bytes());
                out.extend_from_slice(&x.to_le_bytes());
                out.extend_from_slice(&y.to_le_bytes());
                out.push(button);
            }
            InputBatchRecord::Key { hwnd, vk, flags } => {
                out.push(TAG_KEY);
                out.extend_from_slice(&hwnd.to_le_bytes());
                out.extend_from_slice(&vk.to_le_bytes());
                out.push(flags);
            }
            InputBatchRecord::Scroll {
                hwnd,
                x,
                y,
                delta_x,
                delta_y,
            } => {
                out.push(TAG_SCROLL);
                out.extend_from_slice(&hwnd.to_le_bytes());
                out.extend_from_slice(&x.to_le_bytes());
                out.extend_from_slice(&y.to_le_bytes());
                out.extend_from_slice(&delta_x.to_le_bytes());
                out.extend_from_slice(&delta_y.to_le_bytes());
            }
            InputBatchRecord::UiaInvoke { hwnd, action_hash } => {
                out.push(TAG_UIA_INVOKE);
                out.extend_from_slice(&hwnd.to_le_bytes());
                out.extend_from_slice(&action_hash.to_le_bytes());
            }
        }
    }
    Ok(())
}

/// Decode a compact binary `input_batch` frame from `buf` into `out`.
pub fn decode_input_batch(buf: &[u8], out: &mut Vec<InputBatchRecord>) -> Result<(), String> {
    out.clear();
    if buf.len() < 7 {
        return Err("input_batch buffer too short".to_string());
    }
    if &buf[0..4] != INPUT_BATCH_MAGIC {
        return Err("input_batch invalid magic".to_string());
    }
    if buf[4] != INPUT_BATCH_VERSION {
        return Err(format!("input_batch unsupported version: {}", buf[4]));
    }
    let count = u16::from_le_bytes([buf[5], buf[6]]) as usize;
    let mut cursor = 7usize;

    let read_exact = |cur: &mut usize, n: usize| -> Result<&[u8], String> {
        let end = cur
            .checked_add(n)
            .ok_or_else(|| "input_batch offset overflow".to_string())?;
        if end > buf.len() {
            return Err("input_batch truncated payload".to_string());
        }
        let slice = &buf[*cur..end];
        *cur = end;
        Ok(slice)
    };

    out.reserve(count);
    for _ in 0..count {
        let tag = read_exact(&mut cursor, 1)?[0];
        let rec = match tag {
            TAG_POST_MESSAGE => {
                let s = read_exact(&mut cursor, 28)?;
                InputBatchRecord::PostMessage {
                    hwnd: u64::from_le_bytes(s[0..8].try_into().unwrap()),
                    msg: u32::from_le_bytes(s[8..12].try_into().unwrap()),
                    wparam: u64::from_le_bytes(s[12..20].try_into().unwrap()) as usize,
                    lparam: i64::from_le_bytes(s[20..28].try_into().unwrap()) as isize,
                }
            }
            TAG_MOVE => {
                let s = read_exact(&mut cursor, 16)?;
                InputBatchRecord::Move {
                    hwnd: u64::from_le_bytes(s[0..8].try_into().unwrap()),
                    x: i32::from_le_bytes(s[8..12].try_into().unwrap()),
                    y: i32::from_le_bytes(s[12..16].try_into().unwrap()),
                }
            }
            TAG_CLICK => {
                let s = read_exact(&mut cursor, 17)?;
                InputBatchRecord::Click {
                    hwnd: u64::from_le_bytes(s[0..8].try_into().unwrap()),
                    x: i32::from_le_bytes(s[8..12].try_into().unwrap()),
                    y: i32::from_le_bytes(s[12..16].try_into().unwrap()),
                    button: s[16],
                }
            }
            TAG_KEY => {
                let s = read_exact(&mut cursor, 11)?;
                InputBatchRecord::Key {
                    hwnd: u64::from_le_bytes(s[0..8].try_into().unwrap()),
                    vk: u16::from_le_bytes(s[8..10].try_into().unwrap()),
                    flags: s[10],
                }
            }
            TAG_SCROLL => {
                let s = read_exact(&mut cursor, 24)?;
                InputBatchRecord::Scroll {
                    hwnd: u64::from_le_bytes(s[0..8].try_into().unwrap()),
                    x: i32::from_le_bytes(s[8..12].try_into().unwrap()),
                    y: i32::from_le_bytes(s[12..16].try_into().unwrap()),
                    delta_x: i32::from_le_bytes(s[16..20].try_into().unwrap()),
                    delta_y: i32::from_le_bytes(s[20..24].try_into().unwrap()),
                }
            }
            TAG_UIA_INVOKE => {
                let s = read_exact(&mut cursor, 16)?;
                InputBatchRecord::UiaInvoke {
                    hwnd: u64::from_le_bytes(s[0..8].try_into().unwrap()),
                    action_hash: u64::from_le_bytes(s[8..16].try_into().unwrap()),
                }
            }
            other => return Err(format!("input_batch unknown record tag: {other}")),
        };
        out.push(rec);
    }

    if cursor != buf.len() {
        return Err("input_batch trailing bytes".to_string());
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn input_batch_roundtrip() {
        let records = vec![
            InputBatchRecord::PostMessage {
                hwnd: 0x1234,
                msg: 0x0201,
                wparam: 1,
                lparam: -42,
            },
            InputBatchRecord::Move {
                hwnd: 0x1234,
                x: 100,
                y: 200,
            },
            InputBatchRecord::Click {
                hwnd: 0x1234,
                x: 100,
                y: 200,
                button: 1,
            },
            InputBatchRecord::Key {
                hwnd: 0x1234,
                vk: 0x41,
                flags: 0,
            },
            InputBatchRecord::Scroll {
                hwnd: 0x1234,
                x: 50,
                y: 60,
                delta_x: 0,
                delta_y: -120,
            },
            InputBatchRecord::UiaInvoke {
                hwnd: 0x5678,
                action_hash: 0xDEAD_BEEF_CAFE_BABE,
            },
        ];

        let mut encoded = Vec::new();
        encode_input_batch(&records, &mut encoded).expect("encode");
        let mut decoded = Vec::new();
        decode_input_batch(&encoded, &mut decoded).expect("decode");
        assert_eq!(decoded, records);
    }

    #[test]
    fn ring_buffer_wraparound_roundtrip() {
        let name = format!("Local\\gh_shm_test_{}", std::process::id());
        let writer = ShmRingBuffer::create(&name, 64).expect("create");
        let reader = ShmRingBuffer::open(&name, 64).expect("open");

        let mut out = Vec::new();
        assert!(!reader.try_read(&mut out).expect("empty read"));

        for i in 0..20u8 {
            let payload = vec![i; 12];
            assert!(writer.try_write(&payload).expect("write"));
            assert!(reader.try_read(&mut out).expect("read"));
            assert_eq!(out, payload);
        }
    }
}
