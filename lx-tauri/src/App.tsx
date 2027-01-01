import { memo, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Channel, invoke } from "@tauri-apps/api/core";
import { getVersion } from "@tauri-apps/api/app";
import { listen } from "@tauri-apps/api/event";
import { open as openDialog, save } from "@tauri-apps/plugin-dialog";
import { openUrl } from "@tauri-apps/plugin-opener";
import {
  BrandMark,
  CopyIcon,
  DiscIcon,
  DownloadIcon,
  ExportIcon,
  ExternalLinkIcon,
  FileTextIcon,
  InfoIcon,
  ListIcon,
  PlugIcon,
  SearchIcon,
  SettingsIcon,
} from "./icons";
import { SyncSource, type SyncPlaylist } from "./SyncSource";
import { DownloadQueue, type DownloadJob } from "./DownloadQueue";
import "./App.css";

interface Playlist {
  id: string;
  name: string;
  cnt: number;
  songs?: Song[];
  skipped?: number;
}

/** 单个音源的体检结果（与 Rust SourceProbe 对应） */
interface SourceProbe {
  name: string;
  /** ok = 全部探测成功；flaky = 部分成功；dead = 一次都没成功 */
  status: "ok" | "flaky" | "dead";
  okCount: number;
  total: number;
  /** 响应耗时中位数（毫秒）；没有成功样本时为 null */
  speedMs: number | null;
  error: string;
}

interface ProbeReport {
  sources: SourceProbe[];
  probedAt: number;
}

/** 更新检查结果（与 Rust UpdateInfo 对应） */
interface UpdateInfo {
  ok: boolean;
  preview?: boolean;
  latest: string;
  name: string;
  notes: string;
  pageUrl: string;
  downloadUrl: string;
  assetName: string;
  assetSize: number;
  publishedAt: string;
  error: string;
}

interface UpdateTransfer {
  id: number;
  bytes: number;
  total: number;
  cancelling?: boolean;
  cancelError?: string;
}

function UpdateProgress({ bytes, total, cancelling, cancelError, onCancel }: UpdateTransfer & { onCancel: () => void }) {
  const percent = total > 0 ? Math.min(100, Math.floor(bytes * 100 / total)) : undefined;
  const size = (n: number) => `${(n / 1024 ** 2).toFixed(1)} MB`;
  const label = bytes === 0 ? "正在连接…" :
    percent === 100 ? "正在校验并保存…" : "正在下载更新";
  return (
    <div className="update-progress">
      <div>
        <strong>{label}</strong>
        <span>{size(bytes)}{total > 0 && ` / ${size(total)} · ${percent}%`}</span>
        <button className="ghost-btn" onClick={onCancel} disabled={cancelling}>
          {cancelling ? "正在取消…" : "取消下载"}
        </button>
      </div>
      <progress aria-label="更新包下载进度" max={100} value={percent} />
      {cancelError && <span role="alert">{cancelError}</span>}
    </div>
  );
}

/** 内置引擎状态（与 Rust EngineStatus 对应） */
interface EngineStatus {
  ok: boolean;
  /** 不可用时的具体原因（解压失败 / 磁盘满 / 无权限…） */
  reason: string | null;
  engineDir: string | null;
  logPath: string | null;
}

/**
 * 引擎上报的「文件实际保存到哪」（与 Rust DownloadLocation 对应）。
 *
 * 为什么要有：用户设的目录写不进去时引擎会自动换一个可写目录，过去这件事
 * 只出现在几千行日志里的一行，用户下完才发现文件不在自己指定的位置。
 * 现在用一条常驻横幅把它说清楚，并给出「打开文件夹」。
 */
interface DownloadLocation {
  /** 用户在「下载目录」里填的（可能为空，表示用引擎默认目录） */
  requested: string;
  /** 引擎真正写文件的位置 */
  actual: string;
  /** 换目录的原因（未换目录时为空串） */
  reason: string;
  /** 引擎是否换过目录 */
  fallback: boolean;
  /** 实际位置是否在系统临时目录下（会被定期清理） */
  inTemp: boolean;
}

interface LogLine {
  kind: "info" | "ok" | "error" | "done";
  data: string;
}

type LogEntry = LogLine & { id: number };
const MAX_LOGS = 800;

type Tab =
  | "playlists"
  | "search"
  | "download"
  | "export"
  | "sources"
  | "settings"
  | "about";

/** 把字节/秒换算成人看的速度文本（B/s → KB/s → MB/s）。 */
function formatSpeed(bytesPerSec?: number): string {
  if (!bytesPerSec || bytesPerSec <= 0) return "";
  const mb = bytesPerSec / (1024 * 1024);
  if (mb >= 1) return `${mb.toFixed(1)} MB/s`;
  return `${(bytesPerSec / 1024).toFixed(0)} KB/s`;
}

/** 把秒数换算成「1 小时 05 分」「3 分 20 秒」这种可读剩余时间。 */
function formatEta(etaSec?: number | null): string {
  if (etaSec == null || !Number.isFinite(etaSec) || etaSec < 0) return "";
  const s = Math.round(etaSec);
  if (s < 60) return `${s} 秒`;
  const m = Math.floor(s / 60);
  const rest = s % 60;
  if (m < 60) return rest ? `${m} 分 ${rest} 秒` : `${m} 分`;
  const h = Math.floor(m / 60);
  const mm = m % 60;
  return mm ? `${h} 小时 ${mm} 分` : `${h} 小时`;
}

const QUALITY_OPTIONS = [
  { value: "flac24bit", label: "Hi-Res 无损", hint: "FLAC 24bit" },
  { value: "flac", label: "无损", hint: "FLAC" },
  { value: "320k", label: "高品质", hint: "320k MP3" },
  { value: "192k", label: "较高", hint: "192k MP3" },
  { value: "128k", label: "标准", hint: "128k MP3" },
];

/** 引擎 --search / --list-songs 返回的歌曲结构 */
export interface Song {
  name: string;
  singer: string;
  source: string;
  interval?: number | string | null;
  id: string;
  songmid?: string | null;
  via?: string;
  album?: string;
  qualitys?: string[];
  /** 引擎 --list-songs 带回的原始 meta（含纯数字 songId），单曲下载必须透传 */
  meta?: Record<string, unknown> | null;
}

interface Progress {
  done: number;
  total: number;
  success: number;
  fail: number;
  skip: number;
  active?: number;
  /** 已完成首数 / 已用秒数（不是实时吞吐） */
  speed?: number;
  /** 实时吞吐（字节/秒），含在途分片；界面换算成 MB/s 显示 */
  bytesPerSec?: number;
  /** 按平均速度估算的剩余秒数；速度为 0 或未知时为 null */
  etaSec?: number | null;
  /** 正在下载的歌曲（最多 3 首），让用户看到「现在在干嘛」 */
  activeSongs?: string[];
  /**
   * 是否处于「二次重试」阶段。
   *
   * 为什么必须显示：首轮跑完时进度已是 233/233，但引擎还在用 4 个 worker
   * 重试失败的那些歌，可能持续好几分钟。之前界面没有任何提示，
   * 作者实测时以为卡住了（「这是下载完了吗，为什么还是显示正在下载」）。
   */
  retrying?: boolean;
  /** 二次重试已处理首数（配合 retryTotal 显示 X/Y） */
  retryDone?: number;
  /** 二次重试总首数 */
  retryTotal?: number;
  /** 引擎已收尾（成功/失败/跳过都算完，含重试）——兜底复位用 */
  finished?: boolean;
}

/** 引擎 ##STAGE## 阶段事件：让用户知道当前在等什么（取链/搜索/传输/校验）。 */
interface StageEvent {
  taskId: string;
  song: string;
  stage: string;
  text: string;
}

/** 引擎 ##TASK## 结构化任务结果：失败诊断与阶段耗时。 */
interface TaskResult {
  taskId: string;
  name: string;
  singer: string;
  songKey?: string;
  source?: string;
  requestedQuality?: string;
  finalQuality?: string;
  phase?: string;
  outcome: string;
  prefetchHit?: boolean;
  candidateCount?: number;
  counts?: Record<string, number>;
  stagesMs?: Record<string, number>;
  failureCategory?: string;
  failureLabel?: string;
  retryable?: boolean;
  suggestion?: string;
  evidence?: string;
  diagnostic?: string;
}

/** 引擎 ##SUMMARY## 整批汇总：阶段耗时中位/高分位与请求数。 */
interface DownloadSummary {
  totalMs?: number;
  success?: number;
  fail?: number;
  skip?: number;
  firstPassSuccess?: number;
  retrySongs?: number;
  retrySuccess?: number;
  prefetchHits?: number;
  stageP50Ms?: Record<string, number | null>;
  stageP90Ms?: Record<string, number | null>;
  counts?: Record<string, number>;
  avgLinkRequestsPerAttemptedSong?: number;
}

const AUTHOR = {
  name: "MyGodKnow",
  qq: "1973490065",
  email: "114514woguizhidaoya@gmail.com",
  repo: "https://github.com/MyGodKnow/lx-music-downloader",
  issues: "https://github.com/MyGodKnow/lx-music-downloader/issues",
  /** GitHub 点 Star 直达链接（仓库主页即可，Star 按钮在右上角） */
  star: "https://github.com/MyGodKnow/lx-music-downloader",
};

/** 只比较主、次、修订号，允许 v 前缀和省略末段。拒绝只有开头像版本号的字符串。 */
function parseVersion(value: string) {
  const text = value?.trim().replace(/^v/i, "");
  const match = text?.match(/^(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:-[\da-z-]+(?:\.[\da-z-]+)*)?(?:\+[\da-z-]+(?:\.[\da-z-]+)*)?$/i);
  if (!match) return null;
  const parts = [Number(match[1]), Number(match[2] ?? 0), Number(match[3] ?? 0)];
  return parts.every(Number.isSafeInteger) ? { text, parts } : null;
}

/** 两个接口都读取当前安装包的版本，前端不写死版本号。 */
async function readAppVersion() {
  const version = parseVersion(await getVersion().catch(() => ""));
  return version ?? parseVersion(await invoke<string>("app_version").catch(() => ""));
}

/**
 * 给体检结果算「综合得分」，用于一键按体检结果重排音源优先级。
 *
 * 两个维度，权重刻意拉开：
 *   - 稳定性（主导）：全部探测成功 > 部分成功（flaky）> 全失败（dead）
 *   - 速度（次要）：同等稳定性下，响应快的优先
 *
 * 分数区间：稳定性 ok=1000 / flaky=500 / dead=0，速度最多再加 0~100。
 * 这样「稳定但慢」永远排在「不稳定但快」之前——一个偶尔抽风的源哪怕很快，
 * 中途失败要重试，代价远大于多等几百毫秒。
 */
function scoreProbe(status: SourceProbe["status"], speedMs: number | null, maxSpeed: number): number {
  const stability = status === "ok" ? 1000 : status === "flaky" ? 500 : 0;
  if (stability === 0) return 0;
  if (speedMs == null || maxSpeed <= 0) return stability;
  return stability + Math.max(0, 100 * (1 - speedMs / maxSpeed));
}

/**
 * 按「稳定性 → 速度」生成新的音源优先级顺序。
 *
 * 返回的文件名数组用于写回 .order.json（即用户拖拽用的同一份优先级）。
 * 处理三类源：
 *   1. 体检里存活（ok/flaky）：按得分降序
 *   2. 体检里失活（dead）：排在最后（保留但不建议用；用户可自行删除）
 *   3. 没参与本次体检的（体检后新导入）：保持原有相对顺序，插在存活源之后
 * 这样既落实了排序结果，又不会把用户其它的源弄丢。
 */
function buildSortedOrder(report: ProbeReport, existing: string[]): string[] {
  const alive = report.sources.filter((s) => s.status !== "dead");
  const maxSpeed = Math.max(
    ...alive.filter((s) => s.speedMs != null).map((s) => s.speedMs as number),
    1,
  );

  const ranked = alive
    .map((s) => ({ name: s.name, score: scoreProbe(s.status, s.speedMs, maxSpeed) }))
    .sort((a, b) => b.score - a.score || a.name.localeCompare(b.name))
    .map((x) => x.name);

  const seen = new Set(ranked);
  const deadSet = new Set(report.sources.filter((s) => s.status === "dead").map((s) => s.name));

  // 未参与体检的源：保持原有相对顺序
  const untouched = existing.filter((n) => !seen.has(n) && !deadSet.has(n));
  // 失活的源：也按原顺序排在最末
  const dead = existing.filter((n) => deadSet.has(n));

  return [...ranked, ...untouched, ...dead];
}

const SOURCE_LABELS: Record<string, string> = {
  kw: "酷我",
  wy: "网易云",
  tx: "QQ音乐",
  kg: "酷狗",
  mg: "咪咕",
};

function sourceLabel(src: string) {
  return SOURCE_LABELS[src] || src || "未知";
}

/** 把引擎返回的 interval（秒数或 mm:ss）统一成 mm:ss 展示 */
function formatInterval(v: number | string | null | undefined): string {
  if (v == null || v === "") return "—";
  if (typeof v === "number" || /^\d+(\.\d+)?$/.test(String(v))) {
    const total = Math.round(Number(v));
    if (!total) return "—";
    const m = Math.floor(total / 60);
    const s = total % 60;
    return `${m}:${String(s).padStart(2, "0")}`;
  }
  return String(v);
}

function syncExportLines(songs: Song[]) {
  const lines = new Map<string, string>();
  const normalize = (s: string) => s.replace(/[！-～]/g, c => String.fromCharCode(c.charCodeAt(0) - 0xfee0))
    .replace(/\s+/g, " ").trim().toLowerCase();
  for (const { singer, name } of songs) {
    const key = JSON.stringify([normalize(singer), normalize(name)]);
    if (!lines.has(key)) lines.set(key, singer ? `${singer} - ${name}` : name);
  }
  return Array.from(lines.values());
}

function App() {
  const [tab, setTab] = useState<Tab>("playlists");
  const [playlists, setPlaylists] = useState<Playlist[]>([]);
  const [loadingPl, setLoadingPl] = useState(false);
  const [syncMode, setSyncMode] = useState(false);
  const [syncAddress, setSyncAddress] = useState("");
  const [synced, setSynced] = useState(false);
  const [dbPath, setDbPath] = useState("");
  const [pythonPath, setPythonPath] = useState("");

  const [quality, setQuality] = useState("flac");
  const [fallback, setFallback] = useState(true);
  // 默认允许降到 128k：目标场景是「能听就行」，320k 起降级常常直接失败收场。
  // 注意这是**新用户**的默认值；老用户设置里已存的 min_quality 会被原样读回，
  // 不会被这里的默认值覆盖。
  const [minQuality, setMinQuality] = useState("128k");
  const [workers, setWorkers] = useState(0);
  const [dir, setDir] = useState("");
  const [selected, setSelected] = useState<string>("");
  const selectedList = playlists.find(p => p.id === selected);
  const [batchSelection, setBatchSelection] = useState<Set<string>>(new Set());
  const nonemptyLists = useMemo(() => playlists.filter(p => p.cnt > 0), [playlists]);
  const batchLists = useMemo(() => nonemptyLists.filter(p => batchSelection.has(p.id)), [nonemptyLists, batchSelection]);

  const [logs, setLogs] = useState<LogEntry[]>([]);
  const logSequence = useRef(0);
  const pendingLogs = useRef<LogEntry[]>([]);
  const logTimer = useRef<number | undefined>(undefined);
  const [running, setRunning] = useState(false);
  // 已发出停止信号、但引擎还在收尾；此期间禁止再起新任务
  const [stopping, setStopping] = useState(false);
  const jobSequence = useRef(0);
  const currentJob = useRef<DownloadJob | null>(null);
  const [waiting, setWaiting] = useState<DownloadJob[]>([]);
  const [queueHeld, setQueueHeld] = useState(false);
  const finishJob = useCallback(() => {
    currentJob.current = null;
    setRunning(false);
    setStopping(false);
  }, []);
  const [progress, setProgress] = useState<Progress | null>(null);
  // 下载治理：当前阶段（##STAGE##）、失败诊断（##TASK##）、整批汇总（##SUMMARY##）。
  // 这些事件不进入日志区，由 Rust 单独转发成 Tauri event；这里只保留最近一批。
  const [stageEvent, setStageEvent] = useState<StageEvent | null>(null);
  const [taskFailures, setTaskFailures] = useState<TaskResult[]>([]);
  const [downloadSummary, setDownloadSummary] = useState<DownloadSummary | null>(null);
  const logBoxRef = useRef<HTMLDivElement>(null);

  // ===== 单曲搜索 =====
  const [keyword, setKeyword] = useState("");
  const [searching, setSearching] = useState(false);
  const [results, setResults] = useState<Song[]>([]);
  const [picked, setPicked] = useState<Set<string>>(new Set());
  const [searchHint, setSearchHint] = useState("");

  // ===== 歌单歌曲展开 =====
  const [songs, setSongs] = useState<Song[]>([]);
  const [songsOf, setSongsOf] = useState<string>("");
  /** 歌单列表请求序号：用于丢弃过期响应，避免快速切换时内容错位 */
  const songsRequestRef = useRef(0);
  const [loadingSongs, setLoadingSongs] = useState(false);

  // ===== 音源管理 =====
  const [sourceFiles, setSourceFiles] = useState<string[]>([]);
  const [sourcesDir, setSourcesDir] = useState("");
  const [lxApiPath, setLxApiPath] = useState<string | null>(null);
  const [importingLx, setImportingLx] = useState(false);
  const sourceInputRef = useRef<HTMLInputElement>(null);

  // ===== 音源体检（失活检测 + 测速）=====
  const [probing, setProbing] = useState(false);
  const [probeReport, setProbeReport] = useState<ProbeReport | null>(null);
  /** 体检后用户勾选要删除的失活音源 */
  const [deadPicked, setDeadPicked] = useState<Set<string>>(new Set());
  /** 体检日志面板是否展开 */
  /**
   * 体检过程中的实时日志行。
   *
   * 为什么需要单独一份：体检面板原本以 probeReport 为渲染条件，
   * 而 probeReport 要等全部跑完才有值，导致「运行中看不到任何东西」。
   * 这里把引擎写 stderr 的 [体检] 行实时收集起来，体检期间就能滚动显示。
   */
  const [probeLiveLines, setProbeLiveLines] = useState<string[]>([]);
  /** 体检进行中（与 probing 的区别：probing 表示整个流程，这里表示日志流是否活跃） */
  const probeLogRef = useRef<HTMLDivElement | null>(null);

  // 体检日志实时滚动到底部：新行进来就跟着走，不用手动拖
  useEffect(() => {
    const box = probeLogRef.current;
    if (!box) return;
    box.scrollTop = box.scrollHeight;
  }, [probeLiveLines]);

  // ===== 导出 =====
  const [exportLines, setExportLines] = useState<string[]>([]);
  const [exporting, setExporting] = useState(false);
  const exportText = exportLines.join("\n");

  // ===== 重试上次失败的歌 =====
  // failedCount > 0 才显示按钮。数量由后端 count_failed 读 failed.txt 得出，
  // 前端不自己解析文件（解析逻辑只在引擎里维护一份，避免两处格式定义漂移）。
  const [failedCount, setFailedCount] = useState(0);

  /** 应用版本号（启动时从 Tauri 读，唯一来源 tauri.conf.json） */
  const [appVersion, setAppVersion] = useState("");

  // ===== 内置引擎状态 =====
  // 引擎包解压失败（zip 损坏 / 磁盘满 / 目录无权限）时，后端会降级到系统 Python，
  // 用户最终看到的只是「启动子进程失败」。这里把真实原因显示出来，并给出日志路径，
  // 否则这类工单完全没法远程诊断。
  const [engineIssue, setEngineIssue] = useState<EngineStatus | null>(null);

  /**
   * 首次启动的引擎释放进度。
   *
   * 引擎包 43MB → 解压后 103MB，冷机要十几秒。这段时间界面原本只有一个空列表，
   * 用户以为程序卡死了（本项目收到过多次「双击后没反应」的反馈）。
   * 这里轮询后端进度，解压期间显示明确说明与百分比。
   * null 表示没在释放（绝大多数启动都是这种情况，不显示任何东西）。
   */
  const [enginePrep, setEnginePrep] = useState<{ done: number; total: number } | null>(null);

  // ===== 文件实际落点 =====
  const [location, setLocation] = useState<DownloadLocation | null>(null);
  /** 用户点过「知道了」后本次不再显示（新一次下载会重新显示） */
  const [locationDismissed, setLocationDismissed] = useState(false);
  /**
   * 实际落点是否与用户设置的目录不同。
   *
   * 不能只看 fallback：同一目录的写法差异（尾斜杠、大小写、斜杠方向）不该弹告警，
   * 否则每次下载都会看到一条吓人的横幅，用户很快就学会无视它。
   */
  const locationDiverted = useMemo(() => {
    if (!location) return false;
    if (location.fallback) return true;
    const norm = (s: string) =>
      s.trim().replace(/\//g, "\\").replace(/\\+$/, "").toLowerCase();
    return norm(location.requested) !== norm(location.actual);
  }, [location]);

  // ===== 检查更新 =====
  const updateDialog = useRef<HTMLDialogElement>(null);
  const updateInFlight = useRef(false);
  const [checkingUpdate, setCheckingUpdate] = useState(false);
  const [updateStatus, setUpdateStatus] = useState("");
  const [updateInfo, setUpdateInfo] = useState<UpdateInfo | null>(null);
  const [updateTransfer, setUpdateTransfer] = useState<UpdateTransfer | null>(null);
  const transferSequence = useRef(0);
  const downloadingUpdate = updateTransfer !== null;
  const [downloadStatus, setDownloadStatus] = useState("");

  // 只合并日志绘制，停止、完成等状态仍由事件处理器立即更新。
  const pushLog = useCallback((line: LogLine) => {
    const pending = pendingLogs.current;
    pending.push({ ...line, id: ++logSequence.current });
    if (pending.length >= MAX_LOGS * 2) pending.splice(0, MAX_LOGS);
    if (logTimer.current !== undefined) return;
    logTimer.current = window.setTimeout(() => {
      logTimer.current = undefined;
      const batch = pendingLogs.current;
      pendingLogs.current = [];
      setLogs(prev => prev.concat(batch).slice(-MAX_LOGS));
    }, 50);
  }, []);

  useEffect(() => () => {
    window.clearTimeout(logTimer.current);
    logTimer.current = undefined;
  }, []);

  const addLog = useCallback(
    (kind: LogLine["kind"], data: string) => {
      pushLog({ kind, data });
    },
    [pushLog],
  );

  const handleLog = useCallback(
    (line: LogLine) => {
      pushLog(line);
      // 体检期间把 [体检] 开头的行同步收集到面板里，实现实时滚动。
      // 引擎把这些进度写 stderr，Rust 的 spawn_task 会按行推成 download-log。
      if (line.data.includes("[体检]")) {
        setProbeLiveLines((prev) => {
          const next = prev.concat(line.data.trim());
          // 上限保护：一次体检最多几十行，留 200 足够
          return next.length > 200 ? next.slice(next.length - 200) : next;
        });
      }
      if (line.kind === "done") finishJob();
    },
    [pushLog, finishJob],
  );

  // 数据库不同，即使歌单 ID 相同也不能复用旧详情或接受旧请求的结果。
  const playlistRequest = useRef(0);
  const sourceRevision = useRef(0);
  const playlistTimer = useRef<number | undefined>(undefined);
  const dbEdited = useRef(false);
  const usingSync = useRef(false);
  const loadImmediately = useRef(false);
  const clearPlaylistDetails = useCallback(() => {
    ++sourceRevision.current;
    ++songsRequestRef.current;
    setSongsOf("");
    setSongs([]);
    setLoadingSongs(false);
    setExportLines([]);
    setExporting(false);
  }, []);

  function selectPlaylist(id: string) {
    if (id === selected) return;
    clearPlaylistDetails();
    setSelected(id);
  }

  const invalidatePlaylists = useCallback(() => {
    window.clearTimeout(playlistTimer.current);
    ++playlistRequest.current;
    clearPlaylistDetails();
    setPlaylists([]);
    setBatchSelection(new Set());
    setSynced(false);
    setSelected("");
    setLoadingPl(false);
  }, [clearPlaylistDetails]);

  const loadPlaylists = useCallback(async () => {
    window.clearTimeout(playlistTimer.current);
    const request = ++playlistRequest.current;
    setBatchSelection(new Set());
    setLoadingPl(true);
    try {
      const pls = await invoke<Playlist[]>("list_playlists", {
        db: dbPath || null,
        python: pythonPath || null,
      });
      if (request !== playlistRequest.current) return;
      setPlaylists(pls);
      setSelected((cur) => (cur && pls.some((p) => p.id === cur) ? cur : pls[0]?.id ?? ""));
      addLog("info", `成功读取 ${pls.length} 个歌单`);
    } catch (err) {
      if (request !== playlistRequest.current) return;
      invalidatePlaylists();
      // 带上上下文：空字符串错误（Tauri 侧 reject 无 payload 时会出现）
      // 以前会打出一行只有 "error" 两个字、完全没有信息的日志，用户
      // 和我们都没法判断是配置错误、引擎缺失还是数据库被占用。
      addLog("error", `读取歌单失败: ${err instanceof Error ? err.message : String(err) || "未知原因"}`);
    } finally {
      if (request === playlistRequest.current) setLoadingPl(false);
    }
  }, [dbPath, pythonPath, addLog, invalidatePlaylists]);

  function switchSource(useSync: boolean) {
    if (useSync === syncMode) return;
    invalidatePlaylists();
    loadImmediately.current = true;
    usingSync.current = useSync;
    setSyncMode(useSync);
  }

  function acceptSync(lists: SyncPlaylist[]) {
    invalidatePlaylists();
    setPlaylists(lists.map(p => ({ ...p, cnt: p.songs.length })));
    setSelected((lists.find(p => p.songs.length) ?? lists[0])?.id ?? "");
    setSynced(true);
    addLog("ok", `已同步 ${lists.length} 个歌单`);
  }

  function changeDatabase(path: string, immediate = false) {
    dbEdited.current = true;
    invalidatePlaylists();
    if (path === dbPath) {
      void loadPlaylists();
      return;
    }
    loadImmediately.current = immediate;
    setDbPath(path);
  }

  /**
   * 手动选择落雪数据库文件。
   *
   * 为什么要这个入口：自动探测只能按常见路径找，遇到「安全软件拦读取」
   * 「OneDrive 占位文件」「装在非标准目录」这些情况时，用户看到的是
   * 「未能解析到歌单」，却没有任何自救手段。这里让用户直接把文件指过来。
   */
  async function pickDatabaseFile() {
    try {
      const picked = await openDialog({
        multiple: false,
        directory: false,
        filters: [{ name: "落雪数据库/歌单", extensions: ["db", "db.0", "lxmc", "json"] }],
      });
      if (typeof picked !== "string" || !picked || usingSync.current) return;
      changeDatabase(picked, true);
      addLog("info", `已选择数据库文件: ${picked}`);
    } catch (err) {
      addLog("error", `选择数据库文件失败: ${err instanceof Error ? err.message : String(err)}`);
    }
  }

  const refreshSources = useCallback(async () => {
    try {
      // get_source_order 已经包含「实际存在 + 用户排序 + 新文件追加」，直接用它
      const [ordered, dirPath, lxPath] = await Promise.all([
        invoke<string[]>("get_source_order"),
        invoke<string>("get_sources_dir"),
        invoke<string | null>("find_lx_desktop_api"),
      ]);
      setSourceFiles(ordered);
      setSourcesDir(dirPath);
      setLxApiPath(lxPath);
    } catch (err) {
      // 同样带上上下文，避免出现只有 "error" 一行、无法定位的日志
      addLog("error", `读取音源列表失败: ${err instanceof Error ? err.message : String(err) || "未知原因"}`);
    }
  }, [addLog]);

  /**
   * 查询下载目录里有多少首失败歌曲（决定是否显示「重试」按钮）。
   *
   * 目录留空时传 null：后端不传值，由引擎退回它自己的默认下载目录
   * （与「开始下载」留空时的落点一致）——这是主路径，大多数用户不填目录。
   * 任何错误都按 0 处理——「没有失败清单」是正常状态，不该在日志区刷错误。
   */
  const refreshFailedCount = useCallback(async () => {
    try {
      const n = await invoke<number>("count_failed", {
        dir: dir.trim() || null,
        python: pythonPath || null,
      });
      setFailedCount(n);
    } catch {
      setFailedCount(0);
    }
  }, [dir, pythonPath]);

  // 三种时机会重新统计：目录变更、python 路径变更、任务结束（running 变 false）。
  // 合成一个 effect 而不是两个，避免同一次变更触发两遍查询。
  // 防抖 400ms：用户手打路径时不该每敲一个字符都起一次引擎子进程。
  useEffect(() => {
    const timer = window.setTimeout(() => {
      refreshFailedCount();
    }, 400);
    return () => window.clearTimeout(timer);
  }, [refreshFailedCount, running]);

  // 启动检查独立于引擎轮询，避免被其它初始化逻辑的清理函数提前截断。
  useEffect(() => {
    void checkForUpdate(true);
  }, []);

  useEffect(() => {
    if (updateInfo) updateDialog.current?.showModal();
  }, [updateInfo]);

  // 首页自动加载（只在挂载时跑一次）。
  // 歌曲列表的加载由下面的 effect 单独负责（它才需要跟随 dbPath/pythonPath 变化）。
  useEffect(() => {
    // 内置引擎体检：解压失败必须让用户看见原因（见 engine_status 的注释）。
    // 同时轮询释放进度 —— engine_status 本身就会触发首次解压，所以两件事必须并行：
    // 一个在等结果，一个在报告「进度到哪了」。
    // cancelled：组件卸载后必须停止轮询，否则会对着已卸载的组件 setState
    // （StrictMode 双挂载时尤其明显，属于本文件其它 effect 一贯的写法）。
    let cancelled = false;
    let prepDone = false;
    let prepTimer: number | undefined;
    const pollPrep = async () => {
      if (prepDone || cancelled) return;
      try {
        const pr = await invoke<{ active: boolean; done: number; total: number }>("engine_progress");
        if (prepDone || cancelled) return;
        setEnginePrep(pr.active && pr.total > 0 ? { done: pr.done, total: pr.total } : null);
        prepTimer = window.setTimeout(() => void pollPrep(), 400);
      } catch {
        // 查询失败就停止轮询，不要让异常循环刷屏
      }
    };
    void pollPrep();
    invoke<EngineStatus>("engine_status")
      .then((st) => {
        if (cancelled) return;
        if (!st.ok) {
          setEngineIssue(st);
          addLog(
            "error",
            `内置引擎不可用：${st.reason ?? "未知原因"}（已退回使用系统 Python，未安装时无法下载）`,
          );
        }
      })
      .catch(() => {
        /* 状态查询本身失败不打扰用户，下载时仍会给出错误 */
      })
      .finally(() => {
        prepDone = true;
        if (prepTimer) window.clearTimeout(prepTimer);
        if (!cancelled) setEnginePrep(null);
      });
    // 载入上次的体检缓存：不必每次进页面都等一两分钟
    invoke<ProbeReport | null>("load_probe_cache")
      .then((r) => { if (!cancelled && r) setProbeReport(r); })
      .catch(() => { /* 没有缓存是正常状态 */ });
    return () => {
      cancelled = true;
      if (prepTimer) window.clearTimeout(prepTimer);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // 歌单：跟随数据库路径 / Python 路径变化重新加载，但加 600ms 防抖。
  // 不加防抖的话，用户在输入框每敲一个字符都会触发一次 list_playlists
  // —— 那是一个最长 60 秒的引擎子进程，输入一个路径等于起几十个进程。
  useEffect(() => {
    if (syncMode) return;
    playlistTimer.current = window.setTimeout(loadPlaylists, loadImmediately.current ? 0 : 600);
    loadImmediately.current = false;
    return () => window.clearTimeout(playlistTimer.current);
  }, [loadPlaylists, syncMode]);

  // 音源列表只需在挂载时加载一次（导入/删除后会显式 refreshSources）
  useEffect(() => {
    refreshSources();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // 启动时读取持久化设置。
  // 设置存在引擎的 %APPDATA%\lx-downloader-config.json（与命令行界面共用），
  // 这样「音质 / 最低音质 / 并发 / 下载目录」改完重启就不会丢。
  // 读失败不阻断界面：只是回到各 state 的默认值。
  useEffect(() => {
    let cancelled = false;
    void invoke<Record<string, unknown>>("read_settings", { python: pythonPath || null })
      .then((cfg) => {
        if (cancelled || !cfg) return;
        if (typeof cfg.quality === "string") setQuality(cfg.quality);
        if (typeof cfg.fallback_quality === "boolean") setFallback(cfg.fallback_quality);
        if (typeof cfg.min_quality === "string") setMinQuality(cfg.min_quality);
        if (typeof cfg.workers === "number") setWorkers(cfg.workers);
        // 目录与数据库路径为空时保持界面默认（空串表示「自动探测」）
        if (typeof cfg.dir === "string") setDir(cfg.dir);
        if (!dbEdited.current && typeof cfg.db === "string" && cfg.db) {
          // 启动设置可能晚于用户切换来源到达，只刷新仍在使用的本地库。
          if (!usingSync.current) invalidatePlaylists();
          setDbPath(cfg.db);
        }
      })
      .catch((err) => {
        // 静默回退到默认值即可，但要留一条可见记录：
        // 设置读失败通常意味着引擎释放出了问题，完全不提示会让用户
        // 下次发现「改了设置没保存」却毫无线索。
        addLog("error", `读取设置失败（将使用默认值）: ${err instanceof Error ? err.message : String(err) || "未知原因"}`);
      });
    return () => { cancelled = true; };
    // 只在挂载时读一次；pythonPath 变化不该重新覆盖用户当前选择
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // 设置变化时持久化（防抖 600ms）。
  // 这些控件都是用户在界面里直接改的，改动即保存比「点保存按钮」更顺手；
  // 防抖是为了避免拖动数值输入框时每敲一下就起一个引擎子进程。
  // 首次挂载时也会触发一次，但那次写入的就是刚读出来的值，无副作用。
  const settingsReady = useRef(false);
  useEffect(() => {
    // 跳过挂载后的第一次（此时 read_settings 可能还没回来，
    // 直接写会把用户已保存的设置覆盖成 state 默认值）。
    if (!settingsReady.current) {
      settingsReady.current = true;
      return;
    }
    const timer = window.setTimeout(() => {
      void invoke("save_settings", {
        patch: {
          quality,
          fallback_quality: fallback,
          min_quality: minQuality,
          workers,
          dir,
        },
        python: pythonPath || null,
      }).catch(() => { /* 保存失败不打断使用 */ });
    }, 600);
    return () => window.clearTimeout(timer);
  }, [quality, fallback, minQuality, workers, dir, pythonPath]);

  // 自动滚到底部：节流到 200ms 一次，且只在用户没有手动上翻时滚动。
  // 每条日志都 smooth scroll 会在批量下载时明显掉帧。
  useEffect(() => {
    const box = logBoxRef.current;
    if (!box) return;
    const timer = window.setTimeout(() => {
      // 只滚动日志框，避免新日志把正在阅读的失败诊断带出视口。
      if (box.scrollHeight - box.scrollTop - box.clientHeight < 80) {
        box.scrollTop = box.scrollHeight;
      }
    }, 200);
    return () => window.clearTimeout(timer);
  }, [logs]);

  // 订阅下载日志
  useEffect(() => {
    // cancelled 标志：listen() 是异步的，若在它 resolve 之前组件就卸载，
    // 原写法 unH 还没被赋值，cleanup 里的 unH?.() 是空操作，
    // 监听器会永久残留（StrictMode 双挂载时会重复订阅，日志每条触发两次）。
    let cancelled = false;
    let unH: (() => void) | undefined;
    (async () => {
      const off = await listen<LogLine>("download-log", (e) => handleLog(e.payload));
      if (cancelled) off();        // 已卸载：立刻注销
      else unH = off;
    })();
    return () => {
      cancelled = true;
      unH?.();
    };
  }, [handleLog]);

  // 订阅进度
  useEffect(() => {
    let cancelled = false;
    let unH: (() => void) | undefined;
    (async () => {
      const off = await listen<string>("progress", (e) => {
        try {
          const p = JSON.parse(e.payload) as Progress;
          setProgress(p);
        } catch {
          /* ignore badly-formed progress */
        }
      });
      if (cancelled) off();
      else unH = off;
    })();
    return () => {
      cancelled = true;
      unH?.();
    };
  }, []);

  // 订阅结构化任务事件（##STAGE## / ##TASK## / ##SUMMARY##）。
  // Rust 的 emit_line 识别这些前缀后单独发 Tauri event，不进入日志区。
  useEffect(() => {
    let cancelled = false;
    const offs: (() => void)[] = [];
    (async () => {
      const offStage = await listen<string>("download-stage", (e) => {
        try {
          setStageEvent(JSON.parse(e.payload) as StageEvent);
        } catch {
          /* ignore badly-formed stage */
        }
      });
      const offTask = await listen<string>("download-task", (e) => {
        try {
          const t = JSON.parse(e.payload) as TaskResult;
          const key = t.songKey || `${t.singer}|${t.name}`;
          if (t.outcome === "success" || t.outcome === "skip") {
            // 二次重试成功要把首轮失败条目摘掉，最终只展示仍未完成的歌。
            setTaskFailures((prev) =>
              prev.filter((x) => (x.songKey || `${x.singer}|${x.name}`) !== key),
            );
          } else if (t.outcome === "fail" || t.outcome === "dir_error") {
            setTaskFailures((prev) => {
              const next = prev.filter(
                (x) => (x.songKey || `${x.singer}|${x.name}`) !== key,
              );
              next.push(t);
              return next.slice(-200);
            });
          }
        } catch {
          /* ignore badly-formed task */
        }
      });
      const offSummary = await listen<string>("download-summary", (e) => {
        try {
          setDownloadSummary(JSON.parse(e.payload) as DownloadSummary);
        } catch {
          /* ignore badly-formed summary */
        }
      });
      if (cancelled) {
        offStage();
        offTask();
        offSummary();
      } else {
        offs.push(offStage, offTask, offSummary);
      }
    })();
    return () => {
      cancelled = true;
      offs.forEach((off) => off());
    };
  }, []);

  // 订阅「文件实际落点」：引擎每次开始下载都会发一次（未换目录也发），
  // 所以横幅既能提示「被换走了」，也能在新一批正常下载时自动复位。
  useEffect(() => {
    let cancelled = false;
    let unH: (() => void) | undefined;
    (async () => {
      const off = await listen<DownloadLocation>("download-location", (e) => {
        setLocation(e.payload);
        setLocationDismissed(false);
      });
      if (cancelled) off();
      else unH = off;
    })();
    // 挂载时补取一次：切 Tab / 重载页面后横幅要立刻恢复，
    // 不能等到下一次下载才出现（用户可能就是来找「刚才的歌在哪」）。
    void invoke<DownloadLocation | null>("last_download_location")
      .then((v) => {
        if (!cancelled && v) setLocation(v);
      })
      .catch(() => {
        /* 取不到就当没下过载，不打扰用户 */
      });
    return () => {
      cancelled = true;
      unH?.();
    };
  }, []);

  function clearLogs() {
    pendingLogs.current = [];
    setLogs([]);
  }

  // ===================== 下载动作 =====================

  function downloadArgs() {
    return {
      quality,
      dir: dir || null,
      workers,
      fallback,
      minQuality,
      python: pythonPath || null,
    };
  }

  function songJob(list: Song[], title: string): DownloadJob {
    return {
      id: ++jobSequence.current, title, command: "download_songs",
      args: {
        ...downloadArgs(),
        songs: list.map(s => ({
          name: s.name, singer: s.singer, source: s.source,
          interval: s.interval ?? null, id: s.id,
          // 保留数据库中的平台原始 ID，不能只使用带前缀的显示 ID。
          songmid: s.songmid ?? String(s.meta?.songmid ?? s.meta?.songId ?? s.id),
          meta: s.meta ?? null,
        })),
      },
    };
  }

  function playlistJob(list: Playlist): DownloadJob {
    if (list.songs) return songJob(list.songs, `同步歌单「${list.name}」`);
    return {
      id: ++jobSequence.current, title: `歌单「${list.name}」`, command: "start_download",
      args: { ...downloadArgs(), playlist: list.id, db: dbPath || null },
    };
  }

  const launchJob = useCallback(async (job: DownloadJob) => {
    currentJob.current = job;
    setRunning(true);
    setProgress({ done: 0, total: 0, success: 0, fail: 0, skip: 0 });
    setStageEvent(null);
    setTaskFailures([]);
    setDownloadSummary(null);
    addLog("info", `开始下载${job.title}…（音质 ${job.args.quality}）`);
    try {
      await invoke(job.command, job.args);
    } catch (err) {
      addLog("error", `${job.title}：${String(err)}`);
      if (currentJob.current === job) finishJob();
    }
  }, [addLog, finishJob]);

  function enqueue(jobs: DownloadJob[]) {
    if (!jobs.length) return;
    // 同一次点击同步占用任务槽，防止在下一次渲染前重复启动。
    const startNow = !currentJob.current && !waiting.length && !probing && !stopping;
    if (startNow) void launchJob(jobs[0]);
    const pending = startNow ? jobs.slice(1) : jobs;
    if (pending.length) {
      setWaiting(list => list.concat(pending));
      addLog("info", `已加入下载队列：${pending.length} 项`);
    }
  }

  useEffect(() => {
    if (!waiting.length) {
      if (queueHeld && !stopping) setQueueHeld(false);
      return;
    }
    if (running || stopping || probing || queueHeld || currentJob.current) return;
    const next = waiting[0];
    setWaiting(list => list.filter(job => job !== next));
    void launchJob(next);
  }, [running, stopping, probing, queueHeld, waiting, launchJob]);

  function startPlaylistDownload() {
    if (!selectedList || (syncMode && !selectedList.songs?.length)) return;
    enqueue([playlistJob(selectedList)]);
  }

  function toggleBatchList(id: string) {
    setBatchSelection(previous => {
      const next = new Set(previous);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }

  function enqueueBatch() {
    if (!batchLists.length || loadingPl || stopping || probing) return;
    // 按歌单显示顺序一次性入队，沿用单个歌单的来源和下载设置快照。
    enqueue(batchLists.map(playlistJob));
    setBatchSelection(new Set());
    setTab("download");
  }

  function downloadSongs(list: Song[], label: string) {
    if (list.length) enqueue([songJob(list, label)]);
  }

  function retryFailed() {
    enqueue([{
      id: ++jobSequence.current, title: `重试上次失败的 ${failedCount} 首`,
      command: "retry_failed", args: { ...downloadArgs(), dir: dir.trim() || null },
    }]);
  }

  async function stop() {
    // 先锁定按钮。启动取消或 done 可能比 stop_task 的响应更早抵达。
    const target = currentJob.current;
    setQueueHeld(true);
    setStopping(true);
    try {
      addLog("info", "已请求停止，正在等待在途任务收尾…");
      // 后端只做「写信号 + 立即返回」，不会阻塞界面；真正的等待在后台线程。
      const mode = await invoke<string>("stop_task");
      if (mode === "stopping") {
        // 保持 running=true：引擎退出时会推 done 事件，那时才真正解除。
        // 若这里立刻置 false，用户可能在收尾期间就点「开始下载」，
        // 新旧任务会争抢同一个引擎目录与停止信号文件。
        addLog("info", "停止信号已发出：引擎会先收尾（保留已下载文件、清理半成品），超时才强制结束");
        return;
      }
      if (mode === "starting") {
        // 启动命令返回时解除锁定。
        addLog("info", "已请求取消启动，正在等待引擎收尾");
        return;
      }
      if (mode === "killing") {
        addLog("error", "停止信号写入失败，正在强制结束进程");
        return;
      }
      addLog("info", "当前没有正在运行的任务");
      if (currentJob.current === target) finishJob();
    } catch (err) {
      addLog("error", String(err));
      // 允许再次请求停止，任务仍由结束事件或状态查询解锁。
      setStopping(false);
    }
  }

  // ===== 音源拖拽排序 =====
  const [dragIndex, setDragIndex] = useState<number | null>(null);
  const [dropIndex, setDropIndex] = useState<number | null>(null);
  const [reordering, setReordering] = useState(false);

  /** 把 from 位置的音源移动到 to 位置，并立刻持久化 */
  const moveSource = useCallback(
    async (to: number) => {
      const from = dragIndex;
      setDragIndex(null);
      setDropIndex(null);
      if (from == null || from === to) return;

      const next = [...sourceFiles];
      const [moved] = next.splice(from, 1);
      next.splice(to, 0, moved);
      setSourceFiles(next); // 先乐观更新，拖拽手感不卡

      setReordering(true);
      try {
        await invoke("set_source_order", { order: next });
        addLog("ok", `音源优先级已更新：${moved} → 第 ${to + 1} 位`);
      } catch (err) {
        addLog("error", `保存音源顺序失败: ${err}`);
        await refreshSources(); // 失败则回滚到磁盘上的真实顺序
      } finally {
        setReordering(false);
      }
    },
    [dragIndex, sourceFiles, addLog, refreshSources],
  );

  // ===================== 搜索 =====================

  async function doSearch() {
    const kw = keyword.trim();
    if (!kw) {
      addLog("error", "请输入歌名或「歌手 歌名」");
      return;
    }
    setSearching(true);
    setResults([]);
    setPicked(new Set());
    setSearchHint("");
    addLog("info", `搜索「${kw}」…`);
    try {
      const list = await invoke<Song[]>("search_songs", {
        keyword: kw,
        limit: 30,
        python: pythonPath || null,
      });
      setResults(list);
      if (list.length === 0) {
        setSearchHint("没有找到结果，换个关键词试试（可用「歌手 歌名」）");
        addLog("info", "搜索完成，没有匹配结果");
      } else {
        addLog("ok", `搜索完成，共 ${list.length} 个结果`);
      }
    } catch (err) {
      setSearchHint(String(err));
      addLog("error", String(err));
    } finally {
      setSearching(false);
    }
  }

  function togglePick(key: string) {
    setPicked((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }

  const songKey = (s: Song) => `${s.source}|${s.id}|${s.name}|${s.singer}`;

  // ===================== 歌单歌曲 =====================

  async function toggleSongs(playlistId: string) {
    const token = ++songsRequestRef.current;
    if (songsOf === playlistId) {
      setSongsOf("");
      setSongs([]);
      setLoadingSongs(false);
      return;
    }
    if (syncMode) {
      setSongsOf(playlistId);
      setSongs(playlists.find(p => p.id === playlistId)?.songs ?? []);
      return;
    }
    // 请求序号：快速点 A→B 时，若 A 的响应后到会覆盖 B 的歌曲列表，
    // 造成「标题是 B、内容却是 A 的歌」，点「下载整张歌单」就会下错歌。
    // 每次请求递增，await 回来后只接受最新一次的结果。
    setLoadingSongs(true);
    setSongs([]);
    setSongsOf(playlistId);
    try {
      const list = await invoke<Song[]>("list_songs", {
        playlist: playlistId,
        db: dbPath || null,
        python: pythonPath || null,
      });
      // 已有更新的请求发出 → 丢弃这次结果（连日志一起丢弃，避免误导）
      if (token !== songsRequestRef.current) return;
      setSongs(list);
      const pl = playlists.find((p) => p.id === playlistId);
      addLog("info", `歌单\u300c${pl?.name ?? playlistId}\u300d共 ${list.length} 首`);
    } catch (err) {
      if (token !== songsRequestRef.current) return;
      addLog("error", String(err));
      setSongsOf("");
    } finally {
      if (token === songsRequestRef.current) setLoadingSongs(false);
    }
  }

  // ===================== 音源 =====================

  async function onPickSource(e: React.ChangeEvent<HTMLInputElement>) {
    const file = e.target.files?.[0];
    e.target.value = "";
    if (!file) return;
    try {
      const text = await new Promise<string>((resolve, reject) => {
        const r = new FileReader();
        r.onload = () => resolve(String(r.result));
        r.onerror = () => reject(new Error("读取音源文件失败"));
        r.readAsText(file);
      });
      const name = await invoke<string>("import_source", {
        fileName: file.name,
        content: text,
      });
      addLog("ok", `已导入音源: ${name}`);
      await refreshSources();
    } catch (err) {
      addLog("error", String(err));
    }
  }

  async function removeSource(name: string) {
    try {
      await invoke("remove_source", { fileName: name });
      addLog("info", `已删除音源: ${name}`);
      await refreshSources();
    } catch (err) {
      addLog("error", String(err));
    }
  }

  /** 检查更新：有新版就提示用户，由用户决定是否下载 */
  async function checkForUpdate(silent = false) {
    // StrictMode 重跑挂载逻辑时，第二次调用可能早于 React 提交状态。
    if (updateInFlight.current || downloadingUpdate) return;
    updateInFlight.current = true;
    setCheckingUpdate(true);
    setDownloadStatus("");
    try {
      const current = await readAppVersion();
      setAppVersion(current?.text ?? "");
      if (!current) throw new Error("无法获取当前版本，请稍后重试");
      const info = await invoke<UpdateInfo>("check_update", {
        python: pythonPath || null,
      });
      if (!info.ok) throw new Error(info.error || "更新服务暂时不可用");
      const latest = parseVersion(info.latest);
      if (!latest) throw new Error("无法识别发布版本号");
      const index = latest.parts.findIndex((part, i) => part !== current.parts[i]);
      if (index >= 0 && latest.parts[index] > current.parts[index]) {
        const message = `${info.preview ? "更新预览" : "发现新版本"} ${latest.text}（当前 ${current.text}）`;
        setUpdateStatus(message);
        setUpdateInfo(info);
        addLog("ok", message);
      } else {
        setUpdateStatus("已是最新版本");
        if (!silent) addLog("info", `已是最新版本（${current.text}）`);
      }
    } catch (err) {
      const message = `检查更新失败：${err instanceof Error ? err.message : err}`;
      setUpdateStatus(message);
      if (!silent) addLog("error", message);
    } finally {
      updateInFlight.current = false;
      setCheckingUpdate(false);
    }
  }

  /** 下载更新包：让用户选保存位置，然后下载到那里 */
  async function downloadUpdate() {
    if (!updateInfo?.downloadUrl || downloadingUpdate) return;
    setDownloadStatus("");
    let path: string | null = null;
    try {
      path = await save({
        title: "保存更新包",
        defaultPath: updateInfo.assetName || `落雪音乐下载器-${updateInfo.latest}.exe`,
        filters: [{ name: "可执行文件", extensions: ["exe"] }],
      });
    } catch (err) {
      // 对话框本身失败（权限/后端异常）时给出明确反馈，
      // 否则会变成未处理的 Promise rejection，用户点了没反应。
      const message = `打开保存对话框失败：${err}`;
      setDownloadStatus(message);
      addLog("error", message);
      return;
    }
    if (!path) return;   // 用户取消

    const total = updateInfo.assetSize;
    const id = ++transferSequence.current;
    setUpdateTransfer({ id, bytes: 0, total });
    addLog("info", `正在下载 ${updateInfo.latest}…`);
    // 每次下载使用独立通道，重试时不接收上一轮滞到的进度。
    try {
      const onProgress = new Channel<number>((bytes) => {
        setUpdateTransfer(prev => prev?.id === id ? { ...prev, bytes } : prev);
      });
      await invoke<string>("download_update", {
        transferId: id,
        url: updateInfo.downloadUrl,
        path,
        assetSize: total,
        onProgress,
      });
      setDownloadStatus(`下载完成，已保存到 ${path}。请关闭本程序后，用下载的文件替换旧程序。`);
      addLog("ok", `下载完成：${path}`);
      addLog("info", "请关闭本程序后，用新下载的文件替换旧程序即可完成升级");
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      const cancelled = message === "已取消更新包下载";
      setDownloadStatus(cancelled ? message : `下载失败：${message}`);
      addLog(cancelled ? "info" : "error", message);
    } finally {
      setUpdateTransfer(prev => prev?.id === id ? null : prev);
    }
  }

  async function cancelUpdate() {
    if (!updateTransfer || updateTransfer.cancelling) return;
    const id = updateTransfer.id;
    setUpdateTransfer(prev => prev?.id === id ? { ...prev, cancelling: true, cancelError: "" } : prev);
    // 下载命令负责报告最终结果。取消请求返回时可能已进入保存阶段，或用户已开始下一次下载。
    try {
      if (await invoke<boolean>("cancel_update", { transferId: id })) return;
      setUpdateTransfer(prev => prev?.id === id ? { ...prev, cancelling: false } : prev);
    } catch (err) {
      setUpdateTransfer(prev => prev?.id === id
        ? { ...prev, cancelling: false, cancelError: `请求取消失败：${err}` } : prev);
    }
  }

  /**
   * 等待体检子进程真正结束。
   *
   * 轮询后端状态，以免短任务退出时错过结束事件。
   * 同时设 10 分钟上限，避免引擎异常时永久挂住界面。
   */
  async function waitForProbeDone() {
    const deadline = Date.now() + 10 * 60 * 1000;
    // 先等 300ms，避开「刚 spawn 还没登记 child」的窗口
    await new Promise((r) => setTimeout(r, 300));
    while (Date.now() < deadline) {
      try {
        const busy = await invoke<boolean>("is_task_running");
        if (!busy) return;
      } catch {
        /* 查询失败按「还在跑」处理，下一轮再试 */
      }
      await new Promise((r) => setTimeout(r, 400));
    }
  }

  async function probeSources() {
    if (probing) return;
    // 与后端任务互斥保持一致。
    if (running || stopping) {
      addLog("info", "请等当前下载任务结束后再体检");
      return;
    }
    setProbing(true);
    // 清空上一轮实时日志（面板会自动出现在音源列表下方）
    setProbeLiveLines([]);
    // 清掉上一轮结果：否则重新体检期间会一直显示旧结果，看不出在跑
    setProbeReport(null);
    // 同时清掉上一轮的勾选。否则体检失败/超时后 probeReport 为 null，
    // 但 deadPicked 还留着上次的音源名 —— 界面会出现「已勾选 N 个失活音源」
    // 却看不到任何复选框（复选框依赖 probeReport），点删除会删掉看不见的文件。
    setDeadPicked(new Set());
    addLog("info", "开始音源体检（逐个实测取链接 + 测速），可能需要一两分钟…");
    try {
      // 流式跑：日志由 download-log 事件实时推过来（引擎把进度写 stderr），
      // probe_sources 只负责「启动」，会立刻返回 "started"；
      // 必须等 done 事件（进程真正结束）再去读缓存，否则读到的是空文件。
      await invoke<string>("probe_sources", { python: pythonPath || null });
      await waitForProbeDone();
      const report = await invoke<ProbeReport | null>("load_probe_cache");
      if (!report) {
        addLog("error", "体检未产出结果，请查看上方日志");
        return;
      }
      setProbeReport(report);

      const dead = report.sources.filter((s) => s.status === "dead");
      const flaky = report.sources.filter((s) => s.status === "flaky");
      const ok = report.sources.filter((s) => s.status === "ok");

      addLog(
        dead.length ? "error" : "ok",
        `体检完成：正常 ${ok.length} 个，不稳定 ${flaky.length} 个，失活 ${dead.length} 个`,
      );
      // 默认勾选失活音源，用户可自行取消
      setDeadPicked(new Set(dead.map((s) => s.name)));
    } catch (err) {
      addLog("error", String(err));
    } finally {
      setProbing(false);
    }
  }
  /**
   * 按体检结果重排音源优先级（稳定性 → 速度），并写入 .order.json。
   *
   * 这会改变实际下载时的音源尝试顺序——不只是界面上好看：
   * 排在前面的源会被优先调用，稳定又快的源先上，能减少失败重试。
   */
  async function applyProbeOrder() {
    if (!probeReport || reordering) return;
    const next = buildSortedOrder(probeReport, sourceFiles);
    if (!next.length) {
      addLog("error", "没有可用于排序的音源");
      return;
    }
    setReordering(true);
    try {
      await invoke("set_source_order", { order: next });
      await refreshSources();
      const alive = probeReport.sources.filter((s) => s.status !== "dead").length;
      addLog("ok", `已按体检结果排序：${alive} 个可用音源按「稳定 → 快」重排，优先尝试靠前的源`);
    } catch (err) {
      addLog("error", `保存排序失败: ${err}`);
      await refreshSources();
    } finally {
      setReordering(false);
    }
  }



  /** 删除体检中勾选的失活音源（用户确认后才会走到这里） */
  async function deletePickedSources() {
    const names = Array.from(deadPicked);
    if (!names.length) return;
    try {
      const removed = await invoke<string[]>("remove_sources", { names });
      addLog("ok", `已删除 ${removed.length} 个音源${removed.length ? "：" + removed.join("、") : ""}`);
      setDeadPicked(new Set());
      setProbeReport((prev) =>
        prev ? { ...prev, sources: prev.sources.filter((s) => !removed.includes(s.name)) } : prev,
      );
      await refreshSources();
    } catch (err) {
      addLog("error", String(err));
    }
  }

  /** 从落雪音乐桌面端导入音源（自动探测 user_api.json，也可手动选文件） */
  async function importFromLxDesktop(manualPath?: string) {
    setImportingLx(true);
    try {
      const names = await invoke<string[]>("import_lx_desktop_sources", {
        path: manualPath ?? null,
      });
      addLog("ok", `已从落雪音乐导入 ${names.length} 个音源：${names.join("、")}`);
      await refreshSources();
    } catch (err) {
      addLog("error", String(err));
    } finally {
      setImportingLx(false);
    }
  }

  async function pickLxApiFile() {
    const picked = await openDialog({
      title: "选择落雪音乐的 user_api.json",
      multiple: false,
      filters: [{ name: "落雪音源", extensions: ["json"] }],
    });
    if (typeof picked === "string") {
      await importFromLxDesktop(picked);
    }
  }

  // ===================== 导出 =====================

  async function doExport() {
    if (!selected) {
      addLog("error", "请先选择一个歌单");
      return;
    }
    const request = sourceRevision.current;
    setExporting(true);
    setExportLines([]);
    try {
      const lines = syncMode ? syncExportLines(selectedList?.songs ?? []) : await invoke<string[]>("export_songs", {
        playlist: selected,
        db: dbPath || null,
        python: pythonPath || null,
      });
      if (request !== sourceRevision.current) return;
      setExportLines(lines);
      const pl = playlists.find((p) => p.id === selected);
      addLog("ok", `已导出歌单「${pl?.name ?? selected}」，共 ${lines.length} 首`);
    } catch (err) {
      if (request === sourceRevision.current) addLog("error", String(err));
    } finally {
      if (request === sourceRevision.current) setExporting(false);
    }
  }

  async function copyExport() {
    if (!exportText) return;
    try {
      await navigator.clipboard.writeText(exportText);
      addLog("ok", "清单已复制到剪贴板");
      return;
    } catch {
      try {
        const ta = document.createElement("textarea");
        ta.value = exportText;
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        document.body.removeChild(ta);
        addLog("ok", "清单已复制到剪贴板");
      } catch {
        addLog("error", "复制失败，请手动全选复制");
      }
    }
  }

  async function saveExport() {
    if (!exportText) return;
    const pl = playlists.find((p) => p.id === selected);
let path: string | null = null;
    try {
        path = await save({
        title: "另存歌单歌曲清单",
        defaultPath: `${pl?.name || "歌单"}.txt`,
        filters: [{ name: "文本文件", extensions: ["txt"] }],
      });
    } catch (err) {
      addLog("error", `打开保存对话框失败: ${err}`);
      return;
    }
    if (!path) return;
    try {
      await invoke("save_text_file", { path, content: exportText + "\n" });
      addLog("ok", `已保存: ${path}`);
    } catch (err) {
      addLog("error", String(err));
    }
  }

  async function copyText(text: string, okMsg: string) {
    try {
      await navigator.clipboard.writeText(text);
      addLog("ok", okMsg);
    } catch {
      addLog("error", "复制失败，请手动选择复制");
    }
  }

  /**
   * 复制诊断信息到剪贴板。
   *
   * 为什么要这个按钮：用户报障时最需要的是 startup.log 与引擎状态，但此前要他自己
   * 去 %LOCALAPPDATA%\落雪下载\ 里翻文件，结果绝大多数工单没有任何现场信息。
   * 复制失败（剪贴板被拦）时退回复制失败提示，仍把内容写进日志区。
   */
  async function copyDiagnostics() {
    try {
      const report = await invoke<string>("diagnostics_report");
      await navigator.clipboard.writeText(report);
      addLog("ok", "诊断信息已复制到剪贴板，粘贴到反馈里即可");
    } catch (err) {
      addLog("error", `复制诊断信息失败: ${err instanceof Error ? err.message : String(err)}`);
    }
  }

  async function openExternal(url: string) {
    try {
      await openUrl(url);
    } catch (err) {
      addLog("error", `打开链接失败: ${err}`);
    }
  }

  /** 在资源管理器里打开「实际保存位置」 */
  async function openDownloadFolder() {
    if (!location) return;
    try {
      await invoke("reveal_in_explorer", { path: location.actual });
    } catch (err) {
      addLog("error", `打开文件夹失败: ${err instanceof Error ? err.message : String(err)}`);
    }
  }

  async function copyDownloadLocation() {
    if (!location) return;
    try {
      await navigator.clipboard.writeText(location.actual);
      addLog("ok", `已复制保存位置: ${location.actual}`);
    } catch (err) {
      addLog("error", `复制失败: ${err instanceof Error ? err.message : String(err)}`);
    }
  }

  // 收到最终进度仍可能在写失败清单。若错过 done，确认子进程退出后再解锁。
  useEffect(() => {
    if (!running || (!stopping && !progress?.finished)) return;
    let active = true;
    let timer: number;
    const check = async () => {
      try {
        const busy = await invoke<boolean>("is_task_running");
        if (active && !busy) {
          finishJob();
          return;
        }
      } catch {
        /* 下轮重试 */
      }
      if (active) timer = window.setTimeout(check, 1000);
    };
    timer = window.setTimeout(check, 1000);
    const timeout = stopping && window.setTimeout(() => {
      finishJob();
      addLog("error", "停止超时：已解除界面锁定，若仍有残留进程请重新开启应用");
    }, 28000);
    return () => {
      active = false;
      window.clearTimeout(timer);
      if (timeout) window.clearTimeout(timeout);
    };
  }, [running, stopping, progress?.finished, addLog, finishJob]);

  // 统计成功行数。原来直接 `logs.filter(...)` 写在渲染体里，
  // 而下载中 progress 事件频繁触发重渲染，等于每次绘制都全量扫一遍
  // （最多 800 条）——用 useMemo 只在 logs 变化时才重算。
  const okCount = useMemo(() => logs.filter((l) => l.kind === "ok").length, [logs]);
  const pickedSongs = results.filter((s) => picked.has(songKey(s)));

  const NAV: [Tab, string, React.ReactNode][] = [
    ["playlists", "我的歌单", <ListIcon size={17} />],
    ["search", "搜索单曲", <SearchIcon size={17} />],
    ["download", "下载歌曲", <DownloadIcon size={17} />],
    ["export", "导出歌单", <ExportIcon size={17} />],
    ["sources", "音源", <PlugIcon size={17} />],
    ["settings", "设置", <SettingsIcon size={17} />],
    ["about", "关于", <InfoIcon size={17} />],
  ];

  return (
    <div className="shell">
      <aside className="sidebar">
        <div className="brand">
          <div className="brand-icon">
            <BrandMark size={44} />
          </div>
          <div className="brand-text">
            <h1>落雪下载</h1>
            <span>Lossless · 320k</span>
          </div>
        </div>
        <nav>
          {NAV.map(([key, label, icon]) => (
            <button
              key={key}
              className={`nav-item ${tab === key ? "active" : ""}`}
              onClick={() => setTab(key)}
            >
              <span className="nav-icon">{icon}</span>
              {label}
            </button>
          ))}
        </nav>
        <div className="sidebar-foot">
          <span className={`status-dot ${running ? "pulse" : ""}`} />
          {stopping ? "正在停止…" : running ? "任务运行中" : "空闲"}
        </div>
      </aside>

      <main className="content">
        <header className="topbar">
          <h2>{tabTitle(tab)}</h2>
          <div className="topbar-actions">
            {logs.length > 0 && (
              <button className="ghost-btn" onClick={clearLogs}>
                清空日志
              </button>
            )}
            {running && (
              <button className="danger-btn" onClick={stop} disabled={stopping}>
                {stopping ? "正在停止…" : "停止"}
              </button>
            )}
          </div>
        </header>

        {updateInfo && (
          <dialog
            ref={updateDialog}
            className="update-dialog"
            aria-labelledby="update-title"
            aria-describedby={updateInfo.preview ? "update-description preview-message" : "update-description"}
            onClose={() => setUpdateInfo(null)}
          >
            <div className="update-heading">
              <BrandMark size={48} />
              <div>
                <h3 id="update-title">发现新版本 {updateInfo.latest}</h3>
                <p id="update-description">
                  当前版本 {appVersion}
                  {!downloadingUpdate && updateInfo.downloadUrl && updateInfo.assetSize > 0 &&
                    ` · 更新包 ${(updateInfo.assetSize / 1024 ** 2).toFixed(1)} MB`}
                </p>
              </div>
            </div>
            {updateInfo.preview ? (
              <>
                <p id="preview-message">此更新仅供预览，暂不提供下载。</p>
                <div className="update-actions">
                  <button className="primary-btn" onClick={() => updateDialog.current?.close()}>
                    知道了
                  </button>
                </div>
              </>
            ) : (
              <>
                {!updateInfo.downloadUrl && <p>此版本暂未提供更新包，请查看发布详情。</p>}
                {updateInfo.downloadUrl && !updateTransfer && !downloadStatus && (
                  <p>下载完成后，请退出下载器并手动替换原文件。</p>
                )}
                {updateTransfer && <UpdateProgress {...updateTransfer} onCancel={cancelUpdate} />}
                {downloadStatus && <p role="status">{downloadStatus}</p>}
                <div className="update-actions">
                  <button className="ghost-btn" onClick={() => updateDialog.current?.close()}>
                    {downloadingUpdate ? "后台下载" : "稍后"}
                  </button>
                  <button
                    className="ghost-btn"
                    onClick={() => openExternal(updateInfo.pageUrl || AUTHOR.repo + "/releases")}
                  >
                    查看详情 <ExternalLinkIcon size={14} />
                  </button>
                  <button
                    className="primary-btn"
                    onClick={downloadUpdate}
                    disabled={downloadingUpdate || !updateInfo.downloadUrl}
                  >
                    <DownloadIcon size={16} /> {downloadingUpdate ? "下载中…" : "下载更新"}
                  </button>
                </div>
              </>
            )}
          </dialog>
        )}

        {/* ===== 首次启动：正在释放内置引擎 ===== */}
        {enginePrep && (
          <div className="engine-prep">
            <div className="engine-prep-title">首次启动，正在释放内置引擎…</div>
            <div className="engine-prep-bar">
              <div
                className="engine-prep-bar-fill"
                style={{ width: `${Math.min(100, Math.round((enginePrep.done / enginePrep.total) * 100))}%` }}
              />
            </div>
            <div className="engine-prep-meta">
              {enginePrep.done} / {enginePrep.total} 个文件
              {enginePrep.done === 0 ? "（正在准备）" : ""}
              ｜只需这一次，之后启动是秒开
            </div>
          </div>
        )}

        {/* ===== 内置引擎不可用提示条 ===== */}
        {engineIssue && !engineIssue.ok && (
          <div className="update-banner engine-banner">
            <div className="update-banner-text">
              <strong>内置下载引擎不可用，已退回系统 Python</strong>
              <span>
                原因：{engineIssue.reason ?? "未知"}
                {engineIssue.logPath ? `（详情见 ${engineIssue.logPath}）` : ""}
              </span>
              <span className="engine-banner-hint">
                若本机没装 Python，搜索和下载都用不了。删掉引擎目录后重启程序会自动重新解压
                {engineIssue.engineDir ? `：${engineIssue.engineDir}` : ""}
              </span>
            </div>
            <div className="update-banner-actions">
              <button className="ghost-btn small" onClick={() => setEngineIssue(null)}>
                知道了
              </button>
            </div>
          </div>
        )}

        {/* ===== 文件实际保存位置 ===== */}
        {location && !locationDismissed && (
          <div className={`update-banner loc-banner ${locationDiverted ? "loc-warn" : ""}`}>
            <div className="update-banner-text">
              <strong>{locationDiverted ? "文件没有存到你设置的目录" : "本次文件保存位置"}</strong>
              <span className="loc-path">{location.actual}</span>
              {locationDiverted && (
                <span className="loc-reason">
                  {location.requested
                    ? `你设置的是：${location.requested}`
                    : "你没有设置下载目录（用的是默认目录）"}
                  {location.reason ? ` ｜ 原因：${location.reason}` : ""}
                </span>
              )}
              {location.inTemp && (
                <span className="loc-hint">
                  这个位置在系统临时目录下，清理磁盘时可能被删除；建议在「设置」里换一个固定目录。
                </span>
              )}
            </div>
            <div className="update-banner-actions">
              <button className="ghost-btn small" onClick={openDownloadFolder}>
                打开文件夹
              </button>
              <button className="ghost-btn small" onClick={copyDownloadLocation}>
                复制路径
              </button>
              <button className="ghost-btn small" onClick={() => setLocationDismissed(true)}>
                知道了
              </button>
            </div>
          </div>
        )}

        {progress && (
          <div className="progressbar-wrap">
            <div className="progress-meta">
              <span>
                {progress.total > 0
                  ? `进度 ${progress.done}/${progress.total}`
                  : "准备中…"}
              </span>
              <span className="progress-stats">
                <em className="st-ok">成功 {progress.success}</em>
                <em className="st-fail">失败 {progress.fail}</em>
                <em className="st-skip">跳过 {progress.skip}</em>
                {progress.active != null && progress.active > 0 && (
                  <em className="st-active">· 进行中 {progress.active}</em>
                )}
                {progress.retrying && (
                  <em className="st-retry">
                    · 正在二次重试
                    {progress.retryTotal != null
                      ? ` ${progress.retryDone ?? 0}/${progress.retryTotal} 首`
                      : "失败歌曲"}
                  </em>
                )}
                {progress.speed != null && <em>· {progress.speed}首/秒</em>}
                {formatSpeed(progress.bytesPerSec) && (
                  <em className="st-speed">· {formatSpeed(progress.bytesPerSec)}</em>
                )}
                {formatEta(progress.etaSec) && (
                  <em className="st-eta">· 剩余约 {formatEta(progress.etaSec)}</em>
                )}
              </span>
            </div>
            {progress.activeSongs && progress.activeSongs.length > 0 && (
              <div className="progress-active-songs" title="正在下载的歌曲">
                {progress.activeSongs.map((s) => (
                  <span key={s} className="active-song">
                    {s}
                  </span>
                ))}
              </div>
            )}
            {stageEvent && (
              <div className="stage-line">
                当前阶段：<strong>{stageEvent.text}</strong>
                {stageEvent.song && <span className="hint">（{stageEvent.song}）</span>}
              </div>
            )}
            <div className="progressbar">
              <div
                className="progressbar-fill"
                style={{
                  width: `${progress.total > 0 ? Math.min(100, (progress.done / progress.total) * 100) : 0}%`,
                }}
              />
            </div>
          </div>
        )}

        {downloadSummary && progress?.finished && (
          <div className="task-summary hint">
            整批：{downloadSummary.success ?? 0} 成功 · {downloadSummary.fail ?? 0} 失败 ·{" "}
            {downloadSummary.skip ?? 0} 跳过
            {downloadSummary.stageP50Ms?.linkFetch != null
              ? ` · 取链中位 ${Math.round(downloadSummary.stageP50Ms.linkFetch)} ms`
              : ""}
            {downloadSummary.stageP90Ms?.linkFetch != null
              ? ` · P90 ${Math.round(downloadSummary.stageP90Ms.linkFetch)} ms`
              : ""}
            {downloadSummary.prefetchHits != null
              ? ` · 预取命中 ${downloadSummary.prefetchHits}`
              : ""}
          </div>
        )}

        <div className="page">
          {/* ==================== 我的歌单 ==================== */}
          {tab === "playlists" && (
            <section className="panel">
              <div className="playlist-source" role="group" aria-label="歌单来源">
                <button aria-pressed={!syncMode} onClick={() => switchSource(false)}>
                  <ListIcon size={16} /> 本地歌单
                </button>
                <button aria-pressed={syncMode} onClick={() => switchSource(true)}>
                  <PlugIcon size={16} /> 同步歌单
                </button>
              </div>

              {syncMode ? (
                <SyncSource
                  address={syncAddress}
                  onChange={address => {
                    invalidatePlaylists();
                    setSyncAddress(address);
                  }}
                  onSync={acceptSync}
                  summary={synced ? (playlists.length
                    ? `已读取 ${playlists.length} 个歌单。点击歌单可查看曲目并下载，也可前往「下载歌曲」设置音质和目录。`
                    : "同步端暂无歌单。请先在落雪音乐中添加歌曲并同步。") : ""}
                />
              ) : (
                <>
                  <div className="panel-row">
                    <label className="field grow">
                      <span>落雪数据库路径（留空自动探测）</span>
                      <input
                        value={dbPath}
                        onChange={(e) => changeDatabase(e.target.value)}
                        placeholder="自动查找落雪音乐桌面版的数据库"
                      />
                    </label>
                    <button
                      className="ghost-btn"
                      onClick={pickDatabaseFile}
                      title="手动指定落雪数据库文件（自动探测失败时用）"
                    >
                      选择数据库文件…
                    </button>
                    <button className="primary-btn" onClick={loadPlaylists} disabled={loadingPl}>
                      {loadingPl ? "加载中…" : "刷新歌单"}
                    </button>
                  </div>

                  <p className="hint">
                    也可以直接填入落雪导出的 <code>.lxmc</code> / <code>.json</code>{" "}
                    歌单文件路径读取。点歌单卡片可展开歌曲列表，逐首下载。
                  </p>
                </>
              )}

              {playlists.length > 0 && (
                <>
                  <div className="playlist-batch" role="group" aria-label="批量选择歌单">
                    <button className="ghost-btn" disabled={loadingPl || batchLists.length === nonemptyLists.length}
                      onClick={() => setBatchSelection(new Set(nonemptyLists.map(p => p.id)))}>
                      全选非空歌单
                    </button>
                    <button className="ghost-btn" disabled={!batchLists.length} onClick={() => setBatchSelection(new Set())}>
                      清空选择
                    </button>
                    <span role="status" className="hint">
                      已选 {batchLists.length} 个歌单
                      {playlists.length > nonemptyLists.length && ` · 跳过 ${playlists.length - nonemptyLists.length} 个空歌单`}
                    </span>
                    <button className="primary-btn" disabled={!batchLists.length || loadingPl || stopping || probing}
                      title="使用「下载歌曲」中的设置，按列表顺序依次下载" onClick={enqueueBatch}>
                      批量加入队列
                    </button>
                  </div>
                  <div className="playlist-grid">
                    {playlists.map((p) => (
                      <div className="playlist-item" key={p.id}>
                        <button
                          className={`playlist-card ${selected === p.id ? "selected" : ""}`}
                          onClick={() => {
                            selectPlaylist(p.id);
                            toggleSongs(p.id);
                          }}
                        >
                          <div className="pl-art">{p.name.charAt(0)}</div>
                          <div className="pl-info">
                            <div className="pl-name">{p.name}</div>
                            <div className="pl-cnt">
                              {p.cnt} 首{p.skipped ? ` · 已跳过 ${p.skipped} 首` : ""}
                            </div>
                          </div>
                          {!syncMode && <span className="pl-id" title={p.id}>{p.id}</span>}
                        </button>
                        <label className="playlist-check">
                          <input type="checkbox" aria-label={`选择${p.name}`} disabled={loadingPl || !p.cnt}
                            checked={batchSelection.has(p.id)} onChange={() => toggleBatchList(p.id)} />
                        </label>
                      </div>
                    ))}
                  </div>
                </>
              )}

              {!syncMode && playlists.length === 0 && !loadingPl && (
                <div className="empty">
                  <div className="empty-icon">
                    <DiscIcon size={44} />
                  </div>
                  <p>暂时没有读取到歌单</p>
                  <p className="hint">请确认落雪音乐桌面版已运行，或手动填入数据库 / 歌单路径</p>
                </div>
              )}

              {songsOf && (
                <div className="song-panel">
                  <div className="song-panel-head">
                    <strong>
                      {playlists.find((p) => p.id === songsOf)?.name ?? songsOf}
                    </strong>
                    <span className="hint">共 {songs.length} 首</span>
                    <button
                      className="primary-btn small"
                      disabled={running || stopping || probing || songs.length === 0}
                      onClick={() =>
                        downloadSongs(
                          songs,
                          `歌单「${playlists.find((p) => p.id === songsOf)?.name ?? songsOf}」`,
                        )
                      }
                    >
                      下载整张歌单
                    </button>
                    {(running || waiting.length > 0) && (
                      <button className="ghost-btn" disabled={stopping || probing || !songs.length}
                        onClick={() => downloadSongs(songs, `歌单「${selectedList?.name ?? songsOf}」`)}>
                        加入队列
                      </button>
                    )}
                    <button className="ghost-btn" onClick={() => toggleSongs(songsOf)}>
                      收起
                    </button>
                  </div>
                  {syncMode && !!playlists.find(p => p.id === songsOf)?.skipped && (
                    <p className="hint">已跳过同步端的本地文件及无法识别的歌曲。</p>
                  )}
                  {loadingSongs ? (
                    <p className="hint">正在读取歌曲…</p>
                  ) : syncMode && !songs.length ? (
                    <p className="hint">这个歌单里没有可下载的在线歌曲。</p>
                  ) : (
                    <div className="song-table">
                      {songs.map((s, i) => (
                        <div className="song-row" key={`${s.id}-${i}`}>
                          <span className="song-idx">{i + 1}</span>
                          <span className="song-name" title={s.name}>
                            {s.name}
                          </span>
                          <span className="song-singer" title={s.singer}>
                            {s.singer || "—"}
                          </span>
                          <span className="song-src">{sourceLabel(s.source)}</span>
                          <span className="song-time">{formatInterval(s.interval)}</span>
                          <button
                            className="icon-btn"
                            title="下载这首"
                            disabled={running || stopping || probing}
                            onClick={() => downloadSongs([s], `单曲「${s.name}」`)}
                          >
                            <DownloadIcon size={16} />
                          </button>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              )}

              <LogView logs={logs} logBoxRef={logBoxRef} />
            </section>
          )}

          {/* ==================== 搜索单曲 ==================== */}
          {tab === "search" && (
            <section className="panel">
              <div className="panel-row">
                <label className="field grow">
                  <span>搜索歌曲（支持「歌手 歌名」，也可只输歌名）</span>
                  <input
                    value={keyword}
                    onChange={(e) => setKeyword(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" && !searching) doSearch();
                    }}
                    placeholder="例如：周杰伦 晴天"
                  />
                </label>
                <button className="primary-btn" onClick={doSearch} disabled={searching}>
                  {searching ? "搜索中…" : "搜索"}
                </button>
                {picked.size > 0 && (
                  <button
                    className="primary-btn"
                    disabled={running || stopping || probing}
                    onClick={() => downloadSongs(pickedSongs, "搜索结果选中项")}
                  >
                    下载选中 {picked.size} 首
                  </button>
                )}
              </div>

              <p className="hint">
                搜索结果来自各平台音源；勾选后可批量下载，或直接点单曲右侧的下载按钮。
                下载同样经过时长 / 版本词 / 歌手 / 音质四重校验。
              </p>

              {searchHint && <p className="hint">{searchHint}</p>}

              {results.length > 0 && (
                <div className="song-table">
                  <div className="song-row song-row-head">
                    <span className="song-idx" />
                    <span className="song-name">歌名</span>
                    <span className="song-singer">歌手</span>
                    <span className="song-src">平台</span>
                    <span className="song-time">时长</span>
                    <span className="song-act">操作</span>
                  </div>
                  {results.map((s) => {
                    const k = songKey(s);
                    return (
                      <div className="song-row" key={k}>
                        <span className="song-idx">
                          <input
                            type="checkbox"
                            checked={picked.has(k)}
                            onChange={() => togglePick(k)}
                            aria-label={`选择 ${s.name}`}
                          />
                        </span>
                        <span className="song-name" title={s.name}>
                          {s.name}
                          {s.album ? <em className="song-album"> · {s.album}</em> : null}
                        </span>
                        <span className="song-singer" title={s.singer}>
                          {s.singer || "—"}
                        </span>
                        <span className="song-src" title={s.via}>
                          {sourceLabel(s.source)}
                        </span>
                        <span className="song-time">{formatInterval(s.interval)}</span>
                        <span className="song-act">
                          <button
                            className="icon-btn"
                            title="下载这首"
                            disabled={running || stopping || probing}
                            onClick={() => downloadSongs([s], `单曲「${s.name}」`)}
                          >
                            <DownloadIcon size={16} />
                          </button>
                        </span>
                      </div>
                    );
                  })}
                </div>
              )}

              {!searching && results.length === 0 && !searchHint && (
                <div className="empty">
                  <div className="empty-icon">
                    <SearchIcon size={40} />
                  </div>
                  <p>输入歌名或「歌手 歌名」开始搜索</p>
                </div>
              )}

              <LogView logs={logs} logBoxRef={logBoxRef} />
            </section>
          )}

          {/* ==================== 下载歌曲（歌单） ==================== */}
          {tab === "download" && (
            <section className="panel">
              <div className="panel-row">
                <label className="field grow">
                  <span>{syncMode ? "目标歌单（同步端）" : "目标歌单"}</span>
                  <select value={selected} onChange={(e) => selectPlaylist(e.target.value)}>
                    {playlists.map((p) => (
                      <option key={p.id} value={p.id}>
                        {p.name}（{p.cnt} 首）
                      </option>
                    ))}
                  </select>
                </label>
                <label className="field grow">
                  <span>下载目录（留空用默认）</span>
                  <input
                    value={dir}
                    onChange={(e) => setDir(e.target.value)}
                    placeholder="例如 D:\Music"
                  />
                </label>
              </div>

              <div className="panel-row">
                <div className="field">
                  <span>音质</span>
                  <div className="quality-grid">
                    {QUALITY_OPTIONS.map((q) => (
                      <button
                        key={q.value}
                        className={`quality-btn ${quality === q.value ? "active" : ""}`}
                        onClick={() => setQuality(q.value)}
                      >
                        <div>{q.label}</div>
                        <small>{q.hint}</small>
                      </button>
                    ))}
                  </div>
                </div>
              </div>

              <div className="panel-row opt-row">
                <label className="checkbox">
                  <input
                    type="checkbox"
                    checked={fallback}
                    onChange={(e) => setFallback(e.target.checked)}
                  />
                  <span>失败时自动降级音质</span>
                </label>
                <label className="field slim" title="目标音质拿不到时，最多降到哪一档">
                  <span>最低降级到</span>
                  <select
                    value={minQuality}
                    onChange={(e) => setMinQuality(e.target.value)}
                    disabled={!fallback}
                  >
                    <option value="128k">128k (标准，推荐)</option>
                    <option value="192k">192k (较高)</option>
                    <option value="320k">320k (高品质)</option>
                    <option value="flac">flac (无损)</option>
                    <option value="flac24bit">flac24bit (Hi-Res)</option>
                  </select>
                </label>
                <label className="field slim">
                  <span>并发数(0=自动)</span>
                  <input
                    type="number"
                    min={0}
                    max={32}
                    value={workers}
                    onChange={(e) => {
                      // 必须钳制成整数：Rust 侧参数是 usize，输入 1.5 或空串会在
                      // 反序列化阶段失败，前端只能看到一条难以理解的 invoke 错误。
                      // 0 表示「自动」，上限 32（与引擎内的 clamp 一致）。
                      const raw = e.target.value.trim();
                      if (raw === "") {
                        setWorkers(0);
                        return;
                      }
                      const n = Math.trunc(Number(raw));
                      if (Number.isNaN(n)) return;
                      setWorkers(Math.max(0, Math.min(32, n)));
                    }}
                  />
                </label>
              </div>

              <div className="panel-row">
                <button
                  className="primary-btn big"
                  onClick={startPlaylistDownload}
                  disabled={running || stopping || probing || waiting.length > 0 || loadingPl || !selected || (syncMode && !selectedList?.cnt)}
                >
                  {stopping ? "正在停止…" : running ? "正在下载…" : "开始下载"}
                </button>
                {(running || waiting.length > 0) && (
                  <button className="ghost-btn" onClick={startPlaylistDownload}
                    disabled={stopping || probing || loadingPl || !selectedList?.cnt}>
                    加入队列
                  </button>
                )}
                {/* 只有下载目录里确实存在失败清单时才出现，避免常态干扰 */}
                {failedCount > 0 && (
                  <button
                    className="ghost-btn"
                    onClick={retryFailed}
                    disabled={running || stopping || probing}
                    title="读取下载目录下的 failed.txt，只补下其中失败过的歌曲"
                  >
                    重试上次失败的 {failedCount} 首
                  </button>
                )}
                {playlists.length === 0 && (
                  <span className="hint">请先在「我的歌单」页加载歌单</span>
                )}
              </div>

              {failedCount > 0 && (
                <p className="hint">
                  「重试」只下载 <code>failed.txt</code> 里记录的歌；已存在的会自动跳过，
                  补下成功的会从清单中移除。
                </p>
              )}

              <DownloadQueue current={currentJob.current} waiting={waiting} setWaiting={setWaiting}
                held={queueHeld} resume={() => setQueueHeld(false)} />

              {taskFailures.length > 0 && (
                <FailureDiagnosis taskFailures={taskFailures} downloadSummary={downloadSummary} />
              )}

              <LogView logs={logs} logBoxRef={logBoxRef} />
            </section>
          )}

          {/* ==================== 导出 ==================== */}
          {tab === "export" && (
            <section className="panel">
              <div className="panel-row">
                <label className="field grow">
                  <span>选择歌单</span>
                  <select value={selected} onChange={(e) => selectPlaylist(e.target.value)}>
                    {playlists.map((p) => (
                      <option key={p.id} value={p.id}>
                        {p.name}（{p.cnt} 首）
                      </option>
                    ))}
                  </select>
                </label>
                <button
                  className="primary-btn"
                  onClick={doExport}
                  disabled={exporting || loadingPl || !selected}
                >
                  {exporting ? "导出中…" : "导出歌单txt"}
                </button>
                <button className="ghost-btn" onClick={syncMode ? () => setTab("playlists") : loadPlaylists}>
                  {syncMode ? "返回同步歌单" : "刷新歌单"}
                </button>
              </div>

              <p className="hint">
                导出为「歌手 - 歌名」清单，按歌单原顺序，同一首歌多平台记录只保留一行。
              </p>

              {exportLines.length > 0 ? (
                <>
                  <div className="export-toolbar">
                    <span className="export-count">
                      共 {exportLines.length} 首
                      {exportLines.length <
                        (playlists.find((p) => p.id === selected)?.cnt ?? 0) &&
                        "（已按歌手+歌名去重）"}
                    </span>
                    <button className="ghost-btn" onClick={copyExport}>
                      复制
                    </button>
                    <button className="ghost-btn" onClick={saveExport}>
                      另存为 .txt
                    </button>
                  </div>
                  <textarea
                    className="export-box"
                    readOnly
                    value={exportText}
                    spellCheck={false}
                  />
                </>
              ) : (
                <div className="empty">
                  <div className="empty-icon">
                    <FileTextIcon size={44} />
                  </div>
                  <p>点击「导出歌单txt」生成歌曲清单</p>
                </div>
              )}

              <LogView logs={logs} logBoxRef={logBoxRef} />
            </section>
          )}

          {/* ==================== 音源 ==================== */}
          {tab === "sources" && (
            <section className="panel">
              <div className="lx-import-card">
                <div className="lx-import-main">
                  <div className="lx-import-title">
                    <PlugIcon size={18} />
                    从落雪音乐桌面端导入
                  </div>
                  <p className="hint">
                    自动读取落雪音乐 App 里已添加的音源（
                    <code>user_api.json</code>
                    ），逐个解码后存入本程序音源目录，无需手工复制。
                  </p>
                  <code className="sources-dir">
                    {lxApiPath ?? "未检测到落雪音乐的音源文件"}
                  </code>
                </div>
                <div className="lx-import-actions">
                  <button
                    className="primary-btn"
                    onClick={() => importFromLxDesktop()}
                    disabled={importingLx || !lxApiPath}
                    title={lxApiPath ? "从检测到的文件导入" : "未检测到落雪音源文件"}
                  >
                    {importingLx ? "导入中…" : "一键导入"}
                  </button>
                  <button className="ghost-btn" onClick={pickLxApiFile} disabled={importingLx}>
                    手动选择文件
                  </button>
                </div>
              </div>

              <div className="settings-grid">
                <label className="field">
                  <span>音源目录（导入的音源保存在这里，不随程序更新丢失）</span>
                  <code className="sources-dir">{sourcesDir || "…"}</code>
                </label>
              </div>

              <div className="sources-toolbar">
                <button
                  className="primary-btn"
                  onClick={() => sourceInputRef.current?.click()}
                  disabled={importingLx}
                >
                  导入音源文件
                </button>
                <button className="ghost-btn" onClick={refreshSources}>
                  刷新
                </button>
                <button
                  className="ghost-btn"
                  onClick={probeSources}
                  // 关键：下载中/停止中也必须禁用。
                  // 体检和下载共用后端的 TaskState.child（spawn_task 会先杀掉上一个任务），
                  // 允许在下载时体检 = 静默杀掉用户正在跑的下载。
                  disabled={probing || running || stopping || sourceFiles.length === 0}
                  title={
                    running || stopping
                      ? "请等当前下载任务结束后再体检"
                      : "逐个实测每个音源能否真的取到可下载链接，并测出响应速度"
                  }
                >
                  {probing ? "体检中…" : "音源体检"}
                </button>
                <input
                  ref={sourceInputRef}
                  type="file"
                  accept=".js,.json"
                  style={{ display: "none" }}
                  onChange={onPickSource}
                />
              </div>

              {sourceFiles.length > 1 && (
                <p className="hint">
                  按住音源左侧的 <strong>⠿</strong> 拖拽可调整优先级：越靠上越先被尝试。
                  顺序会保存到音源目录，下次启动依然生效。
                </p>
              )}

              <div className="source-list">
                {sourceFiles.length === 0 ? (
                  <p className="hint">
                    尚未导入音源。可点上方「一键导入」从落雪音乐读取，或手动导入 .js / .json
                    音源文件。没有音源时下载会提示「请先导入音源」。
                  </p>
                ) : (
                  sourceFiles.map((name, index) => (
                    <div
                      key={name}
                      className={`source-item ${dragIndex === index ? "dragging" : ""} ${
                        dropIndex === index ? "drop-target" : ""
                      }`}
                      draggable={!reordering}
                      onDragStart={(e) => {
                        setDragIndex(index);
                        e.dataTransfer.effectAllowed = "move";
                        // Firefox 需要设置数据才会触发 drag
                        e.dataTransfer.setData("text/plain", name);
                      }}
                      onDragOver={(e) => {
                        e.preventDefault();
                        e.dataTransfer.dropEffect = "move";
                        if (dropIndex !== index) setDropIndex(index);
                      }}
                      onDragLeave={() => {
                        setDropIndex((d) => (d === index ? null : d));
                      }}
                      onDrop={(e) => {
                        e.preventDefault();
                        moveSource(index);
                      }}
                      onDragEnd={() => {
                        setDragIndex(null);
                        setDropIndex(null);
                      }}
                      title="按住左侧手柄拖拽可调整优先级"
                    >
                      <span className="drag-handle" aria-hidden>
                        ⠿
                      </span>
                      <span className="source-rank">{index + 1}</span>
                      <span className="source-name">{name}</span>
                      <button
                        className="danger-btn"
                        onClick={() => removeSource(name)}
                        disabled={reordering}
                      >
                        删除
                      </button>
                    </div>
                  ))
                )}
              </div>

              {/* ===== 体检面板（放在音源列表下方，不遮挡音源）=====
                  只有一份日志：
                    - 体检中：显示实时滚动的进度行
                    - 跑完：同一块区域改为显示结果明细（不再重复出现第二份日志） */}
              {(probing ||
                probeLiveLines.length > 0 ||
                (probeReport && probeReport.sources.length > 0)) && (
                <div className="probe-panel">
                  <div className="probe-head">
                    <strong>{probing ? "体检中…" : "体检日志"}</strong>
                    <span className="hint">
                      {probing
                        ? "正在逐个音源实测，日志实时刷新"
                        : probeReport?.probedAt
                          ? new Date(probeReport.probedAt).toLocaleString("zh-CN")
                          : ""}
                    </span>
                    {!probing && probeReport && (
                      <span className="probe-summary">
                        正常 {probeReport.sources.filter((s) => s.status === "ok").length}
                        {" · "}不稳定 {probeReport.sources.filter((s) => s.status === "flaky").length}
                        {" · "}失活 {probeReport.sources.filter((s) => s.status === "dead").length}
                      </span>
                    )}
                  </div>

                  {/* 体检中：实时滚动日志；跑完：切换为「测速排行图」。
                      两者互斥，只显示其中一个，不会出现两份内容。 */}
                  {!probing && probeReport && probeReport.sources.length > 0 ? (
                    <>
                      {/* ===== 测速排行图 =====
                          按速度排序，每行：排名 / 名称 / 状态徽标 / 耗时 / 速度条 / 详情 */}
                      <div className="probe-list">
                        {probeReport.sources.map((s, i) => {
                          const dead = s.status === "dead";
                          const flaky = s.status === "flaky";
                          const maxSpeed = Math.max(
                            ...probeReport.sources.map((x) => x.speedMs || 0),
                            1,
                          );
                          const barPct =
                            s.speedMs != null
                              ? Math.max(6, Math.round((s.speedMs / maxSpeed) * 100))
                              : 0;
                          return (
                            <div
                              key={`rank-${s.name}`}
                              className={`probe-row ${dead ? "dead" : flaky ? "flaky" : "ok"}`}
                            >
                              <span className="probe-rank">{i + 1}</span>
                              <span className="probe-name" title={s.name}>
                                {s.name}
                              </span>
                              <span className={`probe-badge ${s.status}`}>
                                {dead ? "失活" : flaky ? "不稳定" : "正常"}
                              </span>
                              <span className="probe-speed">
                                {s.speedMs != null ? `${s.speedMs} ms` : "—"}
                              </span>
                              <span className="probe-bar" aria-hidden>
                                <i
                                  className={`probe-bar-fill ${s.status}`}
                                  style={{ width: `${barPct}%` }}
                                />
                              </span>
                              <span className="probe-detail" title={s.error}>
                                {dead ? s.error || "取不到链接" : `${s.okCount}/${s.total} 成功`}
                              </span>
                            </div>
                          );
                        })}
                      </div>
                      <div className="probe-foot">
                        体检时间：
                        {probeReport.probedAt
                          ? new Date(probeReport.probedAt).toLocaleString("zh-CN")
                          : "未知"}
                        ｜探测样本：晴天、夜曲（酷我）+ 晴天（网易云）
                      </div>
                    </>
                  ) : (
                    <div className="probe-log" ref={probeLogRef}>
                      {probeLiveLines.length === 0 ? (
                        <div className="probe-log-line">
                          <span className="probe-log-detail">正在启动引擎…</span>
                        </div>
                      ) : (
                        probeLiveLines.map((text, i) => {
                          const isDead = text.includes("失活");
                          const isFlaky = text.includes("不稳定");
                          const cls = isDead ? "dead" : isFlaky ? "flaky" : "ok";
                          return (
                            <div key={`live-${i}`} className={`probe-log-line ${cls}`}>
                              <span className="probe-log-detail">{text}</span>
                            </div>
                          );
                        })
                      )}
                    </div>
                  )}

                  {/* 失活音源：勾选后可批量删除 */}
                  {!probing && probeReport && deadPicked.size > 0 && (
                    <div className="probe-actions">
                      <span className="hint">已勾选 {deadPicked.size} 个失活音源</span>
                      <button className="danger-btn" onClick={deletePickedSources}>
                        删除勾选的音源
                      </button>
                      <button className="ghost-btn" onClick={() => setDeadPicked(new Set())}>
                        取消勾选
                      </button>
                    </div>
                  )}

                  {/* 按体检结果一键排序：稳定性优先、同档内按速度 */}
                  {!probing && probeReport && probeReport.sources.some((s) => s.status !== "dead") && (
                    <div className="probe-sort-row">
                      <button
                        className="primary-btn small"
                        onClick={applyProbeOrder}
                        disabled={reordering}
                        title="按「稳定优先、同档内按速度」重排音源优先级，并保存生效"
                      >
                        {reordering ? "排序中…" : "按体检结果排序"}
                      </button>
                      <span className="hint">
                        稳定优先，同档内速度快的靠前；失活的排最后。
                        排序结果会保存为实际下载时的音源尝试顺序。
                      </span>
                    </div>
                  )}


                  {/* 勾选框：跑完后对每个失活音源显示，让用户决定删不删 */}
                  {!probing && probeReport && probeReport.sources.some((s) => s.status === "dead") && (
                    <div className="probe-pick-row">
                      <span className="hint">要删除哪些失活音源？勾选后点上方「删除勾选的音源」</span>
                      {probeReport.sources
                        .filter((s) => s.status === "dead")
                        .map((s) => (
                          <label key={`pick-${s.name}`} className="probe-pick">
                            <input
                              type="checkbox"
                              checked={deadPicked.has(s.name)}
                              onChange={(e) => {
                                setDeadPicked((prev) => {
                                  const next = new Set(prev);
                                  if (e.target.checked) next.add(s.name);
                                  else next.delete(s.name);
                                  return next;
                                });
                              }}
                            />
                            {s.name}
                          </label>
                        ))}
                    </div>
                  )}
                </div>
              )}
            </section>
          )}

          {/* ==================== 设置 ==================== */}
          {tab === "settings" && (
            <section className="panel">
              <div className="settings-grid">
                <label className="field">
                  <span>Python 可执行路径（默认使用内置引擎，一般无需填写）</span>
                  <input
                    value={pythonPath}
                    onChange={(e) => { if (!syncMode) invalidatePlaylists(); setPythonPath(e.target.value); }}
                    placeholder="例如 C:\Users\你\AppData\Local\Programs\Python\python.exe"
                  />
                </label>
              </div>
              <div className="stats">
                <div className="stat">
                  <div className="stat-num">{playlists.length}</div>
                  <div className="stat-label">已加载歌单</div>
                </div>
                <div className="stat">
                  <div className="stat-num">{sourceFiles.length}</div>
                  <div className="stat-label">已导入音源</div>
                </div>
                <div className="stat">
                  <div className="stat-num">{okCount}</div>
                  <div className="stat-label">成功条目</div>
                </div>
              </div>
              <p className="hint">
                本应用复用已验证的 Python 下载引擎：多源搜索桥接、下载内容音质校验、
                版本词与歌手校验等能力均保留。下载目录留空时使用引擎默认目录。
              </p>
            </section>
          )}

          {/* ==================== 关于 ==================== */}
          {tab === "about" && (
            <section className="panel">
              <div className="about-hero">
                <div className="about-avatar-wrap">
                  <img
                    className="about-avatar"
                    src="/avatar/author-460.jpg"
                    alt="作者头像"
                    width={96}
                    height={96}
                    loading="lazy"
                  />
                  <BrandMark size={34} className="about-avatar-badge" />
                </div>
                <div>
                  <h3>落雪下载</h3>
                  <p className="hint">
                    读取落雪音乐歌单，多音源批量下载无损音乐。个人学习与研究用途。
                  </p>
                  <div className="about-update">
                    {appVersion && <span className="about-version">v{appVersion}</span>}
                    <button
                      className="ghost-btn"
                      onClick={() => checkForUpdate()}
                      disabled={checkingUpdate || downloadingUpdate}
                    >
                      {checkingUpdate ? "检查中…" : "检查更新"}
                    </button>
                    {updateTransfer && !updateInfo && <UpdateProgress {...updateTransfer} onCancel={cancelUpdate} />}
                    <span role="status">
                      {checkingUpdate || downloadingUpdate ? "" : downloadStatus || updateStatus}
                    </span>
                  </div>
                </div>
              </div>

              {/* ===== Star 引导 ===== */}
              <div className="star-card">
                <div className="star-emoji">⭐</div>
                <div className="star-body">
                  <h4>Star 滞销，帮帮我们</h4>
                  <p>
                    这个项目全靠业余时间用爱发电。如果它帮你省下了下歌的时间，
                    点个 <strong>Star</strong> 就是最实在的支持——
                    不花钱，但能让更多人看到它，也是我继续维护的动力。
                  </p>
                  <div className="star-actions">
                    <button
                      className="primary-btn star-btn"
                      onClick={() => openExternal(AUTHOR.star)}
                    >
                      ⭐ 去 GitHub 点个 Star
                    </button>
                    <span className="hint">
                      已经点过了？那也谢谢你，欢迎推荐给同样在下歌的朋友 😄
                    </span>
                  </div>
                </div>
              </div>

              <div className="about-grid">
                <div className="about-card">
                  <div className="about-card-title">作者</div>
                  <div className="about-card-body">{AUTHOR.name}</div>
                </div>
                <div className="about-card">
                  <div className="about-card-title">QQ</div>
                  <div className="about-card-body about-row">
                    <span>{AUTHOR.qq}</span>
                    <button
                      className="icon-btn"
                      title="复制 QQ 号"
                      onClick={() => copyText(AUTHOR.qq, "QQ 号已复制")}
                    >
                      <CopyIcon size={15} />
                    </button>
                  </div>
                </div>
                <div className="about-card wide">
                  <div className="about-card-title">反馈邮箱</div>
                  <div className="about-card-body about-row">
                    <a href={`mailto:${AUTHOR.email}`} className="about-link">
                      {AUTHOR.email}
                    </a>
                    <button
                      className="icon-btn"
                      title="复制邮箱"
                      onClick={() => copyText(AUTHOR.email, "邮箱已复制")}
                    >
                      <CopyIcon size={15} />
                    </button>
                  </div>
                </div>
              </div>

              <div className="about-feedback">
                <p>
                  遇到问题或有建议，欢迎通过<strong>邮箱</strong>或
                  <strong>GitHub Issues</strong> 反馈。提交问题时请附上：操作步骤、
                  日志区的报错内容、以及使用的音源名称。
                  点下方「<strong>复制诊断信息</strong>」可一次性带上版本、WebView2 版本、
                  引擎状态与启动日志尾部——这些正是远程定位问题的关键。
                </p>
                <div className="about-actions">
                  <button
                    className="primary-btn"
                    onClick={() => openExternal(AUTHOR.issues)}
                  >
                    <ExternalLinkIcon size={15} /> 打开 GitHub Issues
                  </button>
                  <button
                    className="ghost-btn"
                    onClick={() => openExternal(`mailto:${AUTHOR.email}`)}
                  >
                    发送邮件
                  </button>
                  <button className="ghost-btn" onClick={() => openExternal(AUTHOR.repo)}>
                    项目仓库
                  </button>
                  <button className="ghost-btn" onClick={copyDiagnostics}>
                    <CopyIcon size={15} /> 复制诊断信息
                  </button>
                </div>
              </div>

              <p className="hint about-legal">
                本工具不包含任何音乐内容，也不分发第三方音源脚本。请自行确认所用音源的
                授权与合规性，下载内容仅限个人试听，请勿传播或用于商业用途，并支持正版。
              </p>
            </section>
          )}
        </div>
      </main>
    </div>
  );
}

function tabTitle(tab: Tab): string {
  const map: Record<Tab, string> = {
    playlists: "我的歌单",
    search: "搜索单曲",
    download: "下载歌曲",
    export: "导出歌单",
    sources: "音源",
    settings: "设置",
    about: "关于",
  };
  return map[tab];
}

const FailureDiagnosis = memo(function FailureDiagnosis({
  taskFailures,
  downloadSummary,
}: {
  taskFailures: TaskResult[];
  downloadSummary: DownloadSummary | null;
}) {
  // 失败诊断按稳定错误码分组；可重试与建议动作由引擎给出（前端不解析自由文本）。
  const groups: Record<
    string,
    { label: string; retryable: boolean; suggestion: string; items: TaskResult[] }
  > = {};
  for (const t of taskFailures) {
    const key = t.failureCategory || "unknown";
    if (!groups[key]) {
      groups[key] = {
        label: t.failureLabel || key,
        retryable: !!t.retryable,
        suggestion: t.suggestion || "",
        items: [],
      };
    }
    groups[key].items.push(t);
  }
  const failureGroups = Object.entries(groups).sort((a, b) => b[1].items.length - a[1].items.length);

  return (
    <div className="task-diagnosis">
      <div className="task-diagnosis-head">
        失败诊断：{taskFailures.length} 首
        {downloadSummary && downloadSummary.success != null && (
          <span className="hint">
            {" "}· 成功 {downloadSummary.success} · 失败 {downloadSummary.fail ?? 0}
            {downloadSummary.retrySuccess
              ? ` · 二次重试救回 ${downloadSummary.retrySuccess}`
              : ""}
          </span>
        )}
      </div>
      <p className="hint">
        播放器能播放不等于下载接口能取得文件：播放可能使用客户端登录态、临时流媒体地址或平台专用解密，
        而下载需要音源脚本返回可访问的音频文件直链。
      </p>
      {failureGroups.map(([key, g]) => (
        <details key={key} className="task-group">
          <summary>
            {g.label}（{g.items.length} 首）—{" "}
            {g.retryable ? "值得稍后重试" : "当前条件受限，重试前先看建议"}
          </summary>
          {g.suggestion && <p className="task-suggestion">建议：{g.suggestion}</p>}
          <ul className="task-list">
            {g.items.slice(0, 20).map((t, i) => (
              <li key={`${t.taskId || "task"}-${i}`}>
                <span className="task-name">
                  {t.singer ? `${t.singer} - ${t.name}` : t.name}
                </span>
                {t.evidence && <span className="task-evidence">{t.evidence}</span>}
              </li>
            ))}
          </ul>
        </details>
      ))}
    </div>
  );
});

/**
 * 日志区。
 *
 * 用 memo 包一层：下载过程中 `progress` 事件每几百毫秒就来一次，
 * 每次都会让 App 重渲染。若不隔离，这里最多 800 个日志节点会被
 * 重新 diff 一遍（`logs` 引用没变也照算），纯属浪费。
 * 只有 `logs` 真正变化时才需要重画。
 */
const LogView = memo(function LogView({
  logs,
  logBoxRef,
}: {
  logs: LogEntry[];
  logBoxRef: React.RefObject<HTMLDivElement | null>;
}) {
  return (
    <div className="logbox" ref={logBoxRef}>
      {logs.length === 0 ? (
        <div className="log-empty">运行日志将显示在这里</div>
      ) : (
        logs.map((l) => (
          <div key={l.id} className={`log-line ${l.kind}`}>
            <span className="log-tag">{l.kind}</span>
            <span className="log-text">{l.data}</span>
          </div>
        ))
      )}
    </div>
  );
});

export default App;
