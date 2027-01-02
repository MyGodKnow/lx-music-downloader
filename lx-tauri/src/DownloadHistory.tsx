import { useCallback, useRef, useState } from "react";
import type { DownloadJob } from "./DownloadQueue";
import type { Progress, TaskResult } from "./App";
import "./DownloadHistory.css";

const key = "lx.download-history.v1";
const states = ["已完成", "有失败", "已停止", "启动失败", "异常结束"] as const;
type Status = (typeof states)[number];
type Track = { name: string; singer: string; result: string; reason: string };
type Entry = {
  title: string; time: number; status: Status; quality: string;
  success: number; fail: number; skip: number; tracks: Track[];
};

function readHistory(): { entries: Entry[]; warning: string } {
  try {
    const data: Entry[] = JSON.parse(localStorage.getItem(key) ?? "[]");
    if (!Array.isArray(data) || !data.every(e => e && typeof e.title === "string"
      && typeof e.quality === "string" && states.includes(e.status)
      && [e.time, e.success, e.fail, e.skip].every(Number.isFinite)
      && Array.isArray(e.tracks) && e.tracks.every(t => t &&
        [t.name, t.singer, t.reason, t.result].every(s => typeof s === "string")))) {
      throw new Error();
    }
    return { entries: data.slice(0, 50), warning: "" };
  } catch {
    return { entries: [], warning: "无法读取本机下载历史。本次任务仍可正常下载。" };
  }
}

// 单曲列表重试会保留原行号。旧引擎和整单任务没有行号时沿用歌曲标识。
export function trackResultKey(t: TaskResult) {
  return t.inputIndex != null && Number.isInteger(t.inputIndex) && t.inputIndex >= 0
    ? "row:" + t.inputIndex
    : "song:" + (t.songKey || JSON.stringify([t.name, t.singer]));
}

export function useDownloadHistory() {
  const [data, setData] = useState(readHistory);
  const latest = useRef(data.entries);
  const batch = useRef<{
    job: DownloadJob;
    progress?: Progress;
    stopped: boolean;
    tracks: Map<string, Track>;
  } | null>(null);

  const begin = useCallback((job: DownloadJob) => {
    batch.current = { job, stopped: false, tracks: new Map() };
  }, []);

  const record = useCallback((t: TaskResult) => {
    if (!batch.current) return;
    const result = t.outcome === "success" ? "成功" : t.outcome === "skip" ? "跳过" :
      t.outcome === "stopped" ? "停止" : "失败";
    // 二次重试覆盖同一首歌的第一次结果，避免重复计算失败。
    batch.current.tracks.set(trackResultKey(t), {
      name: t.name || "未知歌曲", singer: t.singer || "", result,
      reason: result === "失败" ? (t.failureLabel || "") : "",
    });
  }, []);

  const finish = useCallback((startFailed = false) => {
    const running = batch.current;
    if (!running) return;
    batch.current = null;
    const { job, progress: p, stopped } = running;
    const tracks = [...running.tracks.values()];
    const total = (result: string) => tracks.filter(t => t.result === result).length;
    const fail = p?.fail ?? total("失败");
    const status: Status = stopped ? "已停止" : startFailed ? "启动失败" :
      !p?.finished ? "异常结束" : fail > 0 ? "有失败" : "已完成";
    const entry: Entry = {
      time: Date.now(), title: job.title, quality: job.args.quality, status,
      success: p?.success ?? total("成功"), fail, skip: p?.skip ?? total("跳过"),
      tracks,
    };
    const entries = [entry, ...latest.current].slice(0, 50);
    latest.current = entries;
    let warning = "";
    try {
      localStorage.setItem(key, JSON.stringify(entries));
    } catch {
      warning = "下载历史写入失败，最新记录仅在本次运行中可见。可清空旧记录后再试。";
    }
    setData({ entries, warning });
  }, []);

  function clear() {
    try {
      localStorage.removeItem(key);
      latest.current = [];
      setData({ entries: [], warning: "" });
    } catch {
      setData(previous => ({ ...previous, warning: "无法清除本机下载历史，请稍后重试。" }));
    }
  }

  return { ...data, clear, begin, finish, record, batch };
}

function HistoryEntry({ entry }: { entry: Entry }) {
  const [open, setOpen] = useState(false);
  const [failedOnly, setFailedOnly] = useState(false);
  const { time, title, status, success, skip, fail, quality, tracks } = entry;
  return <details onToggle={e => setOpen(e.currentTarget.open)}>
    <summary>
      <time>{new Date(time).toLocaleString("zh-CN", { hour12: false })}</time>
      <span>{title} · {quality}</span>
      <strong className={fail || status.includes("失败") ? "history-error" : ""}>{status}</strong>
      <span>成功 {success} · 跳过 {skip} · 失败 {fail}</span>
    </summary>
    {open && (tracks.length ? <>
      <label className="checkbox"><input type="checkbox" checked={failedOnly}
        onChange={e => setFailedOnly(e.target.checked)} />只看失败</label>
      <ul>
        {tracks.filter(t => !failedOnly || t.result === "失败").map((t, i) =>
          <li key={i}><b className={t.result === "失败" ? "history-error" : ""}>{t.result}</b>
            {t.name}{t.singer && " · " + t.singer}{t.reason && " · " + t.reason}
          </li>)}
        {failedOnly && !fail && <li>没有失败曲目</li>}
      </ul>
    </> : <p className="hint">此任务未返回曲目明细。</p>)}
  </details>;
}

export function DownloadHistory({ history }: { history: ReturnType<typeof useDownloadHistory> }) {
  const [confirm, setConfirm] = useState(false);
  const { entries, warning } = history;
  return <section className="download-history" aria-label="下载历史">
    <header>
      <strong>下载历史</strong>
      <span className="hint">仅保存在本机，最近 50 项</span>
      {!!entries.length && (confirm ? <>
        <button className="ghost-btn" onClick={() => setConfirm(false)}>取消</button>
        <button className="danger-btn" onClick={() => { history.clear(); setConfirm(false); }}>确认清空记录</button>
      </> : <button className="ghost-btn" onClick={() => setConfirm(true)}>清空历史</button>)}
    </header>
    {warning && <p role="alert">{warning}</p>}
    {!entries.length && !warning && <p className="hint">任务结束后可在这里查看结果。</p>}
    {entries.map((entry, i) => <HistoryEntry key={entry.time + "-" + i} entry={entry} />)}
  </section>;
}
