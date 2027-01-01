import { useMemo, useState } from "react";
import type { Song } from "./App";
import { DownloadIcon } from "./icons";
import "./PlaylistTracks.css";

function normalize(value: string) {
  return value.normalize("NFKC").toLowerCase().trim();
}

interface Props {
  songs: Song[];
  busy: boolean;
  sourceLabel: (source: string) => string;
  formatInterval: (value: Song["interval"]) => string;
  download: (songs: Song[], label: string) => void;
}

export function PlaylistTracks({ songs, busy, sourceLabel, formatInterval, download }: Props) {
  // 原歌单可含同名曲目，甚至相同平台 ID 的多个条目。选择始终绑定原行。
  const [picked, setPicked] = useState<Set<number>>(new Set());
  const [query, setQuery] = useState("");
  const keyword = normalize(query);
  const indexed = useMemo(() => songs.map((song, index) => ({
    song, index,
    text: normalize([song.name, song.singer, song.album, song.meta?.albumName].join(" ")),
  })), [songs]);
  const rows = useMemo(() => {
    const words = keyword.split(/\s+/);
    return indexed.filter(row => words.every(word => row.text.includes(word)));
  }, [indexed, keyword]);
  const count = rows.reduce((n, { index }) => n + Number(picked.has(index)), 0);

  function mark(indices: number[], checked: boolean) {
    setPicked(previous => {
      const next = new Set(previous);
      for (const index of indices) {
        if (checked) next.add(index);
        else next.delete(index);
      }
      return next;
    });
  }

  return <>
    <div className="track-search">
      <input type="search" aria-label="歌单内搜索" placeholder="搜索歌名、歌手或专辑"
        value={query} onChange={e => setQuery(e.target.value)}
        onKeyDown={e => { if (e.key === "Escape" && !e.nativeEvent.isComposing) setQuery(""); }} />
      {keyword && <span className="hint" role="status">找到 {rows.length} 首</span>}
      {query && <button className="ghost-btn" onClick={() => setQuery("")}>清空搜索</button>}
    </div>
    <div className="track-actions">
      <label className="checkbox">
        <input type="checkbox" checked={rows.length > 0 && count === rows.length}
          ref={el => { if (el) el.indeterminate = count > 0 && count < rows.length; }}
          disabled={!rows.length}
          onChange={e => mark(rows.map(r => r.index), e.target.checked)} />
        {keyword ? "全选搜索结果" : "全选"}
      </label>
      {picked.size > count && <span className="hint">含未显示的 {picked.size - count} 首</span>}
      {picked.size > 0 && <button className="ghost-btn" onClick={() => setPicked(new Set())}>清空选择</button>}
      <button className="primary-btn" disabled={busy || !picked.size}
        onClick={() => download(songs.filter((_, i) => picked.has(i)), "歌单所选曲目")}>
        下载所选{picked.size > 0 && `（${picked.size} 首）`}
      </button>
    </div>
    {!rows.length && <p className="hint">没有匹配的歌曲，请换个关键词。</p>}
    <div className="song-table track-table" key={keyword} hidden={!rows.length}>
      {rows.map(({ song: s, index: i }) => (
        <div key={i} className={`song-row${picked.has(i) ? " is-picked" : ""}`}>
          <label className="track-check">
            <input type="checkbox" checked={picked.has(i)} aria-label={`选择第 ${i + 1} 首 ${s.name}`}
              onChange={e => mark([i], e.target.checked)} />
            <span>{i + 1}</span>
          </label>
          <span className="song-name" title={s.name}>{s.name}</span>
          <span className="song-singer" title={s.singer}>{s.singer || "—"}</span>
          <span className="song-src">{sourceLabel(s.source)}</span>
          <span className="song-time">{formatInterval(s.interval)}</span>
          <button className="icon-btn" title="下载这首" disabled={busy}
            onClick={() => download([s], `单曲「${s.name}」`)}>
            <DownloadIcon size={16} />
          </button>
        </div>
      ))}
    </div>
  </>;
}
