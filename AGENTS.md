# AGENTS.md — 给接手者的工作约定

> 本文件是**给 AI 助手/接手开发者**的操作约定与当前状态快照。
> 任务清单看 `NEXT-TASKS.md`；构建步骤看 `BUILD.md`；历史背景看 `HANDOVER.md`。
> 最后更新：2026-12-31

---

## 一、当前状态（2026-12-31）

| 项 | 值 |
|---|---|
| 发布版本 | **[v1.2.0](https://github.com/MyGodKnow/lx-music-downloader/releases/tag/v1.2.0)**（提交 a5b066d，Release ID 505427182，作者已实测通过，已核对 latest） |
| 发布文件 | LX-Music-Downloader-1.2.0.exe（Windows x64，唯一上传资产，59,042,304 字节） |
| SHA-256 | C2574FE5DE297BC5E9F17D7A68A3ABA9738F6DAC6FED3230A402AE1F6262779F（公开下载回拉、构建产物与验证版一致） |
| 本机验证包 | 验证版-a5b066d/落雪音乐下载器.exe。仓库根目录同名文件仍为 1.1.2 |
| 引擎测试 | Python 3.13 下 345 项通过，Node 语法检查通过 |
| Rust 测试 / clippy | 87 项通过，Clippy 无告警 |
| 前端 tsc | 0 错误 |

**发版流程**：作者本人验证通过并明确指示发布 → `git push` → 打对应版本的 tag 并推送 → 建 Release（只挂**一个** exe）→ 从公开下载地址回拉并比对 SHA-256。

---

## 二、环境事实（实测，不要重新猜）

| 事项 | 结论 |
|---|---|
| 网络 | 必须 `$env:HTTPS_PROXY = "http://127.0.0.1:7896"`（Clash 是 7896） |
| 引擎测试 | 必须用 Python 3.13：`C:\Users\God Know\AppData\Local\Microsoft\WindowsApps\PythonSoftwareFoundation.Python.3.13_qbz5n2kfra8p0\python.exe`（3.12 无 mutagen，会有 6 项假失败） |
| 发布构建 | 必须 `cd lx-tauri && npx tauri build --no-bundle`；`cargo build --release` 不含前端资源 |
| 产物复制 | 复制到仓库根 `落雪音乐下载器.exe` 前，**先确认该文件没被正在运行的实例占用**（否则静默失败，你会发旧包） |
| 引擎打包 | 改 Python 后必须重打：`python -m PyInstaller --noconfirm --clean lx_music_downloader.spec`，再用 .NET `ZipFile.CreateFromDirectory(dist\lx_music_downloader, engine.zip, Optimal, false)`（**必须先删旧 zip**，否则抛「已存在」） |
| git 凭据 | **不要**用 `git credential fill`（助手路径损坏会卡死）；push 靠已缓存凭据，会出现 wincred 找不到的告警但**不影响** |
| 杀软 | 安全中心里 Kaspersky 是**残留登记**（没装）；实际装的是 **火绒 Huorong 6.0.0.0**（HipsDaemon）+ ReasonLabs 服务。判断拦截前先核实是否真在运行 |
| 沙箱 | DSH 沙箱里由助手拉起的进程**写不了** `%TEMP%`、`C:\Users\...\Music`、`C:\Users\Public`，但**能写**工作区与 EXE 同级目录。**不要**用沙箱内现象推断用户环境 |

---

## 三、当前唯一的未解问题（下一个对话的第一优先级）

### 症状

用户双击 `落雪音乐下载器.exe` 下载时：

```
[警告] 预检未通过：C:\Users\God Know\Music\落雪音乐下载 可能不可写（[WinError 5] 拒绝访问。）
[警告] 已自动改用可写目录: ...\落雪下载数据\engine\downloads
```

下载本身**成功**（87 首 / 2.1GB 已下到回退目录），但**不在用户要的音乐目录**。

另外 Rust 侧也报过 `写入歌曲列表失败: 拒绝访问。 (os error 5)`（写 `%TEMP%` 失败）。

### 已排除（都有实测证据，别再重复验证）

| 假设 | 结论 |
|---|---|
| 目录 ACL / Deny 规则 | 无 Deny；`GODKNOW\God Know` 有 FullControl |
| 目录只读属性 | 已去掉，**无改善**（Windows 目录的 ReadOnly 不阻止写入） |
| 下载目录不存在 | 已手工建出 `落雪音乐下载`，引擎**仍**写不进去 |
| CWD（工作目录）失效 | **确实是个真 bug**，已修（Rust 4 处 `current_dir` + 引擎 `_ensure_usable_cwd`）；但**不是本症状的全部原因** |
| 并发抢临时文件 | **确实是个真 bug**，已修（独占临时名 + `os.replace`）；也已不是本症状原因 |
| 文件名非法/控制字符 | 已修，无关 |
| 火绒拦截 | 火绒 `log.db`/`hips.db` 里**没有**针对 `lx_music_downloader.exe` 的记录 |

### 决定性对照实验（关键线索）

同一目录 `C:\Users\God Know\Music\落雪音乐下载`、同一用户、**都未签名**：

| 执行者 | 建目录 | 写文件 |
|---|---|---|
| `pwsh` | ✅ | ✅ |
| 系统 `python.exe` | ✅ | ✅ |
| 未签名 Rust 小 exe（`wtest2.exe`） | ✅ | ✅ |
| **我们的引擎 exe（PyInstaller）** | ❌ WinError 5 | ❌ Errno 13 |
| **同一引擎写 `落雪下载数据\engine\downloads`** | ✅ | ✅ |

→ 结论只能是「**特定进程 × 特定路径**」的拦截。**拦截者尚未确认**。

> ⚠️ 注意：上表后两行来自 DSH 沙箱内（助手拉起），可能含沙箱影响；
> 但用户双击运行时**也**出现同样的 `WinError 5`，说明真实环境同样存在拦截。

### 作者的决定（2026-11-28）：不再追拦截者，改用其它目录 + 界面说清楚

作者明确：定位目标是「查清拦截者」，不要求必须修好；并且**已决定改用其它下载目录**（方案 A）。
因此本节不再是发版阻塞项。落地的是第 5 条那种可接受方案，并做得更彻底一些：

- 引擎在选定下载目录后**无条件**打印一行结构化落点
  `##LOCATION## {"requested":…,"actual":…,"reason":…,"fallback":…,"inTemp":…}`；
- Rust 的 `emit_line` 识别该前缀（与 `##PROGRESS##` 同一机制），存进 `LocationState`、
  发 `download-location` 事件，并在**落点被换掉时**往 `startup.log` 记一行；
- 前端常驻横幅显示「文件实际保存在 X」，回退时变成醒目的琥珀色告警，
  附「打开文件夹 / 复制路径」两键；未回退时也会显示（换好目录重下后旧告警自动复位）。

拦截者仍未确认。本节其余内容（对照实验与 5 条排查顺序）保留，供以后真正要查时使用。

### 建议的下一步（按性价比排序）

1. **先问用户**：`落雪音乐下载` 目录是什么时候不可写的、上上周前后装过/改过什么（火绒？ReasonLabs？Windows 更新？OneDrive？）。
2. 检查 **Windows 受控文件夹访问（Controlled Folder Access）** 的注册表状态 —— `Get-MpPreference` 会报 `0x800106ba`（Defender 服务未运行），改查注册表 `HKLM\SOFTWARE\Microsoft\Windows Defender\Windows Defender Exploit Guard\Controlled Folder Access`。
3. 检查 **ReasonLabs** 的自定义规则（`C:\Program Files\ReasonLabs`、`rsSyncSvc`）—— 它的 HIPS 可能有未记日志的静默拦截。
4. 用 `Process Monitor`（或 `auditpol` + 对象访问审计）抓一次引擎 `CreateFile` 的 `ACCESS DENIED`，能直接看到拦截者与原因。**这是最快的确定性手段**。
5. 若始终查不出：给引擎加「写前自检 + 引导用户改目录」即可接受（当前已有回退），但要在 UI 上明确告知文件落在哪。

---

## 四、本次（1.1.2）已修的坑（都带回归测试，别回退掉）

1. **看门狗判据失效**：`get_webview_window().is_some()` 在 HWND 已销毁后仍返回 `Some`。改为缓存 HWND + Win32 `IsWindow`/`IsWindowVisible` 直查；判定抽成纯函数 `judge_watchdog`。（**不要**改用 `is_visible()`/`hwnd()` 轮询：它们是 `window_getter!`，窗口消失后会**永久阻塞**。）
2. **单实例保护**：`tauri-plugin-single-instance` 锁 **`=2.4.5`**（2.5.x 会强制 tauri 2.12，连带升 wry/tao；升级要单独验证）。
3. **引擎解压失败静默降级**：`resolve_engine` 记 `[警告] 内置引擎不可用`，新增 `engine_status` 命令 + 前端红色横幅。
4. **首次启动进度**：手写逐条目解压 + `engine_progress` 命令 + 前端进度条。**进度用 RAII 守卫复位**（`ensure_engine` 有多个失败出口，手动复位必漏）。
5. **诊断一键复制**：`diagnostics_report` 命令（只读文件、不解压）+ 「关于」页按钮。
6. **孤儿引擎清理**：只删带 `.engine_hash` 标记的 `engine/`，只告警不阻断。
7. **最低音质默认 320k → 128k**（作者确认的产品决策）。
8. **并发抢临时文件**（Errno 13 主因）：独占临时名 `unique_part_suffix()` + `os.replace` 原子落盘 + 同名成品视为成功。
9. **文件名控制字符**（Errno 22）：`sanitize_filename` 清 `\x00-\x1f\x7f`。
10. **失败清单写入抗占用**：`write_failed_file` 重试 3 次 + 退回非原子写。
11. **`_DirUnwritable` 中止链**：它是 `RuntimeError` 子类，曾被 4 处 `except Exception` 吞掉导致中止永不生效。**改动调度层时务必保住这几处 `except _DirUnwritable: raise`**。
12. **回退换目录后同步 `args.dir`**：否则 `failed.txt` 与 GUI 的失败计数分叉。
13. **落点只写在日志里 = 等于没说**（本次新增）：回退到别的目录时，用户下完 87 首才发现文件不在
    自己设置的音乐目录。现在引擎发 `##LOCATION##`、Rust 解析并发事件、前端常驻横幅显示实际路径
    与原因。判定「是否换了目录」必须做写法归一化（尾斜杠 / 大小写 / 斜杠方向），
    否则每次正常下载都会弹假告警——`Path("D:/Music")` 在 Windows 上会变成 `D:\\Music`，
    这就是必须归一化的实证（见 `test_location_marker_normal_run`）。

14. **「未能解析到歌单」是个假象**（本次新增）：真正的错误是引擎里
    sqlite3.OperationalError: unable to open database file（见引擎目录的
    lx-downloader-crash.log），但被两层吃掉：① 引擎 main() 捕获异常后
    打印一条「[致命错误]」就正常返回，**退出码是 0**；② Rust 侧看到成功、
    在 stdout 里找不到歌单行，就报「未能解析到歌单。若数据库已更换…」。
    现在：引擎异常一律 sys.exit(1) 并把 traceback 尾巴打到 stderr；
    detect_database 改成**逐个候选真打开验证**（probe_db_readable，
    区分不存在/0 字节/非数据库/被拦），全部失败时打印每个候选的原因；
    Rust 的 format_playlist_error 透传这套清单，不再折叠成套话；
    前端加「选择数据库文件…」按钮，选完立刻按新路径重读。
    另：_connect_db_ro 加 3 次重试（引擎刚解压完时偶发打不开，
    同一条命令稍后再跑就正常——怀疑 _sqlite3.pyd 还在被安全软件扫描）。


15. **下载慢的两个真因**（本次新增，作者反馈「下载慢」）：
    ① 并发窗口下限是 4，一旦因失败率掉到 4 就**几乎爬不回来**（回升要连续 6 首低失败率，
    而低并发本身更慢、更容易超时）→ 下限提到 8。
    ② 被限速的大文件只分 4 片 → >20MB 且单连接 <3MB/s 时给 6 片；6 片在部分 CDN 上会
    SSL EOF，失败后记住该主机（_MULTIPART_HOST_FAILURES）降回 4 片并重试一次，不让整首失败。
    另有：同 URL 的探测结果缓存 60s（重试不再重复付 DNS/TLS/首包）。
    **进度可见**：进度事件新增 bytesPerSec / etaSec / activeSongs，界面显示
    「· 12.3 MB/s · 剩余约 8 分 20 秒」+ 正在下载的 3 首歌名。


16. **千兆带宽也慢：瓶颈是取链不是下载**（本次新增，2026-11-29）：
    实测每首「取链接 23–154s、下载 1.4–22s」——带宽空转在等音源给链接上。
    现在：① start_prefetcher 用 3 个后台线程按顺序替后面的歌取链（命中即跳过等待）；
    ② 预取/搜索两层缓存都带 TTL（300s）——直链带签名，过期必须丢；预取条目取用即删，
    避免两个 worker 抢同一批链接；③ 前面的源「完全无链接」时并行发跨源搜索并缓存；
    ④ 单首预算 150s→90s。
    实测同一批 8 首：作业跨度 338.9s → 197.1s，成功 4→6 首（失败的两首是音源侧
    本质不支持：加密格式/block ip/仅授权客户端，两批都失败，与提速无关）。


17. **代理把音频下载搞坏了 + 取链三处白等**（本次新增，2026-11-29）：
    作者机器跑下载器时 Clash 开着系统代理，日志里大量 HTTP 502 Bad Gateway 与
    SSL UNEXPECTED_EOF——这是**代理转发音频大流量**的典型症状，不是 CDN 问题。
    现在音频直链统一走 open_audio_url()（ProxyHandler({}) 的 opener，忽略代理环境变量），
    取链仍按原方式走。
    另两处取链白等：① 重试固定睡眠 3s/8s → 0.15s/0.4s；② 失败率 >35% 就降并发 →
    阈值 60%、每次只减 2（502/SSL 不是拥塞，降并发只会更慢）。
    **反面结论（别重做）**：把音质档改成并行预取是负收益——同机同歌单 10 首对照：
    关闭 241s / 取链 24–60s；开启 319–329s / 取链 46–150s。并行请求与真正的取链
    抢同一批音源配额，等到超时还要再问一遍。代码保留为 QUALITY_PREFETCH_ENABLED（默认 False）。
    还有：order_songs_easy_first() 把「上次失败过」与「带伴奏/翻唱/Live/remix」的歌
    排到队尾，先让大批好下的歌快速完成。


18. **「下载完了还显示正在下载」= 二次重试不可见**（本次新增，2026-11-29）：
    作者实测 233 首跑到 233/233、成功 211 后，界面仍显示「正在下载…」。
    真因不是卡死，而是引擎在跑**二次重试**（30 首），而后端进度事件虽然
    一直带 retrying: True，**前端完全没读这个字段**，于是阶段变化对用户不可见。
    现在：引擎在重试进度里补 retryDone / retryTotal，前端在进度条旁显示
    琥珀色的「正在二次重试 X/Y 首」；另外带 finished 的最终进度也会顺手
    复位 running（防 done 事件丢失导致永远卡在「正在下载」）。

    失败原因也做了归类（作者要求「排查下载失败的原因」）：
    classify_failure_reason 把失败分成
      音源侧不可用或超时 / 网关超时(502·504·SSL) / 内容校验不符 /
      音质不达标 / 跨源无候选 / 预算耗尽 / 其他
    结束时打印分组统计（数量 + 例子），不再只给一个「失败 22 首」。
    **判序有讲究**：「HTTP Error 504: Gateway Time-out」必须先判网关超时，
    否则被「超时」二字吃掉；「所有音源均未返回可用链接（…平台排队超时…）」
    外层是套话、括号里才是真因，所以音源类要先于「无候选」判。
    实测那 22 首里约 14 首属第一类，且**二次重试后大多成功** → 是过载。

    因此调度新增「超时密集退让」：最近失败里超时类占 ≥60%（且至少 4 次）时
    窗口降 3（下限 4），而不是继续硬扛。这与第 17 条「502/SSL 不是拥塞」
    并不矛盾：那条说的是**内容类**失败不该降并发，这条针对的是**超时类**过载。

19. **打包版「内置引擎不可用 + 读不到歌单」**（本次新增，2026-11-29，发版后立刻被作者发现并撤包）：
    作者装 1.1.2 后报两条错：
      ① 内置引擎不可用：替换引擎目录失败: 拒绝访问（os error 5）→ 退回系统 Python
      ② 读取歌单失败：lx.data.db 打不开（unable to open database file）

    **现场实测结论（都不是永久故障）**：
      · 用引擎 exe 直接跑 --list 能正常列出 4 个歌单；
      · 对同一个引擎目录手工 rename 两次都成功（RENAME_OK）；
      · 当时机器上没有任何引擎进程、落雪桌面版也没开。
    → 结论：两条错都是**瞬时占用**（刚解压的 exe 被杀软扫描 / 上一轮进程句柄未释放 /
      落雪桌面版正在写库），不是权限配置或文件损坏。旧代码一次失败就判死，于是：
      目录替换失败 → 降级到系统 Python → 用户没装 Python → 整个程序不可用。

    **修法（两处都改成能自愈）**：
      Rust：
        · rename_with_retry：目录 rename 遇到 os error 5/32/33 或 PermissionDenied 时
          重试 4 次（0/80/250/600ms 退避）；其它错误立刻返回，不无谓等待。
        · ensure_engine：替换失败但**现有引擎 exe 还在** → 直接继续用现有引擎
          （只少几个新特性），绝不判死。
        · resolve_engine：降级前再查一次现有引擎，能跑就用它，最后才回退 python。
      Python：
        · db_temp_copy + _connect_db_ro 的兜底：直连重试 3 次仍失败时，
          把库（连同 -wal/-shm）复制到临时目录再以只读打开，绕开独占占用。
          同一源路径只复制一次（缓存），避免每次读歌单都复制几十 MB。

    **验证**：引擎 266 项（新增 3 项：副本可读且缓存、直连失败自动走副本、
    probe 经副本判为可用）；Rust 74 项（新增 3 项：rename 正常/源缺失报错、
    降级前必须先检查现有引擎）；clippy 干净。

    **教训**：写 include_str! 自检式单测时，别用会先匹配到别的函数的锚点
    （「match ensure_engine()」在 engine_status 里也有一处，本会话踩过）；
    另外沙箱里 Rust 测试不能写 %TEMP%，测试目录要用 target/ 下的位置。

---

## 五、写代码时必须遵守

- **每次更新或修复完成后都要在本地执行 git commit**，文档更新也一样。提交前检查差异并运行相关验证，按独立改动分开提交，只暂存本次相关内容。交付时列出提交短哈希和验证结果。推送、打标签和发布仍按作者的明确指示执行。
- **不要**在文档注释里用反引号包裹代码行（本项目注释风格用「」或直接写），历史上有解析问题。
- 修改函数时**先确认原有 doc comment 归属**：本会话出现过 3 次「新函数的注释把旧函数的注释挤走」。
- 失败的诊断/兜底逻辑**必须**有单测；只写不测的东西在本项目反复失效过。
- 引擎侧改动后**必须**重打 `engine.zip` 再打包，否则你测的是旧引擎（本会话踩过一次，浪费很久）。
- 给用户跑验证包前，检查 `落雪音乐下载器.exe` 的**哈希与构建产物一致**。
- 不要在 `NEXT-TASKS.md` 之外新增任务清单文件；历史归档在 `HANDOVER.md`，别照它开工。

---

## 六、给用户跑验证前的自检清单

```powershell
# 1) 引擎测试（3.13）
cd lx-downloader; & "<python3.13路径>" -m unittest discover -s tests   # 1.2.0 基准为 345 项
# 2) 前端 + Rust
cd ../lx-tauri; npx tsc --noEmit
cd src-tauri; cargo test; cargo clippy --all-targets -- -D warnings
# 3) 重打引擎（改了 Python 才需要）
cd ../../lx-downloader; & "<python3.13>" -m PyInstaller --noconfirm --clean lx_music_downloader.spec
#    再删旧 zip 并重建 …\engine\engine.zip
# 4) 正式包
cd ../lx-tauri; npx tauri build --no-bundle
# 5) 复制 + 校验哈希一致（先杀占用进程）
```
