use crate::SongItem;
use serde::{Deserialize, Serialize};
use std::io::{Read, Write};
use std::path::Path;
use std::process::{Command, Stdio};
use std::sync::{Arc, Mutex};

#[derive(Serialize, Deserialize)]
pub(super) struct SyncPlaylist {
    id: String,
    name: String,
    songs: Vec<SongItem>,
    skipped: usize,
}

#[derive(Deserialize)]
#[serde(untagged)]
enum Reply {
    Success { playlists: Vec<SyncPlaylist> },
    Failure { error: String },
}

// 被替换或取消的请求仍要等待子进程退出。关窗时必须等所有请求完成清理。
#[derive(Default, Clone)]
pub(super) struct SyncState(Arc<Mutex<Requests>>);

#[derive(Default)]
struct Requests {
    current: Option<u64>,
    running: usize,
    closing: bool,
}

impl SyncState {
    fn begin(&self, id: u64) -> Result<(), String> {
        let mut state = self.0.lock().unwrap_or_else(|p| p.into_inner());
        if state.closing {
            return Err("窗口正在关闭".into());
        }
        state.current = Some(id);
        state.running += 1;
        Ok(())
    }

    fn active(&self, id: u64) -> bool {
        self.0.lock().unwrap_or_else(|p| p.into_inner()).current == Some(id)
    }

    fn cancel(&self, id: u64) {
        let mut state = self.0.lock().unwrap_or_else(|p| p.into_inner());
        if state.current == Some(id) {
            state.current = None;
        }
    }

    pub(super) fn defer_close(&self) -> bool {
        let mut state = self.0.lock().unwrap_or_else(|p| p.into_inner());
        state.closing = true;
        state.current = None;
        state.running > 0
    }

    fn finish(&self, id: u64) -> bool {
        let mut state = self.0.lock().unwrap_or_else(|p| p.into_inner());
        if state.current == Some(id) {
            state.current = None;
        }
        state.running -= 1;
        state.closing && state.running == 0
    }
}

#[tauri::command]
pub(super) fn cancel_sync(state: tauri::State<'_, SyncState>, request_id: u64) {
    state.cancel(request_id);
}

#[tauri::command]
pub(super) async fn sync_playlists(
    window: tauri::Window,
    state: tauri::State<'_, SyncState>,
    request_id: u64,
    address: String,
    code: String,
) -> Result<Vec<SyncPlaylist>, String> {
    if address.trim().is_empty() || address.len() > 4096 {
        return Err("请填写有效的同步地址。".into());
    }
    if code.trim().is_empty() || code.len() > 1024 {
        return Err("请填写有效的连接码。".into());
    }
    if request_id == 0 {
        return Err("同步请求无效。".into());
    }
    state.begin(request_id)?;
    let worker = state.inner().clone();
    let result = tauri::async_runtime::spawn_blocking(move || {
        let engine = crate::ensure_engine()?;
        read_playlists(&engine, &address, &code, || worker.active(request_id))
    })
    .await;
    if state.finish(request_id) {
        if let Err(err) = window.close() {
            crate::startup_log(&format!("[警告] 歌单同步收尾后关闭窗口失败: {err}"));
        }
    }
    result.map_err(|_| "同步任务异常退出。".to_string())?
}

fn read_playlists(
    engine: &Path,
    address: &str,
    code: &str,
    mut active: impl FnMut() -> bool,
) -> Result<Vec<SyncPlaylist>, String> {
    if !active() {
        return Err("已取消同步".into());
    }
    let node = engine
        .with_file_name("_internal")
        .join("node")
        .join("node.exe");
    let mut cmd = Command::new(node);
    // 命令行只包含编译进应用的固定脚本。连接参数仅走 stdin，脚本自行限制请求和总时长。
    cmd.args(["--input-type=commonjs", "-e", include_str!("sync.cjs")])
        .env_remove("NODE_OPTIONS")
        .env_remove("NODE_TLS_REJECT_UNAUTHORIZED")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x08000000);
    }
    let mut child = cmd
        .spawn()
        .map_err(|_| "无法启动同步组件，请检查内置引擎。")?;
    let input = serde_json::json!({ "address": address, "code": code });
    if child
        .stdin
        .take()
        .unwrap()
        .write_all(input.to_string().as_bytes())
        .is_err()
    {
        let _ = child.kill();
        let _ = child.wait();
        return Err("无法发送同步请求。".into());
    }
    // 并行排空管道，大歌单写满管道时仍能取消。进程退出后等读取线程收到 EOF。
    let mut stdout = child.stdout.take().unwrap();
    let reader = std::thread::spawn(move || {
        let mut buf = Vec::new();
        stdout.read_to_end(&mut buf).map(|_| buf)
    });
    let started = std::time::Instant::now();
    let status = loop {
        let error = if !active() {
            "已取消同步"
        } else if started.elapsed().as_secs() >= 50 {
            "同步超时，请稍后重试。"
        } else {
            match child.try_wait() {
                Ok(Some(status)) => break status,
                Ok(None) => {
                    std::thread::sleep(std::time::Duration::from_millis(50));
                    continue;
                }
                Err(_) => "读取同步结果失败。",
            }
        };
        let _ = child.kill();
        let _ = child.wait();
        let _ = reader.join();
        return Err(error.into());
    };
    let bytes = reader
        .join()
        .ok()
        .and_then(Result::ok)
        .ok_or("读取同步结果失败。")?;
    if !status.success() {
        return Err("同步组件异常退出，请检查内置引擎。".into());
    }
    match serde_json::from_slice(&bytes) {
        Ok(Reply::Success { playlists }) => Ok(playlists),
        Ok(Reply::Failure { error }) => Err(error),
        Err(_) => Err("同步端返回了无法识别的歌单数据。".into()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cancelled_connection_closes_socket_and_does_not_affect_next_request() {
        let tmp = tempfile::tempdir_in("target").unwrap();
        let engine = crate::ensure_engine_at(&tmp.path().join("engine")).unwrap();
        let server = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        server.set_nonblocking(true).unwrap();
        let address = format!("http://{}", server.local_addr().unwrap());
        let state = SyncState::default();
        state.begin(1).unwrap();
        state.begin(2).unwrap();
        state.cancel(1);
        assert!(!state.finish(1));
        assert!(state.active(2));
        let mut socket = None;
        let result = read_playlists(&engine, &address, "fixture", || {
            if let Ok((stream, _)) = server.accept() {
                socket = Some(stream);
                state.cancel(2);
            }
            state.active(2)
        });
        assert_eq!(result.err().as_deref(), Some("已取消同步"));
        assert!(!state.finish(2));
        assert!(!state.defer_close());
        let mut socket = socket.expect("应已发出连接");
        socket
            .set_read_timeout(Some(std::time::Duration::from_secs(2)))
            .unwrap();
        if let Err(e) = std::io::Read::read_to_end(&mut socket, &mut Vec::new()) {
            assert_eq!(e.kind(), std::io::ErrorKind::ConnectionReset);
        }
    }

    #[test]
    fn close_waits_for_replaced_sync_and_does_not_interrupt_update_save() {
        let state = SyncState::default();
        state.begin(1).unwrap();
        state.cancel(1);
        state.begin(2).unwrap();
        let updates = crate::UpdateDownloads::default();
        let job = updates.begin(1).unwrap();
        job.begin_save().unwrap();
        assert!(crate::defer_main_close(&updates, &state));
        assert!(!job.cancelled());
        assert!(!state.active(2));
        assert!(state.begin(3).is_err());
        assert!(!state.finish(2));
        assert!(updates.finish(job));
        assert!(crate::defer_main_close(&updates, &state));
        assert!(state.finish(1));
        assert!(!crate::defer_main_close(&updates, &state));
    }

    #[test]
    fn bundled_node_rejects_bad_address_without_echoing_user_input() {
        let tmp = tempfile::tempdir_in("target").unwrap();
        let engine = crate::ensure_engine_at(&tmp.path().join("engine")).unwrap();
        let result = read_playlists(&engine, "file:///fixture-address", "fixture-code", || true);
        let error = result.err().expect("非法地址不可用");
        assert!(error.contains("同步地址"), "{error}");
        assert!(!error.contains("fixture"));
    }
}
