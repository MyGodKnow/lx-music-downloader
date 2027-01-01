import type { Dispatch, SetStateAction } from "react";
import type { Song } from "./App";
import type { IncrementalRun } from "./IncrementalSync";
import "./DownloadQueue.css";

export interface DownloadJob {
  id: number;
  title: string;
  incremental?: IncrementalRun;
  command: "start_download" | "download_songs" | "retry_failed";
  args: {
    quality: string;
    dir: string | null;
    workers: number;
    fallback: boolean;
    minQuality: string;
    python: string | null;
    playlist?: string;
    db?: string | null;
    songs?: Song[];
  };
}

interface Props {
  current: DownloadJob | null;
  waiting: DownloadJob[];
  setWaiting: Dispatch<SetStateAction<DownloadJob[]>>;
  held: boolean;
  resume: () => void;
}

export function DownloadQueue({ current, waiting, setWaiting, held, resume }: Props) {
  if (!current && !waiting.length) return null;
  return <section className="download-queue" aria-label="下载队列">
    <header>
      <strong>下载队列</strong>
      <span className="hint" role="status">{held && waiting.length ? "已暂停排队 · " : ""}等待 {waiting.length} 项</span>
      {held && !current && waiting.length > 0 &&
        <button className="primary-btn" onClick={resume}>继续队列</button>}
      {waiting.length > 0 &&
        <button className="ghost-btn" onClick={() => setWaiting([])}>清空等待项</button>}
    </header>
    <ol>
      {[...(current ? [current] : []), ...waiting].map((job, i) => (
        <li key={job.id}>
          <span>{current === job ? "当前" : i + (current ? 0 : 1)}</span>
          <div>
            <strong title={job.title}>{job.title}</strong>
            <small title={job.args.dir || "默认目录"}>{job.args.quality} · {job.args.dir || "默认目录"}</small>
          </div>
          {current !== job && <>
            {job !== waiting[0] && <button className="ghost-btn" onClick={() => setWaiting(list => {
              const index = list.indexOf(job);
              if (index <= 0) return list;
              const next = list.slice();
              [next[index - 1], next[index]] = [job, next[index - 1]];
              return next;
            })}>上移</button>}
            <button className="ghost-btn" onClick={() => setWaiting(list => list.filter(w => w !== job))}>移除</button>
          </>}
        </li>
      ))}
    </ol>
    <p className="hint">按加入时的设置依次下载。停止当前任务会保留等待项，退出应用后队列清空。</p>
  </section>;
}
