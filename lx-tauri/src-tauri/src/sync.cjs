// 随应用编译，由内置 Node 22 独立执行一次 LX v4 同步。只输出歌单或预定义错误。
const { createHash, createCipheriv, generateKeyPairSync, privateDecrypt } = require("node:crypto");
const { gunzipSync } = require("node:zlib");

const limit = 32 * 1024 * 1024;
const platforms = new Set(["kw", "kg", "tx", "wy", "mg"]);
class SyncError extends Error {}

function baseUrl(address) {
  let url;
  const value = address.trim();
  try {
    url = new URL(value.includes("://") ? value : "http://" + value);
  } catch { /* 统一提示 */ }
  if (!url || !["http:", "https:"].includes(url.protocol) || url.username || url.password ||
      /[?#\\\s]/.test(value) || value.startsWith("/")) {
    throw new SyncError("请填写有效的 HTTP 或 HTTPS 同步地址，可包含端口和子路径。");
  }
  return url.href.replace(/\/+$/, "");
}

async function request(url, headers) {
  const res = await fetch(url, { headers, redirect: "manual", signal: AbortSignal.timeout(8000) });
  if (res.status >= 300 && res.status < 400) throw new SyncError("同步地址发生重定向，请直接填写最终地址。");
  if (res.status === 403) throw new SyncError("同步端限制了本机连接，请稍后再试。");
  if (headers && res.status === 401) throw new SyncError("连接码不正确，请核对后重试。");
  if (res.status !== 200) throw new SyncError("同步服务未响应，请检查地址和端口。");
  const chunks = [];
  let size = 0;
  for await (const chunk of res.body) {
    size += chunk.length;
    if (size > 4096) throw new SyncError("同步服务响应异常，请核对地址。");
    chunks.push(chunk);
  }
  return Buffer.concat(chunks).toString();
}

// 算法及报文格式由 LX v4 规定，与官方客户端握手互通。
function encrypt(text, key) {
  const cipher = createCipheriv("aes-128-ecb", key, null);
  return Buffer.concat([cipher.update(text), cipher.final()]).toString("base64");
}

async function pair(base, code) {
  if (await request(base + "/hello") !== "Hello~::^-^::~v4~" ||
      !/^OjppZDo6.+/.test(await request(base + "/id"))) {
    throw new SyncError("请检查同步服务地址，当前仅支持落雪 v4 同步协议。");
  }
  const key = Buffer.from(createHash("md5").update(code).digest("hex").slice(0, 16));
  const { publicKey, privateKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });
  const pub = publicKey.export({ type: "spki", format: "der" }).toString("base64");
  const m = encrypt("lx-music auth::\n" + pub + "\n落雪音乐下载器\nlx_music_desktop", key);
  const body = await request(base + "/ah", { m });
  if (body === "Blocked IP") throw new SyncError("同步端限制了本机连接，请稍后再试。");
  if (body === "Auth failed") throw new SyncError("连接码不正确，请核对后重试。");
  try {
    const info = JSON.parse(privateDecrypt(privateKey, Buffer.from(body, "base64")).toString());
    const session = Buffer.from(info.key, "base64");
    if (typeof info.clientId !== "string" || !info.clientId || session.length !== 16) throw new Error();
    const socket = new URL(base + "/socket");
    socket.protocol = socket.protocol === "https:" ? "wss:" : "ws:";
    socket.searchParams.set("i", info.clientId);
    socket.searchParams.set("t", encrypt("lx-music connect", session));
    return socket;
  } catch {
    throw new SyncError("同步端配对响应无效，请检查连接码及服务版本。");
  }
}

function normalize(data) {
  const { defaultList = [], loveList = [], userList = [] } = data ?? {};
  if (![defaultList, loveList, userList].every(Array.isArray) ||
      !(data?.defaultList || data?.loveList || data?.userList)) {
    throw new SyncError("同步端歌单数据格式错误。");
  }
  const lists = [];
  function add(id, name, list) {
    if (!Array.isArray(list)) throw new SyncError("同步端歌单数据格式错误。");
    const songs = [];
    for (const item of list) {
      if (!platforms.has(item?.source) || typeof item.name !== "string" || !item.name.trim()) continue;
      const meta = item.meta && typeof item.meta === "object" && !Array.isArray(item.meta) ? item.meta : {};
      const songId = item.id ?? meta.songId;
      if (typeof songId !== "string" && typeof songId !== "number") continue;
      songs.push({
        id: String(songId), name: item.name.trim(), source: item.source,
        singer: typeof item.singer === "string" ? item.singer.trim() : "",
        interval: typeof item.interval === "string" ? item.interval : "", meta,
      });
    }
    lists.push({ id, name, songs, skipped: list.length - songs.length });
  }
  if (defaultList.length) add("default", "默认列表", defaultList);
  if (loveList.length) add("love", "我的收藏", loveList);
  const occurrences = new Map();
  userList.forEach(pl => {
    // 列表换序后仍可找到上次的同步记录。无 ID 时按名称区分，重复项单独编号。
    const name = typeof pl?.name === "string" && pl.name.trim() || "未命名歌单";
    const hasId = typeof pl?.id === "number" || (typeof pl?.id === "string" && pl.id.trim());
    const key = hasId ? "id:" + pl.id : "name:" + name;
    const occurrence = occurrences.get(key) ?? 0;
    occurrences.set(key, occurrence + 1);
    add("user-" + JSON.stringify([key, occurrence]), name, pl?.list);
  });
  return lists;
}

function decode(frame) {
  try {
    if (typeof frame !== "string" || frame.length > limit) throw new Error();
    const json = frame.startsWith("cg_")
      ? gunzipSync(Buffer.from(frame.slice(3), "base64"), { maxOutputLength: limit }).toString()
      : frame;
    return JSON.parse(json);
  } catch {
    throw new SyncError("同步端数据损坏或歌单过大，请检查后重试。");
  }
}

// LX 首次同步在客户端列表为空时只下发服务端歌单。空服务端不会发 set_list_data。
// 仅响应这一次会话的固定调用序列，不提供合并、反向覆盖或增量写入。
function reader() {
  let stage = "features";
  let lists = [];
  return frame => {
    const { name, path, data } = decode(frame) ?? {};
    if (typeof name !== "string" || !Array.isArray(path) || path.length !== 1 || !Array.isArray(data)) {
      throw new SyncError("同步协议响应不完整。");
    }
    const reply = { name, error: null };
    switch (path[0]) {
      case "getEnabledFeatures":
        if (stage !== "features") break;
        if (data[1]?.list !== 1) throw new SyncError("同步端不支持当前歌单协议版本。");
        reply.data = { list: { skipSnapshot: true } };
        stage = "request";
        return { reply };
      case "list_sync_get_list_data":
        if (stage !== "request") break;
        reply.data = { defaultList: [], loveList: [], userList: [] };
        stage = "receive";
        return { reply };
      case "list_sync_set_list_data":
        if (stage !== "receive") break;
        lists = normalize(data[0]);
        stage = "received";
        return { reply };
      case "list_sync_finished":
        if (stage !== "receive" && stage !== "received") break;
        stage = "done";
        return { reply };
      case "finished":
        if (stage !== "done") throw new SyncError("同步端未完成歌单传输，请重试。");
        return { reply, playlists: lists };
    }
    throw new SyncError("同步协议不兼容，已停止读取。");
  };
}

async function pull(address, code) {
  if (!code.trim()) throw new SyncError("请输入连接码。");
  const url = await pair(baseUrl(address), code);
  const read = reader();
  const ws = new WebSocket(url);
  try {
    return await new Promise((resolve, reject) => {
      ws.onerror = () => reject(new SyncError("同步连接失败，请检查服务端的 WebSocket 配置。"));
      ws.onclose = () => reject(new SyncError("同步连接已断开，请重新同步。"));
      ws.onmessage = ({ data }) => {
        if (data === "ping") return;
        try {
          const { reply, playlists } = read(data);
          ws.send(JSON.stringify(reply));
          if (playlists) resolve(playlists);
        } catch (e) { reject(e); }
      };
    });
  } finally {
    ws.close();
  }
}

if (module.parent) {
  module.exports = { reader, baseUrl, pull };
} else {
  const send = result => process.stdout.write(JSON.stringify(result), () => process.exit(0));
  const deadline = setTimeout(() => send({ error: "同步超时，请检查网络后重试。" }), 45000);
  process.stdin.setEncoding("utf8");
  let input = "";
  process.stdin.on("data", chunk => { input += chunk; });
  process.stdin.on("end", async () => {
    try {
      const { address, code } = JSON.parse(input);
      send({ playlists: await pull(address, code) });
    } catch (e) {
      send({ error: e instanceof SyncError ? e.message : "无法连接同步端，请检查地址、网络和证书。" });
    } finally {
      clearTimeout(deadline);
    }
  });
}
