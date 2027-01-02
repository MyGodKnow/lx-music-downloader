import { useEffect, useMemo, useState } from "react";
import type { Song } from "./App";
import "./IncrementalSync.css";

export interface IncrementalRun {
  key: string;
  ids: string[];
  completed: Set<number>;
  stopped?: boolean;
  finished?: boolean;
  location?: "requested" | "fallback";
}

export interface SyncReport {
  key: string;
  warning?: string;
}

function windowsPath(path: string) {
  const value = path.trim().replace(/\//g, "\\").toLowerCase();
  return /^(?:[a-z]:)?\\+$/.test(value) ? value : value.replace(/\\+$/, "");
}

function server(address: string) {
  const value = address.trim();
  const url = new URL(value.includes("://") ? value : "http://" + value);
  return url.href.replace(/\/+$/, "");
}

// 仅用摘要区分来源与目录，避免把配对地址、数据库路径写入本机记录。
async function storageKey(address: string | null, db: string, playlist: string, dir: string) {
  const source = address === null ? ["local", windowsPath(db)] : ["sync", server(address)];
  const scope = JSON.stringify([source, playlist, windowsPath(dir)]);
  const bytes = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(scope));
  return "lx.incremental.v1." + Array.from(new Uint8Array(bytes), b => b.toString(16).padStart(2, "0")).join("");
}

function songId(song: Song) {
  const id = song.id || song.songmid || song.meta?.songId || song.meta?.songmid;
  return JSON.stringify([song.source, id ? String(id) : [song.singer.trim(), song.name.trim()]]);
}

function readIds(key: string): Set<string> {
  const raw = localStorage.getItem(key);
  if (raw === null) return new Set();
  const ids: unknown = JSON.parse(raw);
  if (!Array.isArray(ids) || !ids.every(id => typeof id === "string")) throw new Error();
  return new Set(ids);
}

export function finishIncremental(run: IncrementalRun): SyncReport {
  const { key, ids, completed } = run;
  if (run.stopped || !run.finished) return { key, warning: "任务未完成，保留上次记录。" };
  if (run.location !== "requested") return { key, warning: "未确认保存到原目录，保留上次记录。" };
  if (!completed.size) return { key, warning: "没有确认完成的曲目，保留上次记录。" };
  try {
    const known = readIds(key);
    for (const index of completed) known.add(ids[index]);
    localStorage.setItem(key, JSON.stringify([...known]));
    return { key };
  } catch {
    return { key, warning: "无法保存增量记录，下次会重新检查这些曲目。" };
  }
}

interface Props {
  address: string | null;
  db: string;
  playlist: string;
  dir: string;
  songs: Song[];
  report?: SyncReport;
  pending: (key: string) => boolean;
  disabled: boolean;
  submit: (songs: Song[], run: IncrementalRun) => void;
}

export function IncrementalSync({ address, db, playlist, dir, songs, report, pending, disabled, submit }: Props) {
  const [key, setKey] = useState("");
  const [cleared, setCleared] = useState<SyncReport | null>();
  const [error, setError] = useState("");
  useEffect(() => {
    let active = true;
    storageKey(address, db, playlist, dir)
      .then(value => { if (active) setKey(value); })
      .catch(() => { if (active) setError("无法识别歌单来源，仍可下载整张歌单。"); });
    return () => { active = false; };
  }, [address, db, playlist, dir]);

  const plan = useMemo(() => {
    if (!key) return null;
    try {
      const known = readIds(key);
      const remaining = new Map<string, Song>();
      for (const song of songs) {
        const id = songId(song);
        if (!known.has(id) && !remaining.has(id)) remaining.set(id, song);
      }
      return { known, remaining };
    } catch {
      return null;
    }
  }, [key, songs, report, cleared]);

  const busy = pending(key);
  const count = plan?.remaining.size ?? 0;
  const warning = error || (key && !plan ? "增量记录读取失败，请清除后重试。" :
    !busy && report !== cleared && report?.key === key ? report.warning : "");
  const [confirm, setConfirm] = useState(false);

  function forget() {
    try {
      localStorage.removeItem(key);
      setCleared(report ?? null);
      setConfirm(false);
      setError("");
    } catch {
      setError("无法清除增量记录，请检查本机存储空间。");
    }
  }

  return <div className="incremental-sync" role="group" aria-label="歌单增量同步">
    <div role="status">
      <strong>增量同步</strong>
      <span>{busy ? "已加入下载队列" : !key ? "正在读取记录…" : !plan ? "" :
        !count ? "没有新增歌曲" : plan.known.size ? `新增或未完成 ${count} 首` : `首次检查全部 ${count} 首`}</span>
      <small>{confirm ? "仅清除当前目录的增量记录，保留文件。" :
        warning || "按下载目录记住已完成的歌曲。刷新歌单后可继续补下。"}</small>
    </div>
    {!busy && key && (!plan || plan.known.size > 0) && (confirm ? <>
      <button className="ghost-btn" onClick={() => setConfirm(false)}>取消</button>
      <button className="ghost-btn" onClick={forget}>确认清除记录</button>
    </> : <button className="ghost-btn" onClick={() => setConfirm(true)}
      title="仅清除此歌单在当前目录的增量记录，已下载的文件会保留">清除记录</button>)}
    {!confirm && <button className="ghost-btn" disabled={disabled || busy || !count} onClick={() => {
      if (plan && count) submit([...plan.remaining.values()], {
        key, ids: [...plan.remaining.keys()], completed: new Set(),
      });
    }}>下载新增{count ? ` ${count} 首` : ""}</button>}
  </div>;
}
