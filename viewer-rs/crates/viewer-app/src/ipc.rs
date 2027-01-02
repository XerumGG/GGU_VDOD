use std::path::{Path, PathBuf};
use std::sync::mpsc;
use std::thread;

use serde::{Deserialize, Serialize};

use crate::cli::CliArgs;

/// Inbound / outbound JSON line message over Windows Named Pipes.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct IpcMessage {
    pub op: String,
    #[serde(default)]
    pub paths: Vec<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub theme_json: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub locale: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub magick_path: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mpv_path: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ffmpeg_path: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mutool_path: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub pdfium_path: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub assimp_path: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub blender_path: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub sevenz_path: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ameba_ipc: Option<String>,
}

impl IpcMessage {
    pub fn open_files_from_cli(cli: &CliArgs) -> Self {
        Self {
            op: "open_files".to_string(),
            paths: cli
                .paths
                .iter()
                .map(|p| p.to_string_lossy().into_owned())
                .collect(),
            theme_json: cli
                .theme_json
                .as_ref()
                .map(|p| p.to_string_lossy().into_owned()),
            locale: cli.locale.clone(),
            magick_path: cli
                .magick_path
                .as_ref()
                .map(|p| p.to_string_lossy().into_owned()),
            mpv_path: cli
                .mpv_path
                .as_ref()
                .map(|p| p.to_string_lossy().into_owned()),
            ffmpeg_path: cli
                .ffmpeg_path
                .as_ref()
                .map(|p| p.to_string_lossy().into_owned()),
            mutool_path: cli
                .mutool_path
                .as_ref()
                .map(|p| p.to_string_lossy().into_owned()),
            pdfium_path: cli
                .pdfium_path
                .as_ref()
                .map(|p| p.to_string_lossy().into_owned()),
            assimp_path: cli
                .assimp_path
                .as_ref()
                .map(|p| p.to_string_lossy().into_owned()),
            blender_path: cli
                .blender_path
                .as_ref()
                .map(|p| p.to_string_lossy().into_owned()),
            sevenz_path: cli
                .sevenz_path
                .as_ref()
                .map(|p| p.to_string_lossy().into_owned()),
            ameba_ipc: cli.ameba_ipc.clone(),
        }
    }

    pub fn open_in_converter(path: &Path) -> Self {
        Self {
            op: "open_in_converter".to_string(),
            paths: vec![path.to_string_lossy().into_owned()],
            theme_json: None,
            locale: None,
            magick_path: None,
            mpv_path: None,
            ffmpeg_path: None,
            mutool_path: None,
            pdfium_path: None,
            assimp_path: None,
            blender_path: None,
            sevenz_path: None,
            ameba_ipc: None,
        }
    }

    /// Serialize to UTF-8 JSON line terminated by `\n`.
    pub fn to_json_line(&self) -> Result<String, serde_json::Error> {
        let mut s = serde_json::to_string(self)?;
        s.push('\n');
        Ok(s)
    }

    /// Parse a UTF-8 JSON line.
    pub fn from_json_line(line: &str) -> Result<Self, serde_json::Error> {
        serde_json::from_str(line.trim())
    }
}

/// Sanitize an OS username into lowercase `[a-z0-9_]` (non-alnum replaced by `_`, fallback `"default"`).
pub fn sanitize_username(raw: &str) -> String {
    let sanitized: String = raw
        .to_ascii_lowercase()
        .chars()
        .map(|c| {
            if c.is_ascii_lowercase() || c.is_ascii_digit() || c == '_' {
                c
            } else {
                '_'
            }
        })
        .collect();
    if sanitized.is_empty() {
        "default".to_string()
    } else {
        sanitized
    }
}

/// Build the per-user Windows Named Pipe path: `\\.\pipe\ameba_ggu_viewer_<sanitized_username>`.
pub fn pipe_name_for_user(username: &str) -> String {
    format!(r"\\.\pipe\ameba_ggu_viewer_{}", sanitize_username(username))
}

/// Resolve the current user's named pipe path from environment (`USERNAME` / `USER`).
pub fn current_user_pipe_name() -> String {
    let user = std::env::var("USERNAME")
        .or_else(|_| std::env::var("USER"))
        .unwrap_or_default();
    pipe_name_for_user(&user)
}

/// Attempt to forward `msg` to an already-running instance on `pipe_name`.
/// Returns `true` if an existing instance accepted the message.
pub fn try_forward_to_existing(pipe_name: &str, msg: &IpcMessage) -> bool {
    let Ok(payload) = msg.to_json_line() else {
        return false;
    };
    send_to_pipe(pipe_name, payload.as_bytes()).is_ok()
}

/// Send `"open_in_converter"` asynchronously on a detached thread so the UI never blocks.
pub fn send_open_in_converter_async(ameba_pipe: String, active_path: PathBuf) {
    thread::spawn(move || {
        let msg = IpcMessage::open_in_converter(&active_path);
        if let Ok(line) = msg.to_json_line() {
            let _ = send_to_pipe(&ameba_pipe, line.as_bytes());
        }
    });
}

/// Spawn the background single-instance named pipe listener thread and return the receiving channel.
pub fn start_pipe_server(pipe_name: String) -> mpsc::Receiver<IpcMessage> {
    let (tx, rx) = mpsc::channel();
    thread::spawn(move || {
        run_pipe_server_loop(&pipe_name, tx);
    });
    rx
}

#[cfg(windows)]
fn to_wide_null(s: &str) -> Vec<u16> {
    use std::os::windows::ffi::OsStrExt;
    std::ffi::OsStr::new(s)
        .encode_wide()
        .chain(std::iter::once(0))
        .collect()
}

#[cfg(windows)]
fn send_to_pipe(pipe_name: &str, payload: &[u8]) -> std::io::Result<()> {
    use std::ptr;
    use windows_sys::Win32::Foundation::{CloseHandle, INVALID_HANDLE_VALUE};
    use windows_sys::Win32::Storage::FileSystem::{
        CreateFileW, FlushFileBuffers, WriteFile, FILE_ATTRIBUTE_NORMAL, FILE_GENERIC_WRITE,
        OPEN_EXISTING,
    };
    use windows_sys::Win32::System::Pipes::WaitNamedPipeW;

    let wide = to_wide_null(pipe_name);
    // Quick non-blocking wait (250 ms) for an existing pipe server
    let _ = unsafe { WaitNamedPipeW(wide.as_ptr(), 250) };

    let handle = unsafe {
        CreateFileW(
            wide.as_ptr(),
            FILE_GENERIC_WRITE,
            0,
            ptr::null(),
            OPEN_EXISTING,
            FILE_ATTRIBUTE_NORMAL,
            ptr::null_mut(),
        )
    };
    if handle == INVALID_HANDLE_VALUE || handle.is_null() {
        return Err(std::io::Error::last_os_error());
    }

    let mut written: u32 = 0;
    let ok = unsafe {
        WriteFile(
            handle,
            payload.as_ptr(),
            payload.len() as u32,
            &mut written,
            ptr::null_mut(),
        )
    };
    unsafe {
        let _ = FlushFileBuffers(handle);
        let _ = CloseHandle(handle);
    }

    if ok == 0 {
        Err(std::io::Error::last_os_error())
    } else {
        Ok(())
    }
}

#[cfg(windows)]
fn run_pipe_server_loop(pipe_name: &str, tx: mpsc::Sender<IpcMessage>) {
    use std::ptr;
    use windows_sys::Win32::Foundation::{
        CloseHandle, GetLastError, ERROR_PIPE_CONNECTED, INVALID_HANDLE_VALUE,
    };
    use windows_sys::Win32::Storage::FileSystem::{ReadFile, PIPE_ACCESS_INBOUND};
    use windows_sys::Win32::System::Pipes::{
        ConnectNamedPipe, CreateNamedPipeW, DisconnectNamedPipe, PIPE_READMODE_BYTE,
        PIPE_TYPE_BYTE, PIPE_UNLIMITED_INSTANCES, PIPE_WAIT,
    };

    let wide = to_wide_null(pipe_name);

    loop {
        let handle = unsafe {
            CreateNamedPipeW(
                wide.as_ptr(),
                PIPE_ACCESS_INBOUND,
                PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT,
                PIPE_UNLIMITED_INSTANCES,
                16 * 1024,
                64 * 1024,
                0,
                ptr::null(),
            )
        };
        if handle == INVALID_HANDLE_VALUE || handle.is_null() {
            thread::sleep(std::time::Duration::from_millis(250));
            continue;
        }

        let connected = unsafe { ConnectNamedPipe(handle, ptr::null_mut()) } != 0
            || unsafe { GetLastError() } == ERROR_PIPE_CONNECTED;

        if connected {
            let mut acc = Vec::new();
            let mut buf = [0u8; 4096];
            loop {
                let mut read_bytes: u32 = 0;
                let ok = unsafe {
                    ReadFile(
                        handle,
                        buf.as_mut_ptr(),
                        buf.len() as u32,
                        &mut read_bytes,
                        ptr::null_mut(),
                    )
                };
                if ok == 0 || read_bytes == 0 {
                    break;
                }
                acc.extend_from_slice(&buf[..read_bytes as usize]);
                if acc.len() > 8 * 1024 * 1024 {
                    break;
                }
            }

            if let Ok(text) = std::str::from_utf8(&acc) {
                for line in text.lines() {
                    let trimmed = line.trim();
                    if trimmed.is_empty() {
                        continue;
                    }
                    if let Ok(msg) = IpcMessage::from_json_line(trimmed) {
                        if tx.send(msg).is_err() {
                            unsafe {
                                let _ = DisconnectNamedPipe(handle);
                                let _ = CloseHandle(handle);
                            }
                            return;
                        }
                    }
                }
            }
        }

        unsafe {
            let _ = DisconnectNamedPipe(handle);
            let _ = CloseHandle(handle);
        }
    }
}

#[cfg(not(windows))]
fn send_to_pipe(_pipe_name: &str, _payload: &[u8]) -> std::io::Result<()> {
    Err(std::io::Error::new(
        std::io::ErrorKind::Unsupported,
        "named pipes are only supported on Windows",
    ))
}

#[cfg(not(windows))]
fn run_pipe_server_loop(_pipe_name: &str, _tx: mpsc::Sender<IpcMessage>) {}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sanitizes_usernames_and_builds_pipe_name() {
        assert_eq!(sanitize_username("Alice.Smith-01"), "alice_smith_01");
        assert_eq!(sanitize_username("USER NAME!"), "user_name_");
        assert_eq!(sanitize_username(""), "default");
        assert_eq!(
            pipe_name_for_user("John Doe"),
            r"\\.\pipe\ameba_ggu_viewer_john_doe"
        );
    }

    #[test]
    fn serializes_and_deserializes_ipc_payloads() {
        let cli = CliArgs {
            theme_json: Some(PathBuf::from("C:\\theme.json")),
            locale: Some("ar".to_string()),
            magick_path: Some(PathBuf::from("C:\\magick.exe")),
            mpv_path: Some(PathBuf::from("C:\\libmpv-2.dll")),
            ffmpeg_path: Some(PathBuf::from("C:\\ffmpeg.exe")),
            mutool_path: Some(PathBuf::from("C:\\mutool.exe")),
            pdfium_path: Some(PathBuf::from("C:\\pdfium.dll")),
            assimp_path: Some(PathBuf::from("C:\\assimp.dll")),
            blender_path: Some(PathBuf::from("C:\\blender.exe")),
            sevenz_path: Some(PathBuf::from("C:\\7z.exe")),
            ameba_ipc: Some(r"\\.\pipe\ameba_main".to_string()),
            paths: vec![PathBuf::from("a.png"), PathBuf::from("b.exr")],
        };
        let msg = IpcMessage::open_files_from_cli(&cli);
        let line = msg.to_json_line().expect("serialize");
        assert!(line.ends_with('\n'));
        let parsed = IpcMessage::from_json_line(&line).expect("deserialize");
        assert_eq!(parsed, msg);
        assert_eq!(parsed.op, "open_files");

        let conv = IpcMessage::open_in_converter(Path::new("C:\\test.webp"));
        let conv_line = conv.to_json_line().expect("serialize converter");
        let parsed_conv = IpcMessage::from_json_line(&conv_line).expect("deserialize converter");
        assert_eq!(parsed_conv.op, "open_in_converter");
        assert_eq!(parsed_conv.paths, vec!["C:\\test.webp".to_string()]);
    }

    #[cfg(windows)]
    #[test]
    fn windows_named_pipe_roundtrip_delivers_json_line() {
        let unique = format!(
            r"\\.\pipe\ameba_ggu_viewer_test_{}_{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_nanos())
                .unwrap_or(0)
        );
        let rx = start_pipe_server(unique.clone());
        // Give the server thread a brief moment to create the pipe instance
        std::thread::sleep(std::time::Duration::from_millis(60));

        let outgoing = IpcMessage {
            op: "open_files".to_string(),
            paths: vec!["C:\\samples\\frame01.png".to_string()],
            theme_json: Some("C:\\samples\\theme.json".to_string()),
            locale: Some("ar".to_string()),
            magick_path: None,
            mpv_path: Some("C:\\samples\\libmpv-2.dll".to_string()),
            ffmpeg_path: Some("C:\\samples\\ffmpeg.exe".to_string()),
            mutool_path: Some("C:\\samples\\mutool.exe".to_string()),
            pdfium_path: Some("C:\\samples\\pdfium.dll".to_string()),
            assimp_path: Some("C:\\samples\\assimp.dll".to_string()),
            blender_path: Some("C:\\samples\\blender.exe".to_string()),
            sevenz_path: Some("C:\\samples\\7z.exe".to_string()),
            ameba_ipc: Some(r"\\.\pipe\ameba_parent".to_string()),
        };

        assert!(try_forward_to_existing(&unique, &outgoing));
        let received = rx
            .recv_timeout(std::time::Duration::from_secs(2))
            .expect("pipe server should receive forwarded IPC message");
        assert_eq!(received, outgoing);
    }

    #[test]
    fn cli_and_ipc_parse_pdfium_path() {
        let cli = CliArgs::parse_from([
            "--pdfium-path",
            "C:\\deps\\pdfium\\bin\\pdfium.dll",
            "book.pdf",
        ]);
        assert_eq!(
            cli.pdfium_path,
            Some(PathBuf::from("C:\\deps\\pdfium\\bin\\pdfium.dll"))
        );
        let msg = IpcMessage::open_files_from_cli(&cli);
        assert_eq!(
            msg.pdfium_path.as_deref(),
            Some("C:\\deps\\pdfium\\bin\\pdfium.dll")
        );
        let line = msg.to_json_line().expect("serialize");
        let parsed = IpcMessage::from_json_line(&line).expect("deserialize");
        assert_eq!(parsed.pdfium_path, msg.pdfium_path);

        let cli_eq = CliArgs::parse_from(["--pdfium-path=D:\\pdfium.dll"]);
        assert_eq!(cli_eq.pdfium_path, Some(PathBuf::from("D:\\pdfium.dll")));
    }

    #[test]
    fn cli_and_ipc_parse_sevenz_path_and_legacy_payload() {
        let cli = CliArgs::parse_from([
            "--sevenz-path",
            "C:\\Program Files\\7-Zip\\7z.exe",
            "bundle.7z",
        ]);
        assert_eq!(
            cli.sevenz_path,
            Some(PathBuf::from("C:\\Program Files\\7-Zip\\7z.exe"))
        );
        let msg = IpcMessage::open_files_from_cli(&cli);
        assert_eq!(
            msg.sevenz_path.as_deref(),
            Some("C:\\Program Files\\7-Zip\\7z.exe")
        );
        let line = msg.to_json_line().expect("serialize");
        let parsed = IpcMessage::from_json_line(&line).expect("deserialize");
        assert_eq!(parsed.sevenz_path, msg.sevenz_path);

        let cli_eq = CliArgs::parse_from(["--sevenz-path=D:\\tools\\7z.exe"]);
        assert_eq!(cli_eq.sevenz_path, Some(PathBuf::from("D:\\tools\\7z.exe")));

        // Legacy IPC payload without sevenz_path must still deserialize cleanly.
        let legacy = r#"{"op":"open_files","paths":["C:\\old.zip"]}"#;
        let parsed_legacy = IpcMessage::from_json_line(legacy).expect("legacy deserialize");
        assert_eq!(parsed_legacy.sevenz_path, None);
        assert_eq!(parsed_legacy.paths, vec!["C:\\old.zip".to_string()]);
    }
}
