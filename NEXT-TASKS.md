# 下一步任务（面向接手者）

> **⚠️ 先读根目录 `AGENTS.md`**：那里有当前状态快照、环境事实、以及**当前唯一的未解问题**
> （引擎写不进 `C:\Users\God Know\Music`，拦截者未确认）与已排除的假设清单。本文档只列任务。
>
> 更新时间：2026-11-28
> 仓库：`C:\Users\God Know\Documents\code\lx-music-download`
> 远端：https://github.com/MyGodKnow/lx-music-downloader （分支 `main`）
> 当前版本：代码里已升到 **1.1.2**，本地有 12 个提交**未推送**（`origin/main` 仍是 `27a57c6`）。
> 作者已撤回 1.1.1 的 GitHub Release（发布页删了，tag `v1.1.1` 仍在），所以 `releases/latest` 现在是 **v1.1.0**。
> 发 1.1.2 的前提：**作者本人验证下载可用**（见 AGENTS.md 第三节）。
> 本文档替代 `HANDOVER.md` 中已过期的待办段落；历史背景仍可查阅 HANDOVER。

---

## 一、先读这些，别重复踩坑

### 环境事实（都是实测得出，不是猜测）

| 事项 | 结论 |
|---|---|
| **网络** | `git push` / GitHub API 必须走代理：`HTTPS_PROXY=http://127.0.0.1:7896`（Clash 用 **7896**，不是常见的 7890）。不设就报 `Connection was reset`。 |
| **`gh` CLI** | **未安装**。建 Release / 传资产用 REST API。凭据在 Windows 凭据管理器 `git:https://github.com`（用户 `MyGodKnow`，有 admin 权限）。 |
| **git 凭据助手** | `~/.gitconfig` 指向 `C:\Users\God Know\.workbuddy\binaries\PortableGit\...\git-credential-wincred.exe`，**该文件不存在**。push 仍能成功（凭据已缓存），但 `git credential fill` 会卡住等输入——**不要用**，会挂死。 |
| **引擎测试** | 必须用 **Python 3.13**（带 mutagen）：`C:\Users\God Know\AppData\Local\Microsoft\WindowsApps\PythonSoftwareFoundation.Python.3.13_qbz5n2kfra8p0\python.exe`。DSH 自带 Python 3.12 **没有 mutagen**，跑测试会有 6 项假失败（`detect_actual_quality` 返回 `''`）。用 3.13 跑 → **184 项全通过**。 |
| **发布构建** | 必须 `cd lx-tauri && npx tauri build --no-bundle`。**`cargo build --release` 不含前端资源**，产物会显示「localhost 拒绝连接」。两者输出路径相同，极易搞混。 |
| **engine.zip** | 已 gitignore。只在改 Python/Node 时重打（PyInstaller + Python 3.13）。当前引擎包（2026-11-22 09:16）已含 `_ensure_utf8_stdio` 修复，**不要无谓重打**。 |
| **引擎 exe 的写入受限** | 沙箱会话里助手拉起的进程写 `%TEMP%` / `C:\Users\...\Music` 会被拒（Errno 13），这是**沙箱策略**，别据此推断用户环境；但用户在真实环境双击运行时**也**出现过同一目录的 `WinError 5`（见 AGENTS.md 第三节对照实验），所以「引擎 × 特定路径」的拦截是真实存在的，**拦截者仍未确认**。作者已决定改用其它下载目录，并在界面上直接显示实际落点（AGENTS.md 第四节第 13 条）。 |
| **本机杀软** | 安全中心里能看到 Kaspersky 的**残留登记**，但**实际没装**（无安装目录/进程/服务）；真正在跑的是 **ReasonLabs**（`C:\Program Files\ReasonLabs`、`rsSyncSvc`、`HipsDaemon`）。判断拦截时别只看安全中心列表。 |

### 上一轮做了什么（1.1.1）

修复「双击后窗口闪一下就消失」。根因：WebView2 的 profile 目录建不出来 →
`CreateCoreWebView2Controller` 失败 → wry 销毁窗口 → Tauri 事件循环不退出 →
进程变成「任务管理器里看得见、界面上没有」的僵尸。

落地了四层防护（都在 `lx-tauri/src-tauri/src/lib.rs`）：

| 机制 | 位置 |
|---|---|
| 数据目录四级回退（实测可写性） | `data_root()` @ 69 |
| WebView2 数据目录可写性探测 | `webview2_data_dir()` @ 2320 |
| 建窗失败按错误类型自愈重试 | `create_main_window()` @ 2243、`is_webview_recoverable()` @ 2302、`reset_webview_data_dir()` @ 2335 |
| 启动看门狗 | `spawn_startup_watchdog()` @ 2198 |
| 启动日志 / 错误弹框 | `startup_log()` @ 117、`run()` @ 2103、`record_boot_trace()` @ 2060 |

---

## 二、P0：三件事（✅ 已于 2026-11-22 全部完成并验证）

> 原则：**先证明问题存在，再改代码**。上一轮的教训是「加了防护但没验证防护本身是否有效」。
>
> 三项目前状态：P0-1 / P0-2 / P0-3 均已落地，验证记录见每节末尾的「验证结果」。
> 版本号尚未改动（仍为 1.1.1），发版由作者决定。

### P0-1　看门狗判据可能完全无效（最优先）

**现象／证据**

`spawn_startup_watchdog()`（`lib.rs:2198`）用 `app.get_webview_window("main").is_some()` 判断窗口是否还在（第 2204 行）。

但在 2026-11-11 的一次实测中：窗口已被销毁、进程存活 14 秒、**错误弹框始终没出现**。
弹框不依赖文件写入，它没出现就说明看门狗走了 `continue` 分支；
也就是说 `get_webview_window("main")` 在 HWND 已被销毁后**仍返回 `Some`**。

**这意味着看门狗目前形同虚设**——它本该兜底的那个故障，它兜不住。

**要先做的验证（不要跳过）**

1. 写一个最小复现：让 WebView2 初始化必然失败（最简单的办法是临时把 `webview2_data_dir()` 指向一个**不可写**路径，或在建窗后立刻 `DestroyWindow`）。
2. 在该场景下打印 `get_webview_window("main").is_some()`、`window.is_visible()`、`window.hwnd()` 的返回值。
3. 确认哪个信号能可靠区分「窗口健在」与「HWND 已销毁」。

**修复方向**

把判据从「管理器里有没有这条记录」改成「窗口是否真的可见／句柄是否有效」，例如：

```rust
let alive = app
    .get_webview_window("main")
    .map(|w| w.is_visible().unwrap_or(false))
    .unwrap_or(false);
```

同时注意**别引入误报**：用户如果在 10 秒内主动关窗，不能弹「启动失败」。
建议先记录「是否曾经观察到窗口可见」，只有「从未可见过」才判定为启动失败；
并把「判定逻辑」抽成纯函数，方便单测（现在的逻辑埋在闭包里，无法测）。

**验收**

- 构造 WebView2 失败场景 → 必须弹框 + 写日志 + 退出码 1，且不留僵尸进程。
- 正常启动 → 10 秒后看门狗安静退出，日志出现「主窗口稳定存在」。
- 启动后 2 秒内关闭窗口 → **不弹任何错误框**，正常退出。
- 新增单测覆盖判定函数。

**实测结论（2026-11-22，一次性 debug 探针，结论落地后探针已删除）**

在「窗口刚被 DestroyWindow、Tauri 还没来得及处理销毁事件」的同一帧采样：

| 现场 | get_webview_window | IsWindow | IsWindowVisible | hwnd() | is_visible() |
|---|---|---|---|---|---|
| 窗口健在可见 | Some | true | true | Ok(句柄) | Ok(true) |
| 窗口被销毁 | **Some（陈旧）** | false | false | Ok(旧句柄) | Ok(false) |
| 窗口在但不可见 | Some | true | false | Ok(句柄) | Ok(false) |

三条结论：

1. `get_webview_window("main").is_some()` **完全无法区分这三种情况**，它只回答「窗口表里有没有记录」，
   这就是漏报的直接原因；复现时旧判据在「窗口不可见」状态下照样打印「主窗口稳定存在，退出监控」。
2. `hwnd()` 单独用不可靠（返回的是陈旧句柄），必须对它调 `IsWindow`。
3. `is_visible()` / `hwnd()` 都是 `window_getter!`，即「发消息给事件循环 + `rx.recv()` 无超时等回包」；
   窗口从 tao 窗口表里消失后那条消息**永远没人应答**，在后台线程调用会永久阻塞——
   所以看门狗**不能用**这两个 API 轮询，只能用缓存的 HWND + Win32 直查。

**落地实现**

- `hwnd_is_alive()` / `hwnd_is_visible()`：Win32 `IsWindow` + `GetWindowThreadProcessId`（防 HWND 复用）与
  `IsWindowVisible`，不发消息、不阻塞。
- `WatchdogObservation` + `judge_watchdog()`：判定逻辑抽成**纯函数**，6 个单测覆盖
  （健康 / 句柄死亡 / 从未可见 / 用户关窗 / 取不到句柄的退化模式 / 「仅凭窗口表不得判健康」的回归）。
- 防误报靠 `seen_visible`：只要曾经看到过窗口可见，之后消失一律判「用户关窗」，不弹框。

**验证结果**

| 场景 | 手段 | 结果 |
|---|---|---|
| 从未可见 | `SW_HIDE` 在首个采样前隐藏窗口（期限缩短到 2s） | 弹框「落雪音乐下载器 启动失败」+ 日志 `[致命] 看门狗：主窗口从未可见` + **退出码 1** + 进程退出 |
| 正常启动 | 正式包连跑 14s | 日志「看门狗：主窗口稳定存在（已观察 10014ms，可见），退出监控」，无弹框 |
| 2 秒内关窗 | WM_CLOSE 关掉主窗口 | 进程正常退出 exitCode=0，**无任何错误框**、无 `[致命]` 日志 |
| 单元测试 | `cargo test` | 54 项全通过（新增 6 项） |

---

### P0-2　没有单实例保护

**现状**

`Cargo.toml` 只有 `tauri-plugin-opener` / `tauri-plugin-dialog`（lib.rs:2149-2150），
没有 `tauri-plugin-single-instance`。

**风险**

双击两次会起两个进程，共享同一个引擎目录与 WebView2 profile：

- 第二个实例可能因 profile 被占用而失败（本项目已确认会撞 `ERROR_BUSY 0x800700AA`）；
- 更糟的是两个实例**同时下载同一批歌、互相覆盖输出文件**；
- 数据目录回退逻辑会让第二个实例悄悄换一个 profile 继续跑，问题被掩盖。

**做法**

接入 [`tauri-plugin-single-instance`](https://tauri.app/plugin/single-instance/)：
第二次启动时把已有窗口 `set_focus()` / 取消最小化，然后立即退出，不要再建窗口。

**验收**

连续双击两次 → 只有一个主窗口、只有一个 `lx-tauri.exe` 进程；
第二次启动在 1 秒内退出，且不产生新的 WebView2 profile 目录。

**落地实现**

- `Cargo.toml`：`tauri-plugin-single-instance = "=2.4.5"`（**精确锁定**，原因见下）。
- `build_app()` 里**第一个**注册该插件；回调里 `unminimize() + show() + set_focus()`。
- 插件在自身 setup 阶段抢命名互斥体，抢不到就转发命令行给已有实例并 `process::exit(0)`——
  这个时机早于本应用的 setup，因此第二个进程**不会建窗、不会碰 WebView2 profile**。

**为什么锁 2.4.5 而不是最新版**

`tauri-plugin-single-instance` 2.5.x 要求 `tauri = ^2.12`，会连带把
`wry 0.55 → 0.57`、`tao 0.35 → 0.37`、`webview2-com 0.38 → 0.39` 一起升上去
（实测 Cargo.lock 变动 487 增 / 247 删）。GUI 核心栈整体跃迁对一次单实例加固来说风险过大，
而 2.4.5 只要求 `^2.10`，与当前 tauri 2.11.5 完全兼容，lock 仅新增 17 行。
**升级 tauri 到 2.12 应作为独立改动单独验证，不要和本项混在一起。**

**验证结果（正式包）**

| 指标 | 结果 |
|---|---|
| 第二次启动退出耗时 | 79 ms（要求 < 1000 ms） |
| 退出码 | 0 |
| `lx-tauri.exe` 进程数 | 1 |
| `webview2*` profile 目录数 | 1 → 1（没有新建） |
| 首个实例日志 | `单实例：检测到重复启动，已聚焦现有窗口` |

---

### P0-3　引擎解压失败会静默降级到系统 Python

**现状**

`resolve_engine()`（`lib.rs:347`）：

```rust
if let Ok(exe) = ensure_engine() { return (exe.to_string_lossy().to_string(), Vec::new()); }
("python".to_string(), vec![default_script()])   // ← 失败静默降级
```

`ensure_engine()` 的错误被 `if let Ok` 吞掉，**完全不留痕**。

**后果**

用户机器上没装 Python 时，最终报的是「启动子进程失败: 系统找不到指定的文件」之类，
而真正原因（engine.zip 损坏 / 磁盘满 / 目录无权限）永远不会出现。这类工单无法远程诊断。

**做法**

1. `resolve_engine()` 改为返回 `Result`，或在失败分支把 `ensure_engine()` 的错误写进 `startup_log`。
2. 若最终必须降级到系统 Python，在降级前记一条 `[警告] 内置引擎不可用: <原因>`。
3. 前端在引擎不可用时给出可读提示（而不是让用户对着空列表猜）。

**验收**

故意破坏 `%LOCALAPPDATA%\落雪下载\engine\`（例如把 `lx_music_downloader.exe` 改名）→
`startup.log` 必须出现具体错误原因；界面给出可读提示。

**落地实现**

- `resolve_engine()` 改为 `match ensure_engine()`，失败分支调 `note_engine_fallback(&err)`：
  用 `OnceLock<String>` 保证**只在首次失败时写日志**（`resolve_engine` 被每条命令调用，
  每次写会把 startup.log 刷爆），日志内容为 `[警告] 内置引擎不可用: <原因>` + 引擎目录 + 日志路径。
- 新增 `engine_status` 命令（async + `spawn_blocking`，首次运行要解压 43MB）返回
  `{ ok, reason, engineDir, logPath }`；前端挂载时查一次。
- 前端：不可用时在顶部显示红色横幅（原因 + 日志路径 + 处置建议），并往日志区补一条 error。

**验证结果（正式包）**

构造方式：把引擎目录整体删除，并在同级的 `engine.staging` 位置放一个普通文件
（`create_dir_all` 必然失败，等价于磁盘异常/残留文件把解压堵死）。

- `startup.log` 出现：
  `[警告] 内置引擎不可用: 创建引擎目录失败: 当文件已存在时，无法创建该文件。 (os error 183)`
  `[警告] 已降级到系统 Python（仅开发环境可用）。引擎目录: …\engine，启动日志: …\startup.log`
- 界面顶部出现红色横幅「内置下载引擎不可用，已退回系统 Python」，含原因、日志路径与处置建议，
  另有「知道了」可关闭（截图见 `.probe/engine-banner2.png`）。
- 移除破坏物后重启：引擎自动重新解压，横幅不再出现。

**注意**：验收文档里「把 `lx_music_downloader.exe` 改名」这种破坏方式其实**验不出问题**——
`ensure_engine()` 发现 `.engine_hash` 与 EXE 都不匹配时会自动重新解压，属于自愈路径。
要复现「解压失败」，得让解压本身失败（占位文件、只读目录、磁盘满）。

---

## 三、P1：用户可感知（建议 1.2.0）

| 项 | 现状 | 建议 |
|---|---|---|
| ~~首次启动无进度~~ ✅ | 已实现进度浮层（逐条目进度 + 百分比） | 见下方「P1-首次启动进度（已完成）」 |
| ~~孤儿引擎副本~~ ✅ | 已实现：启动后后台清理非当前 `data_root()` 下的 `engine/` | 见下方「P1-孤儿引擎副本（已完成）」 |
| ~~诊断难收集~~ ✅ | 已实现：「关于」页「复制诊断信息」按钮 | 见下方「P1-诊断信息一键复制（已完成）」 |
| ~~`--min-quality` 默认~~ ✅ | 已改为 **128k**（作者确认） | 见下方「P1-最低音质默认 128k（已完成）」 |

### P0-BUG-下载报 Errno 13（✅ 2026-11-22 修复，待作者验证）

**现象**：日志里大量 `[Errno 13] Permission denied: '...\xxx.part.partN'`，看起来整批失败。

**关键事实（作者提醒后重新核对，此前结论有误）**

- 这条日志里报 Errno 13 的 15 首歌，**其中 12 首最终都有完整成品**（14~84MB 的 FLAC），
  且下载目录里**没有 part 残留**；整个目录本来就有 150+ 首成功下载的无损。
- 所以 Errno 13 **不是**「目录不可写」。此前我一度判成「安全软件拦截未签名程序写音乐库」，
  **这是错的**：Kaspersky 只有安全中心残留登记（实际没装），真正的 ReasonLabs 也没拦。
  错误根源是：在 DSH 沙箱里由助手拉起的引擎进程写 `%TEMP%` / `Music` 会被拒，
  我拿沙箱现象当成了用户环境现象。

**真正成因：同一首歌被并发下载，两个线程抢同一个临时文件**

临时文件名原本固定为 `<目标>.part`（分片是 `<目标>.part.partN`）。
同一首歌的多条记录（歌单里同名同歌手，实测 804 条里有 53 组）、或多通道/重试重叠时会并发，
两个线程写同一个文件：**Windows 上第二个 `open(...,'wb')` 直接抛 PermissionError(errno 13)**。
而且失败清理的 `safe_unlink` 会删掉对方正在写的分片，
于是两边互相踩，日志里就是一连串 Errno 13；运气好的那次最终写成了成品（所以「有成品、无残留」）。

**修复**

1. 每次下载尝试用**独占临时文件名**（`unique_part_suffix()` = pid+线程 id+序号），
   互不抢句柄；失败清理只清自己的文件。
2. 落盘用 `os.replace` 原子改名；若同名成品已被对方产出，直接视为成功（不报错、不重下）。
3. 目录不可写的可读提示**保留**（真有人是只读目录/磁盘满），但改为
   「单次 PermissionError 不立刻判目录不可写」——先用 `check_dir_writable()` 实测再定性，
   避免把偶发占用误报成环境故障而中止整批。

**验证**

| 场景 | 结果 |
|---|---|
| 并发回归单测（模拟 Windows 独占语义） | 新实现通过；**旧实现必失败**（实测 `WinError 183`） |
| 引擎测试 | 192 项通过（原 184 + 新增 8） |
| Rust 测试 / clippy | 61 项通过 / 干净 |
| 真实目录核对 | 报错歌 15 首中 12 首有成品、0 part 残留 → 佐证「中间失败、最终成功」的判断 |

**仍未解释**：日志里另有 3 首（三叔说-海市蜃楼、人是猫、Billie Jean）确实没有成品，
但那几首的错误是「所有音源均未返回可用链接」/「返回错误页」/「block ip」——属音源侧问题，
与本 bug 无关（修不修都不影响它们的失败原因）。

### P1-首次启动进度（✅ 2026-11-22 完成）

首次启动要把内嵌引擎包 43MB 解压成 103MB、131 个条目。这段时间界面只有一个空列表，
用户以为程序卡死（收到过多次「双击后没反应」的反馈）。

现在后端在解压循环里逐条目更新进度，前端轮询并显示浮层：
「首次启动，正在释放内置引擎…」+ 进度条 +「51 / 131 个文件｜只需这一次，之后启动是秒开」。

实现要点：

- `archive.extract()` 换成手写逐条目循环（这是唯一能拿到进度的办法）。
  已验证与原来**等价**：新解压 132 个文件 / 103.3MB，与旧解压结果逐文件比对只差
  一个运行期产物 `lx-downloader-crash.log`；解压出的引擎直接运行 `--dump-config` 正常返回。
- 用「条目数」而不是字节数做进度：条目数在打开压缩包时就已知，进度条不会卡在 7% 不动。
- 解压失败时进度必须复位，否则界面会永远停在「正在释放」。
- 解压路径用 `enclosed_name()` 过滤带 `..` 的条目，避免越界写入。

**验证方式**：本机解压只要 0.8 秒，进度条一闪而过，无法直接观察。
为此临时加了 `LX_SLOW_EXTRACT` 放慢解压（每 10 个条目 sleep 400ms）跑正式包截图确认浮层渲染正确，
验证后该开关已删除（当前代码中已无此字符串）。

### P1-最低音质默认 128k（✅ 2026-11-22 完成，作者确认的产品决策）

此前默认 `min_quality = 320k`：目标音质缺源时最多只降到 320k，
而本项目面对的多是「能听就行」场景，320k 起降级常常直接失败收场。

改动共 4 处（前端 1 + 引擎 3）：

- `App.tsx` 的 `useState("320k")` → `128k`；下拉框 128k 标注「（推荐）」；
- 引擎 `lower_quality_options()` 默认参数、`DEFAULT_CONFIG['min_quality']`、`--min-quality` argparse 默认值；
- 测试 `test_lower_quality_options_default_floor_is_320k` 相应改名为 `..._is_128k` 并更新期望值。

**注意**：老用户设置里已存的 `min_quality` 会被原样读回（本机实测仍是 320k），
只有新用户 / 恢复默认才会得到 128k。这是刻意的——不覆盖用户已做的选择。

### P1-诊断信息一键复制（✅ 2026-11-22 完成）

用户报障时最需要 `startup.log`、WebView2 版本与引擎状态，但此前要他自己去
`%LOCALAPPDATA%\落雪下载\` 里翻文件——绝大多数工单因此完全没有现场。

现在「关于」页有「复制诊断信息」按钮，后端 `diagnostics_report` 命令一次给出：

- 版本、EXE 路径、WebView2 运行时版本、操作系统；
- 数据目录、启动日志、WebView2 数据目录；
- 内置引擎目录、就绪状态（版本是否匹配）、降级原因（若有）、内嵌引擎包版本前缀；
- `startup.log` 尾部最近 40 行。

**关键约束**：这个命令**不解压、不起子进程**（用 `engine_is_fresh()` 只读判断），
所以首次启动解压到一半时点它也会立刻返回，不会卡界面。

实现：`build_diagnostics_report()` + `diagnostics_report` 命令 + 前端 `copyDiagnostics()`，
复用已有 `navigator.clipboard`（与「复制 QQ / 邮箱」同一条已验证路径）。

### P1-孤儿引擎副本清理（✅ 2026-11-22 完成）

数据目录是按可写性探测出来的，一旦从 AppData 回退到 EXE 同级，旧位置的引擎副本
（实测 111MB）就再没人删了。现在启动后在后台线程扫描全部候选数据根，
清掉**非当前** root 下带 `.engine_hash` 标记的 `engine/`：

- 只认 `.engine_hash` 标记 → 用户目录里碰巧叫 `engine` 的文件夹不会被误删；
- 只删 `engine/` 子目录 → 同级的数据库 / 日志 / 音源不动；
- 删不掉（文件被占用 / 权限不足）只记 `[警告]`，留给下次启动，绝不影响启动流程；
- 单实例保护（P0-2）保证同一时刻只有一个实例，不会删掉别的实例正在用的引擎。

实现：`orphan_engine_dirs()` / `cleanup_orphan_engines_for()` / `spawn_orphan_engine_cleanup()`，
5 项单测（含真实删除路径、标记校验、去重、当前 root 不删、释放字节统计）。

**验证说明**：删除逻辑由单测真实覆盖（同一进程创建并删除目录树）；
DSH 沙箱里 App 进程是受限令牌，连自己在 TEMP 下新建的目录都删不掉（`os error 5`），
所以运行期正向删除无法在沙箱内复现——这不是代码问题（沙箱限制见第五节）。

### P0-落点横幅：把「文件实际保存到哪」显示在界面上（✅ 2026-11-28）

作者实测发现：引擎把文件下到了回退目录（`落雪下载数据\engine\downloads`），
而「已自动改用可写目录」只出现在几千行日志里的一行——用户下完 87 首才发现文件不在自己
设置的音乐目录。作者决定（方案 A）改用其它下载目录，并要求**界面直接说清楚落点**。

**实现三层，缺一层就退化成「只有日志里一行」**

| 层 | 文件 | 内容 |
|---|---|---|
| 引擎 | `lx_music_downloader.py` | `build_location_marker()` 打印 `##LOCATION## {json}`（requested/actual/reason/fallback/inTemp）；未回退也发，界面据此复位旧告警 |
| Rust | `lib.rs` | `parse_location_marker()` + `LocationState` + `download-location` 事件 + `last_download_location` / `reveal_in_explorer` 命令；落点被换掉时同时写 `startup.log` |
| 前端 | `App.tsx` / `App.css` | 常驻横幅：实际路径（等宽字体）+ 原目录 + 原因 +「打开文件夹 / 复制路径」；回退时琥珀色告警，正常时蓝色信息条 |

**关键细节**

- 目录决策已从「启动音源服务之后」提前到「预检之后、启动音源之前」：否则横幅要等 Node 预热几秒才出现。
- 「是否换了目录」必须做写法归一化（尾斜杠 / 大小写 / 斜杠方向），否则每次都弹假告警：
  `Path("D:/Music")` 在 Windows 上会变成 `D:\\Music`，这就是必须归一化的实证。
- 落点标记不进入日志区（与 `##PROGRESS##` 同一机制），避免与引擎自己打的人话警告重复。

**验证**

| 项 | 结果 |
|---|---|
| 引擎单测 | 208 项通过（新增 3 项：标记格式、回退标记、临时目录标记） |
| Rust 单测 | 66 项通过（新增 5 项：解析、忽略无关行、字段容错、写法归一化、打开不存在目录报错） |
| clippy `-D warnings` / tsc | 干净 / 0 错误 |

**未验证**：横幅的实际渲染效果（DSH 沙箱里 WebView2 起不来，无法在沙箱内截图），需作者双击测试包确认。

### P0-跨源兜底：多音源搜索 + 候选暂存 + 逐个试到成功（✅ 2026-11-28）

作者实测时提的要求：「下载失败后多平台搜索（小蜗/小枸/小秋/小芸/小蜜/聚合大会），
然后暂存链接（歌名和歌手符合，且时长只差 ±1 秒以内的），挨个尝试一下，直到成功」。

原来 `searchByName` 其实**已经**跨音源并行搜（`requestHandlers` 全量 × kw/kg/wy/tx 四平台），
但有三处让它在实际使用中几乎用不上：

| 问题 | 原状 | 现在 |
|---|---|---|
| 闸门太早 | 3 个候选 / 2 个源就收工 | **8 个候选 / 4 个不同源** |
| 容差太松 | 时长 ±15s | 兜底路径 **±1s**（筛选与验收都是） |
| 候选不带元数据 | 只有 `{url, quality, via}` | 增加 `name/singer/interval`，Python 才能按规则过滤 |

**落地**

- 引擎新增纯函数：`candidate_has_version_noise()`（伴奏/翻唱/Live/remix 直接丢）、
  `candidate_title_key()`（全半角/大小写/空格/括号后缀归一化）、
  `candidate_matches()`、`filter_cross_source_candidates()`。
- 候选落盘：下载目录下 `.lx-candidates.json`（原子写 + 进程内锁 + 300 首上限）。
  「重试失败的歌」优先用缓存，不必重新搜全网；缓存损坏/版本不符时静默降级为无缓存。
- `download_with_candidates(..., interval_tolerance=15)`：兜底路径传 1，主路径保持 15。
- 尝试顺序改成「外层候选、内层音质档」：一个候选在某档只是音质不达标时，下一档能复用
  同一份文件，先把该候选试完再换下一个；成功即 `break` 两层，不再消耗剩余候选。

**验证**

| 项 | 结果 |
|---|---|
| 引擎测试 | 216 项通过（新增 8 项：归一化/版本噪声/±1s/歌手/畸形条目/缓存往返/缓存损坏/逐个试到成功） |
| 「成功即停」 | 断言只尝试了第 1、2 个候选，第 3 个未被消耗；且不进失败清单、候选已落盘 |

**注意**：`±1s` 严格验收只作用于跨源兜底；主路径（原源/替代源直查）仍是 ±15s，
否则会把数据库时长略有出入的正常文件判死（那是另一类误杀）。

### P1-提速与进度可见（✅ 2026-11-28）

作者反馈「下载慢」，并要求界面能看清进度。实测基线：15 分钟 153 首 / 4.3 GB ≈ 4.8 MB/s。

**提速三处**

| 改动 | 原状 | 现在 | 依据 |
|---|---|---|---|
| 并发窗口下限 | 失败率 >0.35 时降到 4 | 降到 **8** | 掉到 4 之后几乎爬不回来（回升要连续 6 首低失败率，而低并发本身更慢） |
| 大文件分片 | 最多 4 片 | 被限速且 >20MB 时 **6 片** | 无损文件单连接常被 CDN 限速；小文件仍 4 片（固定开销占比高） |
| 探测开销 | 每次重试都探测（DNS+TLS+首包） | 同 URL 结果缓存 **60s** | 批量下载下这部分是纯重复开销 |

**SSL 降级记忆**：6 片在某些 CDN 上会 SSL EOF。失败后记住该主机并降回 4 片重试一次，
而不是让整首歌失败；后续对同一主机直接按 4 片决策（_MULTIPART_HOST_FAILURES）。

**进度可见**

进度事件新增三个字段（引擎 → Rust 原样转发 → 前端渲染）：

- bytesPerSec：实时吞吐（由下载写盘时累加的字节数算出，add_downloaded_bytes）
- etaSec：按平均速度估算的剩余秒数
- activeSongs：正在下载的歌曲名（最多 3 首）

界面在进度条上方显示「· 12.3 MB/s · 剩余约 8 分 20 秒」，下面一行显示正在下载的歌名。

**验证**：引擎 231 项通过（新增 7 项：6 片阈值 / 小文件 4 片 / 快连接不分片 / 主机降级 / 探测缓存命中与过期 / 字节计数）。

### P1-第二轮提速：取链流水线（✅ 2026-11-29）

作者反馈「家宽千兆，还是慢」。实测定位到真正的瓶颈——**不在带宽**：

| 歌曲 | 取链接 | 下载 | 其他 | 合计 |
|---|---|---|---|---|
| Don't You Want Me | 45.8s | 8.8s | 0.0s | 54.6s |
| 刀子 | 40.6s | 22.0s | 0.0s | 62.6s |
| 室内系的TrackMaker | 42.0s | 1.4s | 92.4s | 135.7s |
| 海市蜃楼 | 78.4s | 4.5s | 98.3s | 181.3s |
| 高阶萌妹成长指南 | 153.8s | 5.4s | 40.1s | 199.3s |

取链是下载的 5–30 倍，千兆带宽绝大部分时间空转。

**改动**

1. **取链流水线**（start_prefetcher）：后台 3 个线程按顺序替后面的歌取链，
   worker 命中预取缓存就直接下载，不再排队等链接。
2. **两级缓存都有 TTL**（预取 300s / 搜索 300s）：音源直链带签名，过期链接必须丢弃，
   否则表现为「同一批失效 URL 被反复消费」。预取条目**取用即删**，避免两个 worker 抢同一批链接。
3. **跨源搜索复用**：前面的源「完全无链接」时并行发搜索并缓存结果，兜底阶段直接取用。
4. **单首预算 150s → 90s**（作者确认）：冷门歌更快判失败进清单。

**实测对照（同一批 8 首、同机、16 并发）**

| 指标 | 改前 | 改后 |
|---|---|---|
| 作业跨度 | 338.9s | **197.1s（-42%）** |
| 成功 / 失败 | 4 / 4 | **6 / 2** |
| 单首最长合计 | 199.3s | 136.7s |

**注意**：失败的那两首（Mameyudoufu Remix、消音伴奏）两批都失败，原因是音源侧本质不支持
（加密格式 / block ip / 仅授权客户端 / 只有 128k）。改后成功率提高是因为另外两首原本被
150s 预算拖死，现在能在预算内完成——不是流水线让坏源变好了。

**验证**：引擎 238 项通过（新增 7 项：预取往返与取用即删 / 预取过期 / 键区分音源音质 /
搜索缓存往返与过期 / 清空 / 预算 90s）。

---

## 四、P2 / P3

**P2 工程化**

- 发布流程目前是手工 REST 调用。建议写 `scripts/release.ps1`：
  改版本号 → 构建 → 算 SHA-256 → 建 Release → 上传资产。注意 `gh` 没装，用 REST API。
- 资产命名不统一：v1.0.0 是 `lx-music-downloader-1.0.0-windows-x64.exe`，之后是纯版本号。
  自动更新靠 `assets.find(a => /\.exe$/i.test(a.name))` 挑第一个（`lx_url_server.js:2025`），
  **能工作但很脆**——多传一个 exe 就挑错。固定命名 + 收紧正则。
- 看门狗逻辑无测试覆盖，这正是它失效没被发现的原因（见 P0-1）。

**P3 功能（作者自有待办，见 HANDOVER）**

- 搜索源稳定性：酷我 `search.kuwo.cn/r.s` 是无鉴权老接口，随时可能下线。
- 歌单页日志串页：各 Tab 共用同一个 `logs` 数组。
- 代码签名：Certum 开源证书要求 GitHub 1k star（现 11），短期不现实；
  维持「README 说明 + SHA-256」即可。**不要为 SmartScreen 买 EV，微软已取消 EV 绕过机制。**

---

## 五、不要做的事（已排除的假设，别浪费时间）

- **不要**怀疑「缺少 WebView2 运行时」：`GetAvailableCoreWebView2BrowserVersionString` 返回正常，
  运行时版本探测在 `startup.log` 里能看到。
- **不要**用 HTTPS 代理探测去猜端口：Clash 是 **7896**（`127.0.0.1:7896`，已验证）。
- **不要**用 `git credential fill`：助手路径已损坏，会卡住。
- **不要**用 `cargo build --release` 的产物做发布验证：会得到 dev 页面。
- **不要**在 DSH 沙箱里断言 WebView2 坏掉：沙箱下**任何** 新建 WebView2 控制器都会失败
  （`0x800700AA`），包括别的正常应用，那是沙箱限制不是真实故障。
- **不要**以为引擎测试有历史欠账：用 Python 3.13 跑是全绿的（184/184）。

---

## 六、交付前检查表

```powershell
# 1. 引擎测试（必须用 3.13，带 mutagen）
cd lx-downloader
& "C:\Users\God Know\AppData\Local\Microsoft\WindowsApps\PythonSoftwareFoundation.Python.3.13_qbz5n2kfra8p0\python.exe" -m unittest discover -s tests
# 期望：Ran 184 tests ... OK

# 2. 前端类型 + Rust 测试
cd ..\lx-tauri && npx tsc --noEmit
cd src-tauri && cargo test      # 期望 48+ 项全通过
cargo clippy --all-targets -- -D warnings

# 3. 正式包（不是 cargo build！）
cd ..\lx-tauri && npx tauri build --no-bundle

# 4. 启动验证：窗口 visible=True、WebView2 子进程 >0、startup.log 有「主窗口创建成功」
Get-Content "$env:LOCALAPPDATA\落雪下载\startup.log" -Tail 10

# 5. 发布（记得先设代理）
$env:HTTPS_PROXY = "http://127.0.0.1:7896"
```

发布后必须**从下载地址再拉一次**，比对 SHA-256 与本地一致，才算完成。
