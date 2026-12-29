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

/// Run a Windows Named Pipe JSON-lines server in the current thread.
#[cfg(all(windows, feature = "windows_live"))]
pub(super) fn run_pipe_server(
    pipe_name: &str,
    dry_run: bool,
    kill_switch_path: Option<PathBuf>,
) -> io::Result<()> {
    use windows::core::PCWSTR;
    use windows::Win32::Foundation::{
        CloseHandle, ERROR_PIPE_CONNECTED, HANDLE, INVALID_HANDLE_VALUE,
    };
    use windows::Win32::Storage::FileSystem::{ReadFile, WriteFile, PIPE_ACCESS_DUPLEX};
    use windows::Win32::System::Pipes::{
        ConnectNamedPipe, CreateNamedPipeW, DisconnectNamedPipe, PIPE_READMODE_BYTE,
        PIPE_TYPE_BYTE, PIPE_UNLIMITED_INSTANCES, PIPE_WAIT,
    };

    let wide_name: Vec<u16> = pipe_name.encode_utf16().chain(std::iter::once(0)).collect();
    let state = Arc::new(DaemonState::new_with_mode(DEFAULT_TILE_SIZE, dry_run));
    state.set_kill_switch_path(kill_switch_path);
    println!("ghost-handsd listening on {pipe_name}");
    let _ = io::stdout().flush();

    while !state.shutdown.load(Ordering::Acquire) {
        let pipe_handle: HANDLE = unsafe {
            CreateNamedPipeW(
                PCWSTR(wide_name.as_ptr()),
                PIPE_ACCESS_DUPLEX,
                PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT,
                PIPE_UNLIMITED_INSTANCES,
                65_536,
                65_536,
                0,
                None,
            )
        };
        if pipe_handle == INVALID_HANDLE_VALUE {
            return Err(io::Error::last_os_error());
        }

        let connected = match unsafe { ConnectNamedPipe(pipe_handle, None) } {
            Ok(()) => true,
            Err(err) => err.code() == ERROR_PIPE_CONNECTED.to_hresult(),
        };
        if !connected {
            unsafe {
                let _ = CloseHandle(pipe_handle);
            }
            continue;
        }

        let client_state = Arc::clone(&state);
        let raw_handle = pipe_handle.0 as usize;
        thread::spawn(move || {
            let handle = HANDLE(raw_handle as *mut core::ffi::c_void);
            let mut pending: Vec<u8> = Vec::with_capacity(4096);
            let mut chunk = [0u8; 4096];

            loop {
                let mut bytes_read: u32 = 0;
                let ok = unsafe { ReadFile(handle, Some(&mut chunk), Some(&mut bytes_read), None) };
                if ok.is_err() || bytes_read == 0 {
                    break;
                }
                pending.extend_from_slice(&chunk[..bytes_read as usize]);

                while let Some(pos) = pending.iter().position(|&b| b == b'\n') {
                    let line_bytes: Vec<u8> = pending.drain(..=pos).collect();
                    let line = String::from_utf8_lossy(&line_bytes);
                    let (reply, should_shutdown) = client_state.handle_command(&line);
                    let out = format!("{reply}\n");
                    let mut written: u32 = 0;
                    if unsafe { WriteFile(handle, Some(out.as_bytes()), Some(&mut written), None) }
                        .is_err()
                    {
                        break;
                    }
                    if should_shutdown {
                        unsafe {
                            let _ = DisconnectNamedPipe(handle);
                            let _ = CloseHandle(handle);
                        }
                        return;
                    }
                }
            }

            unsafe {
                let _ = DisconnectNamedPipe(handle);
                let _ = CloseHandle(handle);
            }
        });
    }

    Ok(())
}
