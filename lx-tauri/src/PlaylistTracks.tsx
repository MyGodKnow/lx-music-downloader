import { useMemo, useState } from "react";
import type { Song } from "./App";
import { DownloadIcon } from "./icons";
import "./PlaylistTracks.css";

function normalize(value: string) {
  return value.normalize("NFKC").toLowerCase().trim();
}

const collator = new Intl.Collator("zh-CN", { numeric: true, sensitivity: "base" });
const sortFields = [
  ["name", "歌名"], ["singer", "歌手"], ["platform", "平台"],
] as const;
type SortField = typeof sortFields[number][0];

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
  const [name, setName] = useState("");
  const [singer, setSinger] = useState("");
  const [platform, setPlatform] = useState("");
  const [sort, setSort] = useState<{ field: SortField; descending: boolean } | null>(null);
  const keyword = normalize(query);
  const nameFilter = normalize(name);
  const singerFilter = normalize(singer);
  const filtered = !!(nameFilter || singerFilter || platform);
  const indexed = useMemo(() => songs.map((song, index) => ({
    song, index,
    name: normalize(song.name ?? ""),
    singer: normalize(song.singer ?? ""),
    platform: sourceLabel(song.source),
    text: normalize([song.name, song.singer, song.album, song.meta?.albumName].join(" ")),
  })), [songs, sourceLabel]);
  const platforms = useMemo(() => Array.from(new Set(indexed.map(row => row.platform))).sort(collator.compare), [indexed]);
  const rows = useMemo(() => {
    const words = keyword.split(/\s+/);
    const matches = indexed.filter(row =>
      (!platform || row.platform === platform) &&
      row.name.includes(nameFilter) && row.singer.includes(singerFilter) &&
      words.every(word => row.text.includes(word))
    );
    // 仅重排筛选出的行，同值保持歌单原序，下载和勾选继续使用原始下标。
    if (sort) {
      const { field, descending } = sort;
      matches.sort((a, b) => {
        const order = collator.compare(a[field], b[field]);
        return (descending ? -order : order) || a.index - b.index;
      });
    }
    return matches;
  }, [indexed, keyword, nameFilter, singerFilter, platform, sort]);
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
      {query && <button className="ghost-btn" onClick={() => setQuery("")}>清空搜索</button>}
      <div className="track-sort" role="group" aria-label="曲目排序">
        {sortFields.map(([field, label]) => {
          const active = sort?.field === field;
          const direction = active ? (sort.descending ? "降序" : "升序") : "";
          return <button key={field} aria-pressed={active}
            aria-label={`按${label}排序${active ? "，当前" + direction : ""}`}
            title={`按${label}${active && !sort.descending ? "降序" : "升序"}排列`}
            onClick={() => setSort({ field, descending: active && !sort.descending })}>
            {label}{active && (sort.descending ? " ↓" : " ↑")}
          </button>;
        })}
        <button disabled={!sort} onClick={() => setSort(null)}>恢复原序</button>
      </div>
    </div>
    <div className="track-filters" role="group" aria-label="曲目筛选">
      <input aria-label="按歌名筛选" placeholder="筛选歌名" value={name} onChange={e => setName(e.target.value)} />
      <input aria-label="按歌手筛选" placeholder="筛选歌手" value={singer} onChange={e => setSinger(e.target.value)} />
      <select aria-label="按平台筛选" value={platform} onChange={e => setPlatform(e.target.value)}>
        <option value="">全部平台</option>
        {platforms.map(label => <option key={label} value={label}>{label}</option>)}
      </select>
      <button className="ghost-btn" disabled={!name && !singer && !platform}
        onClick={() => { setName(""); setSinger(""); setPlatform(""); }}>清空筛选</button>
    </div>
    <div className="track-actions">
      <label className="checkbox">
        <input type="checkbox" checked={rows.length > 0 && count === rows.length}
          ref={el => { if (el) el.indeterminate = count > 0 && count < rows.length; }}
          disabled={!rows.length}
          onChange={e => mark(rows.map(r => r.index), e.target.checked)} />
        {filtered ? "全选筛选结果" : keyword ? "全选搜索结果" : "全选"}
      </label>
      {(keyword || filtered) && <span className="hint" role="status">找到 {rows.length} 首</span>}
      {picked.size > count && <span className="hint">含未显示的 {picked.size - count} 首</span>}
      {picked.size > 0 && <button className="ghost-btn" onClick={() => setPicked(new Set())}>清空选择</button>}
      <button className="primary-btn" disabled={busy || !picked.size}
        onClick={() => download(songs.filter((_, i) => picked.has(i)), "歌单所选曲目")}>
        下载所选{picked.size > 0 && `（${picked.size} 首）`}
      </button>
    </div>
    {!rows.length && <p className="hint">没有匹配的歌曲，请调整关键词或筛选条件。</p>}
    <div className="song-table track-table" key={JSON.stringify([keyword, nameFilter, singerFilter, platform, sort])} hidden={!rows.length}>
      {rows.map(({ song: s, index: i, platform: label }) => (
        <div key={i} className={`song-row${picked.has(i) ? " is-picked" : ""}`}>
          <label className="track-check">
            <input type="checkbox" checked={picked.has(i)} aria-label={`选择第 ${i + 1} 首 ${s.name}`}
              onChange={e => mark([i], e.target.checked)} />
            <span>{i + 1}</span>
          </label>
          <span className="song-name" title={s.name}>{s.name}</span>
          <span className="song-singer" title={s.singer}>{s.singer || "—"}</span>
          <span className="song-src" title={label}>{label}</span>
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
