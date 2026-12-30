pub mod args_core;
pub mod args_desktop_matrix;
pub mod args_input;
pub mod cmd_capture_operator;
pub mod cmd_desktop_matrix;
pub mod cmd_input;
pub mod cmd_probe;
pub mod cmd_status;
pub mod dispatch;
pub mod help;
pub mod input_codec;
pub mod kill_switch;
pub mod semantic;
pub mod types;

#[cfg(all(windows, feature = "windows_live"))]
pub mod win_live_capture;
#[cfg(all(windows, feature = "windows_live"))]
pub mod win_live_desktop_matrix;
#[cfg(all(windows, feature = "windows_live"))]
pub mod win_live_input;
#[cfg(all(windows, feature = "windows_live"))]
pub mod win_live_operator;
#[cfg(all(windows, feature = "windows_live"))]
pub mod win_live_window;

#[cfg(test)]
mod tests_core;
#[cfg(test)]
mod tests_desktop_input;
