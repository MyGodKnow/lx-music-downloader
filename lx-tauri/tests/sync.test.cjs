const assert = require("node:assert/strict");
const { test } = require("node:test");
const { createServer } = require("node:http");
const { gzipSync } = require("node:zlib");
const { once } = require("node:events");
const sync = require("../src-tauri/src/sync.cjs");

test("同步地址保留反向代理路径，拒绝非 HTTP 协议、凭据和查询参数", () => {
  assert.equal(sync.baseUrl(" 127.0.0.1:9527/ "), "http://127.0.0.1:9527");
  assert.equal(sync.baseUrl("https://example.org/lx/"), "https://example.org/lx");
  for (const address of ["", "http://", "file:///tmp", "http://user@host", "https://host/?q=x", "bad host"]) {
    assert.throws(() => sync.baseUrl(address), /同步地址/);
  }
});

test("独立服务与桌面版均只协商歌单，跳过双向快照，绝不回传本地数据", () => {
  for (const kind of ["server", "desktop-app"]) {
    const read = sync.reader();
    const call = (method, ...data) => read(JSON.stringify({ name: "req", path: [method], data }));
    assert.deepEqual(call("getEnabledFeatures", kind, { list: 1, dislike: 1 }).reply,
      { name: "req", error: null, data: { list: { skipSnapshot: true } } });
    assert.deepEqual(call("list_sync_get_list_data").reply.data, { defaultList: [], loveList: [], userList: [] });
    call("list_sync_finished");
    assert.deepEqual(call("finished").playlists, []);
  }
});

test("同步歌单换序和改名后保留原 ID，缺少或重复 ID 时仍可独立选择", () => {
  function ids(userList) {
    const read = sync.reader();
    const call = (method, ...data) => read(JSON.stringify({ name: "msg", path: [method], data }));
    call("getEnabledFeatures", "server", { list: 1 });
    call("list_sync_get_list_data");
    call("list_sync_set_list_data", { userList });
    call("list_sync_finished");
    return call("finished").playlists.map(p => p.id);
  }
  const a = { id: "mine", name: "一", list: [] };
  const b = { name: "二", list: [] };
  assert.deepEqual(ids([a, b]), ids([b, { ...a, name: "新名称" }]).reverse());
  assert.equal(new Set(ids([a, b, a, b])).size, 4);
});

test("压缩歌单按原顺序解析，保留平台 ID、音质数据，跳过远端本地文件", () => {
  const read = sync.reader();
  const call = (method, ...data) => read("cg_" + gzipSync(JSON.stringify({
    name: "msg", path: [method], data,
  })).toString("base64"));
  const song = { id: "wy_42", source: "wy", name: "测试", singer: "歌手", interval: null,
    meta: { songId: 42, qualitys: [{ type: "320k" }] } };
  call("getEnabledFeatures", "server", { list: 1 });
  call("list_sync_get_list_data");
  call("list_sync_set_list_data", {
    defaultList: [song], loveList: [song],
    userList: [
      { id: "mine", name: "夜间", list: [{ name: "私有文件", source: "local" }, song] },
      { id: "empty", name: "空歌单", list: [] },
    ],
  });
  call("list_sync_finished");
  const { playlists } = call("finished");
  assert.deepEqual(playlists.map(p => [p.name, p.songs.length]), [
    ["默认列表", 1], ["我的收藏", 1], ["夜间", 1], ["空歌单", 0],
  ]);
  const pl = playlists[2];
  assert.equal(pl.skipped, 1);
  assert.deepEqual(pl.songs[0], { ...song, interval: "" });
});

test("拒绝不兼容版本、合并指令、损坏的数据和缺失歌单完成通知的响应", () => {
  const read = sync.reader();
  const call = (method, ...data) => read(JSON.stringify({ name: "req", path: [method], data }));
  assert.throws(() => call("getEnabledFeatures", "server", { list: 2 }), /版本/);
  assert.throws(() => call("list_sync_get_sync_mode"), /协议/);
  assert.throws(() => read("cg_!"), /数据/);
  assert.throws(() => call("finished"), /未完成/);
  call("getEnabledFeatures", "server", { list: 1 });
  call("list_sync_get_list_data");
  assert.throws(() => call("list_sync_set_list_data", { userList: "bad" }), /数据/);
});

test("连接码错误、限制连接、非同步服务和重定向均不会泄露响应内容或重试", async t => {
  let status = 401;
  const calls = [];
  const server = createServer((req, res) => {
    calls.push(req.url);
    if (req.url === "/lx/hello") return res.end("Hello~::^-^::~v4~");
    if (req.url === "/lx/id") return res.end("OjppZDo6fixture");
    if (req.url === "/other/hello") return res.end("untrusted");
    res.writeHead(status, { Location: "/redirected" });
    res.end("untrusted");
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => server.close());
  const host = "http://127.0.0.1:" + server.address().port;
  for (const [code, message] of [[401, /连接码/], [403, /限制/], [302, /重定向/]]) {
    status = code;
    await assert.rejects(sync.pull(host + "/lx", "fixture"), e => message.test(e.message) && !/untrusted|fixture/.test(e.message));
    assert.deepEqual(calls.splice(0), ["/lx/hello", "/lx/id", "/lx/ah"]);
  }
  await assert.rejects(sync.pull(host + "/other", "fixture"), /同步服务/);
  assert.deepEqual(calls, ["/other/hello"]);
});
