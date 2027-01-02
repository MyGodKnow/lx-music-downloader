import { useRef, useState } from "react";
import { invoke } from "@tauri-apps/api/core";
import type { Song } from "./App";

export interface SyncPlaylist {
  id: string;
  name: string;
  songs: Song[];
  skipped: number;
}

const addressKey = "lx.sync-address.v1";

// 只回填上次成功的端点。拒绝用户信息、查询参数和锚点，即使本机记录被改过。
function validEndpoint(value: string) {
  if (!value || value.length > 2048 || /[?#\\\s]/.test(value) || value.startsWith("/")) return false;
  try {
    const url = new URL(value.includes("://") ? value : "http://" + value);
    return ["http:", "https:"].includes(url.protocol) && !url.username && !url.password;
  } catch {
    return false;
  }
}

export function loadSyncAddress() {
  try {
    const value = localStorage.getItem(addressKey) || "";
    return validEndpoint(value) ? value : "";
  } catch {
    return "";
  }
}

let nextRequest = Date.now();

interface Props {
  address: string;
  onChange: (value: string) => void;
  onSync: (lists: SyncPlaylist[]) => void;
  summary: string;
}

export function SyncSource({ address, onChange, onSync, summary }: Props) {
  const dialog = useRef<HTMLDialogElement>(null);
  const code = useRef<HTMLInputElement>(null);
  const request = useRef(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [saved, setSaved] = useState(loadSyncAddress);
  const [warning, setWarning] = useState("");

  function remember(value: string) {
    try {
      if (value) {
        if (!validEndpoint(value)) return;
        localStorage.setItem(addressKey, value);
      } else {
        localStorage.removeItem(addressKey);
        if (address.trim() === saved) onChange("");
      }
      setSaved(value);
      setWarning("");
    } catch {
      setWarning(value ? "本机无法保存同步地址，下次启动请重新填写。" : "无法清除已保存的地址，请稍后重试。");
    }
  }

  function close() {
    if (request.current) {
      void invoke("cancel_sync", { requestId: request.current }).catch(() => {});
      request.current = 0;
    }
    if (code.current) code.current.value = "";
    dialog.current?.close();
    setBusy(false);
    setError("");
  }

  async function connect() {
    const input = code.current;
    if (!input || busy || !input.value.trim()) return;
    const current = ++nextRequest;
    request.current = current;
    const value = input.value;
    input.value = "";
    setBusy(true);
    setError("");
    try {
      const lists = await invoke<SyncPlaylist[]>("sync_playlists", {
        requestId: current, address: address.trim(), code: value,
      });
      if (current !== request.current || !dialog.current?.open) return;
      request.current = 0;
      close();
      remember(address.trim());
      onSync(lists);
    } catch (err) {
      if (current !== request.current || !dialog.current?.open) return;
      request.current = 0;
      setError(typeof err === "string" ? err : "同步失败，请检查地址和网络后重试。");
      setBusy(false);
      requestAnimationFrame(() => code.current?.focus());
    }
  }

  return (
    <>
      <form className="panel-row" onSubmit={e => {
        e.preventDefault();
        if (!address.trim()) return;
        dialog.current?.showModal();
        code.current?.focus();
      }}>
        <label className="field grow">
          <span>同步地址</span>
          <input
            value={address}
            onChange={e => onChange(e.target.value)}
            placeholder="例如 http://192.168.1.10:9527"
            autoComplete="off"
            spellCheck={false}
            maxLength={2048}
          />
        </label>
        <button className="primary-btn" disabled={!address.trim()}>同步</button>
        {saved && <button type="button" className="ghost-btn" onClick={() => remember("")}>
          忘记地址
        </button>}
      </form>
      {warning && <p role="alert" className="hint">{warning}</p>}
      <p className="hint" role="status">
        {summary || "填入落雪桌面版或独立同步服务的地址，点击同步后输入连接码。公网请使用 HTTPS。"}
      </p>
      <dialog
        className="update-dialog sync-dialog"
        ref={dialog}
        aria-labelledby="sync-title"
        onCancel={e => { e.preventDefault(); close(); }}
        onKeyDown={e => {
          if (e.key === "Escape") {
            e.preventDefault();
            close();
          }
        }}
      >
        <form onSubmit={e => { e.preventDefault(); void connect(); }} autoComplete="off">
          <div className="update-heading">
            <div>
              <h3 id="sync-title">读取同步歌单</h3>
              <p>{address.trim()}</p>
            </div>
          </div>
          <label className="field">
            <span>连接码</span>
            <input
              ref={code}
              type="password"
              placeholder="输入同步端提供的连接码"
              autoComplete="off"
              maxLength={512}
              required
              pattern=".*\S.*"
              readOnly={busy}
            />
          </label>
          {error && <p role="alert">{error}</p>}
          <p>仅读取歌单，不上传本地歌曲列表。连接码不会保存。</p>
          <div className="update-actions">
            <button type="button" className="ghost-btn" onClick={close}>取消</button>
            <button className="primary-btn" disabled={busy}>{busy ? "正在同步…" : "确认同步"}</button>
          </div>
        </form>
      </dialog>
    </>
  );
}
