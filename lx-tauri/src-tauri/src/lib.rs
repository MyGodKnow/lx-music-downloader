mod source_disable;
mod sync;

use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::io::{BufReader, Read};
use std::process::{Child, Command, Stdio};
use std::sync::{Arc, Mutex};
use tauri::{AppHandle, Emitter, Manager, State};

// ============ 启动诊断（WebView2 初始化失败时的唯一现场） ============
//
// 为什么需要：GUI 是 WebView2 撑起来的，一旦它初始化失败，窗口会在几百毫秒内
// 被销毁，用户看到的就是「双击 → 闪屏 → 没了」。此时既没有控制台（windows_subsystem
// = "windows"），也没有任何日志，`expect()` 的 panic 文本也无人可见。
//
// 因此把「WebView2 运行时版本 / 每次尝试的参数 / 最终错误码」全部落盘到
// %LOCALAPPDATA%\落雪下载\startup.log，并在彻底失败时弹一个系统 MessageBox。
// 这是唯一能让「闪退」变成「可诊断、可自助修复」的办法。

#[cfg(windows)]
#[repr(C)]
struct WinSystemTime {
    year: u16,
    month: u16,
    day_of_week: u16,
    day: u16,
    hour: u16,
    minute: u16,
    second: u16,
    milliseconds: u16,
}

#[cfg(windows)]
fn now_string() -> String {
    extern "system" {
        fn GetLocalTime(lp_system_time: *mut WinSystemTime);
    }
    let mut t = WinSystemTime {
        year: 0, month: 0, day_of_week: 0, day: 0,
        hour: 0, minute: 0, second: 0, milliseconds: 0,
    };
    unsafe { GetLocalTime(&mut t) };
    format!(
        "{:04}-{:02}-{:02} {:02}:{:02}:{:02}.{:03}",
        t.year, t.month, t.day, t.hour, t.minute, t.second, t.milliseconds
    )
}

#[cfg(not(windows))]
fn now_string() -> String {
    match std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH) {
        Ok(d) => format!("unix:{}.{:03}", d.as_secs(), d.subsec_millis()),
        Err(_) => "unknown".to_string(),
    }
}

/// 启动日志文件路径（位于可写的数据根目录）。
fn startup_log_path() -> Option<std::path::PathBuf> {
    Some(data_root().join("startup.log"))
}

/// 数据根目录：**实测可写**之后才采用。
///
/// 为什么不能硬编码 `%LOCALAPPDATA%\落雪下载`：这条路径在真实机器上经常写不进去——
/// 受限/漫游账户、组策略把 AppData 重定向、安全软件拦截未签名程序写入、
/// 上一次崩溃留下属主异常的目录……一旦写不进去，后果是连锁的：
/// 启动日志写不出（闪退无从排查）、WebView2 的 profile 建不出来
/// （CreateCoreWebView2Controller 失败 → 窗口被销毁 → 用户看到「闪退」）。
///
/// 因此这里按顺序探测候选目录，用「真的创建一个探针文件」来判定，而不是
/// 只看目录是否存在或者 try 一下 metadata。首个通过者被缓存，全进程一致。
fn data_root() -> std::path::PathBuf {
    use std::sync::OnceLock;
    static ROOT: OnceLock<std::path::PathBuf> = OnceLock::new();
    ROOT.get_or_init(|| {
        let candidates = data_root_candidates();
        for dir in &candidates {
            if dir_is_writable(dir) {
                return dir.clone();
            }
        }
        // 全都不行：仍然返回首选路径，让上层按「失败」处理（而不是 panic）
        candidates.into_iter().next().unwrap_or_else(|| std::path::PathBuf::from("."))
    })
    .clone()
}

/// 数据根目录的候选列表（按优先级）。抽出来是为了让「孤儿引擎清理」知道
/// 上一次可能落在哪些位置——data_root() 只会选中第一个可写的，其余位置的
/// 旧引擎副本（约 100MB）不会自己消失。
fn data_root_candidates() -> Vec<std::path::PathBuf> {
    let mut candidates: Vec<std::path::PathBuf> = Vec::new();
    if let Some(local) = std::env::var_os("LOCALAPPDATA") {
        candidates.push(std::path::PathBuf::from(local).join("落雪下载"));
    }
    // EXE 同级：适合便携版/绿色版，也是 AppData 被锁死时的第一备选
    if let Ok(exe) = std::env::current_exe() {
        if let Some(dir) = exe.parent() {
            candidates.push(dir.join("落雪下载数据"));
        }
    }
    if let Some(tmp) = std::env::var_os("TEMP") {
        candidates.push(std::path::PathBuf::from(tmp).join("lx-downloader"));
    }
    if let Ok(cwd) = std::env::current_dir() {
        candidates.push(cwd.join("lx-downloader-data"));
    }
    // 模拟包的解压和孤儿引擎清理都只访问独立子目录。
    if cfg!(feature = "update-preview") {
        for dir in &mut candidates {
            dir.push("update-preview");
        }
    }
    candidates
}

/// 目录是否**真的**可写：建目录 + 写一个探针文件 + 立刻删掉。
fn dir_is_writable(dir: &std::path::Path) -> bool {
    if std::fs::create_dir_all(dir).is_err() {
        return false;
    }
    // 使用独占创建的文件，避免覆盖用户同名文件或清理其他线程的探针。
    use std::io::Write;
    tempfile::tempfile_in(dir)
        .and_then(|mut file| file.write_all(b"probe"))
        .is_ok()
}

/// 追加一行启动日志。**任何失败都静默忽略**——诊断本身绝不能成为新的崩溃源。
fn startup_log(msg: &str) {
    let Some(path) = startup_log_path() else { return };
    if let Some(dir) = path.parent() {
        let _ = std::fs::create_dir_all(dir);
    }
    // 超过 256KB 就轮转一次，避免长年累月无限增长
    if let Ok(meta) = std::fs::metadata(&path) {
        if meta.len() > 256 * 1024 {
            let _ = std::fs::rename(&path, path.with_extension("log.old"));
        }
    }
    let line = format!("[{}] {}\n", now_string(), msg);
    let _ = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(&path)
        .and_then(|mut f| std::io::Write::write_all(&mut f, line.as_bytes()));
}

/// 读取本机 WebView2 运行时的目录与版本（仅用于诊断日志，失败返回 "unknown"）。
fn webview2_runtime_info() -> String {
    let mut roots: Vec<std::path::PathBuf> = Vec::new();
    for var in ["ProgramFiles(x86)", "ProgramFiles"] {
        if let Some(p) = std::env::var_os(var) {
            roots.push(std::path::PathBuf::from(p).join("Microsoft").join("EdgeWebView").join("Application"));
        }
    }
    for root in roots {
        let Ok(entries) = std::fs::read_dir(&root) else { continue };
        let mut best: Option<(String, std::path::PathBuf)> = None;
        for e in entries.flatten() {
            let name = e.file_name().to_string_lossy().to_string();
            if !name.chars().next().is_some_and(|c| c.is_ascii_digit()) {
                continue;
            }
            if !e.path().join("msedgewebview2.exe").is_file() {
                continue;
            }
            if best.as_ref().is_none_or(|(b, _)| name > *b) {
                best = Some((name.clone(), e.path()));
            }
        }
        if let Some((ver, path)) = best {
            return format!("{ver} ({})", path.display());
        }
    }
    "unknown".to_string()
}

/// 弹一个系统错误框。
///
/// 不走 Tauri 的 dialog 插件：WebView2 起不来时 Tauri 的窗口体系本身就是坏的，
/// 只有 Win32 的 MessageBoxW 还能用。
#[cfg(windows)]
fn show_fatal_dialog(title: &str, message: &str) {
    use std::os::windows::ffi::OsStrExt;
    extern "system" {
        fn MessageBoxW(
            hwnd: *mut core::ffi::c_void,
            text: *const u16,
            caption: *const u16,
            utype: u32,
        ) -> i32;
    }
    let wide = |s: &str| -> Vec<u16> {
        std::ffi::OsStr::new(s).encode_wide().chain(std::iter::once(0)).collect()
    };
    let t = wide(message);
    let c = wide(title);
    unsafe {
        MessageBoxW(std::ptr::null_mut(), t.as_ptr(), c.as_ptr(), 0x10 /* MB_ICONERROR */);
    }
}

#[cfg(not(windows))]
fn show_fatal_dialog(_title: &str, _message: &str) {}

/// 同一窗口只允许一个任务。停止线程始终引用原任务，不能操作后续任务的进程。
#[derive(Default)]
struct TaskState(Mutex<Option<Arc<EngineTask>>>);

struct EngineTask {
    directory: tempfile::TempDir,
    phase: Mutex<TaskPhase>,
}

enum TaskPhase {
    Starting,
    Cancelled,
    Running { child: Child, stopping: bool },
    Terminating,
    Finished { success: bool },
}

/// 从准备参数到进程登记期间持有，所有启动失败路径都会释放任务槽。
struct TaskStart(Arc<EngineTask>);

impl Drop for TaskStart {
    fn drop(&mut self) {
        let mut phase = self.0.phase.lock().unwrap_or_else(|p| p.into_inner());
        if matches!(*phase, TaskPhase::Starting | TaskPhase::Cancelled) {
            *phase = TaskPhase::Finished { success: false };
        }
    }
}

/// 引擎报告的「文件实际保存到哪」。
///
/// 为什么要有这个结构：引擎在用户设的目录写不进去时会自动换一个可写目录，
/// 过去这件事只出现在日志流里（几千行里的一行），用户下完 2600 首歌才发现
/// 文件不在自己指定的位置。引擎现在额外打印一行 ##LOCATION## {json}，
/// 这里解析成结构体后由界面显示成常驻横幅。
///
/// 字段名与引擎 side 的 JSON 一一对应（inTemp 是驼峰，见 rename）。
#[derive(Serialize, Deserialize, Clone, Debug, PartialEq)]
struct DownloadLocation {
    requested: String,
    actual: String,
    #[serde(default)]
    reason: String,
    #[serde(default)]
    fallback: bool,
    #[serde(default, rename = "inTemp")]
    in_temp: bool,
}

impl DownloadLocation {
    /// 实际落点是否与用户设置的目录不同。
    ///
    /// 不能只看 fallback：引擎可能因为规范化（尾斜杠、大小写、软链）而报出
    /// 字符串略有差异的同一目录，那种情况不该弹告警。只有真的换了目录才算。
    fn is_diverted(&self) -> bool {
        self.fallback || !same_dir(&self.requested, &self.actual)
    }
}

/// 宽松比较两个目录字符串是否指向同一位置（Windows 大小写不敏感）。
fn same_dir(a: &str, b: &str) -> bool {
    let norm = |s: &str| {
        s.trim()
            .trim_end_matches(['\\', '/'])
            .replace('/', "\\")
            .to_lowercase()
    };
    norm(a) == norm(b)
}

/// 最近一次引擎报告的落点。放全局状态里，页面重新挂载后可再取一次。
#[derive(Default)]
struct LocationState(Mutex<Option<DownloadLocation>>);

// 退出应用时只回收仍在运行的引擎，随后由 TempDir 清理该任务的文件。
impl Drop for EngineTask {
    fn drop(&mut self) {
        if let TaskPhase::Running { child, .. } =
            self.phase.get_mut().unwrap_or_else(|p| p.into_inner())
        {
            if !matches!(child.try_wait(), Ok(Some(_))) {
                kill_process_tree(child);
            }
        }
    }
}

#[derive(Serialize, Clone)]
struct TaskEvent {
    kind: String, // "info" | "ok" | "error" | "done"
    data: String,
}

/// Python 下载器脚本路径（自动探测，兼容 dev / 打包 / 不同运行目录）。
fn default_script() -> String {
    const NAME: &str = "lx_music_downloader.py";
    let mut candidates: Vec<String> = Vec::new();
    // 从当前目录与 EXE 所在目录逐级向上，在每级找 <级>/lx-downloader/lx_music_downloader.py
    let mut roots: Vec<std::path::PathBuf> = Vec::new();
    if let Ok(cwd) = std::env::current_dir() {
        roots.push(cwd);
    }
    if let Ok(exe) = std::env::current_exe() {
        if let Some(dir) = exe.parent() {
            roots.push(dir.to_path_buf());
        }
    }
    for root in roots {
        let mut cur = Some(root.as_path());
        while let Some(dir) = cur {
            candidates.push(dir.join("lx-downloader").join(NAME).to_string_lossy().to_string());
            candidates.push(dir.join(NAME).to_string_lossy().to_string());
            cur = dir.parent();
        }
    }

    for c in candidates {
        if std::path::Path::new(&c).exists() {
            return c;
        }
    }
    NAME.to_string()
}

// ============ 内置下载引擎（单文件 EXE 自包含） ============
// 引擎 = PyInstaller 冻结的 lx_music_downloader（内含 Python 运行时、Node、
// 音源脚本、ffmpeg），整体打成 zip 在编译期嵌进本 EXE；首次运行释放到
// %LOCALAPPDATA%\落雪下载\engine\，之后直接执行，无需安装 Python/Node。
// 摘要计算与解压共用同一份静态数据，避免编译器把整个压缩包复制进多个代码单元。
static ENGINE_ZIP: &[u8] = include_bytes!("../engine/engine.zip");

/// 引擎释放目录（稳定位置，只在版本变化时重新释放，避免每次启动解压）。
/// 跟随 `data_root()`，这样 AppData 不可写时会自动落到可写位置，
/// 而不是卡在「解压失败 → 引擎起不来 → 整个程序无用」。
fn engine_home() -> Option<std::path::PathBuf> {
    Some(data_root().join("engine"))
}

/// 内嵌 ZIP 随程序一起编译，在进程内只需计算一次内容摘要。
/// 每次检查仍读取磁盘上的版本标记，以便发现引擎被删除或替换。
fn engine_version() -> &'static str {
    use sha2::{Digest, Sha256};
    static VERSION: std::sync::OnceLock<String> = std::sync::OnceLock::new();
    VERSION.get_or_init(|| format!("{:x}", Sha256::digest(ENGINE_ZIP)))
}

/// 串行化引擎释放/升级。
///
/// 必须加锁：`resolve_engine` 会被**每个** Tauri 命令调用
/// （list_playlists、read_settings、spawn_task…），而界面启动时会并发触发
/// 多个命令。两个 ensure_engine 同时升级会争用暂存和备份路径，
/// 可能互相删掉对方正在解压的文件，甚至挪走刚启用的引擎。
/// 用一把进程级锁把它们排成一条队；拿到锁后先复查一遍 fresh，避免重复解压。
static ENGINE_LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());

/// 引擎目录是否已经是最新版本（只读文件判断，**不解压**）。
/// 抽出来是给诊断信息用的：诊断不能顺手触发一次 43MB 解压。
fn engine_is_fresh(dir: &std::path::Path) -> bool {
    let exe = dir.join("lx_music_downloader.exe");
    let marker = dir.join(".engine_hash");
    exe.is_file()
        && std::fs::read_to_string(&marker)
            .map(|v| v.trim() == engine_version())
            .unwrap_or(false)
}

/// 引擎释放进度（首次启动解压 43MB → 103MB，需要十几秒）。
///
/// 为什么需要它：解压发生在后台线程，界面此时只有一个空列表——用户以为程序卡死了。
/// 用「条目总数 / 已完成条目」而不是字节数：zip 条目数在打开压缩包时就已知，
/// 进度条不会因为单个大文件而长时间停在 7%。
#[derive(Default)]
struct EngineProgress {
    /// 是否正在释放
    active: bool,
    /// 已处理条目数
    done: usize,
    /// 总条目数（0 表示尚未开始）
    total: usize,
}

static ENGINE_PROGRESS: std::sync::Mutex<EngineProgress> = std::sync::Mutex::new(EngineProgress {
    active: false,
    done: 0,
    total: 0,
});

/// 进度守卫：只要离开作用域就把进度复位。
///
/// 为什么不用手动复位：ensure_engine 有多个失败出口（写版本标记失败、
/// 两次 rename 失败…），逐个补 set_engine_progress(false, 0, 0) 很容易漏，
/// 漏掉的后果是前端进度条永远停在 100%。用 Drop 保证「任何路径退出」都复位。
struct EngineProgressGuard;

impl Drop for EngineProgressGuard {
    fn drop(&mut self) {
        set_engine_progress(false, 0, 0);
    }
}

/// 更新进度；锁中毒也照常覆盖（进度只是展示用的，绝不能因此 panic）。
fn set_engine_progress(active: bool, done: usize, total: usize) {
    let mut g = ENGINE_PROGRESS.lock().unwrap_or_else(|e| e.into_inner());
    g.active = active;
    g.done = done;
    g.total = total;
}

/// 引擎释放进度（供前端轮询）。
#[derive(Serialize, Clone)]
struct EngineProgressInfo {
    /// 正在解压中
    active: bool,
    done: usize,
    total: usize,
}

#[tauri::command]
fn engine_progress() -> EngineProgressInfo {
    let g = ENGINE_PROGRESS.lock().unwrap_or_else(|e| e.into_inner());
    EngineProgressInfo {
        active: g.active,
        done: g.done,
        total: g.total,
    }
}

/// 确保内置引擎已释放到本地；版本变化（内容哈希不同）时重新释放。
/// 升级只交换内置引擎文件。引擎目录下可能有回退保存的下载成果，必须留在原位。
///
/// 解压过程会更新 ENGINE_PROGRESS：43MB → 103MB 的解压要十几秒，
/// 期间界面必须能说明「在干什么」，否则用户看到的就是一个假死窗口。
fn ensure_engine() -> Result<std::path::PathBuf, String> {
    let dir = engine_home().ok_or_else(|| "无法定位 LOCALAPPDATA".to_string())?;
    ensure_engine_at(&dir)
}

fn ensure_engine_at(dir: &std::path::Path) -> Result<std::path::PathBuf, String> {
    let _guard = ENGINE_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    let exe = dir.join("lx_music_downloader.exe");
    if engine_is_fresh(dir) {
        return Ok(exe);
    }

    // 旧版可能在暂存或备份目录里留下用户文件，只清理引擎自己的条目。
    let staging = dir.with_extension("staging");
    let backup = dir.with_extension("old");
    prepare_engine_workspace(&staging)?;
    let cursor = std::io::Cursor::new(ENGINE_ZIP);
    let mut archive = zip::ZipArchive::new(cursor).map_err(|e| format!("内置引擎包损坏: {e}"))?;
    let total = archive.len();
    // 从这一刻起，无论成功还是任何失败出口，离开作用域都会复位进度
    let _progress_guard = EngineProgressGuard;
    set_engine_progress(true, 0, total);
    // 手工逐条目解压（而不是 archive.extract()）：只有这样才能报告进度。
    // 解压失败时也要把进度复位，否则界面会永远停在「正在释放」。
    let extract_result = (|| -> Result<(), String> {
        for i in 0..total {
            let mut entry = archive
                .by_index(i)
                .map_err(|e| format!("释放内置引擎失败（条目 {i}）: {e}"))?;
            let Some(path) = entry.enclosed_name() else {
                // 带 .. 的恶意/损坏条目：直接跳过，绝不写到目标目录之外
                continue;
            };
            let out_path = staging.join(path);
            if entry.is_dir() {
                std::fs::create_dir_all(&out_path)
                    .map_err(|e| format!("创建引擎子目录失败: {e}"))?;
            } else {
                if let Some(parent) = out_path.parent() {
                    std::fs::create_dir_all(parent)
                        .map_err(|e| format!("创建引擎子目录失败: {e}"))?;
                }
                let mut out = std::fs::File::create(&out_path)
                    .map_err(|e| format!("写入引擎文件失败: {e}"))?;
                std::io::copy(&mut entry, &mut out).map_err(|e| format!("释放内置引擎失败: {e}"))?;
            }
            set_engine_progress(true, i + 1, total);
        }
        Ok(())
    })();
    extract_result?;
    std::fs::write(staging.join(".engine_hash"), engine_version())
        .map_err(|e| format!("写入引擎版本标记失败: {e}"))?;

    activate_engine(dir, &staging, &backup)
}

// PyInstaller 单目录包只占用这两个路径，版本标记最后写入正式目录。
const ENGINE_FILES: [&str; 3] = ["_internal", "lx_music_downloader.exe", ".engine_hash"];

/// 只清理引擎条目。禁止递归删除整棵目录，其中可能还存着下载文件。
fn clear_engine_files(dir: &std::path::Path) -> std::io::Result<()> {
    // 最后移除版本标记。清理被占用的孤儿副本失败时，下次启动仍能识别它。
    for name in ENGINE_FILES {
        let path = dir.join(name);
        let result = if name == "_internal" {
            std::fs::remove_dir_all(path)
        } else {
            std::fs::remove_file(path)
        };
        if let Err(e) = result {
            if e.kind() != std::io::ErrorKind::NotFound {
                return Err(e);
            }
        }
    }
    Ok(())
}

fn prepare_engine_workspace(dir: &std::path::Path) -> Result<(), String> {
    std::fs::create_dir_all(dir)
        .and_then(|_| clear_engine_files(dir))
        .map_err(|e| format!("准备引擎工作目录失败（{}）: {e}", dir.display()))
}

/// 只移动受管条目，任何一步失败都按相反顺序撤销已完成的移动。
fn activate_engine(
    dir: &std::path::Path,
    staging: &std::path::Path,
    backup: &std::path::Path,
) -> Result<std::path::PathBuf, String> {
    let exe = dir.join("lx_music_downloader.exe");
    let mut moved = Vec::new();
    let install = (|| -> Result<(), String> {
        std::fs::create_dir_all(dir).map_err(|e| format!("创建引擎目录失败: {e}"))?;
        prepare_engine_workspace(backup)?;
        for name in ENGINE_FILES.into_iter().rev() {
            let from = dir.join(name);
            if from.try_exists().map_err(|e| format!("检查旧引擎失败: {e}"))? {
                let to = backup.join(name);
                rename_with_retry(&from, &to, "备份旧引擎失败")?;
                moved.push((from, to));
            }
        }
        for name in ENGINE_FILES {
            let from = staging.join(name);
            let to = dir.join(name);
            rename_with_retry(&from, &to, "启用新引擎失败")?;
            moved.push((from, to));
        }
        Ok(())
    })();
    if let Err(e) = install {
        let mut errors = Vec::new();
        for (from, to) in moved.into_iter().rev() {
            if let Err(err) = rename_with_retry(&to, &from, "恢复引擎文件失败") {
                errors.push(format!("{}: {err}", from.display()));
            }
        }
        if !errors.is_empty() {
            return Err(format!("{e}，{}", errors.join("，")));
        }
        if exe.is_file() {
            startup_log(&format!(
                "[警告] 引擎升级失败，继续使用现有引擎（{e}）：{}",
                exe.display()
            ));
            return Ok(exe);
        }
        return Err(e);
    }
    // 备份被占用时留到下次升级。仅移除空目录，绝不递归清空下载文件。
    let _ = clear_engine_files(backup);
    let _ = std::fs::remove_dir(backup);
    let _ = std::fs::remove_dir(staging);
    Ok(exe)
}

fn is_file_busy(error: &std::io::Error) -> bool {
    matches!(error.raw_os_error(), Some(5 | 32 | 33))
        || error.kind() == std::io::ErrorKind::PermissionDenied
}

/// 重命名/移动目录，遇到瞬时占用时重试几次。
///
/// Windows 上「目录里有文件被打开」时，对该目录的 rename 会返回
/// ERROR_ACCESS_DENIED（os error 5）。这在实际场景里几乎总是暂时的：
/// 杀软正在扫描刚写出的文件，或上一个进程刚退出还没释放句柄。
fn rename_with_retry(from: &std::path::Path, to: &std::path::Path, ctx: &str) -> Result<(), String> {
    const DELAYS_MS: [u64; 4] = [0, 80, 250, 600];
    let mut last = String::new();
    for (i, delay) in DELAYS_MS.iter().enumerate() {
        if *delay > 0 {
            std::thread::sleep(std::time::Duration::from_millis(*delay));
        }
        match std::fs::rename(from, to) {
            Ok(()) => return Ok(()),
            Err(e) => {
                last = format!("{ctx}: {e}");
                // 只有「被占用 / 拒绝访问 / 正在使用」值得重试；其它错误立刻返回
                if !is_file_busy(&e) {
                    return Err(last);
                }
                let _ = i;
            }
        }
    }
    Err(last)
}

/// 内置引擎不可用的原因（进程内只记录第一次失败）。
///
/// 为什么要留这一份：resolve_engine 会被**每条** Tauri 命令调用，若每次失败都写日志，
/// startup.log 会被刷爆；但完全不记又会丢掉唯一的现场信息 —— 用户机器上没装 Python 时，
/// 最终报的是「启动子进程失败: 系统找不到指定的文件」，而真正原因（engine.zip 损坏 /
/// 磁盘满 / 目录无权限）永远不出现，这类工单没法远程诊断。
static ENGINE_FALLBACK: std::sync::OnceLock<String> = std::sync::OnceLock::new();

/// 记录一次「内置引擎不可用」并落盘（只在首次调用时真正写日志）。
fn note_engine_fallback(err: &str) {
    if ENGINE_FALLBACK.set(err.to_string()).is_ok() {
        startup_log(&format!("[警告] 内置引擎不可用: {err}"));
        startup_log(&format!(
            "[警告] 已降级到系统 Python（仅开发环境可用）。引擎目录: {}，启动日志: {}",
            engine_home()
                .map(|p| p.display().to_string())
                .unwrap_or_else(|| "（无法定位）".into()),
            startup_log_path()
                .map(|p| p.display().to_string())
                .unwrap_or_else(|| "（无法定位）".into())
        ));
    }
}

/// 引擎解析结果（供前端展示可读提示）。
#[derive(Serialize, Clone)]
struct EngineStatus {
    /// 内置引擎是否可用
    ok: bool,
    /// 不可用时的具体原因（解压失败 / 磁盘满 / 无权限…）
    reason: Option<String>,
    /// 引擎释放目录
    #[serde(rename = "engineDir")]
    engine_dir: Option<String>,
    /// 启动日志路径（让用户/开发者能直接找到现场）
    #[serde(rename = "logPath")]
    log_path: Option<String>,
}

/// 查询内置引擎状态。
///
/// 前端启动时调用一次：引擎不可用就在界面上给一句人话，而不是让用户对着
/// 空列表或「启动子进程失败」猜。必须 async + spawn_blocking：首次运行会
/// 同步解压 43MB 引擎包，不能占住主线程。
#[tauri::command]
async fn engine_status() -> EngineStatus {
    tauri::async_runtime::spawn_blocking(|| match ensure_engine() {
        Ok(_) => EngineStatus {
            ok: true,
            reason: ENGINE_FALLBACK.get().cloned(),
            engine_dir: engine_home().map(|p| p.display().to_string()),
            log_path: startup_log_path().map(|p| p.display().to_string()),
        },
        Err(err) => {
            note_engine_fallback(&err);
            EngineStatus {
                ok: false,
                reason: Some(err),
                engine_dir: engine_home().map(|p| p.display().to_string()),
                log_path: startup_log_path().map(|p| p.display().to_string()),
            }
        }
    })
    .await
    .unwrap_or_else(|e| EngineStatus {
        ok: false,
        reason: Some(format!("引擎状态检查失败: {e}")),
        engine_dir: engine_home().map(|p| p.display().to_string()),
        log_path: startup_log_path().map(|p| p.display().to_string()),
    })
}

/// 从候选数据根里挑出「孤儿引擎目录」：除当前正在用的 root 之外，
/// 其它候选位置下确实由我们释放过（带 .engine_hash 标记）的 engine/ 目录。
///
/// 为什么需要：data_root() 是可写性探测的结果，一旦从 AppData 回退到 EXE 同级，
/// 旧位置的引擎副本（约 100MB）就再也没人删除了。用户磁盘上会静悄悄多占一份。
///
/// 为什么敢删：
///   1. 只认 .engine_hash 标记，用户目录里碰巧叫 engine 的文件夹不会被误伤；
///   2. 仅处理纯引擎副本，发现下载目录、其它文件或无法列举内容时跳过；
///   3. 单实例保护（P0-2）保证同一时刻只有一个实例在跑，不会删掉别的实例正在用的引擎。
fn orphan_engine_dirs(current: &std::path::Path, candidates: &[std::path::PathBuf]) -> Vec<std::path::PathBuf> {
    let mut out: Vec<std::path::PathBuf> = Vec::new();
    for c in candidates {
        if c.as_path() == current {
            continue;
        }
        let engine = c.join("engine");
        if engine.join(".engine_hash").is_file()
            && !out.contains(&engine)
            && std::fs::read_dir(&engine).is_ok_and(|mut entries| {
                entries.all(|entry| entry.is_ok_and(|e| {
                    ENGINE_FILES.iter().any(|&name| e.file_name() == name)
                }))
            })
        {
            out.push(engine);
        }
    }
    out
}

/// 递归统计目录占用（仅用于日志里报「释放了多少」）。
fn dir_size(path: &std::path::Path) -> u64 {
    let mut total = 0u64;
    let Ok(entries) = std::fs::read_dir(path) else { return 0 };
    for e in entries.flatten() {
        let Ok(meta) = e.metadata() else { continue };
        if meta.is_dir() {
            total += dir_size(&e.path());
        } else {
            total += meta.len();
        }
    }
    total
}

/// 清理孤儿引擎目录的实际动作（抽出来便于单测：删除路径必须被真实覆盖，
/// 否则「清理逻辑」又是一段没人验证过的代码）。
///
/// 返回 (成功删除的目录及字节数, 失败的目录及原因)。删不掉通常是文件仍被占用
/// （另一个版本正在跑）或权限不足——记一条警告留给下次启动，绝不影响启动流程。
fn cleanup_orphan_engines_for(
    current: &std::path::Path,
    candidates: &[std::path::PathBuf],
) -> CleanupReport {
    let mut removed = Vec::new();
    let mut failed = Vec::new();
    for dir in orphan_engine_dirs(current, candidates) {
        let bytes = dir_size(&dir);
        match clear_engine_files(&dir).and_then(|_| std::fs::remove_dir(&dir)) {
            Ok(()) => removed.push(RemovedEngine { dir, bytes }),
            Err(err) => failed.push(FailedEngine {
                dir,
                reason: err.to_string(),
            }),
        }
    }
    CleanupReport { removed, failed }
}

/// 一个被成功删除的孤儿引擎目录。
struct RemovedEngine {
    dir: std::path::PathBuf,
    bytes: u64,
}

/// 一个删除失败的孤儿引擎目录及其原因。
struct FailedEngine {
    dir: std::path::PathBuf,
    reason: String,
}

/// 孤儿引擎清理结果。
struct CleanupReport {
    removed: Vec<RemovedEngine>,
    failed: Vec<FailedEngine>,
}

impl CleanupReport {
    /// 释放的总字节数。
    fn freed_bytes(&self) -> u64 {
        self.removed.iter().map(|r| r.bytes).sum()
    }
}

/// 启动后台清理孤儿引擎副本。必须放到独立线程：删几十 MB 文件不能卡住建窗。
fn spawn_orphan_engine_cleanup() {
    std::thread::spawn(|| {
        let current = data_root();
        let report = cleanup_orphan_engines_for(&current, &data_root_candidates());
        for r in &report.removed {
            startup_log(&format!(
                "已清理孤儿引擎副本: {}（约 {} MB）",
                r.dir.display(),
                r.bytes / (1024 * 1024)
            ));
        }
        for f in &report.failed {
            startup_log(&format!("[警告] 清理孤儿引擎失败: {}: {}", f.dir.display(), f.reason));
        }
        if !report.removed.is_empty() || !report.failed.is_empty() {
            startup_log(&format!(
                "孤儿引擎清理完成，共释放约 {} MB",
                report.freed_bytes() / (1024 * 1024)
            ));
        }
    });
}

/// 收集诊断信息，拼成一段可直接粘贴给开发者的纯文本。
///
/// 为什么做成「一段文本」而不是结构化 JSON：用户的操作路径是「复制 → 贴到 issue/邮件」，
/// 中间任何一步需要他自己拼装信息都会让诊断失败。此前用户要自己翻
/// %LOCALAPPDATA%\落雪下载\startup.log，绝大多数工单因此缺现场。
///
/// 注意：这里**不做任何解压/子进程调用**，只读文件和内存里的已知状态，
/// 保证点一下就能立刻出结果（首次启动解压中也不卡界面）。
fn build_diagnostics_report() -> String {
    let mut lines: Vec<String> = Vec::new();
    lines.push("落雪音乐下载器 诊断信息".to_string());
    lines.push(format!("版本: v{}", env!("CARGO_PKG_VERSION")));
    lines.push(format!("EXE: {}", std::env::current_exe().map(|p| p.display().to_string()).unwrap_or_else(|_| "?".into())));
    lines.push(format!("WebView2 运行时: {}", webview2_runtime_info()));
    lines.push(format!("操作系统: {}", std::env::consts::OS));
    lines.push(String::new());

    let root = data_root();
    lines.push(format!("数据目录: {}", root.display()));
    lines.push(format!("启动日志: {}", startup_log_path().map(|p| p.display().to_string()).unwrap_or_else(|| "（无法定位）".into())));
    lines.push(format!("WebView2 数据目录: {}", webview2_data_dir().display()));
    lines.push(String::new());

    // 引擎状态：只读判断，不触发解压
    let dir = engine_home();
    let fresh = dir.as_deref().map(engine_is_fresh).unwrap_or(false);
    lines.push("内置引擎:".to_string());
    lines.push(format!("  目录: {}", dir.as_ref().map(|p| p.display().to_string()).unwrap_or_else(|| "（无法定位）".into())));
    lines.push(format!("  状态: {}", if fresh { "已就绪（版本匹配）" } else { "未就绪（需重新释放）" }));
    if let Some(reason) = ENGINE_FALLBACK.get() {
        lines.push(format!("  降级原因: {reason}"));
    }
    lines.push(format!("  内嵌引擎包版本: {}", &engine_version()[..16]));
    lines.push(String::new());

    // 最近一次启动日志尾部：这是排查启动类问题的核心现场
    lines.push("startup.log 尾部（最近 40 行）:".to_string());
    match startup_log_path().map(|p| std::fs::read_to_string(&p)) {
        Some(Ok(text)) => {
            let tail: Vec<&str> = text.lines().rev().take(40).collect();
            for l in tail.into_iter().rev() {
                lines.push(format!("  {l}"));
            }
        }
        Some(Err(e)) => lines.push(format!("  （读取失败: {e}）")),
        None => lines.push("  （无法定位日志文件）".to_string()),
    }
    lines.join("\n")
}

/// 供前端「关于」页一键复制诊断信息。
#[tauri::command]
fn diagnostics_report() -> String {
    build_diagnostics_report()
}

/// 最近一次下载的落点（引擎上报的那个）。
///
/// 页面重新挂载 / 用户切 Tab 后横幅要能立刻恢复，所以除了事件之外还要一个
/// 拉取入口；没有下过载时返回 None。
#[tauri::command]
fn last_download_location(state: State<'_, LocationState>) -> Option<DownloadLocation> {
    state.0.lock().ok().and_then(|g| g.clone())
}

/// 在资源管理器里打开下载目录。
///
/// 为什么不用 opener 插件：那需要在 capabilities 里额外开权限，而这里只需要
/// 打开一个已经验证存在的目录，自己起 explorer.exe 更直接、也不会因为权限
/// 配置缺失在用户机器上静默失败。
/// 调用系统 shell 打开一个目录（Windows：ShellExecuteW）。
///
/// 为什么不再自己 spawn explorer.exe：
/// 作者实测点「打开文件夹」弹出「explorer.exe - Application Error (0xc0000142)」。
/// 0xc0000142 是 STATUS_DLL_INIT_FAILED，即子进程起来后初始化失败。
/// 我们排除了「工作目录无效」这个猜想——实测那种情况 CreateProcess 直接返回
/// 「目录名称无效」，根本走不到 DLL 初始化，错误也不会长这样。
/// 剩下能确定的是：自己起 explorer.exe 这条路本身不稳（环境块继承、
/// shell 会话、令牌等任意一环出问题都会这样）。
/// ShellExecuteW 把「打开」这件事交给已经在运行的用户 shell，
/// 不产生新的 explorer 进程，从根上绕开这一类问题。
#[cfg(windows)]
fn shell_open_dir(target: &std::path::Path) -> Result<(), String> {
    use std::os::windows::ffi::OsStrExt;

    // ShellExecuteW 的返回值 > 32 才算成功（<=32 是文档定义的错误码）。
    const SW_SHOWNORMAL: i32 = 1;

    #[link(name = "shell32")]
    extern "system" {
        fn ShellExecuteW(
            hwnd: *mut core::ffi::c_void,
            operation: *const u16,
            file: *const u16,
            parameters: *const u16,
            directory: *const u16,
            show_cmd: i32,
        ) -> isize;
    }

    fn wide(s: &std::ffi::OsStr) -> Vec<u16> {
        s.encode_wide().chain(std::iter::once(0)).collect()
    }

    let verb: Vec<u16> = "open\0".encode_utf16().collect();
    let file = wide(target.as_os_str());

    let rc = unsafe {
        ShellExecuteW(
            std::ptr::null_mut(),
            verb.as_ptr(),
            file.as_ptr(),
            std::ptr::null(),
            std::ptr::null(),
            SW_SHOWNORMAL,
        )
    };
    if rc as usize > 32 {
        Ok(())
    } else {
        Err(format!("系统 shell 未能打开该目录（错误码 {rc}）"))
    }
}

#[cfg(not(windows))]
fn shell_open_dir(_target: &std::path::Path) -> Result<(), String> {
    Err("仅支持 Windows".to_string())
}

#[tauri::command]
fn reveal_in_explorer(path: String) -> Result<(), String> {
    if path.trim().is_empty() {
        return Err("未指定下载目录".into());
    }
    // 相对路径以引擎的工作目录为准，不能跟随启动快捷方式的起始位置。
    let resolved = engine_workdir().join(&path);
    let target = resolved.as_path();
    if !target.is_dir() {
        return Err(format!("目录不存在：{path}"));
    }
    // 首选：交给系统 shell（不产生新的 explorer 进程）。
    if let Ok(()) = shell_open_dir(target) {
        return Ok(());
    }
    // 回退：仍然自己起 explorer.exe，但这次显式给一个**存在**的工作目录，
    // 避免再踩「继承到一个已经不存在的目录」导致 CreateProcess 直接失败。
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x08000000;
        let safe_cwd = if target.is_dir() {
            target.to_path_buf()
        } else {
            std::env::temp_dir()
        };
        Command::new("explorer.exe")
            .arg(target)
            .current_dir(&safe_cwd)
            .creation_flags(CREATE_NO_WINDOW)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .map_err(|e| format!("打开资源管理器失败：{e}（系统 shell 也未能打开：{path}）"))?;
    }
    Ok(())
}

/// 解析下载引擎命令，返回 (程序, 前置参数)：
///   1. 用户显式指定了 python 路径 → 开发模式：python + 脚本
///   2. 内置引擎可用（默认） → 冻结 EXE，无前置参数
///   3. 兜底 → 系统 python + 脚本（仅开发环境能用）
fn resolve_engine(python: Option<&String>) -> (String, Vec<String>) {
    if let Some(p) = python {
        let t = p.trim();
        if !t.is_empty() {
            return (t.to_string(), vec![default_script()]);
        }
    }
    match ensure_engine() {
        Ok(exe) => (exe.to_string_lossy().to_string(), Vec::new()),
        Err(err) => {
            // 最后一道保险：解压/升级失败，但磁盘上已经有能跑的引擎 →
            // 直接用它。退回系统 Python 在用户机器上等于「完全不能用」
            // （绝大多数人没装 Python），而用旧引擎只是少几个新特性。
            if let Some(exe) = engine_home()
                .map(|d| d.join("lx_music_downloader.exe"))
                .filter(|p| p.is_file())
            {
                note_engine_fallback(&format!("{err}（已回退到现有引擎）"));
                return (exe.to_string_lossy().to_string(), Vec::new());
            }
            // 降级前必须留痕：这是「为什么下载不了」的唯一现场。
            note_engine_fallback(&err);
            ("python".to_string(), vec![default_script()])
        }
    }
}

/// 结束子进程并连带清理其子孙进程（Python 会派生 node）。
///
/// 三层保险，任何一层都不允许无限阻塞：
///   1. `taskkill /T /F` 放到独立线程执行，主流程最多等 2s —— 安全软件拦截
///      taskkill 时它是同步 `output()` 会永久挂起，绝不能让它拖住调用方
///      （调用方可能是主线程或窗口关闭路径）
///   2. `child.kill()` 直接 TerminateProcess，不依赖外部命令
///   3. 回收最多等 3s，超时放弃（进程已被杀，句柄随 Child drop 释放）
fn kill_process_tree(child: &mut Child) {
    let pid = child.id();

    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x08000000;
        // 独立线程跑 taskkill：即使被拦截挂起，也不会阻塞本函数
        let (tx, rx) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            let _ = Command::new("taskkill")
            .current_dir(std::env::temp_dir())
                .args(["/PID", &pid.to_string(), "/T", "/F"])
                .creation_flags(CREATE_NO_WINDOW)
                .stdin(Stdio::null())
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .output();
            let _ = tx.send(());
        });
        // 最多等 2 秒；等不到就继续走 child.kill()
        let _ = rx.recv_timeout(std::time::Duration::from_secs(2));
    }
    #[cfg(not(windows))]
    {
        let _ = pid;
    }

    let _ = child.kill();

    // 最多等 3 秒回收，超时则放弃（进程已被 kill，句柄随 Child drop 释放）
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(3);
    loop {
        match child.try_wait() {
            Ok(Some(_)) => break,
            Ok(None) => {}
            Err(_) => break,
        }
        if std::time::Instant::now() >= deadline {
            break;
        }
        std::thread::sleep(std::time::Duration::from_millis(50));
    }
}

/// 引擎子进程的工作目录。
///
/// 为什么必须显式设置：子进程默认继承父进程的 CWD，而 CWD 指向的目录**可能已被删除**
/// （用户移动/删除了程序目录，或删了下载目录）。Windows 上 CWD 失效会让子进程里所有
/// 相对路径、tempfile 探测全部失败，报出来的却是极具误导性的错误：
///
/// - [Errno 2] No usable temporary directory found in [...]
/// - [Errno 13] Permission denied / [WinError 5] 拒绝访问
///
/// 实测复现：把引擎的 CWD 设成一个随后被删除的目录，就能稳定复现用户报的那两组错误。
/// 因此这里统一钉到一个**必定存在且可写**的位置（数据根目录）。
fn engine_workdir() -> std::path::PathBuf {
    let dir = data_root();
    let _ = std::fs::create_dir_all(&dir);
    dir
}

/// 所有引擎命令都继承桌面版的 APPDATA。模拟包仅指定下载器自己的配置目录。
fn engine_command(program: &str) -> Command {
    let mut cmd = Command::new(program);
    cmd.current_dir(engine_workdir());
    if cfg!(feature = "update-preview") {
        cmd.env("LX_DOWNLOADER_PREVIEW_DIR", data_root());
    } else {
        cmd.env_remove("LX_DOWNLOADER_PREVIEW_DIR");
    }
    cmd
}

/// 校验 python 路径是否为一个可信的解释器可执行文件。
/// 空串视为默认（不校验）；非解释器名或路径不存在则拒绝，避免任意命令执行。
fn validate_python(python: Option<&String>) -> Result<(), String> {
    let Some(p) = python else { return Ok(()) };
    let t = p.trim();
    if t.is_empty() {
        return Ok(());
    }
    let path = std::path::Path::new(t);
    if !path.is_file() {
        return Err(format!("python 路径不存在: {t}"));
    }
    let base = path
        .file_name()
        .map(|n| n.to_string_lossy().to_lowercase())
        .unwrap_or_default();
    let ok_names = ["python.exe", "pythonw.exe", "py.exe", "python", "pythonw", "py"];
    if !ok_names.contains(&base.as_str()) {
        return Err("python 路径必须是 python/pythonw/py 可执行文件".to_string());
    }
    Ok(())
}

/// 统一拒绝以 `-` 开头的命令行参数值，防止被 argparse 当作选项吞掉。
fn reject_flag_prefix(label: &str, value: &str) -> Result<(), String> {
    if value.trim_start().starts_with('-') {
        return Err(format!("{label} 不能以 - 开头"));
    }
    Ok(())
}

/// GUI 留空表示自动探测。必须显式传空值，否则引擎会沿用配置里保存的手选路径。
fn database_arg(db: Option<&str>) -> Result<String, String> {
    let path = db.unwrap_or_default().trim();
    reject_flag_prefix("数据库路径", path)?;
    Ok(format!("--db={path}"))
}

/// 音质档位白名单（与引擎 QUALITY_OPTIONS 的键一致）。
///
/// 这是「值域校验」而非「前缀校验」：`quality` 是直接拼进 argv 的值，
/// 若只挡 `-` 开头，像 `flac --dir C:\Windows\System32` 这种仍会被 argparse
/// 解析成第二个 `--dir` 并覆盖下载落点。白名单能彻底杜绝这类注入。
const QUALITY_WHITELIST: [&str; 5] = ["128k", "192k", "320k", "flac", "flac24bit"];

/// 校验音质参数；空值表示「用引擎默认值」，也允许。
fn validate_quality(quality: &str) -> Result<(), String> {
    let q = quality.trim();
    if q.is_empty() || QUALITY_WHITELIST.contains(&q) {
        return Ok(());
    }
    Err(format!("不支持的音质: {quality}"))
}

/// 统一的分行日志读取线程：按行缓冲并解码，避免多字节字符被块边界截断。
/// 主日志流结束后等待所属进程退出，避免旧任务的结束事件解锁新任务。
fn spawn_log_reader<R: Read + Send + 'static>(
    app: AppHandle,
    event_name: String,
    stream: R,
    owner: Option<std::sync::Weak<EngineTask>>,
) -> std::thread::JoinHandle<()> {
    std::thread::spawn(move || {
        let mut buf = [0u8; 8192];
        let mut reader = BufReader::new(stream);
        let mut leftover: Vec<u8> = Vec::new();
        loop {
            let n = match reader.read(&mut buf) {
                Ok(0) => break,
                Ok(n) => n,
                Err(_) => break,
            };
            leftover.extend_from_slice(&buf[..n]);
            // 用读游标扫描，最后一次性把已消费前缀截掉。
            //
            // 原实现是 `leftover.drain(..=pos)`：每取出一行就要把后面所有
            // 数据前移一次，总代价随「单块行数 × 剩余长度」平方增长。
            // 实测同样的 8192 字节块重复 2000 次：drain 版 31.0ms，
            // 游标版 8.5ms（3.6 倍）。批量下载时这里是持续的日志洪流，
            // 差值是白烧的 CPU。
            let mut start = 0usize;
            for i in 0..leftover.len() {
                if leftover[i] == b'\n' {
                    emit_line(&app, &event_name, &leftover[start..i]);
                    start = i + 1;
                }
            }
            if start > 0 {
                leftover.drain(..start);
            }
            // 防御：极长的单行（无换行）不应无限增长内存
            if leftover.len() > 1 << 20 {
                leftover.clear();
            }
        }
        if !leftover.is_empty() {
            emit_line(&app, &event_name, &leftover);
        }
        if let Some(owner) = owner {
            while owner.upgrade().is_some_and(|task| task.busy()) {
                std::thread::sleep(std::time::Duration::from_millis(50));
            }
            let state = app.state::<TaskState>();
            let mut current = state.0.lock().unwrap_or_else(|p| p.into_inner());
            if !current.as_ref().is_some_and(|task| owner.ptr_eq(&Arc::downgrade(task))) {
                return;
            }
            let finished = current.take();
            let _ = app.emit(event_name.as_str(), TaskEvent {
                kind: "done".to_string(),
                data: "任务已结束".to_string(),
            });
            drop(current);
            drop(finished);
        }
    })
}

fn probe_body(line: &str) -> Option<&str> {
    line.trim_start().strip_prefix("[体检]").map(str::trim_start)
}

/// 按行首结构化标记归类日志，避免子串误判。
fn classify_log(decoded: &str) -> &'static str {
    let t = decoded.trim_start();
    if let Some(body) = probe_body(t) {
        // 只在判定状态时略过进度，传给界面的日志仍保留计数。
        static PROGRESS: std::sync::LazyLock<regex::Regex> =
            std::sync::LazyLock::new(|| regex::Regex::new(r"^进度 [0-9]+/[0-9]+ · ").unwrap());
        let body = PROGRESS.find(body).map_or(body, |prefix| &body[prefix.end()..]);
        return match body.split_whitespace().next() {
            Some("正常") => "ok",
            Some("失活") => "error",
            _ if body.starts_with("缓存写入失败") || body.starts_with("失败：") => "error",
            _ => "info",
        };
    }
    const ERR_TAGS: [&str; 4] = ["[致命错误]", "[错误]", "[失败]", "[停止]"];
    const OK_TAGS: [&str; 2] = ["[成功]", "[转换完成]"];
    if ERR_TAGS.iter().any(|k| t.starts_with(k)) {
        "error"
    } else if OK_TAGS.iter().any(|k| t.starts_with(k)) {
        "ok"
    } else {
        "info"
    }
}

fn log_event(mut data: String) -> TaskEvent {
    let kind = classify_log(&data).to_string();
    if let Some(body) = probe_body(&data) {
        data.drain(..data.len() - body.len());
    }
    TaskEvent { kind, data }
}

/// 带超时运行命令并收集输出。超时返回 None，并连带清理子进程树。
/// 用于 list_playlists 等一次性命令，避免阻塞 UI 无限等待。
fn run_command_output(
    command: &mut Command,
    timeout_secs: u64,
) -> Result<Option<std::process::Output>, String> {
    // 本函数依赖 child.stdout/stderr 读取输出，必须管道化（否则 None → panic）；
    // stdin 置空避免子进程等待交互，同时隐藏控制台窗口。
    command
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .stdin(Stdio::null());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x08000000;
        command.creation_flags(CREATE_NO_WINDOW);
    }
    let mut child = command
        .spawn()
        .map_err(|e| format!("启动子进程失败: {e}"))?;
    let stdout = child.stdout.take().expect("no stdout");
    let stderr = child.stderr.take().expect("no stderr");
    let out_buf: std::sync::Arc<std::sync::Mutex<Vec<u8>>> = Default::default();
    let err_buf: std::sync::Arc<std::sync::Mutex<Vec<u8>>> = Default::default();
    let drain = |stream: Box<dyn Read + Send>, buf: std::sync::Arc<std::sync::Mutex<Vec<u8>>>| {
        std::thread::spawn(move || {
            let mut r = BufReader::new(stream);
            let mut chunk = [0u8; 8192];
            loop {
                match r.read(&mut chunk) {
                    Ok(0) => break,
                    Ok(n) => {
                        if let Ok(mut g) = buf.lock() {
                            g.extend_from_slice(&chunk[..n]);
                        }
                    }
                    Err(_) => break,
                }
            }
        });
    };
    drain(Box::new(stdout), out_buf.clone());
    drain(Box::new(stderr), err_buf.clone());

    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(timeout_secs);
    let status = loop {
        if let Some(st) = child
            .try_wait()
            .map_err(|e| format!("等待子进程失败: {e}"))?
        {
            break st;
        }
        if std::time::Instant::now() >= deadline {
            kill_process_tree(&mut child);
            return Ok(None);
        }
        std::thread::sleep(std::time::Duration::from_millis(100));
    };
    Ok(Some(std::process::Output {
        status,
        stdout: out_buf.lock().map(|g| g.to_vec()).unwrap_or_default(),
        stderr: err_buf.lock().map(|g| g.to_vec()).unwrap_or_default(),
    }))
}

impl TaskState {
    fn begin(&self, root: &std::path::Path) -> Result<TaskStart, String> {
        // 每次启动创建独立目录，普通版、预览版及前后两次任务都不会争用信号。
        let directory = tempfile::Builder::new().prefix("task-").tempdir_in(root)
            .map_err(|e| format!("创建任务目录失败: {e}"))?;
        let mut current = self.0.lock().unwrap_or_else(|p| p.into_inner());
        if current.as_ref().is_some_and(|task| task.busy()) {
            return Err("已有任务在运行，请等它结束后再试".into());
        }
        let task = Arc::new(EngineTask { directory, phase: Mutex::new(TaskPhase::Starting) });
        *current = Some(task.clone());
        Ok(TaskStart(task))
    }

    fn current(&self) -> Option<Arc<EngineTask>> {
        self.0.lock().unwrap_or_else(|p| p.into_inner()).clone()
    }
}

impl EngineTask {
    fn signal(&self) -> std::path::PathBuf {
        self.directory.path().join("stop.flag")
    }

    fn busy(&self) -> bool {
        let mut phase = self.phase.lock().unwrap_or_else(|p| p.into_inner());
        if let TaskPhase::Running { child, stopping } = &mut *phase {
            if let Ok(Some(status)) = child.try_wait() {
                *phase = TaskPhase::Finished { success: status.success() && !*stopping };
            }
        }
        !matches!(*phase, TaskPhase::Finished { .. })
    }

    fn set_paused(&self, paused: bool, timeout: std::time::Duration) -> Result<(), String> {
        let flag = self.directory.path().join("pause.flag");
        let ack = self.directory.path().join("paused.ack");
        let can_change = || matches!(
            *self.phase.lock().unwrap_or_else(|p| p.into_inner()),
            TaskPhase::Starting | TaskPhase::Running { stopping: false, .. }
        );
        if !can_change() {
            return Err("任务已结束或正在停止".into());
        }
        if paused {
            std::fs::write(&flag, b"pause").map_err(|e| format!("暂停信号写入失败：{e}"))?;
        } else if let Err(e) = std::fs::remove_file(&flag) {
            if e.kind() != std::io::ErrorKind::NotFound {
                return Err(format!("继续信号写入失败：{e}"));
            }
        }
        // 降级使用旧引擎时可能没有暂停能力。等目标进程确认，不能只凭文件写入成功就改变界面。
        let until = std::time::Instant::now() + timeout;
        while can_change() {
            if ack.try_exists().is_ok_and(|active| active == paused) {
                return Ok(());
            }
            if std::time::Instant::now() >= until {
                if paused {
                    let _ = std::fs::remove_file(&flag);
                    return Err("引擎未确认暂停，已撤回请求。请检查引擎版本。".into());
                }
                return Err("引擎尚未确认继续，请重试或停止任务。".into());
            }
            std::thread::sleep(std::time::Duration::from_millis(40));
        }
        Err("任务已结束或正在停止".into())
    }

    fn stop(self: &Arc<Self>) -> &'static str {
        {
            let mut phase = self.phase.lock().unwrap_or_else(|p| p.into_inner());
            match &mut *phase {
                TaskPhase::Starting | TaskPhase::Cancelled => {
                    *phase = TaskPhase::Cancelled;
                    return "starting";
                }
                TaskPhase::Finished { .. } => return "idle",
                TaskPhase::Terminating => return "killing",
                TaskPhase::Running { child, stopping } => {
                    if let Ok(Some(status)) = child.try_wait() {
                        *phase = TaskPhase::Finished { success: status.success() && !*stopping };
                        return "idle";
                    }
                    if *stopping {
                        return "stopping";
                    }
                    *stopping = true;
                }
            }
        }
        let graceful = std::fs::write(self.signal(), b"stop\n").is_ok();
        let task = Arc::downgrade(self);
        std::thread::spawn(move || {
            if graceful {
                let deadline = std::time::Instant::now() + std::time::Duration::from_secs(20);
                while std::time::Instant::now() < deadline {
                    if !task.upgrade().is_some_and(|t| t.busy()) {
                        return;
                    }
                    std::thread::sleep(std::time::Duration::from_millis(150));
                }
            }
            if let Some(task) = task.upgrade() {
                task.terminate();
            }
        });
        if graceful { "stopping" } else { "killing" }
    }

    fn terminate(&self) {
        let mut phase = self.phase.lock().unwrap_or_else(|p| p.into_inner());
        if !matches!(*phase, TaskPhase::Running { stopping: true, .. }) {
            return;
        }
        let TaskPhase::Running { mut child, .. } = std::mem::replace(&mut *phase, TaskPhase::Terminating)
        else {
            unreachable!()
        };
        drop(phase);
        if !matches!(child.try_wait(), Ok(Some(_))) {
            kill_process_tree(&mut child);
        }
        *self.phase.lock().unwrap_or_else(|p| p.into_inner()) = TaskPhase::Finished { success: false };
    }
}

impl TaskStart {
    fn check_cancelled(&self) -> Result<(), String> {
        let phase = self.0.phase.lock().unwrap_or_else(|p| p.into_inner());
        if matches!(*phase, TaskPhase::Cancelled) {
            return Err("已取消启动任务".into());
        }
        Ok(())
    }

    fn attach(&self, mut child: Child) -> Result<(), String> {
        let mut phase = self.0.phase.lock().unwrap_or_else(|p| p.into_inner());
        // 不在锁内启动进程；若取消恰好发生在 spawn 期间，只回收本次创建的进程。
        if matches!(*phase, TaskPhase::Cancelled) {
            drop(phase);
            if !matches!(child.try_wait(), Ok(Some(_))) {
                kill_process_tree(&mut child);
            }
            return Err("已取消启动任务".into());
        }
        *phase = TaskPhase::Running { child, stopping: false };
        Ok(())
    }
}

fn launch_engine_task(
    start: &TaskStart,
    args: &[String],
    python: Option<&String>,
) -> Result<(std::process::ChildStdout, std::process::ChildStderr), String> {
    start.check_cancelled()?;
    let engine = resolve_engine(python);
    start.check_cancelled()?;
    let mut cmd = engine_command(&engine.0);
    cmd.args(&engine.1).args(args).arg("--stop-file").arg(start.0.signal());
    cmd.stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .stdin(Stdio::null());
    // 后台静默运行：不弹出命令提示符窗口
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x08000000;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }

    let mut child = cmd.spawn().map_err(|e| format!("启动子进程失败: {e}"))?;
    let stdout = child.stdout.take().expect("no stdout");
    let stderr = child.stderr.take().expect("no stderr");
    start.attach(child)?;
    Ok((stdout, stderr))
}

fn spawn_task(
    app: AppHandle,
    start: TaskStart,
    args: Vec<String>,
    python: Option<&String>,
) -> Result<String, String> {
    let (stdout, stderr) = launch_engine_task(&start, &args, python)?;
    let event_name = "download-log";
    let owner = Some(Arc::downgrade(&start.0));
    spawn_log_reader(app.clone(), event_name.to_string(), stdout, owner);
    spawn_log_reader(app, event_name.to_string(), stderr, None);
    Ok("started".into())
}

fn emit_line(app: &AppHandle, event_name: &str, bytes: &[u8]) {
    // 注意：这里的路径要尽量避免重复分配。
    // 每行日志都会走一遍，批量下载时是成千上万次调用；
    // 原实现按「trim_end 复制 + decode_line 复制 + classify 再复制」
    // 一行做了 3 次堆分配，纯属浪费。
    let trimmed = trim_end_slice(bytes);
    if trimmed.is_empty() {
        return;
    }
    let decoded = decode_line(trimmed);
    if decoded.trim().is_empty() {
        return;
    }
    // 结构化进度事件：单独发射，不进入日志区
    if let Some(rest) = decoded.strip_prefix("##PROGRESS## ") {
        let _ = app.emit("progress", rest.trim().to_string());
        return;
    }
    // 结构化任务/阶段/汇总事件（2026-12 下载治理）：
    // 同样不进入日志区，前端用它们显示「当前阶段」「失败原因/是否可重试」
    // 与整批汇总。用纯函数识别前缀，便于单测（见 structured_event_for）。
    if let Some((event_name, payload)) = structured_event_for(&decoded) {
        let _ = app.emit(event_name, payload.to_string());
        return;
    }
    // 结构化落点事件：同样不进入日志区（引擎自己已经打过人话版警告），
    // 界面用独立横幅显示「文件实际保存到哪」。
    if let Some(loc) = parse_location_marker(&decoded) {
        // 落点被换掉时同步写一行到 startup.log：
        // 用户报「文件找不到」时，工单里能直接看到「原目录不可写、实际落在哪」，
        // 不必再让他翻几千行下载日志。
        if loc.is_diverted() {
            let reason = if loc.reason.trim().is_empty() {
                "未说明原因"
            } else {
                loc.reason.as_str()
            };
            startup_log(&format!(
                "[警告] 文件实际保存到 {}（原目录 {} 不可用：{}）",
                loc.actual, loc.requested, reason
            ));
        }
        if let Some(state) = app.try_state::<LocationState>() {
            if let Ok(mut guard) = state.0.lock() {
                *guard = Some(loc.clone());
            }
        }
        let _ = app.emit("download-location", loc);
        return;
    }
    let _ = app.emit(event_name, log_event(decoded));
}

/// 引擎结构化流事件（##TASK## / ##STAGE## / ##SUMMARY##）的前缀 → 事件名。
///
/// 返回 (事件名, 载荷) ；不是这类行时返回 None。单独抽成纯函数是为了
/// 能用单测钉住前缀——写错一个井号，界面就永远收不到阶段和失败诊断。
fn structured_event_for(line: &str) -> Option<(&'static str, &str)> {
    for (prefix, event) in [
        ("##TASK## ", "download-task"),
        ("##STAGE## ", "download-stage"),
        ("##SUMMARY## ", "download-summary"),
    ] {
        if let Some(rest) = line.strip_prefix(prefix) {
            return Some((event, rest.trim()));
        }
    }
    None
}

/// 引擎落点标记的前缀（与 Python 侧 build_location_marker 必须一致）。
const LOCATION_PREFIX: &str = "##LOCATION## ";

/// 解析引擎打印的落点标记行；不是该标记或 JSON 有误时返回 None。
///
/// 单独抽成纯函数是为了能测：这条链路一旦断掉，界面会退回「只有日志里一行」
/// 的老样子，而那正是这次要修的问题。
fn parse_location_marker(line: &str) -> Option<DownloadLocation> {
    let rest = line.trim().strip_prefix(LOCATION_PREFIX)?;
    serde_json::from_str::<DownloadLocation>(rest.trim()).ok()
}

/// 去掉行尾的 `\r` / `\n`，返回**借用**的切片（零拷贝）。
///
/// 日志路径上每行都会调用，没必要为此分配一个 Vec。
/// [`trim_end`] 保留给测试与需要所有权的调用方。
fn trim_end_slice(bytes: &[u8]) -> &[u8] {
    let mut end = bytes.len();
    while end > 0 && (bytes[end - 1] == b'\n' || bytes[end - 1] == b'\r') {
        end -= 1;
    }
    &bytes[..end]
}

fn decode_line(bytes: &[u8]) -> String {
    if let Ok(s) = std::str::from_utf8(bytes) {
        return s.to_string();
    }
    let (enc, _, _) = encoding_rs::GBK.decode(bytes);
    enc.into_owned()
}

#[derive(Serialize, Clone)]
struct Playlist {
    id: String,
    name: String,
    cnt: usize,
}

/// 探测数据库 / 导入歌单并返回可用歌单列表。
///
/// 该命令最多阻塞 60s（等引擎子进程）。Tauri 2 的同步命令占用主线程会冻结界面，
/// 因此改为 async + spawn_blocking，把阻塞工作挪到线程池。
#[tauri::command]
async fn list_playlists(db: Option<String>, python: Option<String>) -> Result<Vec<Playlist>, String> {
    tauri::async_runtime::spawn_blocking(move || list_playlists_blocking(db, python))
        .await
        .map_err(|e| format!("任务执行失败: {e}"))?
}

fn list_playlists_blocking(
    db: Option<String>,
    python: Option<String>,
) -> Result<Vec<Playlist>, String> {
    validate_python(python.as_ref())?;
    let args = [database_arg(db.as_deref())?, "--list".into()];
    let (program, prefix) = resolve_engine(python.as_ref());
    let mut cmd = engine_command(&program);
    cmd.args(&prefix).args(&args);
    let out = match run_command_output(&mut cmd, 60) {
        Ok(Some(o)) => o,
        Ok(None) => {
            return Err("列出歌单超时（60s），请检查 python 与落雪数据库后重试".to_string());
        }
        Err(e) => return Err(e),
    };
    let text = decode_line(&out.stdout);
    let stderr_text = decode_line(&out.stderr);
    if !out.status.success() {
        // 引擎失败时输出里已经有「哪个候选数据库、为什么不可用」的清单
        // （引擎侧 detect_database_with_report 生成）。这里整段带出去，
        // 不要把原因再折叠成一句「未能解析到歌单」——那正是本次故障里
        // 让用户完全无法自救的原因。
        return Err(format_playlist_error(&format!("{}{}", text, stderr_text), false));
    }
    parse_playlists(&text)
}

/// 把引擎的歌单读取失败输出整理成「用户能看到并照着做」的文本。
///
/// 为什么单独抽成函数：这条链路上出过一次很贵的错——引擎崩溃后退出码
/// 仍然是 0，Rust 侧以为成功、解析不到歌单就报「未能解析到歌单」，
/// 真正原因（数据库打不开）被彻底吞掉，用户和我都无从下手。
fn format_playlist_error(combined: &str, _unused: bool) -> String {
    let combined = combined.trim();
    if combined.contains("未找到可用的落雪音乐数据库") || combined.contains("未找到落雪音乐数据库") {
        // 引擎已经给出了「每个候选为什么不可用」的清单，原样透传。
        return combined.to_string();
    }
    // 引擎崩溃：只保留尾部若干行，那才是异常类型与消息。
    let tail = combined
        .lines()
        .filter(|l| !l.trim().is_empty())
        .rev()
        .take(3)
        .collect::<Vec<_>>()
        .into_iter()
        .rev()
        .collect::<Vec<_>>()
        .join("\n");
    if tail.trim().is_empty() {
        "引擎读取歌单失败（无输出）。可在下方手动选择数据库文件重试。".to_string()
    } else {
        tail
    }
}

fn parse_playlists(stdout: &str) -> Result<Vec<Playlist>, String> {
    let mut playlists = Vec::new();
    let re = regex::Regex::new(r"\[\s*([^\]]+?)\s*\]\s*(.+?)\s*\((\d+)\s*首\)").unwrap();
    for cap in re.captures_iter(stdout) {
        let id = cap[1].trim().to_string();
        let name = cap[2].trim().to_string();
        let cnt: usize = cap[3].parse().unwrap_or(0);
        playlists.push(Playlist { id, name, cnt });
    }
    if playlists.is_empty() {
        return Err("未能解析到歌单。若数据库已更换，请在上传歌单处导入。".to_string());
    }
    Ok(playlists)
}

/// 开始下载歌单。
/// 参数较多是 Tauri 命令的固有形态（前端按名字逐个传），不宜合并成结构体。
///
/// 必须 async：`resolve_engine` 在首次运行时会同步解压 41MB 内嵌引擎包，
/// 而同步命令跑在主线程，会造成启动即卡死。这里用 AppHandle（'static）取状态，
/// 绕开 `State<'_, _>` 无法移入 spawn_blocking 闭包的生命周期限制。
#[allow(clippy::too_many_arguments)]
#[tauri::command]
async fn start_download(
    app: AppHandle,
    playlist: String,
    quality: String,
    dir: Option<String>,
    workers: usize,
    fallback: bool,
    min_quality: Option<String>,
    db: Option<String>,
    python: Option<String>,
) -> Result<String, String> {
    let start = app.state::<TaskState>().begin(&engine_workdir())?;
    tauri::async_runtime::spawn_blocking(move || {
        start_download_blocking(
            app, start, playlist, quality, dir, workers, fallback, min_quality, db, python,
        )
    })
    .await
    .map_err(|e| format!("任务执行失败: {e}"))?
}

#[allow(clippy::too_many_arguments)]
fn start_download_blocking(
    app: AppHandle,
    start: TaskStart,
    playlist: String,
    quality: String,
    dir: Option<String>,
    workers: usize,
    fallback: bool,
    min_quality: Option<String>,
    db: Option<String>,
    python: Option<String>,
) -> Result<String, String> {
    validate_python(python.as_ref())?;
    let playlist = playlist.trim();
    if playlist.is_empty() {
        return Err("歌单不能为空".to_string());
    }
    reject_flag_prefix("歌单 id", playlist)?;
    // quality 直接进 argv，必须做值域白名单（仅挡 `-` 前缀不足以防 `flac --dir X`）
    validate_quality(&quality)?;
    // 统一校验：进入 argv 的空字符串值不得以 `-` 开头
    for (label, v) in [
        ("下载目录", dir.as_deref().unwrap_or("").trim()),
        ("min_quality", min_quality.as_deref().unwrap_or("").trim()),
    ] {
        if !v.is_empty() {
            reject_flag_prefix(label, v)?;
        }
        if label == "min_quality" {
            validate_quality(v)?;
        }
    }
    let mut args = vec!["--playlist".into(), playlist.to_string(), "--quality".into(), quality];
    if let Some(d) = dir {
        if !d.trim().is_empty() {
            args.push("--dir".into());
            args.push(d.trim().into());
        }
    }
    if workers > 0 {
        args.push("--workers".into());
        args.push(workers.to_string());
    }
    if fallback {
        args.push("--fallback-quality".into());
        if let Some(mq) = min_quality {
            if !mq.trim().is_empty() {
                args.push("--min-quality".into());
                args.push(mq.trim().into());
            }
        }
    }
    args.push(database_arg(db.as_deref())?);
    spawn_task(app, start, args, python.as_ref())
}

/// 启动中的任务直接取消，运行中的引擎优先自行收尾，等待与超时处理在后台完成。
#[tauri::command]
fn stop_task(state: State<'_, TaskState>) -> Result<String, String> {
    Ok(state.current().map_or("idle", |task| task.stop()).into())
}

#[tauri::command]
async fn set_task_paused(state: State<'_, TaskState>, paused: bool) -> Result<(), String> {
    let task = state.current().ok_or("当前没有下载任务")?;
    tauri::async_runtime::spawn_blocking(move || {
        task.set_paused(paused, std::time::Duration::from_secs(5))
    }).await.map_err(|e| e.to_string())?
}

#[tauri::command]
fn is_task_running(state: State<'_, TaskState>) -> bool {
    state.current().is_some_and(|task| task.busy())
}

// ============ 音源管理 ============
// 用户音源目录与 Python 的 USER_SOURCES_DIR 一致。模拟包单独存放，避免改动普通版音源。
fn user_sources_dir() -> std::path::PathBuf {
    if cfg!(feature = "update-preview") {
        return data_root().join("lx-downloader-sources");
    }
    let base = std::env::var_os("APPDATA").unwrap_or_else(|| ".".into());
    std::path::PathBuf::from(base).join("lx-downloader-sources")
}

/// 音源文件名校验：只保留 basename 并限定 .js/.json，防止目录穿越。
fn validate_source_name(raw: &str) -> Result<String, String> {
    let name = std::path::Path::new(raw)
        .file_name()
        .map(|n| n.to_string_lossy().to_string())
        .unwrap_or_default();
    if name.is_empty() || name == "." || name == ".." {
        return Err("音源文件名非法".to_string());
    }
    let lower = name.to_lowercase();
    if !lower.ends_with(".js") && !lower.ends_with(".json") {
        return Err("仅支持 .js / .json 音源文件".to_string());
    }
    Ok(name)
}

/// 返回用户音源目录（供界面展示）。
#[tauri::command]
fn get_sources_dir() -> String {
    user_sources_dir().to_string_lossy().to_string()
}

/// 音源目录里属于「程序自己的元数据文件」，不是音源，任何列表/排序/加载都要排除。
///
/// `.order.json` 存拖拽顺序，`.health.json` 存音源健康度。两者都是 `.json`，
/// 若不显式排除会被当成音源脚本：既会出现在音源列表里让用户困惑，
/// 又会被 Node 当脚本加载（内容不是合法音源，白白报错）。
fn is_meta_file(name: &str) -> bool {
    matches!(name.to_ascii_lowercase().as_str(), ".order.json" | ".health.json" | ".probe.json")
}

/// 体检、删除和排序必须使用原文件名，不能把路径截断成另一个同名文件。
fn check_source_file(name: &str) -> Result<(), String> {
    if validate_source_name(name)? != name || name.contains(['/', '\\', ':', '\0']) || is_meta_file(name) {
        return Err("不是有效的音源文件名".into());
    }
    Ok(())
}

/// 列出用户已导入的音源文件。
#[tauri::command]
fn list_sources() -> Vec<String> {
    let dir = user_sources_dir();
    let mut out: Vec<String> = Vec::new();
    if let Ok(rd) = std::fs::read_dir(&dir) {
        for entry in rd.flatten() {
            let name = entry.file_name().to_string_lossy().to_string();
            let lower = name.to_lowercase();
            if (lower.ends_with(".js") || lower.ends_with(".json")) && !is_meta_file(&name) {
                out.push(name);
            }
        }
    }
    out.sort();
    out
}

/// 导入音源：把前端传来的音源内容写入用户音源目录。
///
/// 用 async + spawn_blocking：混淆音源可达数 MB，同步写 + 杀软扫描可能
/// 让主线程卡上几百毫秒甚至更久。
#[tauri::command]
async fn import_source(file_name: String, content: String) -> Result<String, String> {
    let name = validate_source_name(&file_name)?;
    check_source_file(&name)?;
    let dir = user_sources_dir();
    let target = dir.join(&name);
    tauri::async_runtime::spawn_blocking(move || {
        std::fs::create_dir_all(&dir).map_err(|e| format!("创建音源目录失败: {e}"))?;
        std::fs::write(&target, content).map_err(|e| format!("写入音源失败: {e}"))
    })
    .await
    .map_err(|e| format!("导入任务执行失败: {e}"))??;
    Ok(name)
}

/// 删除用户已导入的音源。
#[tauri::command]
async fn remove_source(file_name: String) -> Result<(), String> {
    tauri::async_runtime::spawn_blocking(move || {
        remove_manual_source(&user_sources_dir(), file_name)
    })
    .await
    .map_err(|e| format!("删除任务执行失败: {e}"))?
}

// ============ 音源优先级（拖拽、速度和体检排序） ============

#[derive(Debug, Serialize)]
struct SourceOrder {
    order: Vec<String>,
}

// 应用数据目录保存带音源目录绑定的排序，音源目录仍使用旧数组格式。
#[derive(Serialize, Deserialize)]
struct BackupOrder {
    directory: std::path::PathBuf,
    order: Vec<String>,
}

fn source_order_dir() -> std::path::PathBuf {
    engine_workdir().join("source-order")
}

#[tauri::command]
fn get_source_order() -> SourceOrder {
    read_source_order(&user_sources_dir(), &source_order_dir())
}

fn load_order_file(
    path: &std::path::Path,
    bound_to: Option<&std::path::Path>,
) -> Option<(std::time::SystemTime, Vec<String>)> {
    let file = std::fs::File::open(path).ok()?;
    let modified = file.metadata().ok()?.modified().ok()?;
    let reader = BufReader::new(file);
    let order = if let Some(dir) = bound_to {
        let saved: BackupOrder = serde_json::from_reader(reader).ok()?;
        if saved.directory != std::path::absolute(dir).ok()? { return None; }
        saved.order
    } else {
        serde_json::from_reader(reader).ok()?
    };
    Some((modified, order))
}

fn existing_source_names(dir: &std::path::Path) -> std::io::Result<std::collections::BTreeSet<String>> {
    let mut files = std::collections::BTreeSet::new();
    for entry in std::fs::read_dir(dir)? {
        let entry = entry?;
        let name = entry.file_name().to_string_lossy().into_owned();
        if check_source_file(&name).is_ok() && entry.path().is_file() {
            files.insert(name);
        }
    }
    Ok(files)
}

/// 与 Node 一致：使用最新的有效排序，时间相同则沿用音源目录的旧格式文件。
fn read_source_order(dir: &std::path::Path, store: &std::path::Path) -> SourceOrder {
    let legacy = load_order_file(&dir.join(".order.json"), None);
    let stored = load_order_file(&store.join(".order.json"), Some(dir));
    let use_stored = stored.as_ref().is_some_and(|(time, _)| {
        legacy.as_ref().is_none_or(|(old, _)| time > old)
    });
    let saved = if use_stored { stored } else { legacy };
    let mut rest = existing_source_names(dir).unwrap_or_default();
    let mut order = saved.map(|(_, names)| names).unwrap_or_default();
    order.retain(|name| rest.remove(name));
    order.extend(rest);
    SourceOrder { order }
}

/// 同目录写临时文件再替换。任一步失败都保留原文件和只读属性。
fn persist_order(
    dir: &std::path::Path,
    other: &std::path::Path,
    data: &[u8],
) -> std::io::Result<()> {
    use std::io::Write;
    let path = dir.join(".order.json");
    if path.metadata().is_ok_and(|meta| meta.permissions().readonly()) {
        return Err(std::io::Error::new(std::io::ErrorKind::PermissionDenied, "排序文件只读"));
    }
    std::fs::create_dir_all(dir)?;
    let mut temp = tempfile::NamedTempFile::new_in(dir)?;
    temp.write_all(data)?;
    temp.as_file().sync_all()?;
    let pending = temp.into_temp_path();
    // 快速连续保存、跨卷时间精度差异或系统时钟回拨时，旧副本也不能抢先。
    if let Ok(previous) = other.join(".order.json").metadata().and_then(|m| m.modified()) {
        if pending.metadata()?.modified()? <= previous {
            let time = previous.checked_add(std::time::Duration::from_secs(2))
                .ok_or_else(|| std::io::Error::other("排序文件时间异常"))?;
            std::fs::File::options().write(true).open(&pending)?.set_modified(time)?;
            if pending.metadata()?.modified()? <= previous {
                return Err(std::io::Error::other("无法更新排序文件时间"));
            }
        }
    }
    pending.persist(path).map_err(|e| e.error)
}

#[tauri::command]
fn set_source_order(order: Vec<String>) -> Result<SourceOrder, String> {
    write_source_order(&user_sources_dir(), &source_order_dir(), order)
}

fn write_source_order(
    dir: &std::path::Path,
    store: &std::path::Path,
    order: Vec<String>,
) -> Result<SourceOrder, String> {
    let mut rest = existing_source_names(dir).map_err(|e| format!("读取音源目录失败：{e}"))?;
    let mut clean = Vec::new();
    for name in order {
        check_source_file(&name)?;
        if rest.remove(&name) {
            clean.push(name);
        }
    }
    let legacy = serde_json::to_vec_pretty(&clean).map_err(|err| err.to_string())?;
    let primary = std::path::absolute(dir).and_then(|directory| {
        let saved = BackupOrder {
            directory,
            order: clean,
        };
        persist_order(store, dir, &serde_json::to_vec_pretty(&saved)?)
    });
    let mirror = persist_order(dir, store, &legacy);
    if let (Err(primary_err), Err(mirror_err)) = (primary, mirror) {
        return Err(format!(
            "应用数据目录：{primary_err}；音源目录：{mirror_err}"
        ));
    }
    Ok(read_source_order(dir, store))
}

// ============ 从落雪音乐桌面端导入音源 ============
// 落雪桌面版把用户在 App 内添加的音源存在 %APPDATA%\lx-music-desktop\LxDatas\user_api.json，
// 结构为 {"userApis":[{"name","version","author","script":"gz_<base64(zlib)>"|"<js>"}]}。
// 这里把其中每个音源拆成独立的 .js 文件写入本程序的音源目录，
// 这样引擎就能直接加载，无需用户手工复制。

/// 落雪桌面版 user_api.json 的候选路径（官方版 / 便携版 / 中文目录名）。
fn lx_desktop_api_candidates() -> Vec<std::path::PathBuf> {
    let appdata = std::env::var_os("APPDATA").map(std::path::PathBuf::from);
    let mut out = Vec::new();
    if let Some(base) = appdata {
        out.push(base.join("lx-music-desktop").join("LxDatas").join("user_api.json"));
        out.push(base.join("lx-music-desktop").join("user_api.json"));
        out.push(base.join("洛雪音乐").join("LxDatas").join("user_api.json"));
    }
    out
}

/// 探测落雪桌面版音源文件，返回存在的第一个路径。
#[tauri::command]
fn find_lx_desktop_api() -> Option<String> {
    lx_desktop_api_candidates()
        .into_iter()
        .find(|p| p.is_file())
        .map(|p| p.to_string_lossy().to_string())
}

/// 解码落雪音源脚本：gz_ 前缀是 base64(zlib(deflate))，其余为明文 JS。
fn decode_lx_script(script: &str) -> Result<String, String> {
    if let Some(rest) = script.strip_prefix("gz_") {
        use base64::Engine;
        let raw = base64::engine::general_purpose::STANDARD
            .decode(rest.trim())
            .map_err(|e| format!("音源 base64 解码失败: {e}"))?;
        let mut out = Vec::new();
        // 限制解压后的最大字节数：user_api.json 来自用户导入的文件，
        // 恶意构造的 zlib 压缩炸弹可在几 KB 内解出 GB 级数据，直接把内存打满。
        // 正常音源（含混淆）最大也就几 MB，64MB 足够且安全。
        const MAX_SCRIPT_BYTES: u64 = 64 * 1024 * 1024;
        let mut decoder = flate2::read::ZlibDecoder::new(raw.as_slice());
        let mut limited = std::io::Read::take(&mut decoder, MAX_SCRIPT_BYTES + 1);
        std::io::Read::read_to_end(&mut limited, &mut out)
            .map_err(|e| format!("音源解压失败: {e}"))?;
        if out.len() as u64 > MAX_SCRIPT_BYTES {
            return Err("音源解压后过大（疑似压缩炸弹），已拒绝".to_string());
        }
        String::from_utf8(out).map_err(|e| format!("音源不是合法 UTF-8: {e}"))
    } else {
        Ok(script.to_string())
    }
}

/// 从落雪桌面端导入全部音源，返回导入的文件名列表。
/// 解压大音源可能耗时，改 async + spawn_blocking 避免冻结界面。
#[tauri::command]
async fn import_lx_desktop_sources(path: Option<String>) -> Result<Vec<String>, String> {
    tauri::async_runtime::spawn_blocking(move || import_lx_desktop_sources_impl(path))
        .await
        .map_err(|e| format!("任务执行失败: {e}"))?
}

fn import_lx_desktop_sources_impl(path: Option<String>) -> Result<Vec<String>, String> {
    let src = match path {
        Some(p) if !p.trim().is_empty() => std::path::PathBuf::from(p.trim()),
        _ => lx_desktop_api_candidates()
            .into_iter()
            .find(|p| p.is_file())
            .ok_or_else(|| "未找到落雪音乐桌面版的音源文件（user_api.json）。请先在落雪 App 内添加音源，或用「导入音源」手动选择文件。".to_string())?,
    };
    if !src.is_file() {
        return Err(format!("文件不存在: {}", src.display()));
    }
    let raw = std::fs::read_to_string(&src).map_err(|e| format!("读取音源文件失败: {e}"))?;
    let parsed: serde_json::Value =
        serde_json::from_str(&raw).map_err(|e| format!("音源文件不是合法 JSON: {e}"))?;
    let apis = parsed
        .get("userApis")
        .and_then(|v| v.as_array())
        .ok_or_else(|| "音源文件缺少 userApis 数组（可能不是落雪导出的 user_api.json）".to_string())?;
    if apis.is_empty() {
        return Err("落雪音源列表为空：请先在落雪音乐 App 内添加音源".to_string());
    }

    let dir = user_sources_dir();
    std::fs::create_dir_all(&dir).map_err(|e| format!("创建音源目录失败: {e}"))?;

    let mut imported = Vec::new();
    let mut errors = Vec::new();
    for (i, api) in apis.iter().enumerate() {
        let name = api.get("name").and_then(|v| v.as_str()).unwrap_or("");
        let script = api.get("script").and_then(|v| v.as_str()).unwrap_or("");
        if script.trim().is_empty() {
            errors.push(format!("第 {} 个音源没有脚本内容", i + 1));
            continue;
        }
        let js = match decode_lx_script(script) {
            Ok(s) => s,
            Err(e) => {
                errors.push(format!("{}: {e}", if name.is_empty() { format!("第{}个", i + 1) } else { name.to_string() }));
                continue;
            }
        };
        // 文件名取音源名并做安全清理；重名时加序号
        let base = if name.trim().is_empty() {
            format!("lx-source-{}", i + 1)
        } else {
            name.trim().to_string()
        };
        let safe = sanitize_file_stem(&base);
        let mut file_name = format!("{safe}.js");
        let mut n = 2;
        while dir.join(&file_name).exists() {
            file_name = format!("{safe}-{n}.js");
            n += 1;
        }
        std::fs::write(dir.join(&file_name), js)
            .map_err(|e| format!("写入音源 {file_name} 失败: {e}"))?;
        imported.push(file_name);
    }

    if imported.is_empty() {
        return Err(if errors.is_empty() {
            "没有可导入的音源".to_string()
        } else {
            format!("导入失败：{}", errors.join("；"))
        });
    }
    Ok(imported)
}

/// 把任意字符串清理成安全的文件名主体（去掉 Windows 非法字符与控制字符）。
fn sanitize_file_stem(raw: &str) -> String {
    let cleaned: String = raw
        .chars()
        .map(|c| match c {
            '\\' | '/' | ':' | '*' | '?' | '"' | '<' | '>' | '|' => '_',
            c if (c as u32) < 0x20 => '_',
            c => c,
        })
        .collect();
    let trimmed = cleaned.trim().trim_matches('.').trim();
    if trimmed.is_empty() {
        "lx-source".to_string()
    } else {
        // 文件名过长会写入失败，截断到 80 字符
        trimmed.chars().take(80).collect()
    }
}

/// 导出歌单为“歌手 - 歌名”清单（去重、按歌单原顺序）。
/// 最多阻塞 60s（等引擎），改 async + spawn_blocking 避免冻结界面。
#[tauri::command]
async fn export_songs(
    playlist: String,
    db: Option<String>,
    python: Option<String>,
) -> Result<Vec<String>, String> {
    tauri::async_runtime::spawn_blocking(move || export_songs_blocking(playlist, db, python))
        .await
        .map_err(|e| format!("任务执行失败: {e}"))?
}

fn export_songs_blocking(
    playlist: String,
    db: Option<String>,
    python: Option<String>,
) -> Result<Vec<String>, String> {
    validate_python(python.as_ref())?;
    let playlist = playlist.trim();
    if playlist.is_empty() {
        return Err("歌单不能为空".to_string());
    }
    reject_flag_prefix("歌单 id", playlist)?;
    let args = [
        "--playlist".into(), playlist.to_string(), "--export-songs".into(),
        database_arg(db.as_deref())?,
    ];
    let (program, prefix) = resolve_engine(python.as_ref());
    let mut cmd = engine_command(&program);
    cmd.args(&prefix).args(&args);
    let out = match run_command_output(&mut cmd, 60) {
        Ok(Some(o)) => o,
        Ok(None) => {
            return Err("导出歌单超时（60s），请检查 python 与数据库后重试".to_string());
        }
        Err(e) => return Err(e),
    };
    let text = decode_line(&out.stdout);
    if !out.status.success() {
        let msg = if text.contains("未找到") {
            "未找到落雪音乐数据库或歌单，请先导入/确认歌单。".to_string()
        } else {
            text
        };
        return Err(msg);
    }
    Ok(text
        .lines()
        .map(|l| l.trim().to_string())
        .filter(|l| !l.is_empty())
        .collect())
}

/// 把文本以 UTF-8 写入用户选择的文件（配合前端保存对话框“另存为”）。
///
/// `path` 来自 dialog 插件（用户自己选的），不是音源脚本可控的输入，
/// 因此不做目录白名单限制；但仍做纵深防御：
///   - 拒绝空路径、目录
///   - 限制扩展名（本命令只用于导出歌单清单）
///   - 限制内容大小，避免一次 IPC 把内存打满
///
/// 用 async + spawn_blocking：目标可能是 U 盘 / 网络盘 / 被占用文件，
/// 同步写可能卡住事件循环（表现为「点保存后界面卡住」）。
#[tauri::command]
async fn save_text_file(path: String, content: String) -> Result<(), String> {
    if path.trim().is_empty() {
        return Err("保存路径为空".to_string());
    }
    const MAX_TEXT_BYTES: usize = 32 * 1024 * 1024; // 32MB 足够放几十万首歌单
    if content.len() > MAX_TEXT_BYTES {
        return Err("导出内容过大（超过 32MB）".to_string());
    }
    let target = std::path::PathBuf::from(&path);
    if target.is_dir() {
        return Err("保存路径是一个目录".to_string());
    }
    // 本命令只用于导出清单，限制为文本扩展名，避免被当成通用写文件原语
    let ext = target
        .extension()
        .map(|e| e.to_string_lossy().to_lowercase())
        .unwrap_or_default();
    if !matches!(ext.as_str(), "txt" | "csv" | "json" | "m3u" | "m3u8" | "log") {
        return Err(format!("不支持的导出文件类型: .{ext}（请用 .txt/.csv/.json/.m3u）"));
    }
    tauri::async_runtime::spawn_blocking(move || {
        std::fs::write(&target, content.as_bytes()).map_err(|e| format!("写入文件失败: {e}"))
    })
    .await
    .map_err(|e| format!("保存任务执行失败: {e}"))?
}

/// 单曲搜索结果（与引擎 --search 的 JSON 字段对应）。
#[derive(Serialize, Clone, serde::Deserialize)]
struct SearchSong {
    name: String,
    #[serde(default)]
    singer: String,
    #[serde(default)]
    source: String,
    #[serde(default)]
    interval: Option<f64>,
    #[serde(default)]
    id: String,
    #[serde(default)]
    songmid: Option<String>,
    #[serde(default)]
    via: String,
    #[serde(default)]
    album: String,
    #[serde(default)]
    qualitys: Vec<String>,
}

/// 歌单内歌曲（与引擎 --list-songs 的 JSON 字段对应）。
///
/// `meta` 必须原样保留：数据库里的 id 是带平台前缀的（如 `wy_30070747`），
/// 音源真正需要的是 meta 里的纯数字 songId。丢掉 meta 会让单曲下载取链失败。
#[derive(Serialize, Clone, serde::Deserialize)]
struct SongItem {
    name: String,
    #[serde(default)]
    singer: String,
    #[serde(default)]
    source: String,
    #[serde(default)]
    interval: String,
    #[serde(default)]
    id: String,
    #[serde(default)]
    meta: serde_json::Value,
}

/// 单曲搜索：按关键词搜索歌曲，返回候选列表（不下载）。
/// 最多阻塞 90s（等引擎 + 网络），改 async + spawn_blocking 避免冻结界面。
#[tauri::command]
async fn search_songs(
    keyword: String,
    limit: Option<usize>,
    python: Option<String>,
) -> Result<Vec<SearchSong>, String> {
    tauri::async_runtime::spawn_blocking(move || search_songs_blocking(keyword, limit, python))
        .await
        .map_err(|e| format!("任务执行失败: {e}"))?
}

fn search_songs_blocking(
    keyword: String,
    limit: Option<usize>,
    python: Option<String>,
) -> Result<Vec<SearchSong>, String> {
    validate_python(python.as_ref())?;
    let kw = keyword.trim();
    if kw.is_empty() {
        return Err("搜索关键词不能为空".to_string());
    }
    reject_flag_prefix("搜索关键词", kw)?;
    let n = limit.unwrap_or(30).clamp(1, 100);
    let args = vec![
        "--search".to_string(),
        kw.to_string(),
        "--search-limit".to_string(),
        n.to_string(),
    ];
    let text = run_engine_json(python.as_ref(), args, 90, "搜索")?;
    let list: Vec<SearchSong> =
        serde_json::from_str(&text).map_err(|e| format!("解析搜索结果失败: {e}"))?;
    Ok(list)
}

/// 列出指定歌单的全部歌曲（GUI 歌单页展开用）。
/// 最多阻塞 60s，改 async + spawn_blocking 避免冻结界面。
#[tauri::command]
async fn list_songs(
    playlist: String,
    db: Option<String>,
    python: Option<String>,
) -> Result<Vec<SongItem>, String> {
    tauri::async_runtime::spawn_blocking(move || list_songs_blocking(playlist, db, python))
        .await
        .map_err(|e| format!("任务执行失败: {e}"))?
}

fn list_songs_blocking(
    playlist: String,
    db: Option<String>,
    python: Option<String>,
) -> Result<Vec<SongItem>, String> {
    validate_python(python.as_ref())?;
    let pl = playlist.trim();
    if pl.is_empty() {
        return Err("歌单不能为空".to_string());
    }
    reject_flag_prefix("歌单 id", pl)?;
    let args = vec![
        "--playlist".to_string(),
        pl.to_string(),
        "--list-songs".to_string(),
        database_arg(db.as_deref())?,
    ];
    let text = run_engine_json(python.as_ref(), args, 60, "读取歌单歌曲")?;
    let list: Vec<SongItem> =
        serde_json::from_str(&text).map_err(|e| format!("解析歌曲列表失败: {e}"))?;
    Ok(list)
}

/// 单曲/多曲下载：把选中的歌曲写入临时 JSON，交给引擎的 --song-file 模式下载。
/// 走与歌单下载完全相同的管线（取链 → 四重校验 → 落盘 → 失败重试）。
/// 参数较多是 Tauri 命令的固有形态（前端按名字逐个传），不宜合并成结构体。
///
/// 必须 async：`resolve_engine` 首次运行会同步解压 41MB 引擎包，不能阻塞主线程。
#[allow(clippy::too_many_arguments)]
#[tauri::command]
async fn download_songs(
    app: AppHandle,
    songs: Vec<serde_json::Value>,
    quality: String,
    dir: Option<String>,
    workers: usize,
    fallback: bool,
    min_quality: Option<String>,
    python: Option<String>,
) -> Result<String, String> {
    let start = app.state::<TaskState>().begin(&engine_workdir())?;
    tauri::async_runtime::spawn_blocking(move || {
        download_songs_blocking(app, start, songs, quality, dir, workers, fallback, min_quality, python)
    })
    .await
    .map_err(|e| format!("任务执行失败: {e}"))?
}

#[allow(clippy::too_many_arguments)]
fn download_songs_blocking(
    app: AppHandle,
    start: TaskStart,
    songs: Vec<serde_json::Value>,
    quality: String,
    dir: Option<String>,
    workers: usize,
    fallback: bool,
    min_quality: Option<String>,
    python: Option<String>,
) -> Result<String, String> {
    validate_python(python.as_ref())?;
    validate_quality(&quality)?;
    if songs.is_empty() {
        return Err("请先选择要下载的歌曲".to_string());
    }
    for (label, v) in [
        ("下载目录", dir.as_deref().unwrap_or("").trim()),
        ("min_quality", min_quality.as_deref().unwrap_or("").trim()),
    ] {
        if !v.is_empty() {
            reject_flag_prefix(label, v)?;
        }
        if label == "min_quality" {
            validate_quality(v)?;
        }
    }

    // 使用已验证可写的独占任务目录，避免同时启动时覆盖上一份歌曲清单。
    let tmp = start.0.directory.path().join("songs.json");
    let payload = serde_json::to_vec(&serde_json::json!({ "songs": songs }))
        .map_err(|e| format!("歌曲列表序列化失败: {e}"))?;
    std::fs::write(&tmp, &payload).map_err(|e| format!("写入歌曲列表失败: {e}"))?;

    let mut args = vec![
        "--song-file".to_string(),
        tmp.to_string_lossy().to_string(),
        "--quality".to_string(),
        quality,
    ];
    if let Some(d) = dir {
        if !d.trim().is_empty() {
            args.push("--dir".to_string());
            args.push(d.trim().to_string());
        }
    }
    if workers > 0 {
        args.push("--workers".to_string());
        args.push(workers.to_string());
    }
    if fallback {
        args.push("--fallback-quality".to_string());
        if let Some(mq) = min_quality {
            if !mq.trim().is_empty() {
                args.push("--min-quality".to_string());
                args.push(mq.trim().to_string());
            }
        }
    }
    spawn_task(app, start, args, python.as_ref())
}

/// 校验失败清单目录参数（`--retry-failed` / `--count-failed` 的值直接进 argv）。
///
/// 返回 `None` 表示「用户没指定目录」——此时**不传值**，由引擎退回它自己的
/// 默认下载目录（与「开始下载」留空时的落点完全一致）。这是主路径：
/// 绝大多数用户不填下载目录，失败清单就在默认目录里。
fn validate_failed_dir(dir: Option<&String>) -> Result<Option<String>, String> {
    let d = dir.map(|s| s.trim()).unwrap_or("");
    if d.is_empty() {
        return Ok(None);
    }
    reject_flag_prefix("下载目录", d)?;
    Ok(Some(d.to_string()))
}

/// 更新检查结果（与引擎 --check-update 的 JSON 对应）。
#[derive(Default, Serialize, Clone, serde::Deserialize)]
struct UpdateInfo {
    // 仅本地模拟构建可以设置，远端返回的同名字段无效。
    #[serde(skip_deserializing)]
    preview: bool,
    #[serde(default)]
    ok: bool,
    #[serde(default)]
    latest: String,
    #[serde(default)]
    name: String,
    #[serde(default)]
    notes: String,
    #[serde(default, rename = "pageUrl")]
    page_url: String,
    #[serde(default, rename = "downloadUrl")]
    download_url: String,
    #[serde(default, rename = "assetName")]
    asset_name: String,
    #[serde(default, rename = "assetSize")]
    asset_size: u64,
    #[serde(default, rename = "publishedAt")]
    published_at: String,
    #[serde(default)]
    error: String,
}

/// 当前应用版本（来自 tauri.conf.json，编译期确定）。
#[tauri::command]
fn app_version(app: AppHandle) -> String {
    app.package_info().version.to_string()
}

/// 检查 GitHub 上是否有新版本。
///
/// 走 Node 而不是 Rust：本项目没有引入 HTTP 客户端依赖，而 Node 已在运行时里。
/// 必须 async + spawn_blocking（要联网，同步会卡界面）。
#[tauri::command]
async fn check_update(python: Option<String>) -> Result<UpdateInfo, String> {
    // 仅替换发布信息，版本读取、版本比较和弹窗仍走原流程。
    if cfg!(feature = "update-preview") {
        return Ok(UpdateInfo {
            ok: true,
            preview: true,
            latest: "1.2.3".into(),
            ..Default::default()
        });
    }
    tauri::async_runtime::spawn_blocking(move || {
        validate_python(python.as_ref())?;
        let text = run_engine_json(python.as_ref(), vec!["--check-update".to_string()], 90,
                                   "检查更新")?;
        serde_json::from_str::<UpdateInfo>(&text)
            .map_err(|e| format!("解析更新信息失败: {e}"))
    })
    .await
    .map_err(|e| format!("任务执行失败: {e}"))?
}

/// 只让下载进程写入本次独占的临时文件。校验成功后才在同一目录原子替换目标，
/// 任何一步失败都由临时文件守卫清理，不删除用户选中的文件。
fn save_update(
    target: &std::path::Path,
    asset_size: Option<u64>,
    mut report: impl FnMut(u64) + Send,
    download: impl FnOnce(std::fs::File) -> Result<(), String>,
) -> Result<(), String> {
    let parent = target.parent().ok_or("更新包保存路径无效")?;
    let temp = tempfile::Builder::new()
        .prefix(".lx-update-")
        .suffix(".part")
        .tempfile_in(parent)
        .map_err(|e| format!("创建更新包临时文件失败: {e}"))?;
    let file = temp.as_file();
    let output = file.try_clone().map_err(|e| format!("打开更新包临时文件失败: {e}"))?;
    // curl 仍直接写入独占文件。按句柄读取长度，避免读到原文件或同目录的其它下载。
    // 下载返回时唤醒采样线程，补报最后一段，并在校验、替换或清理前结束采样。
    std::thread::scope(|scope| {
        use std::sync::mpsc::{channel, RecvTimeoutError};
        let (stop, rx) = channel::<()>();
        scope.spawn(move || {
            let mut last = 0;
            loop {
                let tick = rx.recv_timeout(std::time::Duration::from_millis(150));
                if let Ok(meta) = file.metadata() {
                    let bytes = meta.len();
                    if bytes > last {
                        report(bytes);
                        last = bytes;
                    }
                }
                if tick != Err(RecvTimeoutError::Timeout) {
                    break;
                }
            }
        });
        let result = download(output);
        drop(stop);
        result
    })?;
    let size = file.metadata().map_err(|e| format!("读取更新包大小失败: {e}"))?.len();
    if size < 1024 * 1024 {
        return Err(format!("下载的文件过小（{size} 字节），可能不是有效安装包"));
    }
    // GitHub API 提供准确字节数。网页兜底可能缺少该字段或返回 0。
    if let Some(expected) = asset_size.filter(|&n| n > 0) {
        if size != expected {
            return Err(format!("更新包大小不符（应为 {expected} 字节，实际 {size} 字节）"));
        }
    }
    file.sync_all().map_err(|e| format!("写入更新包失败: {e}"))?;
    // 临时占用时复用本次已经校验的文件，只重试原子替换，不重新下载。
    let mut pending = temp;
    let mut delays = [80, 250, 600].into_iter();
    loop {
        match pending.persist(target) {
            Ok(_) => return Ok(()),
            Err(e) => {
                let Some(ms) = delays.next().filter(|_| is_file_busy(&e.error)) else {
                    return Err(format!("保存更新包失败: {}", e.error));
                };
                pending = e.file;
                std::thread::sleep(std::time::Duration::from_millis(ms));
            }
        }
    }
}

const UPDATE_CANCELLED: &str = "已取消更新包下载";
const UPDATE_TIMEOUT: &str = "更新包下载超时，请检查网络后重试";
const UPDATE_MAX_SECS: u64 = 1800;

#[derive(Default)]
struct UpdateDownloads(Mutex<UpdateState>);

#[derive(Default)]
struct UpdateState {
    current: std::sync::Weak<UpdateJob>,
    closing: bool,
}

struct UpdateJob {
    id: u64,
    phase: Mutex<UpdatePhase>,
}

enum UpdatePhase {
    Downloading,
    Cancelled,
    Saving,
}

impl UpdateDownloads {
    // 只有本次下载持有强引用，失败、取消和正常返回都会自动释放下载名额。
    fn begin(&self, id: u64) -> Result<Arc<UpdateJob>, String> {
        let mut state = self.0.lock().unwrap_or_else(|p| p.into_inner());
        if state.closing {
            return Err("窗口正在关闭".into());
        }
        if state.current.upgrade().is_some() {
            return Err("更新包正在下载中".into());
        }
        let job = Arc::new(UpdateJob { id, phase: Mutex::new(UpdatePhase::Downloading) });
        state.current = Arc::downgrade(&job);
        Ok(job)
    }

    fn cancel(&self, id: u64) -> bool {
        let state = self.0.lock().unwrap_or_else(|p| p.into_inner());
        state.current.upgrade().is_some_and(|job| job.id == id && job.cancel())
    }

    // 关窗和开始下载共用同一把锁，避免检查后才启动新的 curl。
    // 已开始保存时不打断原子替换，等待下载命令完成后再关窗。
    fn defer_close(&self) -> bool {
        let mut state = self.0.lock().unwrap_or_else(|p| p.into_inner());
        state.closing = true;
        let Some(job) = state.current.upgrade() else {
            return false;
        };
        job.cancel();
        true
    }

    fn finish(&self, job: Arc<UpdateJob>) -> bool {
        let state = self.0.lock().unwrap_or_else(|p| p.into_inner());
        // 释放命令持有的最后一个引用后，补发的关闭请求即可放行。
        drop(job);
        state.closing
    }
}

impl UpdateJob {
    fn cancel(&self) -> bool {
        let mut phase = self.phase.lock().unwrap_or_else(|p| p.into_inner());
        if matches!(*phase, UpdatePhase::Saving) {
            return false;
        }
        *phase = UpdatePhase::Cancelled;
        true
    }

    fn cancelled(&self) -> bool {
        matches!(*self.phase.lock().unwrap_or_else(|p| p.into_inner()), UpdatePhase::Cancelled)
    }

    // 成功返回后进入校验和保存阶段，此后不再接受取消，防止报告已取消却替换原文件。
    fn begin_save(&self) -> Result<(), String> {
        let mut phase = self.phase.lock().unwrap_or_else(|p| p.into_inner());
        if matches!(*phase, UpdatePhase::Cancelled) {
            return Err(UPDATE_CANCELLED.into());
        }
        *phase = UpdatePhase::Saving;
        Ok(())
    }
}

#[tauri::command]
fn cancel_update(state: State<'_, UpdateDownloads>, transfer_id: u64) -> bool {
    state.cancel(transfer_id)
}

fn run_update_process(
    mut cmd: Command,
    file: std::fs::File,
    job: &UpdateJob,
    limit: std::time::Duration,
) -> Result<(), String> {
    if job.cancelled() {
        return Err(UPDATE_CANCELLED.into());
    }
    let mut child = cmd.stdin(Stdio::null()).stdout(file).stderr(Stdio::piped())
        .spawn().map_err(|e| format!("调用 curl 失败: {e}"))?;
    drop(cmd);
    let started = std::time::Instant::now();
    let status = loop {
        let error = if job.cancelled() {
            UPDATE_CANCELLED.to_string()
        } else if started.elapsed() >= limit {
            UPDATE_TIMEOUT.to_string()
        } else {
            match child.try_wait() {
                Ok(Some(status)) => break status,
                Ok(None) => {
                    std::thread::sleep(std::time::Duration::from_millis(100));
                    continue;
                }
                Err(e) => format!("等待更新下载失败: {e}"),
            }
        };
        // 只结束本次 curl，等它释放输出句柄后才让临时文件守卫清理。
        let _ = child.kill();
        let _ = child.wait();
        return Err(error);
    };
    if status.code() == Some(28) {
        return Err(UPDATE_TIMEOUT.into());
    }
    if !status.success() {
        let mut error = String::new();
        if let Some(mut stderr) = child.stderr.take() {
            let _ = stderr.read_to_string(&mut error);
        }
        return Err(format!("下载失败: {}", error.trim()));
    }
    job.begin_save()
}

/// 下载更新包到用户指定路径（由前端用系统对话框选位置）。
///
/// 只做「下载 + 落盘」，不自动替换自身——正在运行的程序无法安全覆盖自己的 exe，
/// 由用户手动关闭后替换。这样也避免自动更新出错时把程序搞坏。
#[tauri::command]
async fn download_update(
    window: tauri::Window,
    state: State<'_, UpdateDownloads>,
    transfer_id: u64,
    url: String,
    path: String,
    asset_size: Option<u64>,
    on_progress: tauri::ipc::Channel<u64>,
) -> Result<String, String> {
    let job = state.begin(transfer_id)?;
    let result = download_update_to(job.clone(), url, path, asset_size, on_progress).await;
    if state.finish(job) {
        if let Err(err) = window.close() {
            startup_log(&format!("[警告] 更新下载收尾后关闭窗口失败: {err}"));
        }
    }
    result
}

async fn download_update_to(
    job: Arc<UpdateJob>,
    url: String,
    path: String,
    asset_size: Option<u64>,
    on_progress: tauri::ipc::Channel<u64>,
) -> Result<String, String> {
    if !url.starts_with("https://") {
        return Err("更新包地址必须是 https".to_string());
    }
    if path.trim().is_empty() {
        return Err("保存路径为空".to_string());
    }
    tauri::async_runtime::spawn_blocking(move || {
        // 用系统自带 curl.exe 下载：Windows 10+ 必带，支持 https 与重定向，
        // 无需为一次性功能引入 HTTP 依赖。
        //
        // --proto-redir '=https'：限制**重定向目标**也必须是 https。
        // 只校验起始 URL 不够——GitHub 若 302 到 http，curl -L 会照跟，
        // 更新包就会被明文传输（可被中间人替换成恶意 exe）。
        let mut cmd = std::process::Command::new("curl.exe");
        // 同样钉住 CWD：继承来的目录可能已失效，会让 spawn 直接失败
        cmd.current_dir(engine_workdir());
        // 禁用默认配置和 URL 展开，保证单次响应只写到指定的标准输出句柄。
        cmd.args(["--disable", "--globoff", "-L", "--fail", "--silent", "--show-error",
                  "--connect-timeout", "15", "--speed-limit", "1", "--speed-time", "30",
                  "--max-time", &UPDATE_MAX_SECS.to_string(),
                  "--proto", "=https", "--proto-redir", "=https", &url]);
        // 后台静默运行，不弹命令提示符窗口
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            const CREATE_NO_WINDOW: u32 = 0x08000000;
            cmd.creation_flags(CREATE_NO_WINDOW);
        }
        let report = |bytes| {
            // 进度通道与取消信号独立，单次上报失败不影响下载。
            let _ = on_progress.send(bytes);
        };
        save_update(std::path::Path::new(&path), asset_size, report, |file| {
            run_update_process(cmd, file, &job, std::time::Duration::from_secs(UPDATE_MAX_SECS))
        })?;
        Ok(path)
    })
    .await
    .map_err(|e| format!("下载任务执行失败: {e}"))?
}

/// 音源体检结果（与引擎 --probe-sources 的 JSON 对应）。
#[derive(Serialize, Clone, serde::Deserialize)]
struct SourceProbe {
    name: String,
    #[serde(default, rename = "fileName")]
    file_name: String,
    #[serde(default, rename = "fileCount", skip_serializing)]
    file_count: usize,
    #[serde(default, rename = "fileHash", skip_serializing)]
    file_hash: String,
    /// ok / flaky / dead / skipped
    status: String,
    #[serde(default, rename = "okCount")]
    ok_count: usize,
    #[serde(default)]
    total: usize,
    /// 响应耗时（毫秒），没有成功样本时为 null
    #[serde(default, rename = "speedMs")]
    speed_ms: Option<u64>,
    #[serde(default)]
    error: String,
}

#[derive(Serialize, Clone, serde::Deserialize)]
struct ProbeReport {
    sources: Vec<SourceProbe>,
    #[serde(skip_deserializing, rename = "deadFiles")]
    dead_files: Vec<String>,
    #[serde(rename = "probedAt")]
    probed_at: u64,
    #[serde(default, rename = "cacheSaved", skip_serializing_if = "Option::is_none")]
    cache_saved: Option<bool>,
    #[serde(default, rename = "cacheFallback", skip_serializing_if = "Option::is_none")]
    cache_fallback: Option<bool>,
}

/// 仅允许清理本轮全部条目均实测失活、且内容未变的文件。
#[derive(Default)]
struct ProbeCleanup(Mutex<Option<HashMap<String, String>>>);

impl ProbeReport {
    fn prepare_cleanup(&mut self) -> HashMap<String, String> {
        let mut groups: HashMap<&str, Vec<&SourceProbe>> = HashMap::new();
        for row in &self.sources {
            groups.entry(&row.file_name).or_default().push(row);
        }
        let mut allowed = HashMap::new();
        self.dead_files.clear();
        for first in &self.sources {
            let Some(rows) = groups.remove(first.file_name.as_str()) else { continue };
            if check_source_file(&first.file_name).is_err() || first.file_hash.is_empty() {
                continue;
            }
            if rows.iter().all(|s| {
                s.status == "dead" && s.total > 0 && s.ok_count == 0
                    && s.file_count == rows.len() && s.file_hash == first.file_hash
            }) {
                self.dead_files.push(first.file_name.clone());
                allowed.insert(first.file_name.clone(), first.file_hash.clone());
            }
        }
        allowed
    }
}

fn probe_args(dir: &std::path::Path) -> Vec<String> {
    // 覆盖命令行配置中保存的单文件及目录，确保检查的是界面管理的音源。
    vec!["--probe-sources".into(), "--api=".into(), format!("--api-dir={}", dir.display())]
}

// 只限制连续无输出的时间，音源很多时整轮体检可能超过十分钟。
struct ProbeLogStream<R> {
    stream: R,
    last_output: Arc<Mutex<std::time::Instant>>,
}

impl<R: Read> Read for ProbeLogStream<R> {
    fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
        let n = self.stream.read(buf)?;
        if n > 0 {
            *self.last_output.lock().unwrap_or_else(|p| p.into_inner()) = std::time::Instant::now();
        }
        Ok(n)
    }
}

fn collect_probe_report(
    task: &Arc<EngineTask>,
    stdout: impl Read + Send + 'static,
    logs: std::thread::JoinHandle<()>,
    last_output: &Mutex<std::time::Instant>,
    idle_limit: std::time::Duration,
) -> Result<ProbeReport, String> {
    // 必须边跑边排空 stdout。大报告会填满管道，先等日志线程退出会造成死锁。
    let reader = std::thread::spawn(move || {
        serde_json::from_reader::<_, ProbeReport>(BufReader::new(stdout))
    });
    let mut timed_out = false;
    while task.busy() {
        let idle = last_output.lock().unwrap_or_else(|p| p.into_inner()).elapsed();
        if !timed_out && idle >= idle_limit {
            timed_out = true;
            task.stop();
        }
        std::thread::sleep(std::time::Duration::from_millis(50));
    }
    let report = reader.join().map_err(|_| "读取体检报告失败".to_string())?;
    logs.join().map_err(|_| "读取体检日志失败".to_string())?;
    if timed_out {
        return Err("体检长时间无响应，已超时停止".into());
    }
    let phase = task.phase.lock().unwrap_or_else(|p| p.into_inner());
    if !matches!(*phase, TaskPhase::Finished { success: true }) {
        return Err("体检未正常完成，请查看本轮日志".into());
    }
    report.map_err(|_| "未能解析本轮体检结果，请查看本轮日志".into())
}

/// 日志走 stderr，命令等本轮引擎退出后直接返回 stdout 报告。
#[tauri::command]
async fn probe_sources(app: AppHandle, python: Option<String>) -> Result<ProbeReport, String> {
    let start = app.state::<TaskState>().begin(&engine_workdir())?;
    tauri::async_runtime::spawn_blocking(move || {
        validate_python(python.as_ref())?;
        let dir = user_sources_dir();
        let cleanup = app.state::<ProbeCleanup>();
        *cleanup.0.lock().unwrap_or_else(|err| err.into_inner()) = Some(HashMap::new());
        let args = probe_args(&dir);
        let (stdout, stderr) = launch_engine_task(&start, &args, python.as_ref())?;
        let last_output = Arc::new(Mutex::new(std::time::Instant::now()));
        let stream = ProbeLogStream { stream: stderr, last_output: last_output.clone() };
        let logs = spawn_log_reader(app.clone(), "download-log".into(), stream, Some(Arc::downgrade(&start.0)));
        let mut report = collect_probe_report(&start.0, stdout, logs, &last_output, std::time::Duration::from_secs(600))?;
        cleanup.filter_report(&dir, &disabled_sources_path(), &mut report, false)?;
        Ok(report)
    })
    .await
    .map_err(|err| format!("任务执行失败: {err}"))?
}

fn read_probe_cache(dir: &std::path::Path, fallback: &std::path::Path) -> Option<ProbeReport> {
    let mut best: Option<ProbeReport> = None;
    for base in [dir, fallback] {
        let Ok(raw) = std::fs::read_to_string(base.join(".probe.json")) else { continue };
        let Ok(mut report) = serde_json::from_str::<ProbeReport>(&raw) else { continue };
        // 不靠显示名猜文件。忽略旧版无映射的报告及已从磁盘移除的音源。
        report.sources.retain(|s| check_source_file(&s.file_name).is_ok() && dir.join(&s.file_name).is_file());
        if report.sources.is_empty() { continue; }
        report.cache_fallback = (base != dir).then_some(true);
        if best.as_ref().is_none_or(|old| report.probed_at > old.probed_at) {
            best = Some(report);
        }
    }
    best
}

fn disabled_sources_path() -> std::path::PathBuf {
    engine_workdir().join("source-state").join("disabled.json")
}

async fn source_state_task<T: Send + 'static>(
    app: AppHandle,
    operation: impl FnOnce(&ProbeCleanup, &std::path::Path, &std::path::Path) -> Result<T, String> + Send + 'static,
) -> Result<T, String> {
    tauri::async_runtime::spawn_blocking(move || {
        operation(&app.state::<ProbeCleanup>(), &user_sources_dir(), &disabled_sources_path())
    })
    .await
    .map_err(|err| format!("音源状态任务执行失败：{err}"))?
}

#[tauri::command]
async fn load_probe_cache(app: AppHandle) -> Result<Option<ProbeReport>, String> {
    source_state_task(app, |cleanup, dir, path| {
        let fallback = engine_workdir().join("lx-downloader-sources");
        let Some(mut report) = read_probe_cache(dir, &fallback) else { return Ok(None) };
        cleanup.filter_report(dir, path, &mut report, true)?;
        Ok((!report.sources.is_empty()).then_some(report))
    }).await
}

#[tauri::command]
async fn get_disabled_sources(app: AppHandle) -> Result<Vec<String>, String> {
    source_state_task(app, ProbeCleanup::disabled_names).await
}

#[tauri::command]
async fn disable_sources(app: AppHandle, names: Vec<String>) -> Result<source_disable::SourceDisableResult, String> {
    source_state_task(app, move |cleanup, dir, path| cleanup.disable(dir, path, names)).await
}

#[tauri::command]
async fn restore_sources(app: AppHandle, names: Vec<String>) -> Result<source_disable::SourceRestoreResult, String> {
    source_state_task(app, move |cleanup, dir, path| cleanup.restore(dir, path, names)).await
}

struct DeleteFailure {
    reason: String,
    access_denied: bool,
}

impl DeleteFailure {
    fn io(action: &str, error: std::io::Error) -> Self {
        let access_denied = is_file_busy(&error) || error.kind() == std::io::ErrorKind::WouldBlock;
        let mut reason = format!("{action}：{error}");
        if matches!(error.raw_os_error(), Some(32 | 33)) {
            reason.push_str("。请关闭占用文件的程序后重试");
        } else if access_denied {
            reason.push_str("。请检查文件和目录的删除权限或安全软件的拦截记录");
        }
        Self { reason, access_denied }
    }

    fn permanent(reason: impl Into<String>) -> Self {
        Self { reason: reason.into(), access_denied: false }
    }
}

/// 只处理 Windows 普通文件的只读属性，不跟随链接修改目标。
#[cfg(windows)]
fn clear_source_readonly(target: &std::path::Path) -> Result<Option<std::fs::Permissions>, DeleteFailure> {
    let metadata = std::fs::symlink_metadata(target).map_err(|e| DeleteFailure::io("无法读取文件属性", e))?;
    if !metadata.is_file() || !metadata.permissions().readonly() {
        return Ok(None);
    }
    let mut writable = metadata.permissions();
    #[expect(clippy::permissions_set_readonly_false, reason = "仅在 Windows 清除只读属性，Unix 不编译此函数")]
    writable.set_readonly(false);
    std::fs::set_permissions(target, writable).map_err(|e| DeleteFailure::io("无法清除只读属性", e))?;
    Ok(Some(metadata.permissions()))
}

fn remove_source_file(
    target: &std::path::Path,
    delete: impl FnOnce(&std::path::Path) -> std::io::Result<()>,
) -> Result<(), DeleteFailure> {
    #[cfg(windows)]
    let original = clear_source_readonly(target)?;
    if let Err(error) = delete(target) {
        let denied = error.raw_os_error() == Some(5);
        let mut failure = DeleteFailure::io("删除失败", error);
        if denied {
            // 必须在恢复只读属性之前取样，避免把恢复操作误判为失败原因。
            failure.reason.push_str(&format!("。失败后复查：{}", inspect_source_access(target)));
        }
        #[cfg(windows)]
        if let Some(permissions) = original {
            if let Err(e) = std::fs::set_permissions(target, permissions) {
                return Err(DeleteFailure::permanent(format!("{}。恢复只读属性失败：{e}", failure.reason)));
            }
        }
        return Err(failure);
    }
    // 即使系统调用成功，原路径也可能已被重新创建。不能重删新文件。
    match std::fs::symlink_metadata(target) {
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(()),
        Err(e) => Err(DeleteFailure::permanent(format!("无法确认删除结果：{e}"))),
        Ok(_) => Err(DeleteFailure::permanent("删除后原路径仍存在，请重新体检")),
    }
}

fn remove_manual_source(dir: &std::path::Path, name: String) -> Result<(), String> {
    check_source_file(&name)?;
    let target = dir.join(name);
    let attempt = || remove_source_file(&target, |path| std::fs::remove_file(path));
    let mut result = attempt();
    for delay in [80, 250, 600] {
        if !result.as_ref().is_err_and(|failure| failure.access_denied) { break; }
        std::thread::sleep(std::time::Duration::from_millis(delay));
        result = attempt();
    }
    result.map_err(|failure| failure.reason)
}

/// 只请求打开已有对象的权限。不开启删除标记，不改属性，不创建测试文件。
#[cfg(windows)]
fn inspect_delete_right(path: &std::path::Path) -> String {
    use std::os::windows::fs::OpenOptionsExt;
    const DELETE: u32 = 0x10000;
    const FILE_FLAG_OPEN_REPARSE_POINT: u32 = 0x0020_0000;
    match std::fs::File::options().access_mode(DELETE).custom_flags(FILE_FLAG_OPEN_REPARSE_POINT).open(path) {
        Ok(_) => "通过".into(),
        Err(e) => match e.raw_os_error() {
            Some(5) => "被拒绝（错误 5）".into(),
            Some(code @ (32 | 33)) => format!("被占用（错误 {code}）"),
            _ => format!("检查失败（{e}）"),
        },
    }
}

fn inspect_source_access(target: &std::path::Path) -> String {
    let metadata = match std::fs::symlink_metadata(target) {
        Ok(m) if m.is_file() => m,
        Ok(_) => return "不是普通文件，未检查删除权限".into(),
        Err(e) => return format!("无法读取文件属性（{e}）"),
    };
    let attribute = if metadata.permissions().readonly() { "只读" } else { "非只读" };
    #[cfg(windows)]
    return format!("{attribute}，文件删除权限{}", inspect_delete_right(target));
    #[cfg(not(windows))]
    format!("{attribute}，当前系统不支持 Windows 删除权限检查")
}

/// 统计下载目录 failed.txt 里的失败歌曲数，供前端决定是否显示「重试」按钮。
///
/// 必须 async + spawn_blocking：`resolve_engine` 首次运行会同步解压 41MB 引擎包，
/// 同步命令跑在主线程会冻结界面（本项目踩过的坑）。
#[tauri::command]
async fn count_failed(dir: Option<String>, python: Option<String>) -> Result<usize, String> {
    tauri::async_runtime::spawn_blocking(move || count_failed_blocking(dir, python))
        .await
        .map_err(|e| format!("任务执行失败: {e}"))?
}

fn count_failed_blocking(dir: Option<String>, python: Option<String>) -> Result<usize, String> {
    validate_python(python.as_ref())?;
    let mut args = vec!["--count-failed".to_string()];
    if let Some(d) = validate_failed_dir(dir.as_ref())? {
        args.push(d);
    }
    // 超时给 60s：首次运行需要解压引擎包，之后是毫秒级
    let text = run_engine_json(python.as_ref(), args, 60, "统计失败歌曲")?;
    let value: serde_json::Value =
        serde_json::from_str(&text).map_err(|e| format!("解析失败歌曲数量失败: {e}"))?;
    // 引擎返回 {"count":N,"dir":"..."}；字段缺失按 0 处理（没有清单是正常状态）
    Ok(value.get("count").and_then(|v| v.as_u64()).unwrap_or(0) as usize)
}

/// 只重试上次失败的歌：调用引擎的 `--retry-failed`，下载日志走同一个 "download-log" 事件。
///
/// 与 start_download 一样必须 async + spawn_blocking，否则会阻塞主线程。
#[tauri::command]
async fn retry_failed(
    app: AppHandle,
    dir: Option<String>,
    quality: String,
    workers: usize,
    fallback: bool,
    min_quality: Option<String>,
    python: Option<String>,
) -> Result<String, String> {
    let start = app.state::<TaskState>().begin(&engine_workdir())?;
    tauri::async_runtime::spawn_blocking(move || {
        retry_failed_blocking(app, start, dir, quality, workers, fallback, min_quality, python)
    })
    .await
    .map_err(|e| format!("任务执行失败: {e}"))?
}

#[allow(clippy::too_many_arguments)]
fn retry_failed_blocking(
    app: AppHandle,
    start: TaskStart,
    dir: Option<String>,
    quality: String,
    workers: usize,
    fallback: bool,
    min_quality: Option<String>,
    python: Option<String>,
) -> Result<String, String> {
    validate_python(python.as_ref())?;
    // quality 直接进 argv，必须做值域白名单（仅挡 `-` 前缀不足以防 `flac --dir X`）
    validate_quality(&quality)?;
    let dir_value = validate_failed_dir(dir.as_ref())?;
    if let Some(mq) = min_quality.as_deref().map(|s| s.trim()) {
        if !mq.is_empty() {
            reject_flag_prefix("min_quality", mq)?;
            validate_quality(mq)?;
        }
    }

    let mut args = vec!["--retry-failed".to_string()];
    if let Some(d) = &dir_value {
        // 显式传 --dir：让下载落点与失败清单目录一致。
        // 引擎侧也有兜底（未显式给 --dir 时取清单目录），两边都设防。
        args.push(d.clone());
        args.push("--dir".to_string());
        args.push(d.clone());
    }
    args.push("--quality".to_string());
    args.push(quality);
    if workers > 0 {
        args.push("--workers".to_string());
        args.push(workers.to_string());
    }
    if fallback {
        args.push("--fallback-quality".to_string());
        if let Some(mq) = min_quality {
            if !mq.trim().is_empty() {
                args.push("--min-quality".to_string());
                args.push(mq.trim().to_string());
            }
        }
    }
    spawn_task(app, start, args, python.as_ref())
}

/// 运行引擎并解析其 JSON 输出（取最后一行非空输出），供 search_songs / list_songs 复用。
fn run_engine_json(
    python: Option<&String>,
    args: Vec<String>,
    timeout_secs: u64,
    action: &str,
) -> Result<String, String> {
    let (program, prefix) = resolve_engine(python);
    let mut cmd = engine_command(&program);
    cmd.args(&prefix).args(&args);
    let out = match run_command_output(&mut cmd, timeout_secs) {
        Ok(Some(o)) => o,
        Ok(None) => return Err(format!("{action}超时（{timeout_secs}s），请稍后重试")),
        Err(e) => return Err(e),
    };
    let text = decode_line(&out.stdout);
    let stderr_text = decode_line(&out.stderr);
    if !out.status.success() {
        let msg = if text.trim().is_empty() { stderr_text } else { text };
        return Err(if msg.trim().is_empty() {
            format!("{action}失败")
        } else {
            msg.trim().to_string()
        });
    }
    // 引擎可能先打印提示行，JSON 一定在最后一行
    let line = text
        .lines()
        .rev()
        .map(|l| l.trim())
        .find(|l| !l.is_empty())
        .ok_or_else(|| format!("{action}没有返回结果"))?;
    if !line.starts_with('[') && !line.starts_with('{') {
        return Err(format!("{action}返回了非 JSON 内容: {}", line.chars().take(120).collect::<String>()));
    }
    Ok(line.to_string())
}

/// 读取持久化设置（GUI 启动时调用）。
///
/// 普通版与命令行共用设置。模拟包通过 engine_command 将设置保存在独立目录。
#[tauri::command]
async fn read_settings(python: Option<String>) -> Result<serde_json::Value, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let text = run_engine_json(python.as_ref(), vec!["--dump-config".into()], 30, "读取设置")?;
        serde_json::from_str(&text).map_err(|e| format!("设置解析失败: {e}"))
    })
    .await
    .map_err(|e| format!("任务执行失败: {e}"))?
}

/// 保存设置（GUI 修改后调用）。
///
/// 只把 GUI 真正管理的字段传下去；引擎侧还会再做一次白名单过滤，
/// 避免误传的键污染配置文件。
#[tauri::command]
async fn save_settings(
    patch: serde_json::Value,
    python: Option<String>,
) -> Result<serde_json::Value, String> {
    let payload = serde_json::to_string(&patch).map_err(|e| format!("设置序列化失败: {e}"))?;
    tauri::async_runtime::spawn_blocking(move || {
        let text = run_engine_json(
            python.as_ref(),
            vec!["--save-config".into(), payload],
            30,
            "保存设置",
        )?;
        serde_json::from_str(&text).map_err(|e| format!("设置解析失败: {e}"))
    })
    .await
    .map_err(|e| format!("任务执行失败: {e}"))?
}

/// 启动痕迹：在 `main()` 的第一行调用。
///
/// 存在的理由很具体：曾出现过「进程活着、窗口没了、连 startup.log 都没写」的
/// 情况，无法判断到底是没进 `run()`，还是进了但写日志失败。这里用两条相互
/// 独立的痕迹（EXE 同级 + %LOCALAPPDATA%）交叉验证，并且都只做「追加一行」，
/// 不依赖任何第三方初始化。
pub fn record_boot_trace() {
    let stamp = now_string();
    // 痕迹 1：EXE 同级目录（不依赖任何环境变量）
    if let Ok(exe) = std::env::current_exe() {
        if let Some(dir) = exe.parent() {
            let probe = startup_log_probe("main() 已进入");
            let line = format!("[{stamp}] main() 已进入 | startup_log={probe}\n");
            let _ = std::fs::OpenOptions::new()
                .create(true)
                .append(true)
                .open(dir.join("lx-boot-trace.log"))
                .and_then(|mut f| std::io::Write::write_all(&mut f, line.as_bytes()));
        }
    }
    // 痕迹 2：标准启动日志
    startup_log("main() 已进入");
}

/// 诊断用：执行与 `startup_log` 相同的一串动作，但把每一步的结果串成文本返回，
/// 供启动痕迹记录。只为定位「日志为什么没写出来」这类问题，正常路径不受影响。
fn startup_log_probe(msg: &str) -> String {
    let Some(path) = startup_log_path() else {
        return "无法解析 LOCALAPPDATA".to_string();
    };
    let mut steps = vec![format!("path={}", path.display())];
    if let Some(dir) = path.parent() {
        match std::fs::create_dir_all(dir) {
            Ok(()) => steps.push("mkdir=ok".to_string()),
            Err(e) => steps.push(format!("mkdir=ERR({})", e.kind())),
        }
    }
    let line = format!("[{}] {}\n", now_string(), msg);
    match std::fs::OpenOptions::new().create(true).append(true).open(&path) {
        Ok(mut f) => match std::io::Write::write_all(&mut f, line.as_bytes()) {
            Ok(()) => steps.push("write=ok".to_string()),
            Err(e) => steps.push(format!("write=ERR({})", e.kind())),
        },
        Err(e) => steps.push(format!("open=ERR({})", e.kind())),
    }
    steps.join(" ")
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    startup_log(&format!(
        "===== 启动 ===== exe={} WebView2={}",
        std::env::current_exe().map(|p| p.display().to_string()).unwrap_or_else(|_| "?".into()),
        webview2_runtime_info(),
    ));

    let result = build_app().run(tauri::generate_context!());

    // 走到这里说明事件循环已经结束。正常关窗时 Ok(())；WebView2 起不来时
    // tauri 会把错误原样返回（窗口已在几百毫秒内被销毁），此时必须留下现场，
    // 而不是像以前那样 panic 到一个没人看得见的地方。
    if let Err(err) = result {
        let msg = format!("{err}");
        let detail = format!("{err:?}");
        startup_log(&format!("[致命] 应用启动失败: {msg}"));
        startup_log(&format!("[致命] 详细: {detail}"));
        startup_log(&format!("[致命] WebView2 运行时: {}", webview2_runtime_info()));
        show_fatal_dialog(
            "落雪音乐下载器 启动失败",
            &format!(
                "界面内核（Microsoft Edge WebView2）初始化失败，程序无法显示窗口。\n\n\
                 错误信息：{msg}\n\n\
                 常见原因与处理：\n\
                 1) WebView2 运行时缺失或损坏 —— 打开 https://developer.microsoft.com/microsoft-edge/webview2/ \
                 下载「Evergreen Standalone Installer」安装后重试；\n\
                 2) 安全软件（火绒/卡巴斯基等）拦截了 WebView2 子进程 —— 将本程序与 msedgewebview2.exe 加入信任区；\n\
                 3) 系统时间异常或用户配置目录无写权限。\n\n\
                 诊断日志：{}",
                startup_log_path().map(|p| p.display().to_string()).unwrap_or_else(|| "（无法定位）".into())
            ),
        );
        // 显式退出：此时已经没有窗口，继续挂着只会变成一个「任务管理器里能看到、
        // 但界面上怎么点都没反应」的僵尸进程。
        std::process::exit(1);
    }
    startup_log("===== 正常退出 =====");
}

// 两种操作都要收到关窗通知。任何一个仍在收尾时，等它完成后再关窗。
fn defer_main_close(updates: &UpdateDownloads, sync: &sync::SyncState) -> bool {
    let updating = updates.defer_close();
    let syncing = sync.defer_close();
    updating || syncing
}

/// 组装 Tauri 应用。
///
/// 主窗口**不**在 tauri.conf.json 里创建（那里是 `"create": false`），
/// 而是放到 setup 里手工建：只有这样，WebView2 初始化失败才能被这里捕获、
/// 写进 startup.log 并弹框，而不是在启动阶段把窗口建一半又拆掉。
fn build_app() -> tauri::Builder<tauri::Wry> {
    // 单实例保护必须**第一个**注册：
    // 插件在自己的 setup 里抢占命名互斥体，抢不到就说明已有实例在跑——
    // 它会把命令行转发给已有实例，然后立刻 process::exit(0)。
    // 这个时机早于本应用的 setup，所以第二个进程既不会建窗口，也不会碰
    // WebView2 profile（那正是 ERROR_BUSY 0x800700AA 与「两个实例同时下载、
    // 互相覆盖输出文件」的来源）。
    tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _argv, _cwd| {
            // 走到这里说明用户又双击了一次：把已有窗口叫到前台即可。
            match app.get_webview_window("main") {
                Some(w) => {
                    let _ = w.unminimize();
                    let _ = w.show();
                    let _ = w.set_focus();
                    startup_log("单实例：检测到重复启动，已聚焦现有窗口");
                }
                None => {
                    // 首个实例可能还在建窗（setup 尚未完成），此时只留痕，不弹框。
                    startup_log("[警告] 单实例：检测到重复启动，但主窗口尚不存在");
                }
            }
        }))
        .plugin(tauri_plugin_opener::init())
        .plugin(tauri_plugin_dialog::init())
        .manage(TaskState::default())
        .manage(ProbeCleanup::default())
        .manage(sync::SyncState::default())
        .manage(UpdateDownloads::default())
        .manage(LocationState::default())
        .on_window_event(|window, event| {
            if let tauri::WindowEvent::CloseRequested { api, .. } = event {
                if window.label() == "main"
                    && defer_main_close(&window.state::<UpdateDownloads>(), &window.state::<sync::SyncState>())
                {
                    api.prevent_close();
                }
            }
        })
        .invoke_handler(tauri::generate_handler![
            list_playlists,
            sync::sync_playlists,
            sync::cancel_sync,
            start_download,
            stop_task,
            set_task_paused,
            get_sources_dir,
            list_sources,
            import_source,
            remove_source,
            is_task_running,
            get_source_order,
            set_source_order,
            find_lx_desktop_api,
            import_lx_desktop_sources,
            search_songs,
            list_songs,
            download_songs,
            retry_failed,
            count_failed,
            probe_sources,
            load_probe_cache,
            get_disabled_sources,
            disable_sources,
            restore_sources,
            app_version,
            check_update,
            download_update,
            cancel_update,
            export_songs,
            save_text_file,
            read_settings,
            save_settings,
            engine_status,
            engine_progress,
            diagnostics_report,
            last_download_location,
            reveal_in_explorer
        ])
        .setup(|app| {
            create_main_window(app)?;
            // 先把主窗口的 HWND 缓存下来（此刻窗口刚建好、句柄有效），
            // 看门狗后续只用 Win32 直查它，不再经过 Tauri 的消息往返。
            let main_hwnd = app
                .get_webview_window("main")
                .and_then(|w| w.hwnd().ok())
                .map(|h| h.0 as isize);
            if main_hwnd.is_none() {
                startup_log("[警告] 无法获取主窗口 HWND，看门狗退化为按窗口表判断");
            }
            spawn_startup_watchdog(app.handle().clone(), main_hwnd);
            // 后台顺手清掉「上一次落在别的数据目录」遗留的引擎副本（约 100MB）
            spawn_orphan_engine_cleanup();
            Ok(())
        })
}

/// 启动看门狗：把「窗口悄悄消失、进程却还活着」这个最恶心的故障变成明确报错。
///
/// 为什么光靠 `run()` 的返回值不够：WebView2 的初始化是**异步**的。
/// `WebviewWindowBuilder::build()` 会在几百毫秒内返回 Ok（窗口确实建出来了），
/// 之后浏览器进程才在后台启动并失败。wry 收到失败回调后销毁窗口，但 Tauri 的
/// 事件循环并不会因此退出——于是进程就带着 0 个窗口无限空转：
/// 任务管理器里看得到，界面上什么都没有，用户称之为「闪退」。
///
/// 这个线程在窗口建好之后启动，若在超时内发现主窗口不见了，就直接
/// 写日志 + 弹框 + 退出。宁可给一个明确错误，也不要留一个看不见的僵尸进程。
fn spawn_startup_watchdog(app: AppHandle, main_hwnd: Option<isize>) {
    // 期限：正常机器上 WebView2 首帧通常 < 1s；给足 10s 兼容冷启动与慢盘。
    // （debug 构建允许用环境变量缩短，仅为自动化验证服务，正式包不受影响）
    let budget = {
        #[cfg(debug_assertions)]
        {
            std::env::var("LX_WATCHDOG_MS")
                .ok()
                .and_then(|v| v.trim().parse::<u64>().ok())
                .map(std::time::Duration::from_millis)
                .unwrap_or(std::time::Duration::from_secs(10))
        }
        #[cfg(not(debug_assertions))]
        {
            std::time::Duration::from_secs(10)
        }
    };
    startup_log(&format!(
        "看门狗：开始监控（期限 {}ms，主窗口 HWND={}）",
        budget.as_millis(),
        main_hwnd.map(|h| format!("0x{h:x}")).unwrap_or_else(|| "未知".into())
    ));

    std::thread::spawn(move || {
        let start = std::time::Instant::now();
        let mut seen_visible = false;
        loop {
            std::thread::sleep(std::time::Duration::from_millis(250));
            // 只用 Win32 直查句柄：不发消息、不阻塞、不依赖 tao 的窗口表。
            // Tauri 的 is_visible()/hwnd() 都会往事件循环发消息并无超时地等回包，
            // 窗口真的消失时那条消息永远没有应答，会把看门狗线程本身卡死。
            let observation = WatchdogObservation {
                hwnd_known: main_hwnd.is_some(),
                hwnd_alive: main_hwnd.map(hwnd_is_alive).unwrap_or(true),
                hwnd_visible: main_hwnd.map(hwnd_is_visible).unwrap_or(false),
                registered: app.get_webview_window("main").is_some(),
                seen_visible,
                deadline_passed: start.elapsed() >= budget,
            };
            match judge_watchdog(observation) {
                WatchdogVerdict::KeepWatching => continue,
                WatchdogVerdict::Healthy => {
                    seen_visible = true;
                    if observation.deadline_passed {
                        startup_log(&format!(
                            "看门狗：主窗口稳定存在（已观察 {}ms，可见），退出监控",
                            start.elapsed().as_millis()
                        ));
                        return;
                    }
                }
                WatchdogVerdict::ClosedByUser => {
                    // 窗口曾经正常显示过，之后不可见/消失 —— 这是用户自己关窗，
                    // 属于正常退出路径，绝不能弹「启动失败」。
                    startup_log(&format!(
                        "看门狗：主窗口在可见之后消失（用户关闭），不判定为启动失败（已观察 {}ms）",
                        start.elapsed().as_millis()
                    ));
                    return;
                }
                WatchdogVerdict::StartupFailed => {
                    startup_log(&format!(
                        "[致命] 看门狗：主窗口从未可见（已观察 {}ms，registered={} hwnd_alive={} hwnd_visible={}）",
                        start.elapsed().as_millis(),
                        observation.registered,
                        observation.hwnd_alive,
                        observation.hwnd_visible
                    ));
                    startup_log(&format!("[致命] WebView2 运行时: {}", webview2_runtime_info()));
                    show_fatal_dialog(
                        "落雪音乐下载器 启动失败",
                        &format!(
                            "窗口没能显示出来：界面内核（Microsoft Edge WebView2）初始化失败。\n\n\
                             请按下面顺序排查：\n\
                             1) 修复 WebView2 运行时：到 https://developer.microsoft.com/microsoft-edge/webview2/ \
                             下载「Evergreen Standalone Installer」安装后重启本程序；\n\
                             2) 安全软件（火绒 / 卡巴斯基 / ReasonLabs 等）拦截了 msedgewebview2.exe —— \
                             把本程序与 msedgewebview2.exe 加入信任区；\n\
                             3) 若上面都无效，请把诊断日志发给开发者：\n{}\n\n\
                             （程序会保留日志并自动退出，不会在后台残留进程。）",
                            startup_log_path().map(|p| p.display().to_string()).unwrap_or_else(|| "（无法定位）".into())
                        ),
                    );
                    std::process::exit(1);
                }
            }
        }
    });
}

/// 看门狗一次采样的观察结果（纯数据，不含任何 Tauri 类型，便于单测）。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct WatchdogObservation {
    /// 启动时是否成功拿到主窗口 HWND（拿不到就只能退化为按窗口表判断）
    hwnd_known: bool,
    /// 该 HWND 是否仍指向本进程的有效窗口（IsWindow + 属主进程校验）
    hwnd_alive: bool,
    /// 该 HWND 当前是否可见（IsWindowVisible；最小化仍算可见）
    hwnd_visible: bool,
    /// Tauri 窗口表里是否还有 "main"（旧判据，已证明不可信，仅用于日志与退化模式）
    registered: bool,
    /// 此前是否已经观察到过窗口可见
    seen_visible: bool,
    /// 是否已到监控期限
    deadline_passed: bool,
}

/// 看门狗的判定结果。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum WatchdogVerdict {
    /// 还不能下结论，继续监控
    KeepWatching,
    /// 窗口确实可见：健康
    Healthy,
    /// 窗口曾经可见、现在不可见/已消失 → 用户关窗，正常退出，**不许报错**
    ClosedByUser,
    /// 窗口从未可见 → 启动失败（弹框 + 退出码 1）
    StartupFailed,
}

/// 看门狗的核心判据（纯函数，可单测）。
///
/// 设计依据来自 2026-11-22 的最小复现实测（一次性 debug 探针在 HWND 销毁的同一帧
/// 采样，结论落地后探针已删除）：
///
/// | 现场                        | get_webview_window | IsWindow | IsWindowVisible |
/// |-----------------------------|--------------------|----------|-----------------|
/// | 窗口健在且可见              | Some               | true     | true            |
/// | 窗口被销毁（WebView2 失败） | Some（陈旧记录）   | false    | false           |
/// | 窗口还在但不可见            | Some               | true     | false           |
///
/// 结论：get_webview_window("main").is_some() 完全无法区分这三种情况，
/// 它只能回答「窗口表里有没有这条记录」；真正可信的是句柄本身的状态。
/// 2026-11-22 的复现里，旧判据在「窗口不可见」时会打印「主窗口稳定存在，退出监控」，
/// 这正是现场「进程活着、窗口没了、却不报错」的直接原因。
///
/// 防误报：只要**曾经**看到过窗口可见，之后消失就一律按「用户关窗」处理，
/// 绝不弹「启动失败」——用户 10 秒内主动关窗是很常见的动作。
fn judge_watchdog(o: WatchdogObservation) -> WatchdogVerdict {
    if !o.hwnd_known {
        // 退化模式：拿不到 HWND 时只能沿用窗口表判据。只有明确「窗口表里也没了」
        // 且期限已到才判失败，避免因为一条未知信息就误报。
        if o.registered {
            // 表里还在：无法进一步判断，期限到了就当健康退出（不误报为先）
            return if o.deadline_passed { WatchdogVerdict::Healthy } else { WatchdogVerdict::KeepWatching };
        }
        return if o.deadline_passed { WatchdogVerdict::StartupFailed } else { WatchdogVerdict::KeepWatching };
    }
    if o.hwnd_alive && o.hwnd_visible {
        return WatchdogVerdict::Healthy;
    }
    if o.seen_visible {
        // 曾经可见 → 用户关窗/隐藏，正常路径
        return WatchdogVerdict::ClosedByUser;
    }
    if !o.hwnd_alive {
        // 句柄已死且从未可见 → WebView2 在异步初始化阶段挂掉，立即判失败
        return WatchdogVerdict::StartupFailed;
    }
    if o.deadline_passed {
        // 窗口活着但从来没显示出来 → 同样是启动失败
        return WatchdogVerdict::StartupFailed;
    }
    WatchdogVerdict::KeepWatching
}
/// 创建主窗口（含 WebView2）。
///
/// 相比「让 tauri.conf.json 自动建窗」，这里多了两条救命逻辑：
///
/// 1. **失败可诊断**：错误原样向上抛，由 `run()` 写日志 + 弹框；
/// 2. **失败可自愈**：WebView2 的用户数据目录（EBWebView）一旦损坏或残留了
///    半死的状态，后续每次启动都会在 CreateCoreWebView2Controller 阶段失败，
///    表现为「窗口闪一下就消失」。这里检测到首次建窗失败后，把该目录改名备份，
///    再用一个全新的干净目录重试一次——用户无感，也不需要手动删缓存。
fn create_main_window(app: &mut tauri::App) -> Result<(), Box<dyn std::error::Error>> {
    let config = app
        .config()
        .app
        .windows
        .iter()
        .find(|w| w.label == "main")
        .or_else(|| app.config().app.windows.first())
        .cloned()
        .ok_or("tauri.conf.json 里没有配置任何窗口")?;

    // WebView2 的数据目录也必须可写，否则浏览器进程起不来、窗口会在
    // 几百毫秒后被销毁（表现即「闪退」）。默认位置在 AppData 下，若实测
    // 不可写就显式改到可写的数据根目录去。
    let data_dir = webview2_data_dir();
    startup_log(&format!("WebView2 数据目录: {}", data_dir.display()));

    // 第一次：正常路径
    match tauri::WebviewWindowBuilder::from_config(app.handle(), &config)?
        .data_directory(data_dir.clone())
        .build()
    {
        Ok(_) => {
            startup_log("主窗口创建成功");
            return Ok(());
        }
        Err(err) => {
            startup_log(&format!("[警告] 首次创建主窗口失败: {err}（详细: {err:?}）"));
            let msg = format!("{err}");
            // 只有「WebView2 层面」的失败才值得清缓存重试；窗口标签重复之类的
            // 配置错误重试多少次都一样。
            if !is_webview_recoverable(&msg) {
                return Err(Box::new(err));
            }
            reset_webview_data_dir()?;
        }
    }

    // 第二次：换一个干净的数据目录重试
    let retry_dir = data_root().join(format!(
        "webview2-retry-{}",
        now_string().replace([' ', ':', '-', '.'], "")
    ));
    match tauri::WebviewWindowBuilder::from_config(app.handle(), &config)?
        .data_directory(retry_dir)
        .build()
    {
        Ok(_) => {
            startup_log("主窗口创建成功（已自动重置 WebView2 数据目录）");
            Ok(())
        }
        Err(err) => {
            startup_log(&format!("[致命] 重置后仍无法创建主窗口: {err}（详细: {err:?}）"));
            Err(Box::new(err))
        }
    }
}

/// 这个错误是否属于「清掉 WebView2 用户数据目录后可能自愈」的那一类。
fn is_webview_recoverable(msg: &str) -> bool {
    const HINTS: [&str; 6] = [
        "0x800700AA", // ERROR_BUSY：用户数据目录被上一个半死进程占着
        "0x8007000D", // ERROR_INVALID_DATA：目录里的 profile 已损坏
        "0x80070005", // ERROR_ACCESS_DENIED：残留文件的 ACL 坏了
        "0x8007139F", // ERROR_INVALID_STATE
        "WebView2",
        "webview",
    ];
    HINTS.iter().any(|h| msg.to_ascii_lowercase().contains(&h.to_ascii_lowercase()))
}

/// 选择 WebView2 的数据目录（profile 存放处）。
///
/// 默认沿用 Tauri 的位置（`%LOCALAPPDATA%\<identifier>\EBWebView`），
/// 但**先实测可写**：不可写就直接换到 `data_root()/webview2`。
/// 这一步是「闪退」的关键防线——profile 建不出来时，
/// CreateCoreWebView2Controller 必然失败，窗口随即被销毁。
fn webview2_data_dir() -> std::path::PathBuf {
    if cfg!(feature = "update-preview") {
        return data_root().join("webview2");
    }
    if let Some(local) = std::env::var_os("LOCALAPPDATA") {
        let app_dir = std::path::PathBuf::from(local).join("com.lxmusic.downloader");
        if dir_is_writable(&app_dir) {
            return app_dir.join("EBWebView");
        }
    }
    data_root().join("webview2")
}

/// 把 WebView2 用户数据目录挪走（不删除，留作排查），下次启动会自动重建。
///
/// 目录位置固定为 `%LOCALAPPDATA%\<identifier>\EBWebView`，其中 identifier
/// 取自 tauri.conf.json（com.lxmusic.downloader）。改名而不是删除：万一是
/// 我们判断错了，用户还能把备份目录改回来。
fn reset_webview_data_dir() -> Result<(), Box<dyn std::error::Error>> {
    let target = webview2_data_dir();
    if !target.exists() {
        startup_log("WebView2 数据目录不存在，无需重置");
        return Ok(());
    }
    let stamp = now_string().replace([' ', ':', '-', '.'], "");
    let backup = target.with_file_name(format!("EBWebView.bak-{stamp}"));
    match std::fs::rename(&target, &backup) {
        Ok(()) => {
            startup_log(&format!("已重置 WebView2 数据目录 → {}", backup.display()));
            let _ = std::fs::create_dir_all(&target);
            Ok(())
        }
        Err(err) => {
            // 挪不动通常是还有 msedgewebview2.exe 占着。此时把「挪不走」本身
            // 记下来，仍然继续重试一次——万一只是个别文件被占用也可能成功。
            startup_log(&format!("[警告] 重置 WebView2 数据目录失败: {err}"));
            Ok(())
        }
    }
}

// ============ 原生窗口句柄探测（看门狗判据的基础） ============
//
// 为什么不用 Tauri 的 is_visible() / hwnd() 做看门狗判据：
// 这两个方法在 tauri-runtime-wry 里都是 window_getter!，也就是「往事件循环
// 发一条消息，然后 rx.recv() 无超时地等回包」。一旦窗口已经从 tao 的窗口表里
// 消失，事件循环会直接跳过这条消息（没有窗口可处理），**永远不回包** ——
// 在后台线程里调用它的结果不是「返回 false」，而是「永久阻塞」。
// 看门狗线程一旦卡在这里，就再也不会弹框、不会退出进程，比原来的 bug 更糟。
//
// 因此判据只用 Win32 直查句柄：不发消息、不阻塞、不依赖 tao 的内部状态。

/// 句柄是否仍然指向本进程中的一个真实窗口。
///
/// 只判 IsWindow 不够：HWND 会被系统回收复用，窗口销毁后同一个数值
/// 可能已经被别的窗口占用。所以再核对一次属主进程 ID。
#[cfg(windows)]
fn hwnd_is_alive(hwnd: isize) -> bool {
    extern "system" {
        fn IsWindow(hwnd: *mut core::ffi::c_void) -> i32;
        fn GetWindowThreadProcessId(hwnd: *mut core::ffi::c_void, pid: *mut u32) -> u32;
    }
    if hwnd == 0 {
        return false;
    }
    let h = hwnd as *mut core::ffi::c_void;
    unsafe {
        if IsWindow(h) == 0 {
            return false;
        }
        let mut pid = 0u32;
        GetWindowThreadProcessId(h, &mut pid);
        pid == std::process::id()
    }
}

#[cfg(not(windows))]
fn hwnd_is_alive(_hwnd: isize) -> bool {
    true
}

/// 句柄是否存在且当前可见（最小化时 WS_VISIBLE 仍在，仍算「可见」）。
#[cfg(windows)]
fn hwnd_is_visible(hwnd: isize) -> bool {
    extern "system" {
        fn IsWindowVisible(hwnd: *mut core::ffi::c_void) -> i32;
    }
    if hwnd == 0 {
        return false;
    }
    unsafe { IsWindowVisible(hwnd as *mut core::ffi::c_void) != 0 }
}

#[cfg(not(windows))]
fn hwnd_is_visible(_hwnd: isize) -> bool {
    true
}

#[cfg(test)]
mod tests {
    use super::*;

    // ===== 命令行注入防护 =====

    #[test]
    fn reject_flag_prefix_blocks_dash() {
        assert!(reject_flag_prefix("歌单", "-rf").is_err());
        assert!(reject_flag_prefix("歌单", "  --db").is_err());
    }

    #[test]
    fn reject_flag_prefix_allows_normal_values() {
        assert!(reject_flag_prefix("歌单", "love").is_ok());
        assert!(reject_flag_prefix("目录", r"D:\Music").is_ok());
        assert!(reject_flag_prefix("歌单", "").is_ok());
    }

    // ===== 音质白名单（argv 注入防护）=====

    #[test]
    fn validate_quality_accepts_known_tiers() {
        for q in ["128k", "192k", "320k", "flac", "flac24bit"] {
            assert!(validate_quality(q).is_ok(), "{q}");
        }
        // 空值代表「用引擎默认值」
        assert!(validate_quality("").is_ok());
    }

    #[test]
    fn validate_quality_rejects_flag_injection() {
        // 这是本项目最重要的一条注入防护：只挡 `-` 前缀不足以防住这种值，
        // 因为它不以 `-` 开头，却会被 argparse 拆成 "--dir <任意目录>"。
        assert!(validate_quality("flac --dir C:\\Windows\\System32").is_err());
        assert!(validate_quality("flac --db D:\\evil.db").is_err());
        assert!(validate_quality("320k extra").is_err());
        assert!(validate_quality("--quality").is_err());
    }

    #[test]
    fn validate_quality_rejects_unknown() {
        assert!(validate_quality("999k").is_err());
        assert!(validate_quality("flac ").is_ok(), "首尾空白应被容忍");
    }

    // ===== 落点标记（引擎 ##LOCATION## 行）=====

    #[test]
    fn structured_stream_events_are_recognized() {
        assert_eq!(
            structured_event_for(r#"##TASK## {"taskId":"1-primary","outcome":"fail"}"#),
            Some(("download-task", r#"{"taskId":"1-primary","outcome":"fail"}"#))
        );
        assert_eq!(
            structured_event_for(r#"##STAGE## {"stage":"linkFetch","text":"等待音源响应"}"#),
            Some(("download-stage", r#"{"stage":"linkFetch","text":"等待音源响应"}"#))
        );
        assert_eq!(
            structured_event_for(r#"##SUMMARY## {"success":1}"#),
            Some(("download-summary", r#"{"success":1}"#))
        );
        // 进度、落点、普通日志不能误判成结构化任务事件
        assert!(structured_event_for(r#"##PROGRESS## {"done":1}"#).is_none());
        assert!(structured_event_for(r#"##LOCATION## {"requested":"D:\\dl"}"#).is_none());
        assert!(structured_event_for("[失败] 普通日志").is_none());
        assert!(structured_event_for("##TASK## ").is_some());
    }

    #[test]
    fn parse_location_marker_reads_engine_payload() {
        // 与 Python 侧 build_location_marker 的输出逐字节对齐（JSON 里的反斜杠是转义的）
        let line = r#"##LOCATION## {"requested":"C:\\Music\\落雪音乐下载","actual":"D:\\dl","reason":"[WinError 5] 拒绝访问。","fallback":true,"inTemp":false}"#;
        let loc = parse_location_marker(line).expect("必须能解析引擎的落点行");
        assert_eq!(loc.requested, r"C:\Music\落雪音乐下载");
        assert_eq!(loc.actual, r"D:\dl");
        assert_eq!(loc.reason, "[WinError 5] 拒绝访问。");
        assert!(loc.fallback);
        assert!(!loc.in_temp);
        assert!(loc.is_diverted(), "回退时界面必须告警");
    }

    #[test]
    fn parse_location_marker_ignores_unrelated_lines() {
        // 普通日志行、进度行都不能被误判（否则横幅会在正常下载时乱闪）
        assert!(parse_location_marker(r"[警告] 预检未通过：C:\Music").is_none());
        assert!(parse_location_marker(r#"##PROGRESS## {"done":1}"#).is_none());
        assert!(parse_location_marker("##LOCATION## ").is_none(), "空载荷应视为无效");
        assert!(parse_location_marker("##LOCATION## {坏掉的 json").is_none());
    }

    #[test]
    fn parse_location_marker_tolerates_missing_optional_fields() {
        // 引擎未来若精简字段，界面不能整个崩掉或误报回退
        let loc = parse_location_marker(r#"##LOCATION## {"requested":"D:\\dl","actual":"D:\\dl"}"#)
            .expect("最小载荷也要能解析");
        assert_eq!(loc.reason, "");
        assert!(!loc.fallback);
        assert!(!loc.in_temp);
        assert!(!loc.is_diverted(), "落点与设置一致时不应告警");
    }

    #[test]
    fn is_diverted_ignores_path_spelling_differences() {
        // 同一个目录的写法差异（尾斜杠、大小写、斜杠方向）不算「换了目录」
        let mk = |req: &str, act: &str| DownloadLocation {
            requested: req.to_string(),
            actual: act.to_string(),
            reason: String::new(),
            fallback: false,
            in_temp: false,
        };
        assert!(!mk(r"D:\Music", "d:\\music\\").is_diverted());
        assert!(!mk(r"D:\Music", r"D:\Music").is_diverted());
        assert!(!mk("D:/Music", r"D:\Music").is_diverted());
        assert!(mk(r"D:\Music", r"E:\Music").is_diverted());
    }

    #[test]
    fn reveal_in_explorer_rejects_missing_dir() {
        assert!(reveal_in_explorer("  ".into()).unwrap_err().contains("未指定下载目录"));
        // 不能静默失败：目录不存在时要给出可读错误（界面上直接显示）
        let err = reveal_in_explorer(r"Z:\definitely-not-here-8f3a".to_string())
            .expect_err("不存在的目录必须报错");
        assert!(err.contains("目录不存在"), "{err}");
    }

    /// 测试用临时根目录：放在 target 下而不是 %TEMP%。
    /// DSH 沙箱里由助手拉起的进程写不了 %TEMP%，用它会得到假失败。
    fn test_scratch(tag: &str) -> std::path::PathBuf {
        let base = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("target")
            .join("test-scratch")
            .join(format!("{tag}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&base);
        std::fs::create_dir_all(&base).expect("创建测试目录");
        base
    }

    #[test]
    fn database_arg_distinguishes_auto_discovery_from_saved_cli_settings() {
        assert_eq!(database_arg(None).unwrap(), "--db=");
        assert_eq!(database_arg(Some("  ")).unwrap(), "--db=");
        assert_eq!(database_arg(Some(" D:/My Music/list.lxmc ")).unwrap(), "--db=D:/My Music/list.lxmc");
        assert!(database_arg(Some(" --list")).is_err());
    }

    #[test]
    fn engine_keeps_desktop_appdata_separate_from_downloader_settings() {
        let cmd = engine_command("lx_music_downloader.exe");
        assert_eq!(cmd.get_current_dir(), Some(data_root().as_path()));
        assert!(!cmd.get_envs().any(|(key, _)| key == "APPDATA" || key == "LOCALAPPDATA"));
        let (_, preview) = cmd.get_envs()
            .find(|(key, _)| *key == "LX_DOWNLOADER_PREVIEW_DIR").unwrap();
        if cfg!(feature = "update-preview") {
            assert_eq!(preview, Some(data_root().as_os_str()));
            assert_eq!(user_sources_dir(), data_root().join("lx-downloader-sources"));
        } else {
            assert!(preview.is_none());
        }
    }

    #[test]
    fn remote_update_cannot_enable_preview() {
        let info: UpdateInfo = serde_json::from_str(
            r#"{"ok":true,"latest":"1.2.1","preview":true}"#
        ).unwrap();
        assert!(info.ok);
        assert!(!info.preview);
    }

    #[cfg(feature = "update-preview")]
    #[test]
    fn update_preview_is_offline_and_isolated() {
        let info = tauri::async_runtime::block_on(check_update(None)).unwrap();
        assert!(info.ok && info.preview);
        assert_eq!(info.latest, "1.2.3");
        assert!(info.download_url.is_empty() && info.page_url.is_empty());
        assert!(data_root_candidates().iter().all(|dir| dir.ends_with("update-preview")));
        assert_eq!(webview2_data_dir(), data_root().join("webview2"));
    }

    #[test]
    fn update_cancellation_is_scoped_and_stops_before_save() {
        let state = UpdateDownloads::default();
        assert!(!state.cancel(1));
        let first = state.begin(1).unwrap();
        assert!(state.begin(2).is_err());
        assert!(state.cancel(1));
        assert_eq!(first.begin_save().unwrap_err(), UPDATE_CANCELLED);
        drop(first);
        let retry = state.begin(2).unwrap();
        assert!(!state.cancel(1));
        assert!(!retry.cancelled());
        retry.begin_save().unwrap();
        assert!(!state.cancel(2));
        assert!(state.begin(3).is_err());
    }

    #[test]
    fn update_close_waits_for_transfer_cleanup_and_blocks_restarts() {
        let state = UpdateDownloads::default();
        let job = state.begin(1).unwrap();
        assert!(state.defer_close());
        assert!(job.cancelled());
        assert!(state.defer_close());
        assert_eq!(job.begin_save().unwrap_err(), UPDATE_CANCELLED);
        assert!(state.finish(job));
        assert!(state.begin(2).is_err());
        assert!(!state.defer_close());
    }

    #[test]
    fn update_close_preserves_save_and_idle_close_does_not_wait() {
        let state = UpdateDownloads::default();
        let job = state.begin(1).unwrap();
        assert!(!state.finish(job));
        let saving = state.begin(2).unwrap();
        saving.begin_save().unwrap();
        assert!(state.defer_close());
        assert!(!saving.cancelled());
        assert!(state.finish(saving));
        assert!(!state.defer_close());

        let idle = UpdateDownloads::default();
        assert!(!idle.defer_close());
        assert!(idle.begin(1).is_err());
    }

    #[cfg(windows)]
    fn stalled_update(cancel: bool) {
        use std::io::Write;
        use std::net::TcpListener;
        use std::time::Duration;

        // 只用回环地址模拟已开始但不再传输的响应。真实更新命令仍限定 HTTPS。
        let base = test_scratch(if cancel { "cancel-update" } else { "stall-update" });
        let target = base.join("original.exe");
        std::fs::write(&target, b"original").unwrap();
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}/fixture", listener.local_addr().unwrap());
        listener.set_nonblocking(true).unwrap();
        let server = std::thread::spawn(move || {
            let mut conn = None;
            wait_until(|| {
                conn = listener.accept().ok();
                conn.is_some()
            });
            let (mut stream, _) = conn.unwrap();
            stream.set_nonblocking(false).unwrap();
            stream.set_read_timeout(Some(Duration::from_secs(8))).unwrap();
            let mut request = [0u8; 2048];
            assert!(stream.read(&mut request).unwrap() > 0);
            stream.write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 2000000\r\n\r\n").unwrap();
            stream.write_all(&[0x55; 65536]).unwrap();
            // 若子进程遗留，这里会等到超时。
            match stream.read(&mut request) {
                Ok(0) => {}
                Err(e) if e.kind() == std::io::ErrorKind::ConnectionReset => {}
                result => panic!("连接未随下载进程关闭: {result:?}"),
            }
        });
        let mut cmd = Command::new("curl.exe");
        cmd.args(["--disable", "--noproxy", "*", "--silent", "--show-error",
                  "--speed-limit", "1", "--speed-time", if cancel { "30" } else { "1" }, &url]);
        let state = UpdateDownloads::default();
        let job = state.begin(1).unwrap();
        let mut received = 0;
        let result = save_update(&target, Some(2_000_000), |bytes| {
            received = bytes;
            if cancel {
                assert!(state.cancel(1));
            }
        }, |file| run_update_process(cmd, file, &job, Duration::from_secs(6)));
        server.join().unwrap();
        assert!(received > 0);
        assert_eq!(result.unwrap_err(), if cancel { UPDATE_CANCELLED } else { UPDATE_TIMEOUT });
        assert_eq!(std::fs::read(&target).unwrap(), b"original");
        assert_eq!(std::fs::read_dir(&base).unwrap().count(), 1);
        drop(job);
        let retry = state.begin(2).unwrap();
        save_update(&target, Some(1_100_000), |_| {}, |file| {
            file.set_len(1_100_000).unwrap();
            retry.begin_save()
        }).unwrap();
        assert_eq!(std::fs::metadata(target).unwrap().len(), 1_100_000);
        std::fs::remove_dir_all(base).unwrap();
    }

    #[test]
    #[cfg(windows)]
    fn update_cancel_reaps_curl_cleans_temp_and_allows_retry() {
        stalled_update(true);
    }

    #[test]
    #[cfg(windows)]
    fn update_stall_times_out_cleans_temp_and_allows_retry() {
        stalled_update(false);
    }

    #[test]
    #[cfg(windows)]
    fn update_curl_error_preserves_existing_file() {
        let base = test_scratch("update-curl");
        let target = base.join("已有 文件.exe");
        std::fs::write(&target, b"original").unwrap();
        // IPv6 地址缺少右括号，curl 在发起连接之前就会失败。
        let result = tauri::async_runtime::block_on(download_update_to(
            UpdateDownloads::default().begin(1).unwrap(),
            "https://[::1".into(),
            target.to_string_lossy().into_owned(),
            None,
            tauri::ipc::Channel::new(|_| Ok(())),
        ));
        let original = std::fs::read(&target).ok();
        let entries = std::fs::read_dir(&base).unwrap().count();
        std::fs::remove_dir_all(base).unwrap();
        assert!(result.unwrap_err().contains("下载失败"));
        assert_eq!(original.as_deref(), Some(b"original".as_slice()));
        assert_eq!(entries, 1);
    }

    #[test]
    fn update_reports_written_bytes_before_commit_and_flushes_last_chunk() {
        use std::io::Write;
        let base = test_scratch("update-progress");
        let target = base.join("update.exe");
        std::fs::write(&target, b"original").unwrap();
        let (tx, rx) = std::sync::mpsc::channel();
        save_update(
            &target,
            Some(1_200_000),
            |bytes| tx.send(bytes).unwrap(),
            |mut file| {
                file.write_all(&vec![0x5a; 400_000]).unwrap();
                let mut last = 0;
                while last < 400_000 {
                    let bytes = rx.recv_timeout(std::time::Duration::from_secs(5)).unwrap();
                    assert!(bytes > last && bytes <= 400_000);
                    last = bytes;
                }
                assert_eq!(std::fs::read(&target).unwrap(), b"original");
                file.write_all(&vec![0x5a; 800_000]).unwrap();
                Ok(())
            },
        ).unwrap();
        let remaining = rx.try_iter().collect::<Vec<_>>();
        assert_eq!(remaining.last(), Some(&1_200_000));
        assert!(remaining[0] > 400_000 && remaining.windows(2).all(|pair| pair[0] < pair[1]));
        assert_eq!(std::fs::metadata(target).unwrap().len(), 1_200_000);
        std::fs::remove_dir_all(base).unwrap();
    }

    #[test]
    fn update_progress_is_independent_after_interruption_without_total() {
        let base = test_scratch("update-retry");
        let target = base.join("update.exe");
        let mut received = Vec::new();
        let result = save_update(&target, None, |bytes| received.push(bytes), |file| {
            file.set_len(1_500_000).unwrap();
            Err("传输中断".into())
        });
        assert_eq!(result.unwrap_err(), "传输中断");
        assert_eq!(received, [1_500_000]);
        assert!(!target.exists());
        received.clear();
        save_update(&target, Some(0), |bytes| received.push(bytes), |file| {
            file.set_len(1_100_000).unwrap();
            Ok(())
        }).unwrap();
        assert_eq!(received, [1_100_000]);
        assert_eq!(std::fs::read_dir(&base).unwrap().count(), 1);
        std::fs::remove_dir_all(base).unwrap();
    }

    #[test]
    fn update_partial_transfer_keeps_original_and_other_temp_files() {
        use std::io::Write;
        let base = test_scratch("update-partial");
        let target = base.join("old.exe");
        let other = base.join(".lx-update-other.part");
        std::fs::write(&target, b"original").unwrap();
        std::fs::write(&other, b"unrelated").unwrap();
        let result = save_update(&target, None, |_| {}, |mut file| {
            file.write_all(b"partial").unwrap();
            assert_eq!(std::fs::read(&target).unwrap(), b"original");
            Err("传输中断".into())
        });
        assert_eq!(result.unwrap_err(), "传输中断");
        assert_eq!(std::fs::read(target).unwrap(), b"original");
        assert_eq!(std::fs::read(other).unwrap(), b"unrelated");
        assert_eq!(std::fs::read_dir(&base).unwrap().count(), 2);
        std::fs::remove_dir_all(base).unwrap();
    }

    #[test]
    fn update_small_response_does_not_create_or_replace_target() {
        use std::io::Write;
        let base = test_scratch("update-small");
        let target = base.join("update.exe");
        for existing in [false, true] {
            if existing {
                std::fs::write(&target, b"original").unwrap();
            }
            let result = save_update(&target, None, |_| {}, |mut file| {
                file.write_all(b"<html>error</html>").unwrap();
                Ok(())
            });
            assert!(result.unwrap_err().contains("过小"));
            if existing {
                assert_eq!(std::fs::read(&target).unwrap(), b"original");
            }
            assert_eq!(std::fs::read_dir(&base).unwrap().count(), usize::from(existing));
        }
        std::fs::remove_dir_all(base).unwrap();
    }

    #[test]
    fn update_incomplete_large_response_preserves_existing_file() {
        let base = test_scratch("update-short");
        let target = base.join("update.exe");
        std::fs::write(&target, b"original").unwrap();
        let result = save_update(&target, Some(3_000_000), |_| {}, |file| {
            file.set_len(2_000_000).unwrap();
            Ok(())
        });
        assert!(result.is_err(), "未达到发布资产大小的文件不能覆盖原件");
        assert_eq!(std::fs::read(target).unwrap(), b"original");
        assert_eq!(std::fs::read_dir(&base).unwrap().count(), 1);
        std::fs::remove_dir_all(base).unwrap();
    }

    #[test]
    #[cfg(windows)]
    fn update_retries_commit_after_brief_target_lock() {
        use std::os::windows::fs::OpenOptionsExt;
        let base = test_scratch("update-brief-lock");
        let target = base.join("update.exe");
        std::fs::write(&target, b"original").unwrap();
        let lock = std::fs::OpenOptions::new().read(true).share_mode(0).open(&target).unwrap();
        std::thread::scope(|scope| {
            save_update(&target, Some(1_200_000), |_| {}, |file| {
                file.set_len(1_200_000).unwrap();
                scope.spawn(move || {
                    std::thread::sleep(std::time::Duration::from_millis(150));
                    drop(lock);
                });
                Ok(())
            }).unwrap();
        });
        assert_eq!(std::fs::metadata(&target).unwrap().len(), 1_200_000);
        assert_eq!(std::fs::read_dir(&base).unwrap().count(), 1);
        std::fs::remove_dir_all(base).unwrap();
    }

    #[test]
    #[cfg(windows)]
    fn update_locked_target_preserves_existing_file_and_cleans_temp() {
        use std::os::windows::fs::OpenOptionsExt;
        let base = test_scratch("update-locked");
        let target = base.join("running.exe");
        std::fs::write(&target, b"running").unwrap();
        let lock = std::fs::OpenOptions::new().read(true).share_mode(0).open(&target).unwrap();
        let result = save_update(&target, None, |_| {}, |file| {
            file.set_len(2_000_000).unwrap();
            Ok(())
        });
        drop(lock);
        assert!(result.unwrap_err().contains("保存更新包失败"));
        assert_eq!(std::fs::read(target).unwrap(), b"running");
        assert_eq!(std::fs::read_dir(&base).unwrap().count(), 1);
        std::fs::remove_dir_all(base).unwrap();
    }

    #[test]
    fn update_complete_response_commits_only_after_success() {
        use std::io::Write;
        let base = test_scratch("update-complete");
        let target = base.join("更新包.exe");
        let bytes = vec![0x5a; 1_200_000];
        for expected in [None, Some(0), Some(1_200_000)] {
            if expected.is_some() {
                std::fs::write(&target, b"original").unwrap();
            }
            save_update(&target, expected, |_| {}, |mut file| {
                file.write_all(&bytes).unwrap();
                if expected.is_some() {
                    assert_eq!(std::fs::read(&target).unwrap(), b"original");
                } else {
                    assert!(!target.exists());
                }
                Ok(())
            }).unwrap();
            assert!(std::fs::read(&target).unwrap() == bytes);
            assert_eq!(std::fs::read_dir(&base).unwrap().count(), 1);
        }
        std::fs::remove_dir_all(base).unwrap();
    }

    #[test]
    fn engine_upgrade_preserves_downloads_in_place() {
        let base = test_scratch("upgrade-downloads");
        let dir = base.join("engine");
        std::fs::create_dir_all(dir.join("_internal")).unwrap();
        std::fs::write(dir.join("_internal/obsolete"), b"old").unwrap();
        std::fs::write(dir.join("lx_music_downloader.exe"), b"old").unwrap();
        std::fs::write(dir.join(".engine_hash"), b"old").unwrap();
        for name in ["engine", "engine.old", "engine.staging"] {
            let folder = base.join(name).join("downloads/专辑");
            std::fs::create_dir_all(&folder).unwrap();
            std::fs::write(folder.join("sample.bin"), name).unwrap();
        }
        std::fs::create_dir_all(dir.join("落雪音乐下载")).unwrap();
        std::fs::write(dir.join("落雪音乐下载/failed.txt"), b"keep").unwrap();

        let exe = ensure_engine_at(&dir).unwrap();
        assert_eq!(exe, dir.join("lx_music_downloader.exe"));
        assert!(engine_is_fresh(&dir));
        assert!(dir.join("_internal/lx_url_server.js").is_file());
        assert!(!dir.join("_internal/obsolete").exists());
        for name in ["engine", "engine.old", "engine.staging"] {
            let sample = base.join(name).join("downloads/专辑/sample.bin");
            assert_eq!(std::fs::read_to_string(sample).ok().as_deref(), Some(name));
        }
        assert_eq!(std::fs::read(dir.join("落雪音乐下载/failed.txt")).unwrap(), b"keep");
        let _guard = ENGINE_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        assert!(!engine_progress().active);
        std::fs::remove_dir_all(base).unwrap();
    }

    #[test]
    fn engine_upgrade_rolls_back_if_payload_is_incomplete() {
        let base = test_scratch("upgrade-rollback");
        let dir = base.join("engine");
        let staging = base.join("engine.staging");
        for folder in [&dir, &staging] {
            std::fs::create_dir_all(folder.join("_internal")).unwrap();
            std::fs::write(folder.join("lx_music_downloader.exe"), b"exe").unwrap();
        }
        std::fs::write(dir.join("_internal/old"), b"old").unwrap();
        std::fs::write(dir.join(".engine_hash"), b"previous").unwrap();
        std::fs::write(dir.join("personal.txt"), b"keep").unwrap();
        let result = activate_engine(&dir, &staging, &base.join("engine.old"));
        assert!(dir.join("_internal/old").is_file());
        assert_eq!(std::fs::read(dir.join(".engine_hash")).unwrap(), b"previous");
        assert_eq!(std::fs::read(dir.join("personal.txt")).unwrap(), b"keep");
        assert_eq!(result.unwrap(), dir.join("lx_music_downloader.exe"));
        std::fs::remove_dir_all(base).unwrap();
    }

    #[test]
    #[cfg(windows)]
    fn engine_orphan_cleanup_can_retry_after_file_lock() {
        use std::os::windows::fs::OpenOptionsExt;
        let base = test_scratch("orphan-locked");
        let dir = base.join("other/engine");
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join(".engine_hash"), b"old").unwrap();
        let exe = dir.join("lx_music_downloader.exe");
        std::fs::write(&exe, b"locked").unwrap();
        let lock = std::fs::OpenOptions::new().read(true).share_mode(0).open(exe).unwrap();
        let clean = || cleanup_orphan_engines_for(&base.join("current"), &[base.join("other")]);
        assert_eq!(clean().failed.len(), 1);
        drop(lock);
        assert_eq!(clean().removed.len(), 1);
        assert!(!dir.exists());
        std::fs::remove_dir_all(base).unwrap();
    }

    #[test]
    fn engine_orphan_cleanup_preserves_downloads() {
        let base = test_scratch("orphan-downloads");
        let dir = base.join("other/engine");
        std::fs::create_dir_all(dir.join("downloads")).unwrap();
        std::fs::write(dir.join(".engine_hash"), b"old").unwrap();
        std::fs::write(dir.join("downloads/sample.bin"), b"keep").unwrap();
        let report = cleanup_orphan_engines_for(&base.join("current"), &[base.join("other")]);
        assert_eq!(std::fs::read(dir.join("downloads/sample.bin")).unwrap(), b"keep");
        assert_eq!(report.freed_bytes(), 0);
        assert!(report.failed.is_empty());
        std::fs::remove_dir_all(base).unwrap();
    }

    #[test]
    fn rename_with_retry_moves_directory() {
        // 正常情况：一次就成功，且目标真的到位
        let base = test_scratch("ren-ok");
        std::fs::create_dir_all(base.join("from")).unwrap();
        std::fs::write(base.join("from").join("a.txt"), b"x").unwrap();
        rename_with_retry(&base.join("from"), &base.join("to"), "测试").expect("应能重命名");
        assert!(base.join("to").join("a.txt").is_file());
        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn rename_with_retry_reports_missing_source() {
        // 源不存在（非瞬时错误）应立刻失败，不能无谓重试到超时
        let base = test_scratch("ren-miss");
        let err = rename_with_retry(&base.join("nope"), &base.join("dst"), "测试")
            .expect_err("源不存在必须报错");
        assert!(err.starts_with("测试"), "{err}");
        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn engine_fallback_uses_existing_exe_when_upgrade_fails() {
        // 升级失败但磁盘上已有引擎时，绝不能再退回系统 Python。
        // 作者机器没装 Python，退回等于「整个程序不可用」。
        let src = include_str!("lib.rs");
        // 注意：不能直接找 "match ensure_engine()" —— engine_status 里也有一处，
        // 会先匹配到那个函数（本会话真实踩过）。必须先定位 resolve_engine。
        let fn_start = src.find("fn resolve_engine(").expect("必须有 resolve_engine");
        let in_fn = &src[fn_start..];
        let start = in_fn.find("match ensure_engine()").expect("必须有这段降级逻辑");
        let rest = &in_fn[start..];
        // 截到函数结尾（顶格的反花括号），不要用固定长度切：源码含中文，
        // 按字节偏移截断会切在多字节字符中间直接 panic。
        let end = rest.find("\n}").map(|i| i + 2).unwrap_or(rest.len());
        let body = &rest[..end];
        let check = body.find("is_file()");
        assert!(check.is_some(), "降级前必须先检查现有引擎是否可用: {body}");
        // 「回退 python」那一行必须排在检查之后
        if let Some(py) = body.find("(\"python\"") {
            assert!(check.unwrap() < py, "检查现有引擎必须发生在回退 python 之前");
        }
    }

    #[test]
    fn shell_open_dir_opens_existing_directory() {
        // 正常路径：已存在的目录必须能成功打开（走 ShellExecuteW）。
        // 这条测试会真的弹一个资源管理器窗口，因此只在显式允许时跑：
        //   LX_TEST_OPEN_FOLDER=1 cargo test
        // 默认跳过，避免 CI / 无人值守运行时弹出窗口干扰。
        if std::env::var("LX_TEST_OPEN_FOLDER").ok().as_deref() != Some("1") {
            return;
        }
        let dir = std::env::temp_dir();
        assert!(dir.is_dir());
        shell_open_dir(&dir).expect("ShellExecuteW 打开已存在目录必须成功");
    }

    #[test]
    fn shell_open_dir_on_windows_targets_shell_not_child_process() {
        // 回归：这条路径不能再依赖 spawn explorer.exe。
        // 作者实测点「打开文件夹」弹过 explorer.exe - Application Error 0xc0000142，
        // 原因是自己起子进程这条路不稳。源码里 reveal_in_explorer 的首选必须是
        // shell_open_dir，explorer.exe 只能作为回退存在。
        let src = include_str!("lib.rs");
        let start = src.find("fn reveal_in_explorer(path: String)").expect("函数必须存在");
        // 必须按「函数结尾」切片，不能按固定字节数切：
        // 源码里有中文注释，按字节偏移截断会切在多字节字符中间直接 panic。
        let rest = &src[start..];
        let end = rest.find("\n}\n").map(|i| i + 3).unwrap_or(rest.len());
        let body = &rest[..end];
        let shell = body.find("shell_open_dir(target)");
        let explorer = body.find("explorer.exe");
        assert!(shell.is_some(), "首选必须是 shell_open_dir");
        if let Some(e) = explorer {
            assert!(shell.unwrap() < e, "ShellExecute 必须先于 explorer.exe 回退");
        }
    }

    // ===== 失败清单目录（--retry-failed / --count-failed 的 argv 值）=====

    #[test]
    fn validate_failed_dir_accepts_normal_paths() {
        assert_eq!(
            validate_failed_dir(Some(&r"D:\Music".to_string())).unwrap(),
            Some(r"D:\Music".to_string())
        );
        // 首尾空白应被裁掉，否则引擎会把带空白的路径当字面目录名
        assert_eq!(
            validate_failed_dir(Some(&"  D:\\Music  ".to_string())).unwrap(),
            Some(r"D:\Music".to_string())
        );
    }

    #[test]
    fn validate_failed_dir_rejects_flag_injection() {
        // 目录值直接进 argv，以 - 开头会被 argparse 当成另一个选项
        assert!(validate_failed_dir(Some(&"--dir D:\\evil".to_string())).is_err());
        assert!(validate_failed_dir(Some(&"-rf".to_string())).is_err());
    }

    #[test]
    fn validate_failed_dir_empty_means_engine_default() {
        // 空目录不是错误：绝大多数用户不填下载目录，此时不传值，
        // 由引擎退回它自己的默认目录（与「开始下载」留空时落点一致）。
        assert_eq!(validate_failed_dir(None).unwrap(), None);
        assert_eq!(validate_failed_dir(Some(&"   ".to_string())).unwrap(), None);
    }

    // ===== python 路径白名单 =====

    #[test]
    fn validate_python_accepts_empty() {
        assert!(validate_python(None).is_ok());
        assert!(validate_python(Some(&"   ".to_string())).is_ok());
    }
    #[test]
    fn validate_python_rejects_missing_file() {
        assert!(validate_python(Some(&r"C:\nope\python.exe".to_string())).is_err());
    }

    #[test]
    fn validate_python_rejects_non_interpreter() {
        // 存在的文件但不是解释器名 → 拒绝（防止任意命令执行）
        let exe = std::env::current_exe().unwrap();
        let path = exe.to_string_lossy().to_string();
        assert!(validate_python(Some(&path)).is_err());
    }

    // ===== 音源文件名校验（目录穿越防护） =====

    #[test]
    fn validate_source_name_strips_paths() {
        assert_eq!(validate_source_name(r"C:\evil\x.js").unwrap(), "x.js");
        assert_eq!(validate_source_name("../../x.json").unwrap(), "x.json");
    }

    #[test]
    fn validate_source_name_rejects_bad_ext() {
        assert!(validate_source_name("evil.exe").is_err());
        assert!(validate_source_name("noext").is_err());
        assert!(validate_source_name("..").is_err());
        assert!(validate_source_name("").is_err());
    }

    #[test]
    fn validate_source_name_accepts_js_and_json() {
        assert!(validate_source_name("音源 v1.2.js").is_ok());
        assert!(validate_source_name("user_api.JSON").is_ok());
    }

    // ===== 元数据文件排除（.order.json / .health.json 不是音源）=====

    #[test]
    fn is_meta_file_excludes_program_metadata() {
        assert!(is_meta_file(".order.json"));
        assert!(is_meta_file(".health.json"));
    }

    #[test]
    fn is_meta_file_keeps_real_sources() {
        // 真实的音源文件名（含以点开头的合法名）不能被误排除
        for name in ["六音音源.js", "野草🌾.js", "user_api.json", "音源 v1.2.js"] {
            assert!(!is_meta_file(name), "{name} 不应被当成元数据文件");
        }
    }

    #[test]
    fn is_meta_file_covers_probe_cache() {
        // .probe.json 存体检缓存，也是 .json，必须一并排除，
        assert!(is_meta_file(".probe.json"));
    }

    #[test]
    fn meta_files_all_have_json_ext() {
        // 这几个元数据文件之所以需要专门排除，是因为它们的扩展名同样匹配
        // 「.js / .json 即音源」的规则——光靠扩展名校验拦不住。
        for name in [".order.json", ".health.json", ".probe.json"] {
            assert!(name.ends_with(".json"), "{name} 应以 .json 结尾");
            assert!(validate_source_name(name).is_ok(),
                    "{name} 能通过扩展名校验（这正是必须额外排除的原因）");
        }
    }

    #[test]
    fn source_order_saves_without_warning_when_mirror_is_denied() {
        let root = tempfile::tempdir_in("target").unwrap();
        let dir = root.path();
        for name in ["a.js", "b.js"] {
            std::fs::write(dir.join(name), "fixture").unwrap();
        }
        std::fs::create_dir(dir.join(".order.json")).unwrap();
        let store = dir.join("source-order");
        let saved = write_source_order(dir, &store, vec!["b.js".into(), "a.js".into()]).unwrap();
        assert_eq!(
            serde_json::to_value(&saved).unwrap(),
            serde_json::json!({
                "order": ["b.js", "a.js"]
            })
        );
        let restored = read_source_order(dir, &store);
        assert_eq!(restored.order, ["b.js", "a.js"]);
        assert!(dir.join(".order.json").is_dir());
        let other = dir.join("other");
        std::fs::create_dir(&other).unwrap();
        for name in ["a.js", "b.js"] {
            std::fs::write(other.join(name), "fixture").unwrap();
        }
        assert_eq!(read_source_order(&other, &store).order, ["a.js", "b.js"]);
        for invalid in ["../b.js", ".health.json", ".order.json", ".probe.json"] {
            assert!(write_source_order(dir, &store, vec![invalid.into()]).is_err());
        }
        assert_eq!(read_source_order(dir, &store).order, ["b.js", "a.js"]);
    }
    #[test]
    fn source_order_readonly_then_recovery_and_double_failure_keep_last_commit() {
        let root = tempfile::tempdir_in("target").unwrap();
        let dir = root.path();
        let store = dir.join("source-order");
        let reload = || read_source_order(dir, &store).order;
        let mirror = dir.join(".order.json");
        for name in ["a.js", "b.js", "c.js"] {
            std::fs::write(dir.join(name), "fixture").unwrap();
        }
        std::fs::write(&mirror, r#"["c.js"]"#).unwrap();
        let lock = |file: &std::path::Path| {
            let original = file.metadata().unwrap().permissions();
            let mut ro = original.clone();
            ro.set_readonly(true);
            std::fs::set_permissions(file, ro).unwrap();
            original
        };
        assert_eq!(reload(), ["c.js", "a.js", "b.js"]);
        std::fs::File::options()
            .write(true)
            .open(&mirror)
            .unwrap()
            .set_modified(std::time::SystemTime::now() + std::time::Duration::from_secs(10))
            .unwrap();
        let original = lock(&mirror);
        let saved = write_source_order(
            dir,
            &store,
            vec!["b.js".into(), "b.js".into(), "gone.js".into()],
        )
        .unwrap();
        assert_eq!(saved.order, ["b.js", "a.js", "c.js"]);
        assert_eq!(reload(), ["b.js", "a.js", "c.js"]);
        assert_eq!(std::fs::read_to_string(&mirror).unwrap(), r#"["c.js"]"#);
        assert!(mirror.metadata().unwrap().permissions().readonly());
        let primary = store.join(".order.json");
        let original_data = std::fs::read_to_string(&primary).unwrap();
        let store_permissions = lock(&primary);
        let err = write_source_order(dir, &store, vec!["a.js".into()]).unwrap_err();
        assert!(err.contains("应用数据目录") && err.contains("音源目录"));
        assert_eq!(reload(), ["b.js", "a.js", "c.js"]);
        std::fs::set_permissions(&mirror, original).unwrap();
        let saved = write_source_order(dir, &store, vec!["a.js".into()]).unwrap();
        assert_eq!(saved.order, ["a.js", "b.js", "c.js"]);
        assert_eq!(reload(), ["a.js", "b.js", "c.js"]);
        std::fs::set_permissions(&primary, store_permissions).unwrap();
        assert_eq!(std::fs::read_to_string(&primary).unwrap(), original_data);
    }
    #[test]
    fn source_order_selects_newest_valid_file_and_repairs_corrupt_store() {
        let root = tempfile::tempdir_in("target").unwrap();
        let dir = root.path();
        let store = dir.join("source-order");
        let reload = || read_source_order(dir, &store).order;
        let primary = store.join(".order.json");
        let mirror = dir.join(".order.json");
        for name in ["a.js", "b.js", "c.js"] {
            std::fs::write(dir.join(name), "fixture").unwrap();
        }
        write_source_order(dir, &store, vec!["b.js".into()]).unwrap();
        let saved: BackupOrder = serde_json::from_slice(&std::fs::read(&primary).unwrap()).unwrap();
        assert_eq!(saved.directory, std::path::absolute(dir).unwrap());
        assert_eq!(saved.order, ["b.js"]);
        let base = std::time::SystemTime::now();
        let stamp = |path: &std::path::Path, seconds| {
            let time = base + std::time::Duration::from_secs(seconds);
            std::fs::File::options()
                .write(true)
                .open(path)
                .unwrap()
                .set_modified(time)
                .unwrap();
        };
        std::fs::write(&mirror, r#"["c.js"]"#).unwrap();
        stamp(&primary, 10);
        stamp(&mirror, 10);
        assert_eq!(reload(), ["c.js", "a.js", "b.js"]);
        stamp(&primary, 20);
        assert_eq!(reload(), ["b.js", "a.js", "c.js"]);
        std::fs::write(&primary, "{").unwrap();
        stamp(&primary, 30);
        assert_eq!(reload(), ["c.js", "a.js", "b.js"]);
        write_source_order(dir, &store, vec!["c.js".into(), "b.js".into()]).unwrap();
        std::fs::remove_file(mirror).unwrap();
        assert_eq!(reload(), ["c.js", "b.js", "a.js"]);
    }

    #[test]
    fn probe_order_round_trip_keeps_only_real_files_and_preserves_previous_order_on_error() {
        let root = tempfile::tempdir_in("target").unwrap();
        let dir = root.path();
        for name in ["慢.js", "包.json", "未测.js"] {
            std::fs::write(dir.join(name), "fixture").unwrap();
        }
        std::fs::create_dir(dir.join("目录.js")).unwrap();
        let order = ["包.json", "已删.js", "慢.js", "包.json"];
        let backup = dir.join("source-order");
        write_source_order(dir, &backup, order.map(String::from).to_vec()).unwrap();
        let saved = std::fs::read(dir.join(".order.json")).unwrap();
        assert_eq!(serde_json::from_slice::<Vec<String>>(&saved).unwrap(), ["包.json", "慢.js"]);
        for invalid in ["../慢.js", ".probe.json", ".ORDER.json"] {
            assert!(write_source_order(dir, &backup, vec![invalid.into()]).is_err());
        }
        assert_eq!(read_source_order(dir, &backup).order, ["包.json", "慢.js", "未测.js"]);
    }

    #[test]
    fn source_disable_only_accepts_fully_probed_dead_files_and_filters_reports() {
        use sha2::{Digest, Sha256};
        let root = tempfile::tempdir_in("target").unwrap();
        let dir = root.path();
        let mut rows = Vec::new();
        for (file, statuses) in [
            ("包.json", vec!["dead", "dead"]),
            ("同名.js", vec!["ok"]),
            ("混合.json", vec!["dead", "flaky"]),
            ("冷却.json", vec!["dead", "skipped"]),
            ("未测.json", vec!["dead", "unloaded"]),
            ("替换.js", vec!["dead"]),
        ] {
            let apis: Vec<_> = statuses.iter().map(|_| serde_json::json!({
                "name": "同名.js", "script": "fixture"
            })).collect();
            let data = serde_json::json!({"userApis": apis}).to_string();
            std::fs::write(dir.join(file), &data).unwrap();
            for status in &statuses {
                if *status == "unloaded" { continue; }
                rows.push(serde_json::json!({
                    "name": "同名.js", "status": status, "total": 3, "fileName": file,
                    "fileCount": statuses.len(), "fileHash": format!("{:x}", Sha256::digest(&data))
                }));
            }
        }
        rows.push(serde_json::json!({"name": "同名.js", "status": "dead", "total": 3}));
        let cache = serde_json::json!({"sources": rows, "probedAt": 10, "deadFiles": ["同名.js"]});
        std::fs::write(dir.join(".probe.json"), cache.to_string()).unwrap();
        let mut report = read_probe_cache(dir, &dir.join("fallback")).unwrap();
        let allowed = report.prepare_cleanup();
        assert_eq!(report.dead_files, ["包.json", "替换.js"]);
        std::fs::write(dir.join("替换.js"), "new").unwrap();
        let requested = ["包.json", "同名.js", "混合.json", "冷却.json", "未测.json", "替换.js"];
        let path = dir.join("state/disabled.json");
        let cleanup = ProbeCleanup::default();
        *cleanup.0.lock().unwrap() = Some(allowed);
        let result = cleanup.disable(dir, &path, requested.map(String::from).to_vec()).unwrap();
        assert_eq!(result.disabled, ["包.json"]);
        assert_eq!(result.failed.len(), 5);
        assert!(result.failed.iter().any(|f| f.name == "替换.js" && f.reason.contains("变更")));
        assert!(requested.iter().all(|name| dir.join(name).exists()));
        for cached in [true, false] {
            let mut report = read_probe_cache(dir, &dir.join("fallback")).unwrap();
            let restarted = ProbeCleanup::default();
            restarted.filter_report(dir, &path, &mut report, cached).unwrap();
            assert!(report.sources.iter().all(|s| s.file_name != "包.json"));
            assert!(report.sources.iter().any(|s| s.file_name == "同名.js"));
            assert!(!report.dead_files.iter().any(|name| name == "包.json"));
            assert!(!restarted.0.lock().unwrap().as_ref().unwrap().contains_key("包.json"));
        }
    }

    #[test]
    fn probe_cleanup_rejects_paths_metadata_and_missing_files_with_reasons() {
        use sha2::{Digest, Sha256};
        let root = tempfile::tempdir_in("target").unwrap();
        let dir = root.path();
        for file in ["safe.js", ".order.json", ".health.json", ".probe.json"] {
            std::fs::write(dir.join(file), "fixture").unwrap();
        }
        let names = ["../safe.js", ".order.json", ".HEALTH.json", ".probe.json", "missing.js"];
        let allowed = names.iter().map(|s| (s.to_string(), format!("{:x}", Sha256::digest("fixture")))).collect();
        let cleanup = ProbeCleanup::default();
        *cleanup.0.lock().unwrap() = Some(allowed);
        let result = cleanup.disable(dir, &dir.join("state/disabled.json"), names.map(String::from).to_vec()).unwrap();
        assert!(result.disabled.is_empty());
        assert_eq!(result.failed.len(), names.len());
        assert!(result.failed.iter().all(|failure| !failure.reason.is_empty()));
        assert_eq!(std::fs::read_dir(dir).unwrap().count(), 4);
    }

    #[test]
    fn probe_cache_loads_newest_valid_report_and_prefers_primary_on_ties() {
        let root = tempfile::tempdir_in("target").unwrap();
        let dir = root.path();
        let fallback = dir.join("fallback");
        std::fs::create_dir(&fallback).unwrap();
        std::fs::write(dir.join("source.js"), "fixture").unwrap();
        let save = |base: &std::path::Path, time, file| {
            let report = serde_json::json!({
                "probedAt": time,
                "sources": [{"name": "fixture", "fileName": file, "status": "ok"}],
            });
            std::fs::write(base.join(".probe.json"), report.to_string()).unwrap();
        };
        save(dir, 1, "source.js");
        save(&fallback, 2, "source.js");
        let report = read_probe_cache(dir, &fallback).unwrap();
        assert_eq!(report.probed_at, 2);
        assert_eq!(report.cache_fallback, Some(true));
        save(dir, 2, "source.js");
        assert_eq!(read_probe_cache(dir, &fallback).unwrap().cache_fallback, None);
        save(&fallback, 3, "deleted.js");
        assert_eq!(read_probe_cache(dir, &fallback).unwrap().probed_at, 2);
        save(&fallback, 1, "source.js");
        assert_eq!(read_probe_cache(dir, &fallback).unwrap().probed_at, 2);
        std::fs::write(dir.join(".probe.json"), "{").unwrap();
        assert_eq!(read_probe_cache(dir, &fallback).unwrap().probed_at, 1);
    }

    fn cleanup_fixture(dir: &std::path::Path, names: &[String]) -> HashMap<String, String> {
        use sha2::{Digest, Sha256};
        let hash = format!("{:x}", Sha256::digest("fixture"));
        names.iter().map(|name| {
            std::fs::write(dir.join(name), "fixture").unwrap();
            (name.clone(), hash.clone())
        }).collect()
    }

    #[test]
    fn source_disable_is_idempotent_and_restore_requires_a_new_probe() {
        let root = tempfile::tempdir_in("target").unwrap();
        let dir = root.path();
        let path = dir.join("state/disabled.json");
        let names = ["first.js", "second.json"].map(String::from);
        let allowed = cleanup_fixture(dir, &names);
        let cleanup = ProbeCleanup::default();
        *cleanup.0.lock().unwrap() = Some(allowed.clone());
        assert!(cleanup.disabled_names(dir, &path).unwrap().is_empty());
        let first = cleanup.disable(dir, &path, vec![names[0].clone(); 2]).unwrap();
        assert_eq!(first.disabled, names[..1]);
        assert!(first.failed.is_empty());
        assert!(!cleanup.0.lock().unwrap().as_ref().unwrap().contains_key(&names[0]));
        let fresh = ProbeCleanup::default();
        let again = fresh.disable(dir, &path, names.to_vec()).unwrap();
        assert_eq!(again.already_disabled, names[..1]);
        assert_eq!(again.failed.len(), 1);
        assert!(again.disabled.is_empty());
        assert_eq!(serde_json::to_value(&again).unwrap()["alreadyDisabled"][0], "first.js");
        *fresh.0.lock().unwrap() = Some(allowed);
        let restored = fresh.restore(dir, &path, vec![names[0].clone(), names[0].clone(), "../bad.js".into()]).unwrap();
        assert_eq!(restored.restored, names[..1]);
        assert_eq!(restored.failed.len(), 1);
        assert!(fresh.disabled_names(dir, &path).unwrap().is_empty());
        let repeat = fresh.restore(dir, &path, vec![names[0].clone()]).unwrap();
        assert_eq!(serde_json::to_value(repeat).unwrap()["alreadyEnabled"][0], "first.js");
        assert_eq!(fresh.disable(dir, &path, vec![names[0].clone()]).unwrap().failed.len(), 1);
        assert!(dir.join(&names[0]).exists());
    }

    #[test]
    fn source_disable_manifest_rejects_damage_and_foreign_directories() {
        let root = tempfile::tempdir_in("target").unwrap();
        let dir = root.path();
        let path = dir.join("state/disabled.json");
        let names = ["bound.js".to_string()];
        let cleanup = ProbeCleanup::default();
        *cleanup.0.lock().unwrap() = Some(cleanup_fixture(dir, &names));
        cleanup.disable(dir, &path, names.to_vec()).unwrap();
        let raw = std::fs::read(&path).unwrap();
        let saved: serde_json::Value = serde_json::from_slice(&raw).unwrap();
        assert_eq!(saved["version"], 1);
        assert!(std::path::Path::new(saved["directory"].as_str().unwrap()).is_absolute());
        assert_eq!(saved["disabled"][&names[0]].as_str().unwrap().len(), 64);
        assert!(cleanup.disabled_names(&dir.join("other"), &path).is_err());
        #[cfg(windows)]
        {
            let mut alternate = saved.clone();
            alternate["directory"] = saved["directory"].as_str().unwrap().to_uppercase().replace('\\', "/").into();
            std::fs::write(&path, alternate.to_string()).unwrap();
            assert_eq!(cleanup.disabled_names(dir, &path).unwrap(), names);
        }
        for (key, invalid) in [
            ("version", serde_json::json!(2)),
            ("directory", serde_json::json!("relative")),
            ("disabled", serde_json::json!({"../fake.js": "a".repeat(64)})),
            ("disabled", serde_json::json!({"bound.js": "A".repeat(64)})),
        ] {
            let mut changed = saved.clone();
            changed[key] = invalid;
            std::fs::write(&path, changed.to_string()).unwrap();
            assert!(cleanup.disabled_names(dir, &path).is_err());
        }
        std::fs::write(&path, "{").unwrap();
        assert!(cleanup.disabled_names(dir, &path).is_err());
        assert!(cleanup.restore(dir, &path, names.to_vec()).is_err());
        assert!(cleanup.disable(dir, &path, names.to_vec()).is_err());
        assert_eq!(std::fs::read(&path).unwrap(), b"{");
    }

    #[test]
    fn source_disable_failed_save_keeps_previous_commit_and_retry() {
        let root = tempfile::tempdir_in("target").unwrap();
        let dir = root.path();
        let path = dir.join("state/disabled.json");
        let names = ["old.js", "new.js", "second.json"].map(String::from);
        let cleanup = ProbeCleanup::default();
        *cleanup.0.lock().unwrap() = Some(cleanup_fixture(dir, &names));
        cleanup.disable(dir, &path, vec![names[0].clone()]).unwrap();
        let before = std::fs::read(&path).unwrap();
        let original = std::fs::metadata(&path).unwrap().permissions();
        let mut locked = original.clone();
        locked.set_readonly(true);
        std::fs::set_permissions(&path, locked).unwrap();
        let failed = cleanup.disable(dir, &path, names.to_vec()).unwrap();
        assert!(failed.disabled.is_empty());
        assert_eq!(failed.already_disabled, names[..1]);
        assert_eq!(failed.failed.len(), 2);
        let restore = cleanup.restore(dir, &path, names.to_vec()).unwrap();
        assert!(restore.restored.is_empty());
        assert_eq!(restore.failed.len(), 1);
        assert_eq!(restore.already_enabled, names[1..]);
        assert_eq!(std::fs::read(&path).unwrap(), before);
        std::fs::set_permissions(&path, original).unwrap();
        assert_eq!(cleanup.disable(dir, &path, names.to_vec()).unwrap().disabled, names[1..]);
        std::fs::write(dir.join(&names[1]), "replacement").unwrap();
        std::fs::remove_file(dir.join(&names[2])).unwrap();
        assert_eq!(cleanup.disabled_names(dir, &path).unwrap(), names[..1]);
        assert_eq!(cleanup.disable(dir, &path, names[1..].to_vec()).unwrap().failed.len(), 2);
        assert_eq!(cleanup.restore(dir, &path, names.to_vec()).unwrap().restored, names);
    }

    #[test]
    fn source_disable_all_153_keeps_readonly_files_and_order_across_restart() {
        let root = tempfile::tempdir_in("target").unwrap();
        let source = root.path().join("sources");
        let dir = source.as_path();
        std::fs::create_dir(dir).unwrap();
        let path = root.path().join("state/disabled.json");
        let backup = root.path().join("backup");
        let names: Vec<String> = (0..153).rev().map(|idx| format!("case-{idx:03}.js")).collect();
        let cleanup = ProbeCleanup::default();
        *cleanup.0.lock().unwrap() = Some(cleanup_fixture(dir, &names));
        write_source_order(dir, &backup, names.clone()).unwrap();
        let order = std::fs::read(dir.join(".order.json")).unwrap();
        let original = std::fs::metadata(dir.join(&names[0])).unwrap().permissions();
        let mut readonly = original.clone();
        readonly.set_readonly(true);
        for name in &names {
            std::fs::set_permissions(dir.join(name), readonly.clone()).unwrap();
        }
        #[cfg(windows)]
        let _handles: Vec<_> = {
            use std::os::windows::fs::OpenOptionsExt;
            names.iter().map(|name| std::fs::File::options().read(true).share_mode(1).open(dir.join(name)).unwrap()).collect()
        };
        let result = cleanup.disable(dir, &path, names.clone()).unwrap();
        assert_eq!(result.disabled, names);
        assert!(result.failed.is_empty());
        let restarted = ProbeCleanup::default();
        let mut sorted = names.clone();
        sorted.sort();
        assert_eq!(restarted.disabled_names(dir, &path).unwrap(), sorted);
        assert_eq!(read_source_order(dir, &backup).order, names);
        assert_eq!(restarted.restore(dir, &path, names.clone()).unwrap().restored, names);
        assert_eq!(read_source_order(dir, &backup).order, names);
        assert_eq!(std::fs::read(dir.join(".order.json")).unwrap(), order);
        assert_eq!(std::fs::read_dir(dir).unwrap().count(), 154);
        #[cfg(windows)]
        drop(_handles);
        for name in &names {
            let file = dir.join(name);
            assert!(std::fs::metadata(&file).unwrap().permissions().readonly());
            assert_eq!(std::fs::read(&file).unwrap(), b"fixture");
            std::fs::set_permissions(&file, original.clone()).unwrap();
        }
    }

    #[test]
    fn source_disable_restored_file_cannot_be_reauthorized_by_late_cache() {
        let root = tempfile::tempdir_in("target").unwrap();
        let dir = root.path();
        let path = dir.join("state/disabled.json");
        let names = ["a.js", "b.js"].map(String::from);
        let hashes = cleanup_fixture(dir, &names);
        let rows: Vec<_> = names.iter().map(|name| serde_json::json!({
            "name": name, "fileName": name, "fileCount": 1, "fileHash": hashes[name],
            "status": "dead", "total": 1, "okCount": 0
        })).collect();
        let mut report: ProbeReport = serde_json::from_value(serde_json::json!({
            "sources": rows, "probedAt": 1
        })).unwrap();
        let cleanup = ProbeCleanup::default();
        cleanup.filter_report(dir, &path, &mut report, false).unwrap();
        cleanup.disable(dir, &path, vec![names[0].clone()]).unwrap();
        cleanup.restore(dir, &path, vec![names[0].clone()]).unwrap();
        cleanup.filter_report(dir, &path, &mut report, true).unwrap();
        assert_eq!(report.dead_files, names[1..]);
        let result = cleanup.disable(dir, &path, names.to_vec()).unwrap();
        assert_eq!(result.disabled, names[1..]);
        assert_eq!(result.failed[0].name, names[0]);
        cleanup.filter_report(dir, &path, &mut report, false).unwrap();
        assert_eq!(report.dead_files, names[..1]);
    }

    #[test]
    fn source_disable_concurrent_updates_merge_without_lost_writes() {
        let root = tempfile::tempdir_in("target").unwrap();
        let dir = root.path();
        let path = dir.join("state/disabled.json");
        let names = ["a.js", "b.js"].map(String::from);
        let cleanup = ProbeCleanup::default();
        *cleanup.0.lock().unwrap() = Some(cleanup_fixture(dir, &names));
        std::thread::scope(|scope| {
            for name in &names {
                scope.spawn(|| {
                    let result = cleanup.disable(dir, &path, vec![name.clone()]).unwrap();
                    assert_eq!(result.disabled.len(), 1);
                });
            }
        });
        assert_eq!(cleanup.disabled_names(dir, &path).unwrap(), names);
    }

    #[test]
    fn manual_delete_validates_names_without_a_probe_and_preserves_replacements() {
        let root = tempfile::tempdir_in("target").unwrap();
        let dir = root.path();
        let names = ["manual.js", ".probe.json"].map(String::from);
        cleanup_fixture(dir, &names);
        assert!(remove_manual_source(dir, "../manual.js".into()).is_err());
        assert!(remove_manual_source(dir, ".probe.json".into()).is_err());
        let target = dir.join(&names[0]);
        let failed = remove_source_file(&target, |file| {
            std::fs::remove_file(file)?;
            std::fs::write(file, "replacement")
        }).unwrap_err();
        assert!(failed.reason.contains("仍存在"));
        assert_eq!(std::fs::read(&target).unwrap(), b"replacement");
        let mut readonly = std::fs::metadata(&target).unwrap().permissions();
        readonly.set_readonly(true);
        std::fs::set_permissions(&target, readonly).unwrap();
        remove_manual_source(dir, names[0].clone()).unwrap();
        assert!(!target.exists() && dir.join(".probe.json").exists());
    }

    // ===== 歌单解析 =====

    #[test]
    fn parse_playlists_reads_engine_output() {
        let out = "落雪音乐中的歌单：\n  [default] 默认列表 (531 首)\n  [love] 我的收藏 (227 首)\n";
        let pls = parse_playlists(out).unwrap();
        assert_eq!(pls.len(), 2);
        assert_eq!(pls[0].id, "default");
        assert_eq!(pls[0].name, "默认列表");
        assert_eq!(pls[0].cnt, 531);
        assert_eq!(pls[1].id, "love");
        assert_eq!(pls[1].cnt, 227);
    }

    #[test]
    fn parse_playlists_handles_names_with_spaces() {
        let out = "  [userlist_1] 我的 私人 歌单 (12 首)\n";
        let pls = parse_playlists(out).unwrap();
        assert_eq!(pls[0].name, "我的 私人 歌单");
        assert_eq!(pls[0].cnt, 12);
    }

    #[test]
    fn playlist_diagnostics_are_not_collapsed_into_a_vague_message() {
        // 真实故障（2026-11-28）：用户只看到「未能解析到歌单」，
        // 而引擎其实已经打出了「哪个候选数据库、为什么不可用」的清单。
        // 这里锁死：带诊断清单的失败文本必须原样透传。
        let combined = "[错误] 未找到可用的落雪音乐数据库。\n已探测到的候选数据库：\n  [不可用] C:\\x\\lx.data.db — 打不开（unable to open database file）";
        let msg = format_playlist_error(combined, false);
        assert!(msg.contains("unable to open database file"), "{msg}");
        assert!(msg.contains("候选数据库"), "{msg}");
    }

    #[test]
    fn playlist_crash_output_keeps_the_exception_line() {
        // 引擎崩溃（非「未找到数据库」）时，只保留尾部若干行，
        // 但真正的异常类型与消息必须在里面。
        let combined = "Traceback (most recent call last):\n  File \"a.py\", line 1\n  File \"b.py\", line 2\n  File \"c.py\", line 3\n  File \"d.py\", line 4\n  File \"e.py\", line 5\nsqlite3.OperationalError: unable to open database file\n";
        let msg = format_playlist_error(combined, false);
        assert!(msg.contains("OperationalError"), "{msg}");
        assert!(msg.contains("unable to open database file"), "{msg}");
        assert!(!msg.contains("a.py"), "过长的中间帧应被裁掉: {msg}");
    }

    #[test]
    fn playlist_error_falls_back_to_actionable_hint() {
        let msg = format_playlist_error("", false);
        assert!(msg.contains("手动选择数据库文件"), "{msg}");
    }

    #[test]
    fn parse_playlists_errors_when_empty() {
        assert!(parse_playlists("no playlists here").is_err());
    }

    // ===== 日志解码 / 归类 =====

    #[test]
    fn decode_line_prefers_utf8() {
        assert_eq!(decode_line("晴天 - 周杰伦".as_bytes()), "晴天 - 周杰伦");
    }

    #[test]
    fn decode_line_falls_back_to_gbk() {
        // GBK 编码的“中文”，不是合法 UTF-8
        let (gbk, _, _) = encoding_rs::GBK.encode("中文");
        assert_eq!(decode_line(&gbk), "中文");
    }

    #[test]
    fn probe_log_removes_only_the_protocol_prefix() {
        let line = log_event("  [体检]  正常  [体检].js（3/3）".into());
        assert_eq!(line.kind, "ok");
        assert_eq!(line.data, "正常  [体检].js（3/3）");
        assert_eq!(log_event("下载 [体检] 失活".into()).data, "下载 [体检] 失活");
    }

    #[test]
    fn probe_uses_the_gui_directory_even_when_cli_has_saved_a_single_file() {
        let dir = std::path::Path::new("测试 音源");
        assert_eq!(probe_args(dir), ["--probe-sources", "--api=", "--api-dir=测试 音源"]);
    }

    fn run_probe_fixture(script: &str, limit: std::time::Duration) -> Result<ProbeReport, String> {
        let root = tempfile::tempdir_in("target").unwrap();
        let state = TaskState::default();
        let start = state.begin(root.path()).unwrap();
        let mut child = Command::new("node")
            .args(["-e", script])
            .arg(start.0.signal())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn().unwrap();
        let stdout = child.stdout.take().unwrap();
        let last_output = Arc::new(Mutex::new(std::time::Instant::now()));
        let mut stderr = ProbeLogStream {
            stream: child.stderr.take().unwrap(),
            last_output: last_output.clone(),
        };
        start.attach(child).unwrap();
        let logs = std::thread::spawn(move || {
            std::io::copy(&mut stderr, &mut std::io::sink()).unwrap();
        });
        let result = collect_probe_report(&start.0, stdout, logs, &last_output, limit);
        assert!(!start.0.busy());
        assert!(state.begin(root.path()).is_ok());
        result
    }

    #[test]
    fn probe_reads_large_live_report_even_when_cache_save_failed() {
        let script = r#"
            process.stderr.write('log\n'.repeat(40000));
            const row = {name: '本轮.js', status: 'ok', okCount: 3, total: 3, speedMs: 42};
            console.log(JSON.stringify({sources: Array(5000).fill(row), probedAt: 1800000000000, cacheSaved: false}));
        "#;
        let report = run_probe_fixture(script, std::time::Duration::from_secs(10)).unwrap();
        assert_eq!(report.sources.len(), 5000);
        assert_eq!(report.sources[0].name, "本轮.js");
        assert_eq!(report.probed_at, 1800000000000);
        assert_eq!(report.cache_saved, Some(false));
    }

    #[test]
    fn probe_rejects_invalid_output_and_failed_process_with_valid_json() {
        let limit = std::time::Duration::from_secs(5);
        let invalid = run_probe_fixture("console.log('not JSON')", limit);
        assert!(invalid.err().unwrap().contains("解析"));
        let failed = run_probe_fixture(
            r#"console.log('{"sources":[],"probedAt":123}'); process.exitCode = 1;"#, limit,
        );
        assert!(failed.err().unwrap().contains("未正常完成"));
    }

    #[test]
    fn probe_continued_progress_extends_idle_deadline() {
        let script = r#"
            let count = 0;
            const timer = setInterval(() => {
                process.stderr.write('progress\n');
                if (++count === 12) {
                    clearInterval(timer);
                    console.log('{"sources":[],"probedAt":123}');
                }
            }, 100);
        "#;
        assert!(run_probe_fixture(script, std::time::Duration::from_secs(1)).is_ok());
    }

    #[test]
    fn probe_timeout_stops_its_own_process_and_discards_late_report() {
        let script = r#"
            const timer = setInterval(() => {
                if (require('fs').existsSync(process.argv[1])) {
                    clearInterval(timer);
                    console.log('{"sources":[],"probedAt":123}');
                }
            }, 20);
        "#;
        let result = run_probe_fixture(script, std::time::Duration::ZERO);
        assert!(result.err().unwrap().contains("超时"));
    }

    #[test]
    fn probe_log_classifies_only_the_leading_status() {
        assert_eq!(classify_log("  [体检] 正常   失活.js（3/3）"), "ok");
        assert_eq!(classify_log("[体检] 失活   正常.js（0/3）"), "error");
        assert_eq!(classify_log("[体检] 缓存写入失败（拒绝访问）"), "error");
        assert_eq!(classify_log("[体检] 完成：正常 1 个，失活 2 个"), "info");
        assert_eq!(classify_log("[体检] 不稳定  sample.js（1/3）"), "info");
        assert_eq!(classify_log("下载 [体检] 失活"), "info");
    }

    #[test]
    fn probe_progress_keeps_counts_and_classifies_the_result() {
        let line = log_event("[体检] 进度 1/3 · 正常 失活.js（3/3）".into());
        assert_eq!(line.kind, "ok");
        assert_eq!(line.data, "进度 1/3 · 正常 失活.js（3/3）");
        assert_eq!(classify_log("[体检] 进度 2/3 · 失活 正常.js（0/3）"), "error");
        assert_eq!(classify_log("[体检] 进度 3/3 · 跳过 失活.js（冷却中）"), "info");
        assert_eq!(classify_log("[体检] 进度 未知 · 失活 样例.js"), "info");
        assert_eq!(classify_log("进度 1/3 · 正常 样例.js"), "info");
    }

    #[test]
    fn classify_log_uses_line_prefix() {
        assert_eq!(classify_log("[错误] 失败"), "error");
        assert_eq!(classify_log("[失败] 音质不达标"), "error");
        assert_eq!(classify_log("  [致命错误] x"), "error");
        assert_eq!(classify_log("[成功] 晴天 [flac]"), "ok");
        assert_eq!(classify_log("[转换完成] x"), "ok");
        assert_eq!(classify_log("[跳过] 已存在"), "info");
        // 关键字出现在行中不应被误判为错误
        assert_eq!(classify_log("下载 [错误] 已忽略"), "info");
    }

    #[test]
    fn trim_end_strips_crlf() {
        assert_eq!(trim_end_slice(b"line\r\n"), b"line");
        assert_eq!(trim_end_slice(b"line\n\n"), b"line");
        assert_eq!(trim_end_slice(b"line"), b"line");
    }

    #[test]
    fn trim_end_slice_edge_cases() {
        // 空输入、纯换行、只有 \r —— 都要安全且不 panic
        assert_eq!(trim_end_slice(b""), b"");
        assert_eq!(trim_end_slice(b"\r\n"), b"");
        assert_eq!(trim_end_slice(b"\n"), b"");
        assert_eq!(trim_end_slice(b"a\r"), b"a");
        // 行尾空格要保留（只裁换行符）
        assert_eq!(trim_end_slice(b"a b  \r\n"), b"a b  ");
    }

    #[test]
    fn trim_end_slice_handles_multibyte_utf8() {
        // 必须按字节比较，不能把多字节字符的某个字节当成 \r/\n 截掉
        let s = "晴天 - 周杰伦";
        assert_eq!(trim_end_slice(s.as_bytes()), s.as_bytes());
    }

    // ===== 任务状态机 =====

    #[test]
    fn task_state_default_is_idle() {
        assert!(TaskState::default().current().is_none());
    }

    #[test]
    fn task_start_cancellation_survives_engine_preparation() {
        let base = test_scratch("cancel-start");
        let state = TaskState::default();
        let start = state.begin(&base).unwrap();
        assert!(state.begin(&base).is_err());
        assert_eq!(state.current().unwrap().stop(), "starting");
        assert!(start.check_cancelled().is_err());
        assert!(start.0.busy());
        drop(start);
        assert!(!state.current().unwrap().busy());
        let retry = state.begin(&base).unwrap();
        assert!(retry.check_cancelled().is_ok());
        drop(retry);
        drop(state);
        assert_eq!(std::fs::read_dir(&base).unwrap().count(), 0);
        std::fs::remove_dir(base).unwrap();
    }

    #[test]
    fn task_signal_is_unique_across_instances_and_restarts() {
        let base = test_scratch("signal-isolation");
        let normal = TaskState::default();
        let preview = TaskState::default();
        let first = normal.begin(&base).unwrap();
        let other = preview.begin(&base).unwrap();
        let signal = first.0.signal();
        std::fs::write(other.0.signal(), b"stop").unwrap();
        assert!(!signal.exists());
        let old = first.0.clone();
        drop(first);
        let next = normal.begin(&base).unwrap();
        assert_ne!(signal, next.0.signal());
        assert!(other.0.signal().exists());
        assert_eq!(old.stop(), "idle");
        assert!(!next.0.signal().exists());
        assert!(next.check_cancelled().is_ok());
        drop((normal, preview, other, next, old));
        std::fs::remove_dir(base).unwrap();
    }

    #[test]
    fn task_failure_releases_slot_and_does_not_reuse_signal() {
        let base = test_scratch("spawn-error");
        let state = TaskState::default();
        let start = state.begin(&base).unwrap();
        let path = start.0.signal();
        std::fs::write(&path, b"stop").unwrap();
        drop(start);
        let retry = state.begin(&base).unwrap();
        assert!(!path.exists());
        assert!(!retry.0.signal().exists());
        drop((state, retry));
        std::fs::remove_dir(base).unwrap();
    }

    // 用当前测试程序模拟两个独立引擎，不依赖 Python 或真实音源。
    #[test]
    fn task_signal_listener() {
        let Some(path) = std::env::var_os("LX_TEST_SIGNAL_DIR") else { return };
        let dir = std::path::PathBuf::from(path);
        std::fs::write(dir.join("ready"), b"ready").unwrap();
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(15);
        while !dir.join("stop.flag").exists() {
            assert!(std::time::Instant::now() < deadline);
            std::thread::sleep(std::time::Duration::from_millis(20));
        }
        std::fs::write(dir.join("ack"), b"ack").unwrap();
    }

    fn listener_command(dir: &std::path::Path) -> Command {
        let mut cmd = Command::new(std::env::current_exe().unwrap());
        cmd.args(["--exact", "tests::task_signal_listener"])
            .env("LX_TEST_SIGNAL_DIR", dir)
            .stdout(Stdio::null());
        cmd
    }

    fn wait_until(mut ready: impl FnMut() -> bool) {
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(8);
        while !ready() {
            assert!(std::time::Instant::now() < deadline, "等待测试子进程超时");
            std::thread::sleep(std::time::Duration::from_millis(20));
        }
    }

    #[test]
    fn pause_requires_ack_and_never_touches_another_task() {
        let base = test_scratch("pause-ack");
        let state = TaskState::default();
        let other = TaskState::default();
        let active = state.begin(&base).unwrap();
        let idle = other.begin(&base).unwrap();
        let dir = active.0.directory.path();
        let flag = dir.join("pause.flag");
        let ack = dir.join("paused.ack");
        let zero = std::time::Duration::ZERO;
        assert!(active.0.set_paused(true, zero).is_err());
        assert!(!flag.exists());
        std::fs::write(&ack, b"").unwrap();
        active.0.set_paused(true, zero).unwrap();
        assert!(flag.exists());
        assert!(!idle.0.directory.path().join("pause.flag").exists());
        assert!(active.0.set_paused(false, zero).is_err());
        std::fs::remove_file(&ack).unwrap();
        active.0.set_paused(false, zero).unwrap();
        assert!(!flag.exists());
        assert_eq!(active.0.stop(), "starting");
        assert!(active.0.set_paused(true, zero).is_err());
        drop((state, other, active, idle));
        std::fs::remove_dir(base).unwrap();
    }

    #[test]
    fn task_stop_only_reaches_its_own_process_even_after_restart() {
        let base = test_scratch("two-listeners");
        let normal = TaskState::default();
        let preview = TaskState::default();
        let launch = |state: &TaskState| {
            let start = state.begin(&base).unwrap();
            let dir = start.0.directory.path();
            start.attach(listener_command(dir).spawn().unwrap()).unwrap();
            wait_until(|| dir.join("ready").exists());
            start.0.clone()
        };
        let other = launch(&normal);
        let first = launch(&preview);
        assert_eq!(first.stop(), "stopping");
        wait_until(|| !first.busy());
        assert!(first.directory.path().join("ack").exists());
        assert!(other.busy());
        assert!(!other.signal().exists());
        let second = launch(&preview);
        first.terminate();
        assert!(second.busy());
        assert_eq!(second.stop(), "stopping");
        assert_eq!(other.stop(), "stopping");
        wait_until(|| !second.busy() && !other.busy());
        assert!(other.directory.path().join("ack").exists());
        assert!(second.directory.path().join("ack").exists());
        drop((first, second, other, normal, preview));
        std::fs::remove_dir(base).unwrap();
    }

    #[test]
    fn task_cancel_during_spawn_reaps_unregistered_child() {
        let base = test_scratch("cancel-spawn");
        let state = TaskState::default();
        let start = state.begin(&base).unwrap();
        let dir = start.0.directory.path();
        let child = listener_command(dir).spawn().unwrap();
        wait_until(|| dir.join("ready").exists());
        assert_eq!(start.0.stop(), "starting");
        assert!(start.attach(child).is_err());
        drop(start);
        assert!(!state.current().unwrap().busy());
        drop(state);
        std::fs::remove_dir(base).unwrap();
    }

    // ===== 数据目录与启动容错 =====

    #[test]
    fn dir_is_writable_preserves_existing_probe() {
        let base = test_scratch("probe-collision");
        let dir = tempfile::tempdir_in(base).unwrap();
        let existing = dir.path().join(".write-probe");
        std::fs::write(&existing, b"keep").unwrap();
        assert!(dir_is_writable(dir.path()));
        assert_eq!(std::fs::read(existing).ok().as_deref(), Some(b"keep".as_slice()));
        assert_eq!(std::fs::read_dir(dir.path()).unwrap().count(), 1);
    }

    #[test]
    fn dir_is_writable_detects_write_capability() {
        // 正向：数据根目录下的新子目录应判为可写
        let ok_dir = data_root().join("writable-probe");
        assert!(dir_is_writable(&ok_dir), "应判定为可写: {}", ok_dir.display());
        let _ = std::fs::remove_dir_all(&ok_dir);

        // 反向：拿一个「普通文件」当目录用，create_dir_all 必然失败，
        // 此时必须判为不可写——否则程序会把 WebView2 的数据目录
        // 指向一个永远建不出来的位置，又变成「闪退」。
        let blocker = data_root().join("blocker-file");
        let _ = std::fs::write(&blocker, b"x");
        assert!(
            !dir_is_writable(&blocker.join("child")),
            "文件之下的路径必须判为不可写"
        );
        let _ = std::fs::remove_file(&blocker);
    }

    #[test]
    fn data_root_points_to_a_writable_directory() {
        // 回归重点：data_root 一旦落到不可写位置，启动日志写不出、
        // WebView2 的 profile 也建不出来，直接表现为「闪退」。
        let root = data_root();
        assert!(
            dir_is_writable(&root),
            "data_root 必须是实测可写的目录，实际为 {}",
            root.display()
        );
    }

    #[test]
    fn data_root_is_stable_between_calls() {
        assert_eq!(data_root(), data_root(), "数据根目录必须缓存一致");
    }

    #[test]
    fn startup_log_path_lives_under_data_root() {
        let p = startup_log_path().expect("应能定位启动日志路径");
        assert_eq!(p.parent().unwrap(), data_root());
        assert_eq!(p.file_name().unwrap(), "startup.log");
    }

    #[test]
    fn webview2_data_dir_is_writable() {
        // WebView2 的 controller 创建失败大多源于 profile 目录不可写，
        // 因此这里断言选出来的目录确实可写。
        let dir = webview2_data_dir();
        assert!(dir_is_writable(&dir), "WebView2 数据目录不可写: {}", dir.display());
    }

    #[test]
    fn recoverable_errors_cover_the_known_webview2_failures() {
        for msg in [
            "WebView2 error: 0x800700AA",
            "0x8007000D invalid data",
            "failed to create webview",
            "CreateCoreWebView2Controller failed",
        ] {
            assert!(is_webview_recoverable(msg), "应判定为可重试: {msg}");
        }
        for msg in [
            "window label main already exists",
            "tauri.conf.json 里没有配置任何窗口",
        ] {
            assert!(!is_webview_recoverable(msg), "不应重试: {msg}");
        }
    }

    // ===== 引擎版本标记 =====

    #[test]
    fn engine_version_is_stable_and_hex() {
        let a = engine_version();
        let b = engine_version();
        assert_eq!(a, b, "同一份内嵌 zip 必须得到相同版本号");
        assert_eq!(a.len(), 64, "SHA-256 十六进制应为 64 字符");
        assert!(a.chars().all(|c| c.is_ascii_hexdigit()));
    }

    #[test]
    fn engine_version_reuses_embedded_digest_across_threads() {
        use sha2::{Digest, Sha256};
        let first = engine_version();
        let second = std::thread::spawn(engine_version).join().unwrap();
        assert_eq!(first, format!("{:x}", Sha256::digest(ENGINE_ZIP)));
        assert_eq!(first.as_ptr(), second.as_ptr(), "各命令应共享同一份摘要");
    }

    #[test]
    fn engine_version_changes_with_content() {
        // 长度相同、内容不同也必须得到不同版本（这是改用哈希的原因）
        let mut hasher = <sha2::Sha256 as sha2::Digest>::new();
        sha2::Digest::update(&mut hasher, b"aaaa");
        let h1 = format!("{:x}", sha2::Digest::finalize(hasher));
        let mut hasher = <sha2::Sha256 as sha2::Digest>::new();
        sha2::Digest::update(&mut hasher, b"bbbb");
        let h2 = format!("{:x}", sha2::Digest::finalize(hasher));
        assert_ne!(h1, h2);
        assert_eq!(h1.len(), h2.len());
    }

    // ===== 落雪音源导入 =====

    #[test]
    fn decode_lx_script_plain_js() {
        let js = "lx.on('request', () => {})";
        assert_eq!(decode_lx_script(js).unwrap(), js);
    }

    #[test]
    fn decode_lx_script_gz_prefix() {
        // 构造 gz_ = base64(zlib(deflate(js))) 并验证能还原
        use base64::Engine;
        use std::io::Write;
        let js = "const a = 1;";
        let mut enc = flate2::write::ZlibEncoder::new(Vec::new(), flate2::Compression::default());
        enc.write_all(js.as_bytes()).unwrap();
        let compressed = enc.finish().unwrap();
        let b64 = base64::engine::general_purpose::STANDARD.encode(&compressed);
        let decoded = decode_lx_script(&format!("gz_{b64}")).unwrap();
        assert_eq!(decoded, js);
    }

    #[test]
    fn decode_lx_script_rejects_bad_base64() {
        assert!(decode_lx_script("gz_!!!not-base64!!!").is_err());
    }

    #[test]
    fn sanitize_file_stem_strips_illegal_chars() {
        assert_eq!(sanitize_file_stem("a/b:c*d?e\"f<g>h|i"), "a_b_c_d_e_f_g_h_i");
        assert_eq!(sanitize_file_stem("音源 v1.2"), "音源 v1.2");
    }

    #[test]
    fn sanitize_file_stem_handles_empty_and_dots() {
        assert_eq!(sanitize_file_stem(""), "lx-source");
        assert_eq!(sanitize_file_stem("   "), "lx-source");
        assert_eq!(sanitize_file_stem("..."), "lx-source");
    }

    #[test]
    fn sanitize_file_stem_truncates_long_names() {
        let long = "音".repeat(200);
        let out = sanitize_file_stem(&long);
        assert_eq!(out.chars().count(), 80);
    }

    #[test]
    fn lx_api_candidates_cover_known_layouts() {
        let c = lx_desktop_api_candidates();
        assert!(!c.is_empty());
        assert!(c.iter().any(|p| p.to_string_lossy().contains("lx-music-desktop")));
        assert!(c.iter().any(|p| p.to_string_lossy().ends_with("user_api.json")));
    }

    // ===== 引擎 JSON 输出解析 =====

    #[test]
    fn search_song_deserializes() {
        let json = r#"[{"name":"晴天","singer":"周杰伦","source":"kw","interval":269,
                       "id":"51685512","songmid":"51685512","via":"酷我搜索",
                       "album":"","qualitys":[]}]"#;
        let list: Vec<SearchSong> = serde_json::from_str(json).unwrap();
        assert_eq!(list.len(), 1);
        assert_eq!(list[0].name, "晴天");
        assert_eq!(list[0].interval, Some(269.0));
        assert_eq!(list[0].id, "51685512");
    }

    #[test]
    fn search_song_tolerates_missing_optional_fields() {
        let json = r#"[{"name":"A","id":"1"}]"#;
        let list: Vec<SearchSong> = serde_json::from_str(json).unwrap();
        assert_eq!(list[0].singer, "");
        assert_eq!(list[0].source, "");
        assert_eq!(list[0].qualitys.len(), 0);
    }

    #[test]
    fn song_item_deserializes() {
        let json = r#"[{"name":"晴天","singer":"周杰伦","source":"kw",
                       "interval":"04:29","id":"kw_1"}]"#;
        let list: Vec<SongItem> = serde_json::from_str(json).unwrap();
        assert_eq!(list[0].interval, "04:29");
    }

    // ===== 引擎释放进度 =====

    #[test]
    fn engine_progress_roundtrip() {
        let _guard = ENGINE_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        // 进度只是展示用，但必须能正确读写，且失败后能复位
        set_engine_progress(true, 0, 100);
        let p = engine_progress();
        assert!(p.active);
        assert_eq!((p.done, p.total), (0, 100));

        set_engine_progress(true, 42, 100);
        let p = engine_progress();
        assert_eq!(p.done, 42);

        set_engine_progress(false, 0, 0);
        let p = engine_progress();
        assert!(!p.active, "释放结束后必须收起进度，否则界面永远停在「正在释放」");
        assert_eq!(p.total, 0);
    }

    // ===== 诊断信息 =====

    #[test]
    fn diagnostics_report_contains_key_fields() {
        // 回归重点：这份文本是用户唯一会贴给我们的现场，字段缺一个就等于没现场。
        let report = build_diagnostics_report();
        for needle in [
            "落雪音乐下载器 诊断信息",
            "版本: v",
            "WebView2 运行时:",
            "数据目录:",
            "启动日志:",
            "内置引擎:",
            "startup.log 尾部",
        ] {
            assert!(report.contains(needle), "诊断信息缺少字段: {needle}\n---\n{report}");
        }
        // 引擎段必须给出「已就绪 / 未就绪」之一，不能留空
        assert!(
            report.contains("已就绪") || report.contains("未就绪"),
            "引擎状态缺失"
        );
    }

    // ===== 孤儿引擎副本清理 =====

    /// 测试用临时目录：放在数据根目录下（已验证可写），每个用例用独立名字，
    /// 避免并行执行时互相删目录。%TEMP% 在某些账户/沙箱下不可写，不能用。
    fn scratch(tag: &str) -> std::path::PathBuf {
        let dir = data_root().join(format!("test-{tag}"));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn orphan_engine_dirs_skips_current_root() {
        let base = scratch("orphan-current");
        let cur = base.join("cur");
        let other = base.join("other");
        std::fs::create_dir_all(other.join("engine")).unwrap();
        std::fs::write(other.join("engine").join(".engine_hash"), "h").unwrap();
        std::fs::create_dir_all(cur.join("engine")).unwrap();
        std::fs::write(cur.join("engine").join(".engine_hash"), "h").unwrap();

        let out = orphan_engine_dirs(&cur, &[cur.clone(), other.clone()]);
        assert_eq!(out, vec![other.join("engine")], "当前 root 不能被清理");
        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn orphan_engine_dirs_requires_marker() {
        let base = scratch("orphan-marker");
        let cur = base.join("cur");
        let decoy = base.join("decoy");
        // 用户目录里碰巧叫 engine 的文件夹：没有 .engine_hash，绝不能被删
        std::fs::create_dir_all(decoy.join("engine")).unwrap();
        let out = orphan_engine_dirs(&cur, &[cur.clone(), decoy.clone()]);
        assert!(out.is_empty(), "没有标记文件就不能认定是我们的引擎");
        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn orphan_engine_dirs_dedups_and_tolerates_missing() {
        let base = scratch("orphan-dedup");
        let cur = base.join("cur");
        let a = base.join("a");
        std::fs::create_dir_all(a.join("engine")).unwrap();
        std::fs::write(a.join("engine").join(".engine_hash"), "h").unwrap();
        let missing = base.join("missing");
        // 同一路径重复出现只应清理一次；不存在的候选直接跳过
        let out = orphan_engine_dirs(&cur, &[cur.clone(), a.clone(), a.clone(), missing]);
        assert_eq!(out.len(), 1);
        assert_eq!(out[0], a.join("engine"));
        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn cleanup_orphan_engines_removes_marked_dir_only() {
        // 真实删除路径的覆盖：孤儿（带标记）被删掉，兄弟目录与当前 root 原样保留。
        let base = scratch("cleanup-real");
        let cur = base.join("cur");
        let orphan = base.join("orphan");
        std::fs::create_dir_all(cur.join("engine")).unwrap();
        std::fs::write(cur.join("engine").join(".engine_hash"), "h").unwrap();
        std::fs::create_dir_all(orphan.join("engine").join("_internal")).unwrap();
        std::fs::write(orphan.join("engine").join(".engine_hash"), "h").unwrap();
        std::fs::write(orphan.join("engine").join("_internal").join("big.bin"), vec![0u8; 4096])
            .unwrap();
        // 同级的「别的数据」不在清理范围内
        std::fs::write(orphan.join("settings.json"), b"{}").unwrap();

        let report = cleanup_orphan_engines_for(&cur, &[cur.clone(), orphan.clone()]);
        assert!(report.failed.is_empty());
        assert_eq!(report.removed.len(), 1);
        assert_eq!(report.removed[0].dir, orphan.join("engine"));
        assert!(report.removed[0].bytes >= 4096, "应统计出释放的字节数");
        assert!(report.freed_bytes() >= 4096);
        assert!(!orphan.join("engine").exists(), "孤儿引擎目录必须被删除");
        assert!(orphan.join("settings.json").exists(), "同级其它文件不能动");
        assert!(cur.join("engine").join(".engine_hash").exists(), "当前引擎不能动");
        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn dir_size_sums_nested_files() {
        let base = scratch("dir-size");
        std::fs::create_dir_all(base.join("sub")).unwrap();
        std::fs::write(base.join("a.bin"), vec![0u8; 100]).unwrap();
        std::fs::write(base.join("sub").join("b.bin"), vec![0u8; 250]).unwrap();
        assert_eq!(dir_size(&base), 350);
        assert_eq!(dir_size(&base.join("nope")), 0);
        let _ = std::fs::remove_dir_all(&base);
    }

    // ===== 启动看门狗判据（P0-1）=====
    //
    // 这些用例锁定的正是 2026-11-11 那次漏报：窗口已经不可见、进程却还活着，
    // 而旧判据 get_webview_window("main").is_some() 依然返回 true，
    // 于是看门狗打印「主窗口稳定存在」后静静退场，用户永远等不到那个错误框。

    fn obs(
        hwnd_known: bool,
        hwnd_alive: bool,
        hwnd_visible: bool,
        registered: bool,
        seen_visible: bool,
        deadline_passed: bool,
    ) -> WatchdogObservation {
        WatchdogObservation {
            hwnd_known,
            hwnd_alive,
            hwnd_visible,
            registered,
            seen_visible,
            deadline_passed,
        }
    }

    #[test]
    fn watchdog_healthy_when_window_visible() {
        // Healthy 表示「此刻窗口确实可见」这个事实；是否结束监控由调用方看期限决定。
        assert_eq!(
            judge_watchdog(obs(true, true, true, true, false, false)),
            WatchdogVerdict::Healthy
        );
        // 到期时窗口仍可见：同样是 Healthy，调用方据此记录「稳定存在」并退场
        assert_eq!(
            judge_watchdog(obs(true, true, true, true, true, true)),
            WatchdogVerdict::Healthy
        );
    }

    #[test]
    fn watchdog_fails_fast_when_hwnd_destroyed_and_never_visible() {
        // 复现实测场景 A：DestroyWindow 之后 get_webview_window 仍返回 Some，
        // 但句柄已死、且窗口从未显示过 —— 必须立即判失败，而不是等满 10 秒。
        assert_eq!(
            judge_watchdog(obs(true, false, false, true, false, false)),
            WatchdogVerdict::StartupFailed
        );
    }

    #[test]
    fn watchdog_reports_startup_failure_for_never_visible_window() {
        // 复现实测场景 B（旧判据漏报的那一种）：窗口还活着但不可见、从未显示过，
        // 旧判据会说「稳定存在」，新判据在期限到达后判失败。
        assert_eq!(
            judge_watchdog(obs(true, true, false, true, false, false)),
            WatchdogVerdict::KeepWatching,
            "期限内还不能下结论"
        );
        assert_eq!(
            judge_watchdog(obs(true, true, false, true, false, true)),
            WatchdogVerdict::StartupFailed,
            "从未可见即启动失败"
        );
    }

    #[test]
    fn watchdog_never_reports_failure_after_user_closed_window() {
        // 用户 10 秒内主动关窗：曾经可见 → 之后消失只能是用户操作，绝不能弹框。
        assert_eq!(
            judge_watchdog(obs(true, false, false, true, true, false)),
            WatchdogVerdict::ClosedByUser
        );
        // 关窗后 Tauri 可能顺手把记录也摘掉，同样不许报错
        assert_eq!(
            judge_watchdog(obs(true, false, false, false, true, true)),
            WatchdogVerdict::ClosedByUser
        );
        // 窗口被隐藏（最小化到托盘这类情况）也不许报错
        assert_eq!(
            judge_watchdog(obs(true, true, false, true, true, true)),
            WatchdogVerdict::ClosedByUser
        );
    }

    #[test]
    fn watchdog_degrades_when_hwnd_unknown() {
        // 拿不到 HWND（极端情况）时退化：表里还在就不误报
        assert_eq!(
            judge_watchdog(obs(false, true, false, true, false, false)),
            WatchdogVerdict::KeepWatching
        );
        assert_eq!(
            judge_watchdog(obs(false, true, false, true, false, true)),
            WatchdogVerdict::Healthy
        );
        // 表里也没了、期限已到：仍然判失败
        assert_eq!(
            judge_watchdog(obs(false, true, false, false, false, true)),
            WatchdogVerdict::StartupFailed
        );
        // 表里也没了但期限未到：继续等，可能建窗尚未完成
        assert_eq!(
            judge_watchdog(obs(false, true, false, false, false, false)),
            WatchdogVerdict::KeepWatching
        );
    }

    #[test]
    fn watchdog_ignores_window_registry_presence_alone() {
        // 核心回归：只凭「窗口表里有记录」这一个信号，任何组合都不能判健康。
        for &(alive, visible) in &[(false, false), (true, false)] {
            let v = judge_watchdog(obs(true, alive, visible, true, false, true));
            assert_eq!(
                v,
                WatchdogVerdict::StartupFailed,
                "alive={alive} visible={visible} 时不得不报，否则就是漏报"
            );
        }
    }
}
