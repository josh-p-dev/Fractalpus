//! TCP loopback and Windows named pipe transports.

use std::io::{self, BufRead, BufReader, Write};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::path::PathBuf;
use std::sync::atomic::Ordering;
use std::sync::Arc;
use std::thread;
use std::time::Duration;

use super::{DaemonState, DEFAULT_TILE_SIZE};

/// Handle a single TCP client connection until EOF or `SHUTDOWN`.
fn handle_client(stream: TcpStream, state: Arc<DaemonState>, local_addr: SocketAddr) {
    let _ = stream.set_nodelay(true);
    let mut writer = match stream.try_clone() {
        Ok(s) => s,
        Err(_) => return,
    };
    let mut reader = BufReader::new(stream);
    let mut line = String::with_capacity(64);

    loop {
        line.clear();
        match reader.read_line(&mut line) {
            Ok(0) | Err(_) => break,
            Ok(_) => {
                let (reply, should_shutdown) = state.handle_command(&line);
                if writeln!(writer, "{reply}").is_err() || writer.flush().is_err() {
                    break;
                }
                if should_shutdown {
                    // Wake the blocking accept() call so the server exits promptly.
                    let _ = TcpStream::connect_timeout(&local_addr, Duration::from_millis(50));
                    break;
                }
            }
        }
    }
}

/// Start a resident TCP loopback server bound to `bind_addr` in dry-run mode.
/// Returns the bound `SocketAddr`, shared `DaemonState`, and server thread handle.
pub fn spawn_server_dry_run(
    bind_addr: &str,
) -> io::Result<(SocketAddr, Arc<DaemonState>, thread::JoinHandle<()>)> {
    let listener = TcpListener::bind(bind_addr)?;
    let local_addr = listener.local_addr()?;
    let state = Arc::new(DaemonState::new_dry_run(DEFAULT_TILE_SIZE));
    let server_state = Arc::clone(&state);

    let handle = thread::spawn(move || {
        for incoming in listener.incoming() {
            if server_state.shutdown.load(Ordering::Acquire) {
                break;
            }
            let stream = match incoming {
                Ok(s) => s,
                Err(_) => continue,
            };
            if server_state.shutdown.load(Ordering::Acquire) {
                break;
            }
            let client_state = Arc::clone(&server_state);
            thread::spawn(move || handle_client(stream, client_state, local_addr));
        }
    });

    Ok((local_addr, state, handle))
}

/// Start a resident TCP loopback server bound to `bind_addr` (safe dry-run default).
pub fn spawn_server(
    bind_addr: &str,
) -> io::Result<(SocketAddr, Arc<DaemonState>, thread::JoinHandle<()>)> {
    spawn_server_dry_run(bind_addr)
}

/// Run a persistent TCP loopback server in the current thread.
pub(super) fn run_server(
    bind_addr: &str,
    dry_run: bool,
    kill_switch_path: Option<PathBuf>,
) -> io::Result<()> {
    let listener = TcpListener::bind(bind_addr)?;
    let local_addr = listener.local_addr()?;
    let state = Arc::new(DaemonState::new_with_mode(DEFAULT_TILE_SIZE, dry_run));
    state.set_kill_switch_path(kill_switch_path);
    println!("ghost-handsd listening on {local_addr}");
    let _ = io::stdout().flush();

    for incoming in listener.incoming() {
        if state.shutdown.load(Ordering::Acquire) {
            break;
        }
        let stream = match incoming {
            Ok(s) => s,
            Err(_) => continue,
        };
        if state.shutdown.load(Ordering::Acquire) {
            break;
        }
        let client_state = Arc::clone(&state);
        thread::spawn(move || handle_client(stream, client_state, local_addr));
    }

    let _ = state.cleanup_managed_desktops();
    Ok(())
}

/// Run a Windows Named Pipe JSON-lines server in the current thread using
/// overlapped I/O (`PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED`).
#[cfg(all(windows, feature = "windows_live"))]
pub(super) fn run_pipe_server(
    pipe_name: &str,
    dry_run: bool,
    kill_switch_path: Option<PathBuf>,
) -> io::Result<()> {
    let state = Arc::new(DaemonState::new_with_mode(DEFAULT_TILE_SIZE, dry_run));
    state.set_kill_switch_path(kill_switch_path);
    println!("ghost-handsd listening on {pipe_name}");
    let _ = io::stdout().flush();
    run_pipe_server_loop(pipe_name, state, None)
}

/// Spawn a Windows Named Pipe JSON-lines server on a background thread and wait
/// until the first pipe instance is created before returning.
#[cfg(all(windows, feature = "windows_live"))]
pub fn spawn_pipe_server(
    pipe_name: &str,
    dry_run: bool,
) -> io::Result<(Arc<DaemonState>, thread::JoinHandle<()>)> {
    let state = Arc::new(DaemonState::new_with_mode(DEFAULT_TILE_SIZE, dry_run));
    let server_state = Arc::clone(&state);
    let pipe_name_owned = pipe_name.to_string();
    let (ready_tx, ready_rx) = std::sync::mpsc::sync_channel::<io::Result<()>>(1);

    let handle = thread::spawn(move || {
        let _ = run_pipe_server_loop(&pipe_name_owned, server_state, Some(ready_tx));
    });

    match ready_rx.recv() {
        Ok(Ok(())) => Ok((state, handle)),
        Ok(Err(err)) => {
            state.shutdown.store(true, Ordering::Release);
            let _ = handle.join();
            Err(err)
        }
        Err(_) => Err(io::Error::new(
            io::ErrorKind::BrokenPipe,
            "pipe server thread exited before signaling readiness",
        )),
    }
}

#[cfg(all(windows, feature = "windows_live"))]
fn run_pipe_server_loop(
    pipe_name: &str,
    state: Arc<DaemonState>,
    mut ready_tx: Option<std::sync::mpsc::SyncSender<io::Result<()>>>,
) -> io::Result<()> {
    use windows::core::PCWSTR;
    use windows::Win32::Foundation::{
        CloseHandle, ERROR_IO_PENDING, ERROR_PIPE_CONNECTED, HANDLE, INVALID_HANDLE_VALUE,
        WAIT_OBJECT_0, WAIT_TIMEOUT,
    };
    use windows::Win32::Storage::FileSystem::{
        ReadFile, WriteFile, FILE_FLAG_OVERLAPPED, PIPE_ACCESS_DUPLEX,
    };
    use windows::Win32::System::Pipes::{
        ConnectNamedPipe, CreateNamedPipeW, DisconnectNamedPipe, PIPE_READMODE_BYTE,
        PIPE_TYPE_BYTE, PIPE_UNLIMITED_INSTANCES, PIPE_WAIT,
    };
    use windows::Win32::System::Threading::{CreateEventW, WaitForSingleObject};
    use windows::Win32::System::IO::{CancelIoEx, GetOverlappedResult, OVERLAPPED};

    let wide_name: Vec<u16> = pipe_name.encode_utf16().chain(std::iter::once(0)).collect();

    while !state.shutdown.load(Ordering::Acquire) {
        let pipe_handle: HANDLE = unsafe {
            CreateNamedPipeW(
                PCWSTR(wide_name.as_ptr()),
                PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED,
                PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT,
                PIPE_UNLIMITED_INSTANCES,
                65_536,
                65_536,
                0,
                None,
            )
        };
        if pipe_handle == INVALID_HANDLE_VALUE {
            let err = io::Error::last_os_error();
            if let Some(tx) = ready_tx.take() {
                let _ = tx.send(Err(io::Error::new(err.kind(), err.to_string())));
            }
            return Err(err);
        }

        if let Some(tx) = ready_tx.take() {
            let _ = tx.send(Ok(()));
        }

        let connect_event = match unsafe { CreateEventW(None, true, false, None) } {
            Ok(ev) => ev,
            Err(_) => {
                unsafe {
                    let _ = CloseHandle(pipe_handle);
                }
                continue;
            }
        };

        let mut overlapped = OVERLAPPED::default();
        overlapped.hEvent = connect_event;

        let connected = match unsafe { ConnectNamedPipe(pipe_handle, Some(&mut overlapped)) } {
            Ok(()) => true,
            Err(err) => {
                let code = err.code();
                if code == ERROR_PIPE_CONNECTED.to_hresult() {
                    true
                } else if code == ERROR_IO_PENDING.to_hresult() {
                    let mut ok = false;
                    while !state.shutdown.load(Ordering::Acquire) {
                        match unsafe { WaitForSingleObject(connect_event, 50) } {
                            WAIT_OBJECT_0 => {
                                let mut transferred: u32 = 0;
                                ok = unsafe {
                                    GetOverlappedResult(
                                        pipe_handle,
                                        &overlapped,
                                        &mut transferred,
                                        false,
                                    )
                                }
                                .is_ok();
                                break;
                            }
                            WAIT_TIMEOUT => continue,
                            _ => break,
                        }
                    }
                    if !ok {
                        unsafe {
                            let _ = CancelIoEx(pipe_handle, Some(&overlapped));
                        }
                    }
                    ok
                } else {
                    false
                }
            }
        };

        unsafe {
            let _ = CloseHandle(connect_event);
        }

        if !connected || state.shutdown.load(Ordering::Acquire) {
            unsafe {
                let _ = CloseHandle(pipe_handle);
            }
            if state.shutdown.load(Ordering::Acquire) {
                break;
            }
            continue;
        }

        let client_state = Arc::clone(&state);
        let raw_handle = pipe_handle.0 as usize;
        thread::spawn(move || {
            let handle = HANDLE(raw_handle as *mut core::ffi::c_void);
            let io_event = match unsafe { CreateEventW(None, true, false, None) } {
                Ok(ev) => ev,
                Err(_) => {
                    unsafe {
                        let _ = DisconnectNamedPipe(handle);
                        let _ = CloseHandle(handle);
                    }
                    return;
                }
            };

            let mut pending: Vec<u8> = Vec::with_capacity(4096);
            let mut reply_buf: Vec<u8> = Vec::with_capacity(4096);
            let mut chunk = [0u8; 4096];

            'client: loop {
                if client_state.shutdown.load(Ordering::Acquire) {
                    break;
                }
                let mut read_ov = OVERLAPPED::default();
                read_ov.hEvent = io_event;
                let mut bytes_read: u32 = 0;
                let read_res = unsafe {
                    ReadFile(
                        handle,
                        Some(&mut chunk),
                        Some(&mut bytes_read),
                        Some(&mut read_ov),
                    )
                };
                if let Err(err) = read_res {
                    if err.code() == ERROR_IO_PENDING.to_hresult() {
                        match unsafe {
                            GetOverlappedResult(handle, &read_ov, &mut bytes_read, true)
                        } {
                            Ok(()) => {}
                            Err(_) => break,
                        }
                    } else {
                        break;
                    }
                }
                if bytes_read == 0 {
                    break;
                }
                pending.extend_from_slice(&chunk[..bytes_read as usize]);

                let mut cursor = 0usize;
                while let Some(rel_pos) = pending[cursor..].iter().position(|&b| b == b'\n') {
                    let pos = cursor + rel_pos;
                    let line_slice = &pending[cursor..pos];
                    cursor = pos + 1;

                    let line_owned;
                    let line_str = match std::str::from_utf8(line_slice) {
                        Ok(s) => s,
                        Err(_) => {
                            line_owned = String::from_utf8_lossy(line_slice).into_owned();
                            line_owned.as_str()
                        }
                    };
                    let (reply, should_shutdown) = client_state.handle_command(line_str);

                    reply_buf.clear();
                    reply_buf.extend_from_slice(reply.as_bytes());
                    reply_buf.push(b'\n');

                    let mut write_ov = OVERLAPPED::default();
                    write_ov.hEvent = io_event;
                    let mut written: u32 = 0;
                    let write_res = unsafe {
                        WriteFile(
                            handle,
                            Some(&reply_buf),
                            Some(&mut written),
                            Some(&mut write_ov),
                        )
                    };
                    if let Err(err) = write_res {
                        if err.code() == ERROR_IO_PENDING.to_hresult() {
                            if unsafe {
                                GetOverlappedResult(handle, &write_ov, &mut written, true)
                            }
                            .is_err()
                            {
                                break 'client;
                            }
                        } else {
                            break 'client;
                        }
                    }
                    if should_shutdown {
                        break 'client;
                    }
                }

                if cursor > 0 {
                    let remaining = pending.len() - cursor;
                    if remaining == 0 {
                        pending.clear();
                    } else if cursor >= pending.capacity() / 2 {
                        pending.copy_within(cursor.., 0);
                        pending.truncate(remaining);
                    } else {
                        pending.drain(..cursor);
                    }
                }
            }

            unsafe {
                let _ = CloseHandle(io_event);
                let _ = DisconnectNamedPipe(handle);
                let _ = CloseHandle(handle);
            }
        });
    }

    Ok(())
}
