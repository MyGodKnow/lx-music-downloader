import assert from "node:assert/strict";
import { after, before, test } from "node:test";
import path from "node:path";
import { chromium } from "playwright-core";

// 运行实际构建的前端，只替换桌面 IPC 边界。Windows 上用系统 Edge，无需下载浏览器。
let browser;
before(async () => { browser = await chromium.launch({ channel: "msedge" }); });
after(async () => { await browser?.close(); });

const release = {
  ok: true, latest: "1.2.0", name: "落雪音乐下载器 v1.2.0", notes: "",
  pageUrl: "https://github.com/MyGodKnow/lx-music-downloader/releases/tag/v1.2.0",
  downloadUrl: "https://github.com/MyGodKnow/lx-music-downloader/releases/download/v1.2.0/LX-Music-Downloader-1.2.0.exe",
  assetName: "LX-Music-Downloader-1.2.0.exe", assetSize: 59042304,
  publishedAt: "2026-12-31T13:59:54Z", error: "",
};

async function start(t, options = {}) {
  const page = await browser.newPage({ viewport: { width: 900, height: 640 } });
  t.after(() => page.close());
  page.setDefaultTimeout(3500);
  await page.route("**/*", (route) => {
    const url = new URL(route.request().url());
    if (url.origin !== "http://localhost") return route.abort();
    const file = url.pathname === "/" ? "index.html" : url.pathname.slice(1);
    return route.fulfill({ path: path.join("dist", file) });
  });
  await page.addInitScript(({ version, fallback, result, retry, savePath, downloadError, holdDownload, pickedDb, holdAuto, holdSongs, holdStart, holdSync, missingDb, sources, holdCache, cachedProbe, disabledSources = [], stateReadError, cacheError }) => {
    window.disabledSources = new Set(disabledSources);
    window.stateReadError = stateReadError;
    window.sourceActions = [];
    window.removedFiles = [];
    window.dbCalls = [];
    let id = 0;
    let checks = 0;
    const callbacks = new Map();
    window.__TAURI_INTERNALS__ = {
      transformCallback: (callback) => {
        callbacks.set(++id, callback);
        return id;
      },
      unregisterCallback: (key) => callbacks.delete(key),
      invoke: async (cmd, args) => {
        switch (cmd) {
          case "plugin:event|listen":
            if (args.event === "download-log") window.emitLog = callbacks.get(args.handler);
            if (args.event === "progress") window.emitProgress = callbacks.get(args.handler);
            if (args.event === "download-task") window.emitTask = callbacks.get(args.handler);
            if (args.event === "download-location") window.emitLocation = callbacks.get(args.handler);
            return args.handler;
          case "plugin:app|version":
            if (version === null) throw new Error("version unavailable");
            return version;
          case "app_version": return fallback;
          case "check_update":
            if (checks++ && retry) return retry;
            if (result === null) throw new Error("检查超时");
            return result;
          case "plugin:dialog|save": return savePath ?? null;
          case "plugin:dialog|open": return pickedDb ?? null;
          case "start_download":
            (window.jobs ??= []).push(args);
            if (args.playlist === window.failPlaylist) throw "任务启动失败";
            window.taskBusy = true;
            if (holdStart) await new Promise((_, reject) => {
              window.cancelStart = () => {
                window.taskBusy = false;
                reject("已取消启动任务");
              };
            });
            return "started";
          case "set_task_paused":
            if (window.pauseError) throw "引擎未确认暂停";
            (window.pauseRequests ??= []).push(args.paused);
            return;
          case "stop_task":
            return new Promise(resolve => { window.replyStop = () => resolve("starting"); });
          case "is_task_running": return window.taskBusy;
          case "cancel_update":
            if (!args.transferId || args.transferId !== window.transfer.id) return false;
            if (window.cancelError) throw new Error(window.cancelError);
            if (window.holdCancel) return new Promise(resolve => { window.replyCancel = resolve; });
            window.transfer.finish("已取消更新包下载");
            return true;
          case "download_update":
            if (holdDownload) {
              const send = callbacks.get(args.onProgress.id);
              let index = 0;
              await new Promise((resolve, reject) => {
                window.transfer = {
                  id: args.transferId,
                  report: (bytes) => send({ index: index++, message: bytes }),
                  finish: (error) => {
                    send({ index, end: true });
                    if (error) reject(new Error(error));
                    else resolve();
                  },
                };
              });
            }
            if (downloadError) throw new Error(downloadError);
            return args.path;
          case "engine_status": return { ok: true };
          case "engine_progress": return { active: false };
          case "cancel_sync": window.cancelledSync = args.requestId; return;
          case "sync_playlists":
            window.syncRequest = args.requestId;
            if (args.address !== "https://example.org/lx") throw "地址不符";
            if (args.code !== "fixture") throw "连接码不正确";
            if (holdSync) await new Promise(r => { window.releaseSync = r; });
            if (window.emptySync) return [];
            if (window.syncLists) return window.syncLists;
            return [
              { id: "test", name: "远程空列表", songs: [], skipped: 0 },
              { id: "mix", name: "同步收藏", skipped: 1, songs: [
                { id: "wy_42", name: "同步歌曲", singer: "测试", source: "wy", meta: { songId: 42 } },
                { id: "tx_mid", name: "第二首", singer: "测试", source: "tx", meta: { songId: "mid" } },
              ] },
            ];
          case "download_songs":
            window.submitted = args.songs;
            (window.submissions ??= []).push(args);
            if (window.refuseSongs) throw "模拟启动失败";
            window.taskBusy = true;
            return "started";
          case "list_songs":
            if (window.localSongs) return window.localSongs;
            if (holdSongs && !args.db) await new Promise(r => { window.releaseSongs = r; });
            return [{ id: "1", name: args.db ? "新库曲目" : "旧库曲目", singer: "test", source: "test" }];
          case "list_playlists":
            window.dbCalls.push(args.db);
            if (holdAuto && !args.db) await new Promise(r => { window.releaseAuto = r; });
            if (window.localLists) return structuredClone(window.localLists);
            if (missingDb) throw "未找到本地数据库";
            if (pickedDb) {
              const name = args.db === null ? "自动探测歌单" : args.db === pickedDb ? "手动选择歌单" : "未知路径";
              return [{ id: "test", name, cnt: 1 }];
            }
            return [];
          case "get_source_order": return { order: window.savedOrder ?? sources ?? [] };
          case "set_source_order":
            if (window.orderError) throw window.orderError;
            window.savedOrder = args.order;
            return { order: args.order };
          case "plugin:dialog|message":
            window.deletePrompt = args.message;
            return window.deleteChoice ?? "取消";
          case "remove_source":
            window.removedFiles.push(args.fileName);
            if (window.removeError) throw window.removeError;
            window.savedOrder = (window.savedOrder ?? sources).filter(name => name !== args.fileName);
            return;
          case "get_disabled_sources":
            if (window.stateReadError) throw window.stateReadError;
            return (window.savedOrder ?? sources ?? []).filter(name => window.disabledSources.has(name));
          case "disable_sources":
          case "restore_sources": {
            const names = args.names;
            window.sourceActions.push({ cmd, names });
            if (window.stateWriteError) throw window.stateWriteError;
            const disabling = cmd === "disable_sources";
            const response = window.holdSourceState
              ? await new Promise(resolve => { window.finishSourceState = resolve; })
              : window.nextSourceResult ?? (disabling
                ? { disabled: names, alreadyDisabled: [], failed: [] }
                : { restored: names, alreadyEnabled: [], failed: [] });
            window.nextSourceResult = null;
            if (disabling) {
              for (const name of [...response.disabled, ...response.alreadyDisabled]) window.disabledSources.add(name);
            } else {
              for (const name of [...response.restored, ...response.alreadyEnabled]) window.disabledSources.delete(name);
            }
            return response;
          }
          case "probe_sources":
            window.taskBusy = true;
            return new Promise((resolve, reject) => {
              window.finishProbe = report => { window.taskBusy = false; resolve(report); };
              window.failProbe = message => { window.taskBusy = false; reject(message); };
            });
          case "load_probe_cache":
            window.cacheReads = (window.cacheReads ?? 0) + 1;
            if (cacheError) throw cacheError;
            if (holdCache) {
              return new Promise(resolve => { window.releaseCache = resolve; });
            }
            return window.cachedProbe ?? cachedProbe ?? null;
          case "count_failed": return 0;
          case "read_settings": return { dir: window.defaultFolder };
          case "reveal_in_explorer":
            (window.opened ??= []).push(args.path);
            if (window.folderError) throw window.folderError;
            return;
          default: return null;
        }
      },
    };
  }, { version: "1.1.2", result: release, ...options });
  await page.goto("http://localhost/");
  return page;
}

async function openSync(page) {
  await page.getByRole("button", { name: "同步歌单", exact: true }).click();
  await page.getByLabel("同步地址").fill("https://example.org/lx");
  await page.getByRole("button", { name: "同步", exact: true }).click();
  return page.getByLabel("连接码", { exact: true });
}

test("同步连接码可重试，读取后直接从歌单页下载整单并保留原始 ID", async t => {
  const page = await start(t, { version: "1.2.0", pickedDb: "B.db", holdAuto: true });
  await page.waitForFunction(() => !!window.releaseAuto);
  const code = await openSync(page);
  assert.equal(await code.getAttribute("type"), "password");
  await code.fill("wrong");
  await code.press("Enter");
  await page.getByRole("alert").filter({ hasText: "连接码不正确" }).waitFor();
  assert.equal(await code.inputValue(), "");
  await code.fill("fixture");
  await code.press("Enter");
  await page.getByText("同步收藏", { exact: true }).click();
  await page.evaluate(() => window.releaseAuto());
  await page.getByText("同步歌曲", { exact: true }).waitFor();
  assert.equal(await page.locator(".song-name").count(), 2);
  assert.equal(await page.getByText("自动探测歌单", { exact: true }).count(), 0);
  await page.getByRole("button", { name: "下载整张歌单" }).click();
  assert.deepEqual(await page.evaluate(() => window.submitted.map(s => s.meta.songId)), [42, "mid"]);
  assert.equal((await page.locator("body").innerText()).includes("fixture"), false);
});

test("下载页使用同步歌单并禁止下载空歌单，修改地址清除旧内容", async t => {
  const page = await start(t, { version: "1.2.0" });
  const code = await openSync(page);
  await code.fill("fixture");
  await code.press("Enter");
  await page.getByText("同步收藏", { exact: true }).click();
  await page.getByRole("button", { name: "下载歌曲", exact: true }).click();
  const select = page.getByLabel(/目标歌单/);
  const startDownload = page.getByRole("button", { name: "开始下载", exact: true });
  await select.selectOption("test");
  assert.equal(await startDownload.isDisabled(), true);
  await select.selectOption("mix");
  await startDownload.click();
  assert.deepEqual(await page.evaluate(() => window.submitted.map(s => s.id)), ["wy_42", "tx_mid"]);
  await page.getByRole("button", { name: "我的歌单", exact: true }).click();
  await page.getByLabel("同步地址").fill("https://example.org/other");
  assert.equal(await page.locator(".playlist-card, .song-panel").count(), 0);
});

test("本地库读取失败仍能下载同步歌单，再次同步为空时清除旧曲目和下载目标", async t => {
  const page = await start(t, { version: "1.2.1", missingDb: true });
  await page.getByText(/读取歌单失败.*未找到本地数据库/).waitFor();
  const code = await openSync(page);
  await code.fill("fixture");
  await code.press("Enter");
  await page.getByText("同步收藏", { exact: true }).click();
  await page.getByRole("button", { name: "下载整张歌单" }).click();
  assert.deepEqual(await page.evaluate(() => window.submitted.map(s => s.id)), ["wy_42", "tx_mid"]);

  // 先等上一轮下载解锁，确保最后的禁用状态只由空歌单触发。
  await page.evaluate(() => {
    window.taskBusy = false;
    window.emitProgress({ payload: JSON.stringify({
      done: 2, total: 2, success: 2, fail: 0, skip: 0, finished: true,
    }) });
  });
  await page.getByRole("button", { name: "下载整张歌单", disabled: false }).waitFor();

  await page.evaluate(() => { window.emptySync = true; });
  await page.getByRole("button", { name: "同步", exact: true }).click();
  assert.equal(await code.inputValue(), "");
  await code.fill("fixture");
  await code.press("Enter");
  await page.getByText(/同步端暂无歌单/).waitFor();
  assert.equal(await page.locator(".playlist-card, .song-panel").count(), 0);
  await page.getByRole("button", { name: "下载歌曲", exact: true }).click();
  assert.equal(await page.getByLabel(/目标歌单/).locator("option").count(), 0);
  assert.ok(await page.getByRole("button", { name: "开始下载", exact: true }).isDisabled());
});

test("取消同步后切回本地，同 ID 的迟到同步结果不能覆盖本地歌单", async t => {
  const page = await start(t, { version: "1.2.0", pickedDb: "B.db", holdSync: true });
  const code = await openSync(page);
  await code.fill("fixture");
  await code.press("Enter");
  await page.waitForFunction(() => !!window.releaseSync);
  await page.keyboard.press("Escape");
  await page.getByRole("button", { name: "本地歌单", exact: true }).click();
  await page.getByText("自动探测歌单", { exact: true }).waitFor();
  assert.ok(await page.evaluate(() => window.syncRequest > 0 && window.cancelledSync === window.syncRequest));
  await page.evaluate(() => window.releaseSync());
  await page.locator(".playlist-card").click();
  await page.getByText("旧库曲目", { exact: true }).waitFor();
  assert.equal(await page.locator(".pl-name").innerText(), "自动探测歌单");
});

test("同步地址只在配对成功后回填，不保存连接码，可以忘记", async t => {
  const page = await start(t, { version: "1.2.2" });
  const code = await openSync(page);
  await code.fill("wrong");
  await code.press("Enter");
  await page.getByText(/连接码不正确/).waitFor();
  assert.equal(await page.evaluate(() => localStorage.getItem("lx.sync-address.v1")), null);
  await code.fill("fixture");
  await code.press("Enter");
  await page.getByText("同步收藏", { exact: true }).waitFor();
  assert.equal(await page.evaluate(() => JSON.stringify(localStorage).includes("fixture")), false);
  await page.getByLabel("同步地址").fill("https://example.org/changed");
  const showSync = async () => {
    await page.reload();
    await page.getByRole("button", { name: "同步歌单", exact: true }).click();
    return page.getByLabel("同步地址").inputValue();
  };
  assert.equal(await showSync(), "https://example.org/lx");
  assert.ok(await page.evaluate(() => !window.syncRequest));
  await page.getByRole("button", { name: "忘记地址" }).click();
  assert.equal(await showSync(), "");
});

test("同步地址拒绝回填非法内容，无法保存也能显示同步歌单", async t => {
  const page = await start(t, { version: "1.2.2" });
  await page.evaluate(() => localStorage.setItem("lx.sync-address.v1", "https://example.org/?q=fixture"));
  await page.reload();
  await page.getByRole("button", { name: "同步歌单", exact: true }).click();
  assert.equal(await page.getByLabel("同步地址").inputValue(), "");
  await page.evaluate(() => { Storage.prototype.setItem = () => { throw new Error("denied"); }; });
  await page.getByLabel("同步地址").fill("https://example.org/lx");
  await page.getByRole("button", { name: "同步", exact: true }).click();
  const code = page.getByLabel("连接码", { exact: true });
  await code.fill("fixture");
  await code.press("Enter");
  await page.getByText(/无法保存同步地址/).waitFor();
  await page.getByText("同步收藏", { exact: true }).waitFor();
});

test("长同步地址不会撑出连接码弹窗，取消后再次打开不保留输入", async t => {
  const page = await start(t, { version: "1.2.1" });
  await page.getByRole("button", { name: "同步歌单", exact: true }).click();
  await page.getByLabel("同步地址").fill("https://example.org/" + "a".repeat(220));
  const open = page.getByRole("button", { name: "同步", exact: true });
  await open.click();
  const dialog = page.getByRole("dialog", { name: "读取同步歌单" });
  assert.ok(await dialog.evaluate(d => d.scrollWidth <= d.clientWidth));
  const input = page.getByLabel("连接码", { exact: true });
  await input.fill("fixture");
  await dialog.getByRole("button", { name: "取消" }).click();
  await open.click();
  assert.equal(await input.inputValue(), "");
});

test("下载页改选同步歌单后，歌单页不再显示上一张的曲目和整单下载按钮", async t => {
  const page = await start(t, { version: "1.2.1" });
  const code = await openSync(page);
  await code.fill("fixture");
  await code.press("Enter");
  await page.getByText("同步收藏", { exact: true }).click();
  await page.getByText("同步歌曲", { exact: true }).waitFor();
  await page.getByRole("button", { name: "下载歌曲", exact: true }).click();
  await page.getByLabel(/目标歌单/).selectOption("test");
  await page.getByRole("button", { name: "我的歌单", exact: true }).click();
  assert.equal(await page.locator(".playlist-card.selected .pl-name").innerText(), "远程空列表");
  assert.equal(await page.locator(".song-name").count(), 0);
  assert.equal(await page.getByRole("button", { name: "下载整张歌单" }).count(), 0);
});

test("同步歌单单曲下载只提交所选歌曲，导出使用同一份快照", async t => {
  const page = await start(t, { version: "1.2.0" });
  const code = await openSync(page);
  await code.fill("fixture");
  await code.press("Enter");
  await page.getByText("同步收藏", { exact: true }).click();
  await page.getByTitle("下载这首").last().click();
  assert.deepEqual(await page.evaluate(() => window.submitted.map(s => [s.id, s.songmid])), [["tx_mid", "mid"]]);
  await page.getByRole("button", { name: "导出歌单", exact: true }).click();
  await page.getByRole("button", { name: "导出歌单txt", exact: true }).click();
  assert.equal(await page.locator(".export-box").inputValue(), "测试 - 同步歌曲\n测试 - 第二首");
  await page.getByLabel("选择歌单").selectOption("test");
  assert.equal(await page.locator(".export-box").count(), 0);
});

const nextUpdate = {
  version: "1.2.0", result: { ...release, latest: "1.2.1", assetSize: 8 * 1024 ** 2 },
  savePath: "next.exe", holdDownload: true,
};

test("数据库留空时自动读取，手动选文件后立即读取，清空后恢复自动探测", async (t) => {
  const pickedDb = "D:/Music/lx.data.db";
  const page = await start(t, { version: "1.2.0", pickedDb });
  const field = page.getByPlaceholder("自动查找落雪音乐桌面版的数据库");
  await page.getByText("自动探测歌单", { exact: true }).waitFor();
  assert.equal(await field.inputValue(), "");
  await page.locator(".playlist-card").click();
  await page.getByText("旧库曲目", { exact: true }).waitFor();
  await page.getByRole("button", { name: "选择数据库文件…" }).click();
  await page.getByText("手动选择歌单", { exact: true }).waitFor();
  assert.equal(await field.inputValue(), pickedDb);
  assert.equal(await page.locator(".song-panel").count(), 0);
  await page.waitForTimeout(800);
  assert.deepEqual(await page.evaluate(() => window.dbCalls), [null, pickedDb]);
  await field.fill("");
  await page.getByText("自动探测歌单", { exact: true }).waitFor();
});

test("旧歌单响应晚于手动选库时，不覆盖新列表", async (t) => {
  const page = await start(t, { version: "1.2.0", pickedDb: "B.db", holdAuto: true });
  await page.waitForFunction(() => !!window.releaseAuto);
  await page.getByRole("button", { name: "选择数据库文件…" }).click();
  await page.getByText("手动选择歌单", { exact: true }).waitFor();
  await page.evaluate(() => window.releaseAuto());
  await page.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))));
  assert.equal(await page.locator(".pl-name").innerText(), "手动选择歌单");
});

test("不同库有相同歌单 ID 时丢弃迟到的歌曲详情", async (t) => {
  const page = await start(t, { version: "1.2.0", pickedDb: "B.db", holdSongs: true });
  await page.locator(".playlist-card").click();
  await page.waitForFunction(() => !!window.releaseSongs);
  await page.getByRole("button", { name: "选择数据库文件…" }).click();
  await page.getByText("手动选择歌单", { exact: true }).waitFor();
  await page.locator(".playlist-card").click();
  await page.getByText("新库曲目", { exact: true }).waitFor();
  await page.evaluate(() => window.releaseSongs());
  await page.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))));
  assert.equal(await page.locator(".song-name").innerText(), "新库曲目");
});

test("暂停下载等待确认，可继续同一任务、暂停后停止并重开", async t => {
  const page = await start(t, { version: "1.2.2", pickedDb: "B.db" });
  await page.locator(".playlist-card").waitFor();
  const button = name => page.getByRole("button", { name, exact: true });
  await button("下载歌曲").click();
  await button("开始下载").click();
  await page.evaluate(() => { window.pauseError = true; });
  await button("暂停下载").click();
  await page.getByText(/引擎未确认暂停/).waitFor();
  await page.evaluate(() => { window.pauseError = false; });
  await button("暂停下载").click();
  await button("继续下载").click();
  await button("暂停下载").click();
  assert.deepEqual(await page.evaluate(() => window.pauseRequests), [true, false, true]);
  await button("停止").click();
  await page.evaluate(() => {
    window.replyStop();
    window.taskBusy = false;
    window.emitLog({ payload: { kind: "done", data: "结束" } });
  });
  await button("开始下载").click();
  await button("暂停下载").waitFor();
  assert.equal(await button("继续下载").count(), 0);
});

test("启动取消先于停止回复到达时仍能重新开始", async (t) => {
  const page = await start(t, { version: "1.2.0", pickedDb: "B.db", holdStart: true });
  await page.locator(".playlist-card").waitFor();
  await page.getByRole("button", { name: "下载歌曲", exact: true }).click();
  const begin = page.getByRole("button", { name: "开始下载", exact: true });
  await begin.click();
  await page.getByRole("button", { name: "停止", exact: true }).click();
  await page.evaluate(() => window.cancelStart());
  await begin.waitFor();
  await page.evaluate(() => window.replyStop());
  await page.getByText(/已请求取消启动/).waitFor();
  assert.ok(await begin.isEnabled());
});

const sameName = [1, 2].map(id => ({
  id: "wy_" + id, name: "同名", singer: "测试", source: "wy", meta: { songId: id, qualitys: [{ type: "flac" }] },
}));
const incremental = page => page.getByRole("group", { name: "歌单增量同步" });
const downloadNew = (page, count) => incremental(page).getByRole("button", { name: "下载新增 " + count + " 首" });

async function expandLocal(page, songs = sameName) {
  await page.evaluate(list => { window.localSongs = list; }, songs);
  await page.locator(".playlist-card").first().click();
  await incremental(page).waitFor();
}

async function finishIncremental(page, outcomes, fallback = false) {
  await page.evaluate(({ outcomes, fallback }) => {
    window.emitLocation({ payload: { requested: "dir", actual: fallback ? "other" : "dir", fallback, inTemp: false } });
    for (const [inputIndex, outcome] of outcomes) {
      const { name, singer } = window.submitted[inputIndex];
      window.emitTask({ payload: JSON.stringify({ inputIndex, outcome, singer, name }) });
    }
    const total = window.submitted.length;
    window.emitProgress({ payload: JSON.stringify({ done: total, total, finished: true }) });
    window.emitLog({ payload: { kind: "done", data: "结束" } });
  }, { outcomes, fallback });
  await page.locator(".sidebar-foot").filter({ hasText: "空闲" }).waitFor();
}

test("增量同步对同名不同 ID 和重试分别计数，重启后只补新增，清除记录恢复全部", async t => {
  const page = await start(t, { version: "1.2.2", pickedDb: "B.db" });
  await expandLocal(page, [...sameName, sameName[0]]);
  await downloadNew(page, 2).click();
  assert.deepEqual(await page.evaluate(() => window.submitted.map(s => s.meta)), sameName.map(s => s.meta));
  await finishIncremental(page, [[1, "fail"], [0, "success"], [1, "fail"]]);
  await downloadNew(page, 1).click();
  assert.deepEqual(await page.evaluate(() => window.submitted.map(s => s.id)), ["wy_2"]);
  await finishIncremental(page, [[0, "fail"], [0, "success"]]);
  await incremental(page).getByText("没有新增歌曲").waitFor();
  assert.ok(await incremental(page).getByRole("button", { name: "下载新增" }).isDisabled());
  await page.reload();
  await expandLocal(page, [{ ...sameName[0], source: "tx" }, sameName[1], { ...sameName[0], name: "改名" }]);
  await downloadNew(page, 1).click();
  assert.deepEqual(await page.evaluate(() => window.submitted.map(s => s.source)), ["tx"]);
  await finishIncremental(page, [[0, "skip"]]);
  await incremental(page).getByText("没有新增歌曲").waitFor();
  await incremental(page).getByText("清除记录").click();
  await incremental(page).getByText("确认清除记录").click();
  await downloadNew(page, 3).waitFor();
});

test("增量同步按来源、歌单和目录隔离，目录写法归一化，任务中改设置不串单", async t => {
  const { page, button } = await openQueue(t);
  const dir = page.getByLabel(/下载目录（留空/);
  await dir.fill("D:/Music/");
  await button("我的歌单").click();
  await expandLocal(page);
  await downloadNew(page, 2).click();
  assert.ok(await downloadNew(page, 2).isDisabled());
  await button("下载歌曲").click();
  await dir.fill("E:/Music/");
  await finishIncremental(page, [[1, "success"], [0, "skip"]]);
  await button("我的歌单").click();
  await downloadNew(page, 2).waitFor();
  await button("下载歌曲").click();
  await dir.fill("d:\\music");
  await button("我的歌单").click();
  await incremental(page).getByText("没有新增歌曲").waitFor();
  await page.locator(".playlist-card").nth(1).click();
  await downloadNew(page, 2).waitFor();
  await button("选择数据库文件…").click();
  await page.locator(".playlist-card").first().click();
  await downloadNew(page, 2).waitFor();
  assert.equal(await page.evaluate(() => window.submissions[0].dir), "D:/Music/");
});

test("增量同步支持同步端整批排队，切回本地后提交原始歌曲，记录不保存地址和连接码", async t => {
  const { page, button } = await openQueue(t);
  await button("开始下载").click();
  await button("我的歌单").click();
  const code = await openSync(page);
  await code.fill("fixture");
  await code.press("Enter");
  await page.getByText("同步收藏", { exact: true }).click();
  await downloadNew(page, 2).click();
  assert.ok(await downloadNew(page, 2).isDisabled());
  assert.equal(await page.evaluate(() => window.submitted), undefined);
  await button("本地歌单").click();
  await page.evaluate(() => window.finishJob());
  await page.waitForFunction(() => !!window.submitted);
  assert.deepEqual(await page.evaluate(() => window.submitted.map(s => s.meta.songId)), [42, "mid"]);
  await finishIncremental(page, [[0, "success"], [1, "skip"]]);
  const stored = await page.evaluate(() => JSON.stringify(Object.entries(localStorage)
    .filter(([key]) => key.startsWith("lx.incremental."))));
  assert.match(stored, /lx\.incremental/);
  assert.doesNotMatch(stored, /example\.org|fixture/);
  const again = await openSync(page);
  await again.fill("fixture");
  await again.press("Enter");
  await page.getByText("同步收藏", { exact: true }).click();
  await incremental(page).getByText("没有新增歌曲").waitFor();
});

test("增量同步在启动失败、回退目录、停止或缺少逐曲结果时不会提前记为完成", async t => {
  const page = await start(t, { version: "1.2.2", pickedDb: "B.db" });
  await expandLocal(page);
  await page.evaluate(() => { window.refuseSongs = true; });
  await downloadNew(page, 2).click();
  await incremental(page).getByText(/任务未完成/).waitFor();
  await page.evaluate(() => { window.refuseSongs = false; });
  await downloadNew(page, 2).click();
  await finishIncremental(page, [[0, "success"], [1, "success"]], true);
  await incremental(page).getByText(/未确认保存/).waitFor();
  await downloadNew(page, 2).click();
  await page.getByRole("button", { name: "停止", exact: true }).click();
  await page.evaluate(() => window.replyStop());
  await finishIncremental(page, [[0, "success"], [1, "stopped"]]);
  await downloadNew(page, 2).click();
  await finishIncremental(page, []);
  await incremental(page).getByText(/没有确认完成/).waitFor();
  assert.equal(await page.evaluate(() => Object.keys(localStorage).some(key => key.startsWith("lx.incremental."))), false);
});

test("增量同步本机记录损坏可清除，存储写满时提示且不丢待处理曲目", async t => {
  const page = await start(t, { version: "1.2.2", pickedDb: "B.db" });
  await expandLocal(page);
  await downloadNew(page, 2).click();
  await finishIncremental(page, [[1, "success"], [0, "success"]]);
  await incremental(page).getByText("没有新增歌曲").waitFor();
  await page.evaluate(() => {
    const key = Object.keys(localStorage).find(key => key.startsWith("lx.incremental."));
    if (!key) throw new Error("未保存增量记录");
    localStorage.setItem(key, "{");
  });
  await page.reload();
  await expandLocal(page);
  await incremental(page).getByText(/记录读取失败/).waitFor();
  await incremental(page).getByText("清除记录").click();
  await incremental(page).getByText("确认清除记录").click();
  await page.evaluate(() => { Storage.prototype.setItem = () => { throw new Error("full"); }; });
  await downloadNew(page, 2).click();
  await finishIncremental(page, [[1, "success"], [0, "success"]]);
  await incremental(page).getByText(/无法保存增量记录/).waitFor();
  assert.ok(await downloadNew(page, 2).isEnabled());
});

async function openQueue(t) {
  const page = await start(t, { version: "1.2.2", pickedDb: "B.db" });
  await page.locator(".playlist-card").waitFor();
  await page.evaluate(() => {
    window.localLists = ["A", "B", "C", "D"].map(id => ({ id, name: "歌单" + id, cnt: 2 }));
    window.finishJob = () => {
      window.taskBusy = false;
      window.emitLog({ payload: { kind: "done", data: "结束" } });
    };
  });
  await page.getByRole("button", { name: "刷新歌单" }).click();
  await page.locator(".playlist-card").last().filter({ hasText: "歌单D" }).waitFor();
  await page.getByRole("button", { name: "下载歌曲", exact: true }).click();
  const button = name => page.getByRole("button", { name, exact: true });
  const add = async id => {
    await page.getByLabel(/目标歌单/).selectOption(id);
    await button("加入队列").click();
  };
  return { page, button, add };
}

test("打开文件夹紧邻开始下载，默认目录和手动目录都可在下载前打开，失败时就地提示", async t => {
  const { page, button } = await openQueue(t);
  const open = button("打开文件夹");
  assert.equal(await open.evaluate(el => el.previousElementSibling?.textContent), "开始下载");
  await open.click();
  await page.getByRole("alert").filter({ hasText: "未找到默认下载目录" }).waitFor();
  await page.evaluate(() => { window.defaultFolder = "D:/默认音乐"; });
  await open.click();
  const dir = page.getByLabel(/下载目录（留空/);
  await dir.fill("E:/待整理");
  await page.evaluate(() => { window.folderError = "目录不存在"; });
  await open.click();
  await page.getByRole("alert").filter({ hasText: "目录不存在" }).waitFor();
  await dir.fill("E:/音乐");
  await page.evaluate(() => { window.folderError = ""; });
  await open.click();
  await page.getByRole("alert").filter({ hasText: "打开文件夹失败" }).waitFor({ state: "hidden" });
  assert.deepEqual(await page.evaluate(() => window.opened), ["D:/默认音乐", "E:/待整理", "E:/音乐"]);
  assert.equal(await page.evaluate(() => window.jobs), undefined);
});

test("打开文件夹跟随引擎回退，关闭横幅后仍可打开，改目录后不沿用旧位置", async t => {
  const { page, button } = await openQueue(t);
  const dir = page.getByLabel(/下载目录（留空/);
  await dir.fill("D:/Music/");
  await button("开始下载").click();
  await page.evaluate(() => window.emitLocation({ payload: {
    requested: "d:\\music", actual: "E:/保存", fallback: true, reason: "不可写", inTemp: false,
  } }));
  await dir.fill("X:/下一项");
  await page.locator(".loc-banner").getByText("知道了").click();
  await button("打开文件夹").click();
  await page.evaluate(() => window.finishJob());
  await button("开始下载").waitFor();
  await button("打开文件夹").click();
  await dir.fill("D:/Music/");
  await button("打开文件夹").click();
  await dir.fill("F:/新位置");
  await button("打开文件夹").click();
  assert.deepEqual(await page.evaluate(() => window.opened), ["E:/保存", "X:/下一项", "E:/保存", "F:/新位置"]);
});

test("同名曲目按提交行分别记录，重试只覆盖该行，保留另一行的失败诊断", async t => {
  const { page, button } = await openQueue(t);
  await button("我的歌单").click();
  await expandLocal(page);
  await downloadNew(page, 2).click();
  await finishIncremental(page, [[0, "fail"], [1, "fail"], [1, "success"]]);
  await button("下载歌曲").click();
  const history = page.locator(".download-history");
  await history.locator("summary").click();
  await history.getByLabel("只看失败").waitFor();
  assert.equal(await history.locator("li").count(), 2);
  assert.equal(await history.locator("li.history-error, li .history-error").count(), 1);
  await page.getByText(/失败诊断：1 首/).waitFor();
});

test("下载历史保留重试后的结果与失败原因，重载后可筛选和清空", async t => {
  const { page, button } = await openQueue(t);
  await button("开始下载").click();
  await page.evaluate(() => {
    for (const [name, outcome] of [["甲", "fail"], ["乙", "fail"], ["甲", "success"]]) {
      window.emitTask({ payload: JSON.stringify({ name, singer: "测试", outcome, failureLabel: "校验失败",
        evidence: "do-not-save", diagnostic: "do-not-save" }) });
    }
    window.emitProgress({ payload: JSON.stringify({ total: 2, done: 2, fail: 1, success: 1, skip: 0, finished: true }) });
    window.finishJob();
  });
  await page.locator(".download-history summary").waitFor();
  assert.ok(await page.evaluate(() => !JSON.stringify(localStorage).includes("do-not-save")));
  await page.reload();
  await button("下载歌曲").click();
  const history = page.locator(".download-history");
  await history.locator("summary").click();
  await history.getByLabel("只看失败").waitFor();
  assert.equal(await history.locator("li").count(), 2);
  await history.getByLabel("只看失败").check();
  assert.equal(await history.locator("li").count(), 1);
  assert.match(await history.locator("li").innerText(), /乙.*校验失败/);
  await button("清空历史").click();
  await button("确认清空记录").click();
  assert.equal(await history.locator("summary").count(), 0);
  assert.equal(await page.evaluate(() => localStorage.getItem("lx.download-history.v1")), null);
});

test("下载历史处理损坏记录及存储失败，不阻塞队列", async t => {
  const { page, button, add } = await openQueue(t);
  await page.evaluate(() => { Storage.prototype.setItem = () => { throw new Error("full"); }; });
  await button("开始下载").click();
  await add("B");
  await page.evaluate(() => { window.failPlaylist = "B"; window.finishJob(); });
  const history = page.locator(".download-history");
  await history.getByText(/写入失败/).waitFor();
  await history.getByText("启动失败", { exact: true }).waitFor();
  assert.equal(await history.locator("summary").count(), 2);
  await page.evaluate(() => {
    delete Storage.prototype.setItem;
    localStorage["lx.download-history.v1"] = "[{}]";
  });
  await page.reload();
  await button("下载歌曲").click();
  await history.getByText(/无法读取本机/).waitFor();
  assert.ok(await button("开始下载").isVisible());
});

test("批量歌单按列表顺序串行提交，勾选和展开详情互不影响", async t => {
  const { page, button } = await openQueue(t);
  await button("我的歌单").click();
  const check = id => page.getByRole("checkbox", { name: "选择歌单" + id });
  assert.equal(await page.getByRole("checkbox").count(), 4);
  await check("D").check();
  await check("B").check();
  await check("C").check();
  await check("C").uncheck();
  assert.equal(await page.locator(".song-panel").count(), 0);
  await page.getByText("歌单A", { exact: true }).click();
  await page.locator(".song-panel").waitFor();
  assert.ok(await check("D").isChecked());
  await button("批量加入队列").click();
  await page.locator(".download-queue").waitFor();
  assert.deepEqual(await page.locator(".download-queue li strong").allTextContents(), ["歌单「歌单B」", "歌单「歌单D」"]);
  assert.deepEqual(await page.evaluate(() => window.jobs.map(j => j.playlist)), ["B"]);
  await page.evaluate(() => window.finishJob());
  await page.waitForFunction(() => window.jobs.length === 2);
  assert.equal(await page.evaluate(() => window.jobs[1].playlist), "D");
  await button("我的歌单").click();
  assert.ok(await button("批量加入队列").isDisabled());
  assert.equal(await page.getByRole("checkbox", { checked: true }).count(), 0);
});

test("批量歌单全选跳过空项，清空、刷新及改库不会保留同 ID 的选择", async t => {
  const { page, button } = await openQueue(t);
  await button("我的歌单").click();
  await page.evaluate(() => { window.localLists[1].cnt = 0; });
  await button("刷新歌单").click();
  await page.getByText("0 首", { exact: true }).waitFor();
  const checked = page.getByRole("checkbox", { checked: true });
  assert.ok(await page.getByRole("checkbox", { name: "选择歌单B" }).isDisabled());
  await button("全选非空歌单").click();
  assert.equal(await checked.count(), 3);
  await button("清空选择").click();
  assert.equal(await checked.count(), 0);
  await button("全选非空歌单").click();
  await button("刷新歌单").click();
  assert.equal(await checked.count(), 0);
  await button("全选非空歌单").click();
  await button("选择数据库文件…").click();
  await button("全选非空歌单").waitFor();
  assert.ok(await button("批量加入队列").isDisabled());
  await button("全选非空歌单").click();
  await button("批量加入队列").click();
  await page.locator(".download-queue").waitFor();
  assert.deepEqual(await page.locator(".download-queue li strong").allTextContents(),
    ["歌单「歌单A」", "歌单「歌单C」", "歌单「歌单D」"]);
  assert.equal(await page.evaluate(() => window.jobs[0].db), "B.db");
});

test("批量歌单追加到已有等待项后，保留入队时的路径和音质", async t => {
  const { page, button, add } = await openQueue(t);
  await button("开始下载").click();
  await add("B");
  const dir = page.getByLabel(/下载目录（留空/);
  await dir.fill("batch-dir");
  await page.getByText("高品质", { exact: true }).click();
  await button("我的歌单").click();
  await page.getByRole("checkbox", { name: "选择歌单C" }).check();
  await page.getByRole("checkbox", { name: "选择歌单D" }).check();
  await button("批量加入队列").click();
  await dir.fill("changed");
  await page.getByText("标准", { exact: true }).click();
  assert.equal(await page.evaluate(() => window.jobs.length), 1);
  for (let n = 2; n <= 4; n++) {
    await page.evaluate(() => window.finishJob());
    await page.waitForFunction(n => window.jobs.length === n, n);
  }
  assert.deepEqual(await page.evaluate(() => window.jobs.map(j => [j.playlist, j.dir, j.quality])), [
    ["A", null, "flac"], ["B", null, "flac"], ["C", "batch-dir", "320k"], ["D", "batch-dir", "320k"],
  ]);
});

test("批量歌单同步后重置选择，切回本地仍按同步快照下载并跳过空歌单", async t => {
  const { page, button } = await openQueue(t);
  await button("开始下载").click();
  await button("我的歌单").click();
  await page.getByRole("checkbox", { name: "选择歌单A" }).check();
  await page.evaluate(() => {
    window.syncLists = [
      { id: "A", name: "甲", skipped: 0, songs: [
        { id: "wy_11", name: "合成甲", singer: "甲", source: "wy", meta: { songId: 11 } },
      ] },
      { id: "B", name: "空", skipped: 2, songs: [] },
      { id: "C", name: "乙", skipped: 0, songs: [
        { id: "tx_22", name: "合成乙", singer: "乙", source: "tx", meta: { songmid: "original" } },
      ] },
    ];
  });
  const code = await openSync(page);
  await code.fill("fixture");
  await code.press("Enter");
  const submit = button("批量加入队列");
  await submit.waitFor();
  assert.ok(await submit.isDisabled());
  await page.getByRole("checkbox", { name: "选择甲" }).check();
  await button("同步").click();
  await code.fill("fixture");
  await code.press("Enter");
  await code.waitFor({ state: "hidden" });
  assert.ok(await submit.isDisabled());
  await button("全选非空歌单").click();
  assert.equal(await page.getByRole("checkbox", { checked: true }).count(), 2);
  await submit.click();
  assert.equal(await page.locator(".download-queue li").count(), 3);
  await button("我的歌单").click();
  await page.getByRole("checkbox", { name: "选择乙" }).check();
  await button("本地歌单").click();
  await submit.waitFor();
  assert.ok(await submit.isDisabled());
  for (const n of [1, 2]) {
    await page.evaluate(() => window.finishJob());
    await page.waitForFunction(n => window.submissions?.length === n, n);
  }
  assert.deepEqual(await page.evaluate(() => window.submissions.map(j => j.songs.map(s => [s.id, s.songmid]))),
    [[["wy_11", "11"]], [["tx_22", "original"]]]);
});

test("批量歌单全为空时不能加入队列", async t => {
  const { page, button } = await openQueue(t);
  await button("我的歌单").click();
  await page.evaluate(() => { window.localLists = [{ id: "A", name: "空列表", cnt: 0 }]; });
  await button("刷新歌单").click();
  await page.getByText("空列表", { exact: true }).waitFor();
  assert.ok(await button("全选非空歌单").isDisabled());
  assert.ok(await button("批量加入队列").isDisabled());
});

test("下载队列按快照串行运行，进度结束不抢跑，启动失败继续下一项", async t => {
  const { page, button, add } = await openQueue(t);
  await button("开始下载").click();
  const dir = page.getByLabel(/下载目录（留空/);
  await dir.fill("B-dir");
  await add("B");
  await dir.fill("C-dir");
  await add("C");
  await dir.fill("D-dir");
  await add("D");
  await dir.fill("changed");
  await page.evaluate(() => {
    window.failPlaylist = "C";
    window.emitProgress({ payload: JSON.stringify({ done: 2, total: 2, finished: true }) });
  });
  await page.waitForTimeout(1100);
  assert.equal(await page.evaluate(() => window.jobs.length), 1);
  await page.evaluate(() => window.finishJob());
  await page.waitForFunction(() => window.jobs.length === 2);
  await page.evaluate(() => window.finishJob());
  await page.waitForFunction(() => window.jobs.length === 4);
  assert.deepEqual(await page.evaluate(() => window.jobs.map(j => [j.playlist, j.dir])),
    [["A", null], ["B", "B-dir"], ["C", "C-dir"], ["D", "D-dir"]]);
  await page.evaluate(() => window.finishJob());
  await button("开始下载").waitFor();
  assert.equal(await page.locator(".download-queue").count(), 0);
});

test("下载队列保留同步端歌曲快照，切换本地来源后仍按原列表执行", async t => {
  const { page, button } = await openQueue(t);
  await button("开始下载").click();
  await button("我的歌单").click();
  const code = await openSync(page);
  await code.fill("fixture");
  await code.press("Enter");
  await page.getByText("同步收藏", { exact: true }).click();
  await button("加入队列").click();
  await button("本地歌单").click();
  await page.evaluate(() => window.finishJob());
  await page.waitForFunction(() => !!window.submitted);
  assert.deepEqual(await page.evaluate(() => window.submitted.map(t => t.meta.songId)), [42, "mid"]);
});

test("下载队列可调整、移除和清空，手动停止后需明确继续", async t => {
  const { page, button, add } = await openQueue(t);
  await button("开始下载").click();
  await add("B");
  await add("C");
  await button("上移").click();
  await button("移除").last().click();
  await button("停止").click();
  await page.evaluate(() => { window.replyStop(); window.finishJob(); });
  await button("继续队列").waitFor();
  assert.equal(await page.evaluate(() => window.jobs.length), 1);
  await button("继续队列").click();
  await page.waitForFunction(() => window.jobs.length === 2);
  assert.deepEqual(await page.evaluate(() => window.jobs.map(j => j.playlist)), ["A", "C"]);
  await add("D");
  await button("清空等待项").click();
  assert.equal(await page.locator(".download-queue li").count(), 1);
  await page.evaluate(() => window.finishJob());
  assert.equal(await page.evaluate(() => window.jobs.length), 2);
});

test("最终进度早于退出时保持互斥，缺失结束事件也能解锁", async (t) => {
  const page = await start(t, { version: "1.2.0", pickedDb: "B.db" });
  await page.locator(".playlist-card").waitFor();
  await page.getByRole("button", { name: "下载歌曲", exact: true }).click();
  const begin = page.getByRole("button", { name: "开始下载", exact: true });
  await begin.click();
  await page.evaluate(() => window.emitProgress({ payload: JSON.stringify({
    done: 1, total: 1, success: 1, fail: 0, skip: 0, finished: true,
  }) }));
  await page.waitForTimeout(1150);
  assert.ok(await page.getByRole("button", { name: "正在下载…", exact: true }).isDisabled());
  await page.evaluate(() => { window.taskBusy = false; });
  await begin.waitFor();
  assert.ok(await begin.isEnabled());
});

test("更新预览显示版本和下载说明，不误报安装成功，关闭后可重查", async (t) => {
  const page = await start(t, {
    version: "1.2.0",
    result: { ok: true, latest: "1.2.1", preview: true, downloadUrl: "", assetSize: 0 },
  });
  const dialog = page.getByRole("dialog", { name: "发现新版本 1.2.1" });
  await dialog.waitFor();
  assert.match(await dialog.innerText(), /当前版本 1\.2\.0/);
  assert.match(await dialog.innerText(), /此更新仅供预览，暂不提供下载/);
  assert.doesNotMatch(await dialog.innerText(), /模拟发布|测试|成功生效|已安装/);
  assert.equal(await dialog.getByRole("button").count(), 1);
  await dialog.getByRole("button", { name: "知道了" }).click();
  await page.getByRole("button", { name: "关于", exact: true }).click();
  await page.getByRole("status").filter({ hasText: /更新预览 1\.2\.1/ }).waitFor();
  await page.getByRole("button", { name: "检查更新" }).click();
  await dialog.waitFor();
  await page.keyboard.press("Escape");
  await dialog.waitFor({ state: "hidden" });
});

async function startProbe(page) {
  await page.getByRole("button", { name: "音源", exact: true }).click();
  await page.getByRole("button", { name: "音源体检" }).click();
  await page.waitForFunction(() => window.taskBusy && window.emitLog);
}

test("体检面板在文件列表上方，本轮报告取自引擎，旧缓存和失败重试不能冒充本轮结果", async t => {
  const page = await start(t, { version: "1.2.0", sources: ["a.js", "b.js"], holdCache: true });
  await page.waitForFunction(() => window.releaseCache);
  await page.evaluate(() => {
    window.cachedProbe = {
      sources: [{ name: "a.js", fileName: "a.js", status: "dead", total: 3, okCount: 0 }],
      probedAt: new Date(2026, 9, 24, 18, 5, 2).getTime(),
    };
    window.releaseCache(window.cachedProbe);
  });
  await page.getByRole("button", { name: "音源", exact: true }).click();
  const panel = page.locator(".probe-panel");
  const aboveList = () => page.evaluate(() =>
    document.querySelector(".probe-panel").getBoundingClientRect().bottom <=
    document.querySelector(".source-list").getBoundingClientRect().top);
  await panel.getByText("上次体检", { exact: true }).waitFor();
  assert.match(await panel.innerText(), /2026\/10\/24 18:05:02/);
  const reads = await page.evaluate(() => window.cacheReads);
  await startProbe(page);
  await page.evaluate(() => window.emitLog({ payload: { kind: "ok", data: "进度 1/2 · 正常 a.js（3/3）" } }));
  await panel.locator(".log-line").waitFor();
  assert.ok(await aboveList());
  assert.doesNotMatch(await panel.innerText(), /2026\/10\/24/);
  const completed = await page.evaluate(() => {
    const probedAt = Date.now();
    window.finishProbe({
      sources: [{ name: "a.js", fileName: "a.js", status: "ok", total: 3, okCount: 3, speedMs: 42 }],
      probedAt,
      cacheSaved: false,
    });
    return new Date(probedAt).toLocaleString("zh-CN");
  });
  await panel.getByText("体检结果", { exact: true }).waitFor();
  assert.ok(await aboveList());
  assert.equal(await panel.locator(".probe-badge").innerText(), "正常");
  assert.match(await panel.getByRole("status").innerText(), /本轮结果未能保存/);
  assert.equal((await panel.innerText()).split(completed).length, 2);
  assert.equal(await panel.locator(".probe-pick").count(), 0);
  await startProbe(page);
  await page.evaluate(() => window.failProbe("本轮报告损坏"));
  await panel.getByText("本轮报告损坏", { exact: true }).waitFor();
  assert.equal(await panel.locator(".probe-list").count(), 0);
  await startProbe(page);
  await page.evaluate(() => window.finishProbe(window.cachedProbe));
  await panel.getByText(/体检时间异常/).waitFor();
  assert.equal(await panel.locator(".probe-list, .probe-pick").count(), 0);
  assert.equal(await page.evaluate(() => window.cacheReads), reads);
});

test("体检复用日志标签和正文，只显示本轮，清空及停止后可重新体检", async t => {
  const page = await start(t, { version: "1.2.0", sources: ["a.js", "b.js"], holdCache: true });
  await page.waitForFunction(() => window.emitLog);
  await page.evaluate(() => window.emitLog({ payload: { kind: "info", data: "下载 [体检] 文件" } }));
  await startProbe(page);
  await page.evaluate(() => {
    window.releaseCache({ sources: [{ name: "旧.js", status: "dead", total: 1, okCount: 0 }], probedAt: 1 });
    window.emitLog({ payload: { kind: "ok", data: "进度 1/2 · 正常 a.js（3/3）" } });
  });
  const panel = page.locator(".probe-panel");
  const progress = panel.getByRole("progressbar", { name: "体检进度" });
  await panel.getByText("体检中… 1/2", { exact: true }).waitFor();
  assert.equal(await progress.evaluate(el => el.position), 0.5);
  await page.evaluate(() => window.emitLog({ payload: { kind: "error", data: "进度 2/2 · 失活 b.js（0/3）" } }));
  await panel.getByText("体检中… 2/2", { exact: true }).waitFor();
  assert.equal(await progress.evaluate(el => el.position), 1);
  await panel.getByText("进度 2/2 · 失活 b.js（0/3）", { exact: true }).waitFor();
  assert.deepEqual(await panel.locator(".log-tag").allTextContents(), ["ok", "error"]);
  assert.deepEqual(await panel.locator(".log-text").allTextContents(), ["进度 1/2 · 正常 a.js（3/3）", "进度 2/2 · 失活 b.js（0/3）"]);
  await page.getByRole("button", { name: "我的歌单" }).click();
  assert.equal(await page.getByText("进度 1/2 · 正常 a.js（3/3）", { exact: true }).count(), 1);
  await page.getByRole("button", { name: "音源", exact: true }).click();
  await page.getByRole("button", { name: "清空日志" }).click();
  assert.equal(await panel.locator(".log-line").count(), 0);
  await page.getByRole("button", { name: "停止", exact: true }).click();
  await page.waitForFunction(() => window.replyStop);
  await page.evaluate(() => {
    window.replyStop();
    window.emitLog({ payload: { kind: "info", data: "已取消体检" } });
    window.emitLog({ payload: { kind: "done", data: "任务已结束" } });
    window.failProbe("已停止");
  });
  await page.getByRole("button", { name: "音源体检" }).waitFor();
  await panel.getByText("已取消体检", { exact: true }).waitFor();
  assert.equal(await panel.locator(".log-line.error").count(), 0);
  assert.equal(await progress.count(), 0);
  await startProbe(page);
  await panel.getByText("体检中…", { exact: true }).waitFor();
  assert.equal(await progress.count(), 0);
  assert.equal(await panel.locator(".log-line").count(), 0);
});

async function finishProbe(page, sources, deadFiles = []) {
  await startProbe(page);
  await page.evaluate(({ sources, deadFiles }) => {
    window.finishProbe({ sources, deadFiles, probedAt: Date.now() });
  }, { sources, deadFiles });
  await page.locator(".probe-list").waitFor();
}

const deadRow = (fileName, name = fileName) => ({
  fileName, name, status: "dead", total: 3, okCount: 0, speedMs: null, error: "无响应",
});

test("备用缓存区分启动读取与本轮保存，批量停用按失败原因汇总并保留重试选项", async t => {
  const files = Array.from({ length: 141 }, (_, i) => `fixture-${i}.js`);
  const cachedProbe = {
    sources: [deadRow(files[0])], deadFiles: [files[0]], probedAt: 10, cacheSaved: true, cacheFallback: true,
  };
  const page = await start(t, { version: "1.2.0", sources: files, cachedProbe });
  await page.getByRole("button", { name: "音源", exact: true }).click();
  const foot = page.locator(".probe-foot");
  await foot.getByText(/从备用位置读取上次体检结果/).waitFor();
  await startProbe(page);
  await page.evaluate(files => window.finishProbe({
    sources: files.map(name => ({ name, fileName: name, status: "dead", total: 3, okCount: 0 })),
    deadFiles: files, probedAt: Date.now(), cacheSaved: true, cacheFallback: true,
  }), files);
  await foot.getByText(/本轮结果已保存到备用位置/).waitFor();
  assert.doesNotMatch(await foot.innerText(), /未能保存|上次体检/);
  await page.evaluate(files => {
    window.nextSourceResult = {
      disabled: [], alreadyDisabled: [],
      failed: files.map((name, index) => ({ name, reason: index === 140 ? "请重新体检" : "请关闭占用文件的程序" })),
    };
  }, files);
  await page.getByRole("button", { name: /一键停用全部失效音源/ }).click();
  const summary = await page.locator(".source-notice[role=alert]").innerText();
  assert.match(summary, /已停用 0.*失败 141.*fixture-0.js.*等 140 个文件.*请关闭占用文件的程序/);
  assert.match(summary, /fixture-140.js：请重新体检/);
  assert.doesNotMatch(summary, /fixture-4\.js/);
  assert.equal(await page.locator(".probe-pick input:checked").count(), 141);
});

test("勾选停用只提交所选，部分失败保留勾选，成功与已停用分别计数", async t => {
  const files = ["a.js", "b.js", "c.js", "d.js"];
  const page = await start(t, { version: "1.2.0", sources: files });
  await finishProbe(page, files.map(name => deadRow(name)), files);
  await page.getByLabel("d.js", { exact: true }).uncheck();
  await page.evaluate(() => { window.holdSourceState = true; });
  const picked = page.getByRole("button", { name: "停用勾选的音源" });
  await picked.click();
  assert.equal(await picked.isDisabled(), true);
  assert.deepEqual(await page.evaluate(() => window.sourceActions), [
    { cmd: "disable_sources", names: files.slice(0, 3) },
  ]);
  await page.evaluate(() => {
    window.holdSourceState = false;
    window.finishSourceState({ disabled: ["a.js"], alreadyDisabled: ["b.js"], failed: [{ name: "c.js", reason: "文件已变更" }] });
  });
  const notice = page.locator(".source-notice[role=alert]");
  assert.match(await notice.innerText(), /已停用 1.*此前已停用 1.*失败 1.*c.js.*文件已变更/);
  assert.doesNotMatch(await notice.innerText(), /删除/);
  assert.deepEqual(await page.locator(".source-name").allTextContents(), files);
  assert.deepEqual(await page.locator(".probe-name").allTextContents(), ["c.js", "d.js"]);
  assert.equal(await page.locator(".probe-pick input:checked").count(), 1);
  assert.equal(await page.getByLabel("c.js", { exact: true }).isChecked(), true);
  const disabled = page.locator(".source-item").filter({ hasText: "a.js" });
  await disabled.getByText("已停用", { exact: true }).waitFor();
  await disabled.getByRole("button", { name: "恢复", exact: true }).waitFor();
  await picked.click();
  await page.locator(".source-notice[role=status]").filter({ hasText: /已停用 1/ }).waitFor();
  assert.deepEqual(await page.evaluate(() => window.sourceActions.at(-1)), { cmd: "disable_sources", names: ["c.js"] });
  assert.equal(await page.locator(".probe-pick input:checked").count(), 0);
  assert.deepEqual(await page.evaluate(() => [window.savedOrder, window.removedFiles]), [undefined, []]);
});

test("一键停用忽略勾选，按文件去重并保护混合、跳过和同名音源", async t => {
  const sources = ["同名.js", "包.json", "混合.json", "b.js"];
  const page = await start(t, { version: "1.2.0", sources });
  await finishProbe(page, [
    deadRow("包.json", "同名.js"), deadRow("包.json", "第二条"), deadRow("b.js"),
    deadRow("混合.json", "同名.js"), { ...deadRow("混合.json", "冷却"), status: "skipped", total: 0 },
    { ...deadRow("同名.js"), status: "ok", okCount: 3, speedMs: 4 },
  ], ["包.json", "b.js"]);
  await page.getByRole("button", { name: "取消勾选" }).click();
  assert.equal(await page.getByRole("button", { name: "停用勾选的音源" }).isDisabled(), true);
  const actions = page.locator(".probe-actions");
  assert.doesNotMatch(await actions.innerText(), /删除|检查权限/);
  await actions.getByRole("button", { name: /一键停用全部失效音源/ }).click();
  await page.locator(".source-notice").filter({ hasText: /已停用 2/ }).waitFor();
  assert.deepEqual(await page.evaluate(() => window.sourceActions), [{ cmd: "disable_sources", names: ["包.json", "b.js"] }]);
  assert.deepEqual(await page.locator(".source-name").allTextContents(), sources);
  assert.deepEqual(await page.locator(".probe-name").allTextContents(), ["同名.js", "冷却", "同名.js"]);
  assert.equal(await page.locator(".probe-pick").count(), 0);
});

test("全部停用仍保留文件、顺序和恢复入口，刷新后可逐个或全部恢复", async t => {
  const files = ["third.js", "first.js", "second.js"];
  const cachedProbe = { sources: files.map(name => deadRow(name)), deadFiles: files, probedAt: 10 };
  const page = await start(t, { version: "1.2.0", sources: files, cachedProbe });
  await page.getByRole("button", { name: "音源", exact: true }).click();
  await page.getByRole("button", { name: /一键停用全部失效音源/ }).click();
  const banner = page.getByText("全部音源已停用，文件未删除，可逐个或一键恢复", { exact: true });
  await banner.waitFor();
  await page.getByRole("button", { name: "刷新", exact: true }).click();
  await banner.waitFor();
  const probe = page.getByRole("button", { name: "音源体检" });
  assert.equal(await probe.isDisabled(), true);
  assert.equal(await page.getByText(/尚未导入音源/).count(), 0);
  assert.equal(await page.locator(".probe-list, .probe-pick").count(), 0);
  assert.equal(await page.locator(".source-item").getByText("已停用", { exact: true }).count(), files.length);
  assert.deepEqual(await page.locator(".source-name").allTextContents(), files);
  await page.locator(".source-item").nth(1).getByRole("button", { name: "恢复", exact: true }).click();
  await page.locator(".source-notice").filter({ hasText: /已恢复 1/ }).waitFor();
  assert.equal(await probe.isEnabled(), true);
  assert.equal(await banner.count(), 0);
  assert.equal(await page.locator(".probe-pick").count(), 0);
  await page.getByRole("button", { name: "恢复全部" }).click();
  await page.locator(".source-notice").filter({ hasText: /已恢复 2/ }).waitFor();
  assert.deepEqual(await page.evaluate(() => window.sourceActions.slice(1)), [
    { cmd: "restore_sources", names: ["first.js"] }, { cmd: "restore_sources", names: ["third.js", "second.js"] },
  ]);
  assert.equal(await page.getByRole("button", { name: /恢复/ }).count(), 0);
  assert.deepEqual(await page.locator(".source-name").allTextContents(), files);
  assert.deepEqual(await page.evaluate(() => [window.savedOrder, window.removedFiles]), [undefined, []]);
});

test("启动时过滤停用项，恢复部分失败可重试，已启用不计入恢复数", async t => {
  const files = ["x.js", "y.js", "z.js"];
  const cachedProbe = { sources: files.map(name => deadRow(name)), deadFiles: files, probedAt: 10 };
  const page = await start(t, { version: "1.2.0", sources: files, disabledSources: files, cachedProbe });
  await page.getByRole("button", { name: "音源", exact: true }).click();
  const restore = page.getByRole("button", { name: "恢复全部" });
  await restore.waitFor();
  assert.equal(await page.locator(".probe-pick, .probe-name").count(), 0);
  await page.evaluate(() => {
    window.nextSourceResult = { restored: ["x.js"], alreadyEnabled: ["y.js"], failed: [{ name: "z.js", reason: "名单只读" }] };
  });
  await restore.click();
  assert.match(await page.locator(".source-notice[role=alert]").innerText(), /已恢复 1.*已启用 1.*失败 1.*z.js.*名单只读/);
  assert.equal(await page.locator(".probe-pick, .probe-name").count(), 0);
  assert.equal(await page.locator(".source-item").getByRole("button", { name: "恢复", exact: true }).count(), 1);
  await restore.click();
  await restore.waitFor({ state: "hidden" });
  assert.deepEqual(await page.evaluate(() => window.sourceActions.at(-1).names), ["z.js"]);
});

test("名单保存失败保留勾选与原文件，拒绝请求后可重试", async t => {
  const files = ["retry.js", "other.js"];
  const page = await start(t, { version: "1.2.0", sources: files });
  await finishProbe(page, files.map(name => deadRow(name)), files);
  await page.getByRole("button", { name: "取消勾选" }).click();
  await page.evaluate(() => { window.stateWriteError = "保存停用名单失败：拒绝访问"; });
  await page.getByRole("button", { name: /一键停用全部失效音源/ }).click();
  await page.getByRole("alert").filter({ hasText: /保存停用名单失败.*拒绝访问/ }).waitFor();
  assert.equal(await page.locator(".probe-pick input:checked").count(), 2);
  assert.deepEqual(await page.locator(".source-name").allTextContents(), files);
  await page.evaluate(() => { window.stateWriteError = null; });
  await page.getByRole("button", { name: "停用勾选的音源" }).click();
  await page.locator(".source-notice").filter({ hasText: /已停用 2/ }).waitFor();
});

test("名单读取失败时显示错误及原文件，不把未知状态当启用，刷新可恢复", async t => {
  const page = await start(t, { version: "1.2.0", sources: ["a.js"], disabledSources: ["a.js"], stateReadError: "名单损坏" });
  await page.getByRole("button", { name: "音源", exact: true }).click();
  const error = page.getByRole("alert").filter({ hasText: /读取停用名单失败.*名单损坏/ });
  await error.waitFor();
  assert.equal(await page.locator(".source-name").innerText(), "a.js");
  assert.equal(await page.getByRole("button", { name: "音源体检" }).isDisabled(), true);
  await page.evaluate(() => { window.stateReadError = null; });
  await page.getByRole("button", { name: "刷新", exact: true }).click();
  await page.getByRole("button", { name: "恢复全部" }).waitFor();
  assert.equal(await error.count(), 0);
});

test("读取体检缓存失败显示原因，手动单删先确认，取消或拒绝删除时保留文件", async t => {
  const page = await start(t, { version: "1.2.0", sources: ["a.js", "b.js"], disabledSources: ["a.js"], cacheError: "停用名单不可读" });
  await page.getByRole("button", { name: "音源", exact: true }).click();
  await page.getByRole("alert").filter({ hasText: /读取体检缓存失败.*停用名单不可读/ }).waitFor();
  const remove = page.locator(".source-item").first().getByRole("button", { name: "删除", exact: true });
  await remove.click();
  assert.match(await page.evaluate(() => window.deletePrompt), /a.js/);
  assert.deepEqual(await page.evaluate(() => window.removedFiles), []);
  await page.evaluate(() => { window.deleteChoice = "删除"; window.removeError = "文件被占用"; });
  await remove.click();
  await page.getByRole("alert").filter({ hasText: /删除失败.*文件被占用/ }).waitFor();
  assert.equal(await page.locator(".source-name").count(), 2);
  await page.evaluate(() => { window.removeError = null; });
  await remove.click();
  await page.locator(".source-notice").filter({ hasText: /已删除 1/ }).waitFor();
  assert.deepEqual(await page.locator(".source-name").allTextContents(), ["b.js"]);
  assert.deepEqual(await page.evaluate(() => [window.removedFiles, window.sourceActions]), [["a.js", "a.js"], []]);
});

test("按速度排序写入文件优先级，同速保持原序且保留未测文件，可切回稳定优先", async t => {
  const sources = ["失效.js", "未测.js", "慢.js", "z.js", "包.json", "空.js", "跳过.js", "a.js"];
  const page = await start(t, { version: "1.2.0", sources });
  const alive = (fileName, speedMs, status = "ok") => ({
    ...deadRow(fileName), status, speedMs, okCount: status === "ok" ? 3 : 1, error: "",
  });
  await finishProbe(page, [
    alive("不存在.js", 0), { ...alive("包.json", 2, "flaky"), name: "慢.js" },
    alive("a.js", 5), alive("z.js", 5), alive("慢.js", 40),
    { ...alive("包.json", 90), name: "同包稳定项" }, alive("空.js", null),
    { ...deadRow("跳过.js"), status: "skipped", total: 0 }, deadRow("失效.js"),
  ], ["失效.js"]);
  const speed = page.getByRole("button", { name: "按速度排序" });
  await speed.click();
  await page.getByRole("status").filter({ hasText: /^已按速度排序。优先级已保存。$/ }).waitFor();
  const bySpeed = ["包.json", "z.js", "a.js", "慢.js", "未测.js", "空.js", "跳过.js", "失效.js"];
  assert.deepEqual(await page.evaluate(() => window.savedOrder), bySpeed);
  assert.deepEqual(await page.locator(".source-name").allTextContents(), bySpeed);
  await page.getByRole("button", { name: "按体检结果排序" }).click();
  const stable = ["z.js", "a.js", "慢.js", "包.json", "空.js", "未测.js", "跳过.js", "失效.js"];
  assert.deepEqual(await page.evaluate(() => window.savedOrder), stable);
  await page.evaluate(() => { window.orderError = "文件只读"; });
  await speed.click();
  await page.getByRole("alert").filter({ hasText: /保存排序失败.*文件只读/ }).waitFor();
  assert.deepEqual(await page.locator(".source-name").allTextContents(), stable);
});

test("排序保存不显示存储位置，刷新和重启保持顺序，拖拽失败回滚", async t => {
  const page = await start(t, { version: "1.2.0", sources: ["a.js", "b.js"] });
  await finishProbe(page, [
    { ...deadRow("b.js"), status: "ok", speedMs: 5, okCount: 3 }, deadRow("a.js"),
  ], ["a.js"]);
  await page.getByRole("button", { name: "按速度排序" }).click();
  const notice = page.locator(".source-notice");
  await notice.filter({ hasText: /^已按速度排序。优先级已保存。$/ }).waitFor();
  assert.equal(await notice.getAttribute("role"), "status");
  await page.getByRole("button", { name: "刷新", exact: true }).click();
  const items = page.locator(".source-item");
  const names = page.locator(".source-name");
  assert.deepEqual(await names.allTextContents(), ["b.js", "a.js"]);
  const hint = page.locator(".hint").filter({ hasText: "保存后，下次启动仍生效。" });
  await hint.waitFor();
  await page.addInitScript(order => { window.savedOrder = order; }, await page.evaluate(() => window.savedOrder));
  await page.reload();
  await page.getByRole("button", { name: "音源", exact: true }).click();
  await hint.waitFor();
  assert.deepEqual(await names.allTextContents(), ["b.js", "a.js"]);
  await page.evaluate(() => { window.orderError = "两个目录均不可写"; });
  await items.last().scrollIntoViewIfNeeded();
  await items.first().dragTo(items.last());
  await page.getByRole("alert").filter({ hasText: /保存排序失败.*均不可写/ }).waitFor();
  assert.deepEqual(await names.allTextContents(), ["b.js", "a.js"]);
  await page.evaluate(() => { window.orderError = null; });
  await items.last().scrollIntoViewIfNeeded();
  await items.first().dragTo(items.last());
  await page.getByRole("status").filter({ hasText: /已移至第.*位。优先级已保存。$/ }).waitFor();
  assert.deepEqual(await names.allTextContents(), ["a.js", "b.js"]);
  assert.equal(await hint.count(), 1);
  assert.doesNotMatch(await notice.innerText(), /备用位置|音源目录|写入失败/);
});

test("速度和稳定排序只重排启用槽位，恢复后完整顺序不变", async t => {
  const sources = ["慢.js", "停用.js", "快.js", "未测.js"];
  const page = await start(t, { version: "1.2.0", sources, disabledSources: ["停用.js"] });
  await finishProbe(page, [
    { ...deadRow("快.js"), status: "flaky", okCount: 1, speedMs: 2 },
    { ...deadRow("慢.js"), status: "ok", okCount: 3, speedMs: 20 }, deadRow("停用.js"),
  ], ["停用.js"]);
  assert.equal(await page.locator(".probe-pick").count(), 0);
  assert.equal(await page.locator(".probe-name").count(), 2);
  await page.getByRole("button", { name: "按速度排序" }).click();
  assert.deepEqual(await page.evaluate(() => window.savedOrder), ["快.js", "停用.js", "慢.js", "未测.js"]);
  await page.getByRole("button", { name: "按体检结果排序" }).click();
  assert.deepEqual(await page.evaluate(() => window.savedOrder), sources);
  await page.getByRole("button", { name: "恢复全部" }).click();
  await page.locator(".source-notice").filter({ hasText: /已恢复 1/ }).waitFor();
  assert.deepEqual(await page.locator(".source-name").allTextContents(), sources);
  assert.equal(await page.locator(".probe-pick").count(), 0);
});

test("按速度排序允许零毫秒，未获得可用耗时不能覆盖原优先级", async t => {
  const page = await start(t, { version: "1.2.0", sources: ["慢.js", "快.js"] });
  const run = speedMs => finishProbe(page, [
    { ...deadRow("快.js"), status: "flaky", okCount: 1, speedMs },
    { ...deadRow("慢.js"), status: "ok", okCount: 3, speedMs: null },
  ]);
  const speed = page.getByRole("button", { name: "按速度排序" });
  await run(null);
  assert.equal(await speed.isDisabled(), true);
  await run(0);
  await speed.click();
  assert.deepEqual(await page.evaluate(() => window.savedOrder), ["快.js", "慢.js"]);
});

test("体检报告按整批最大耗时绘图，冷却源不能被勾选为失活或提升优先级", async t => {
  const sources = Array.from({ length: 60 }, (_, i) => i + ".js");
  const page = await start(t, { version: "1.2.0", sources: ["未测.js", "冷却.js", ...sources] });
  await startProbe(page);
  await page.evaluate(() => {
    window.speedReads = 0;
    const sources = Array.from({ length: 60 }, (_, i) => ({
      name: i + ".js", fileName: i + ".js", status: "ok", okCount: 3, total: 3, error: "",
      get speedMs() { window.speedReads++; return i + 1; },
    }));
    sources.push({ name: "冷却.js", fileName: "冷却.js", status: "skipped", okCount: 0, total: 0, error: "冷却中", speedMs: null });
    window.finishProbe({ sources, probedAt: Date.now() });
    window.emitLog({ payload: { kind: "done", data: "任务已结束" } });
  });
  await page.locator(".probe-list").waitFor();
  assert.equal(await page.locator(".probe-panel .logbox").count(), 0);
  assert.equal(await page.locator(".probe-bar-fill").nth(29).evaluate(el => el.style.width), "50%");
  assert.ok(await page.evaluate(() => window.speedReads < 60 * 15));
  assert.equal(await page.locator(".probe-badge").last().textContent(), "跳过");
  assert.match(await page.locator(".probe-summary").innerText(), /跳过 1/);
  assert.equal(await page.locator(".probe-pick").count(), 0);
  await page.getByRole("button", { name: "按体检结果排序" }).click();
  assert.deepEqual(await page.evaluate(() => window.savedOrder), [...sources, "未测.js", "冷却.js"]);
});

test("日志满 800 条后追加只替换首尾，保留其余节点", async (t) => {
  const page = await start(t, { version: "1.2.0", pickedDb: "B.db" });
  await page.getByText("自动探测歌单", { exact: true }).waitFor();
  await page.evaluate(() => {
    for (let i = 0; i < 800; i++) window.emitLog({ payload: { kind: "info", data: "行" + i } });
  });
  await page.getByText("行799", { exact: true }).waitFor();
  await page.evaluate(() => {
    window.secondLine = document.querySelectorAll(".log-line")[1];
    window.emitLog({ payload: { kind: "info", data: "行800" } });
  });
  await page.getByText("行800", { exact: true }).waitFor();
  assert.equal(await page.locator(".log-line").count(), 800);
  assert.equal(await page.evaluate(() => document.querySelector(".log-line") === window.secondLine), true);
});

test("预览版本与本地同版时不弹窗", async (t) => {
  const page = await start(t, { version: "1.2.0", result: { ...release, preview: true } });
  await page.getByRole("button", { name: "关于", exact: true }).click();
  await page.getByRole("status").filter({ hasText: /已是最新/ }).waitFor();
  assert.equal(await page.getByRole("dialog").count(), 0);
});

test("新版下载显示实时进度，转入后台后关于页继续更新，保存成功才提示完成", async (t) => {
  const page = await start(t, nextUpdate);
  const dialog = page.getByRole("dialog");
  await dialog.getByText("下载完成后，请退出下载器并手动替换原文件。").waitFor();
  assert.doesNotMatch(await dialog.innerText(), /预览|测试|模拟发布|成功生效/);
  await dialog.getByRole("button", { name: "下载更新" }).click();
  assert.doesNotMatch(await dialog.innerText(), /手动替换原文件/);
  const bar = page.getByRole("progressbar", { name: "更新包下载进度" });
  await bar.waitFor();
  assert.equal(await bar.getAttribute("value"), "0");
  assert.ok(await dialog.getByRole("button", { name: "下载中…" }).isDisabled());
  await page.evaluate(() => window.transfer.report(2 * 1024 ** 2));
  await dialog.getByText("2.0 MB / 8.0 MB · 25%").waitFor();
  assert.equal(await bar.getAttribute("value"), "25");
  await dialog.getByRole("button", { name: "后台下载" }).click();
  await page.getByRole("button", { name: "关于", exact: true }).click();
  const check = page.getByRole("button", { name: "检查更新" });
  assert.ok(await check.isDisabled());
  await page.evaluate(() => window.transfer.report(6 * 1024 ** 2));
  await page.getByText("6.0 MB / 8.0 MB · 75%").waitFor();
  assert.equal(await bar.getAttribute("value"), "75");
  await page.evaluate(() => window.transfer.report(8 * 1024 ** 2));
  await page.getByText("正在校验并保存…").waitFor();
  assert.equal(await page.getByText(/已保存到/).count(), 0);
  await page.evaluate(() => window.transfer.finish());
  await page.getByRole("status").filter({ hasText: /已保存到 next.exe/ }).waitFor();
  assert.equal(await bar.count(), 0);
  assert.ok(await check.isEnabled());
});

test("弹窗可取消更新、从零重试，超时后仍可再次下载", async (t) => {
  const page = await start(t, nextUpdate);
  const dialog = page.getByRole("dialog");
  const download = dialog.getByRole("button", { name: "下载更新", exact: true });
  await download.click();
  const first = await page.evaluate(() => {
    window.transfer.report(1024 ** 2);
    return window.transfer.id;
  });
  await dialog.getByRole("button", { name: "取消下载" }).click();
  await dialog.getByRole("status").filter({ hasText: /^已取消更新包下载$/ }).waitFor();
  assert.equal(await dialog.getByRole("progressbar").count(), 0);
  await download.click();
  assert.notEqual(await page.evaluate(() => window.transfer.id), first);
  assert.equal(await dialog.getByRole("progressbar").getAttribute("value"), "0");
  await page.evaluate(() => window.transfer.finish("下载超时，请重试"));
  await dialog.getByText(/下载超时/).waitFor();
  await download.click();
  await page.evaluate(() => window.transfer.finish());
  await dialog.getByText(/已保存到 next.exe/).waitFor();
});

test("关于页可取消后台更新并重新检查", async (t) => {
  const page = await start(t, nextUpdate);
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("button", { name: "下载更新" }).click();
  await dialog.getByRole("button", { name: "后台下载" }).click();
  await page.getByRole("button", { name: "关于", exact: true }).click();
  await page.getByRole("button", { name: "取消下载" }).click();
  await page.getByRole("status").filter({ hasText: /^已取消更新包下载$/ }).waitFor();
  assert.equal(await page.getByRole("progressbar").count(), 0);
  await page.getByRole("button", { name: "检查更新" }).click();
  await dialog.getByRole("button", { name: "下载更新" }).waitFor();
});

test("取消请求失败时可再试，保存先完成时不误报取消", async (t) => {
  const page = await start(t, nextUpdate);
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("button", { name: "下载更新" }).click();
  await page.evaluate(() => { window.cancelError = "连接中断"; });
  const cancel = dialog.getByRole("button", { name: "取消下载" });
  await cancel.click();
  await dialog.getByRole("alert").filter({ hasText: /连接中断/ }).waitFor();
  await page.evaluate(() => { window.cancelError = ""; window.holdCancel = true; });
  await cancel.click();
  assert.ok(await dialog.getByRole("button", { name: "正在取消…" }).isDisabled());
  await page.evaluate(() => window.transfer.finish());
  await dialog.getByText(/已保存到 next.exe/).waitFor();
  await page.evaluate(() => window.replyCancel(false));
  assert.equal(await dialog.getByRole("progressbar").count(), 0);
  assert.doesNotMatch(await dialog.innerText(), /已取消/);
});

test("缺少总大小时显示已下载量，失败后重试不沿用旧进度", async (t) => {
  const page = await start(t, { ...nextUpdate, result: { ...nextUpdate.result, assetSize: 0 } });
  const dialog = page.getByRole("dialog");
  const download = dialog.getByRole("button", { name: "下载更新" });
  await download.click();
  const bar = dialog.getByRole("progressbar");
  await bar.waitFor();
  await page.evaluate(() => window.transfer.report(3 * 1024 ** 2));
  await dialog.getByText("3.0 MB").waitFor();
  assert.equal(await bar.getAttribute("value"), null);
  assert.doesNotMatch(await dialog.innerText(), /%|NaN|Infinity/);
  await page.evaluate(() => window.transfer.finish("连接中断"));
  await dialog.getByRole("status").filter({ hasText: /连接中断/ }).waitFor();
  assert.equal(await bar.count(), 0);
  await download.click();
  await dialog.getByText("0.0 MB").waitFor();
  await page.evaluate(() => window.transfer.report(1024 ** 2));
  await dialog.getByText("1.0 MB").waitFor();
  await page.evaluate(() => window.transfer.finish());
  await dialog.getByRole("status").filter({ hasText: /下载完成/ }).waitFor();
  assert.equal(await bar.count(), 0);
});

test("1.1.2 启动自动弹出 1.2.0，稍后关闭，手动检查可重新打开", async (t) => {
  const page = await start(t);
  const dialog = page.getByRole("dialog", { name: /1\.2\.0/ });
  await dialog.waitFor();
  assert.match(await dialog.innerText(), /1\.1\.2/);
  assert.ok(await dialog.getByRole("button", { name: "下载更新" }).isEnabled());
  await dialog.getByRole("button", { name: "稍后" }).click();
  await page.getByRole("button", { name: "关于", exact: true }).click();
  await page.getByRole("button", { name: "检查更新" }).click();
  await dialog.waitFor();
  await page.keyboard.press("Escape");
  await dialog.waitFor({ state: "hidden" });
});

test("版本接口失败仍可用后端版本提示，有新版但无附件时可看详情", async (t) => {
  const page = await start(t, {
    version: null, fallback: "1.1.2",
    result: { ...release, downloadUrl: "", assetName: "", assetSize: 0 },
  });
  const dialog = page.getByRole("dialog", { name: /1\.2\.0/ });
  await dialog.waitFor();
  assert.match(await dialog.innerText(), /1\.1\.2/);
  assert.ok(await dialog.getByRole("button", { name: "下载更新" }).isDisabled());
  assert.doesNotMatch(await dialog.innerText(), /手动替换原文件/);
  assert.ok(await dialog.getByRole("button", { name: "查看详情" }).isEnabled());
});

test("启动检查异常后可手动重试，忽略版本前缀并补齐两段版本", async (t) => {
  const page = await start(t, { version: "v1.1", result: null, retry: release });
  await page.getByRole("button", { name: "关于", exact: true }).click();
  await page.getByRole("status").filter({ hasText: /检查超时/ }).waitFor();
  await page.getByRole("button", { name: "检查更新" }).click();
  await page.getByRole("dialog", { name: /1\.2\.0/ }).waitFor();
});

test("下载失败时在弹窗中显示原因并允许重试", async (t) => {
  const page = await start(t, { savePath: "update.exe", downloadError: "保存失败" });
  const dialog = page.getByRole("dialog");
  const download = dialog.getByRole("button", { name: "下载更新" });
  await download.click();
  await dialog.getByRole("status").filter({ hasText: /保存失败/ }).waitFor();
  assert.ok(await download.isEnabled());
});

test("版本接口返回占位符时用后端版本比较，下载完成后显示替换提示", async (t) => {
  const page = await start(t, { version: "…", fallback: "1.1.2", savePath: "update.exe" });
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("button", { name: "下载更新" }).click();
  await dialog.getByRole("status").filter({ hasText: /替换/ }).waitFor();
  assert.match(await dialog.innerText(), /update\.exe/);
});

for (const [scenario, options, message] of [
  ["相同版本", { version: "1.2.0" }, /已是最新/],
  ["本地版本较高", { version: "1.10.0" }, /已是最新/],
  ["版本未知", { version: "…", fallback: null }, /无法获取当前版本/],
  ["远端版本无效", { result: { ...release, latest: "unknown" } }, /无法识别/],
  ["远端版本只含有效数字前缀", { result: { ...release, latest: "2.0oops" } }, /无法识别/],
  ["更新服务不可用", { result: { ok: false, error: "网络超时" } }, /网络超时/],
]) {
  test(scenario + "时不弹窗，关于页可查看检查结果", async (t) => {
    const page = await start(t, options);
    await page.getByRole("button", { name: "关于", exact: true }).click();
    await page.getByRole("status").filter({ hasText: message }).waitFor();
    assert.equal(await page.getByRole("dialog").count(), 0);
  });
}

async function openTracks(t, tracks) {
  const page = await start(t, { version: "1.2.2", pickedDb: "test.db" });
  await page.evaluate(tracks => {
    window.localSongs = tracks ?? [
      { id: "1", name: "Alpha", singer: "雨", source: "wy", album: "月光", meta: { songId: 11 } },
      { id: "1", name: "Beta", singer: "风", source: "tx", meta: { songId: 22 } },
      { id: "1", name: "Alpha", singer: "雨", source: "wy", meta: { songId: 33 } },
    ];
  }, tracks);
  await page.locator(".playlist-card").click();
  await page.locator(".song-name").first().waitFor();
  return page;
}

test("歌单多选按原行区分重复 ID，支持全选、清空与重新展开", async t => {
  const page = await openTracks(t);
  const checks = page.locator(".track-check input");
  const selected = page.getByRole("button", { name: /下载所选/ });
  assert.equal(await checks.count(), 3);
  assert.ok(await selected.isDisabled());
  await checks.last().check();
  const all = page.getByRole("checkbox", { name: "全选", exact: true });
  assert.ok(await all.evaluate(el => el.indeterminate));
  await all.check();
  assert.equal(await page.locator(".track-check input:checked").count(), 3);
  await page.locator(".track-actions").getByRole("button", { name: "清空选择" }).click();
  assert.ok(await selected.isDisabled());
  await checks.first().check();
  await page.getByRole("button", { name: "收起", exact: true }).click();
  await page.locator(".playlist-card").click();
  await checks.last().check();
  await checks.nth(1).check();
  await selected.click();
  assert.deepEqual(await page.evaluate(() => window.submitted.map(s => s.meta.songId)), [22, 33]);
  assert.ok(await selected.isDisabled());
});

test("同步歌单多选保留曲目元数据，切换歌单清除选择", async t => {
  const page = await start(t, { version: "1.2.2" });
  const code = await openSync(page);
  await code.fill("fixture");
  await code.press("Enter");
  await page.locator(".playlist-card").last().click();
  const check = page.locator(".track-check input").last();
  await check.check();
  await page.locator(".playlist-card").first().click();
  await page.locator(".playlist-card").last().click();
  assert.ok(!await check.isChecked());
  await check.check();
  await page.getByRole("button", { name: /下载所选/ }).click();
  assert.deepEqual(await page.evaluate(() => window.submitted.map(s => s.songmid)), ["mid"]);
});

test("歌单内搜索支持组合关键词与专辑，跨结果保留勾选并只全选当前结果", async t => {
  const page = await openTracks(t);
  const search = page.getByRole("searchbox", { name: "歌单内搜索" });
  await search.fill("  ＡlPhA   月光  ");
  assert.deepEqual(await page.locator(".song-name").allTextContents(), ["Alpha"]);
  await page.locator(".track-check input").check();
  await search.fill("Beta 风");
  await page.getByText("含未显示的 1 首").waitFor();
  await page.getByRole("checkbox", { name: "全选搜索结果" }).check();
  await search.fill("未命中");
  assert.equal(await page.locator(".song-name").count(), 0);
  await page.getByText(/没有匹配的歌曲/).waitFor();
  await search.press("Escape");
  assert.equal(await page.locator(".track-check input:checked").count(), 2);
  await page.getByRole("button", { name: /下载所选/ }).click();
  assert.deepEqual(await page.evaluate(() => window.submitted.map(s => s.meta.songId)), [11, 22]);
});

test("歌单内搜索不改变整单范围，清空后恢复原序", async t => {
  const page = await openTracks(t);
  const search = page.getByRole("searchbox", { name: "歌单内搜索" });
  await search.fill("雨");
  assert.equal(await page.locator(".song-name").count(), 2);
  await page.getByRole("button", { name: "清空搜索" }).click();
  assert.deepEqual(await page.locator(".song-name").allTextContents(), ["Alpha", "Beta", "Alpha"]);
  await search.fill("beta");
  await page.getByRole("button", { name: "下载整张歌单" }).click();
  assert.equal(await page.evaluate(() => window.submitted.length), 3);
});

test("排序筛选按歌名、歌手、平台切换升降序，重名曲目的编号和勾选不变", async t => {
  const page = await openTracks(t, [
    { id: "1", name: "曲10", singer: "雨", source: "tx" },
    { id: "1", name: "曲2", singer: "云", source: "kg" },
    { id: "1", name: "曲10", singer: "风", source: "wy" },
    { id: "1", name: "曲1", singer: "风", source: "kg" },
  ]);
  const indices = () => page.locator(".track-check span").allTextContents();
  const third = page.getByRole("checkbox", { name: "选择第 3 首 曲10" });
  await third.check();
  for (const [field, ascending, descending] of [
    ["歌名", ["4", "2", "1", "3"], ["1", "3", "2", "4"]],
    ["歌手", ["3", "4", "1", "2"], ["2", "1", "3", "4"]],
    ["平台", ["2", "4", "3", "1"], ["1", "3", "2", "4"]],
  ]) {
    const sort = page.getByRole("button", { name: new RegExp("按" + field + "排序") });
    await sort.click();
    assert.deepEqual(await indices(), ascending);
    await sort.click();
    assert.deepEqual(await indices(), descending);
    assert.ok(await third.isChecked());
  }
  await page.getByRole("button", { name: "恢复原序" }).click();
  assert.deepEqual(await indices(), ["1", "2", "3", "4"]);
  assert.deepEqual(await page.locator(".is-picked .track-check span").allTextContents(), ["3"]);
});

test("排序筛选独立匹配歌名和歌手，与专辑搜索和平台取交集，清空筛选保留搜索", async t => {
  const page = await openTracks(t, [
    { id: "1", name: "Alpha", singer: "雨", source: "wy", album: "合成" },
    { id: "2", name: "Alpha", singer: "风", source: "wy", album: "合成" },
    { id: "3", name: "Alpha", singer: "雨", source: "tx", album: "合成" },
    { id: "4", name: "雨", singer: "Alpha", source: "wy", album: "合成" },
    { id: "5", name: "Alpha", singer: "雨", source: "wy", album: "其他" },
  ]);
  const indices = () => page.locator(".track-check span").allTextContents();
  await page.getByRole("searchbox", { name: "歌单内搜索" }).fill("合成");
  await page.getByLabel("按歌名筛选").fill("  ＡlＰ  ");
  assert.deepEqual(await indices(), ["1", "2", "3"]);
  await page.getByLabel("按歌手筛选").fill("雨");
  assert.deepEqual(await indices(), ["1", "3"]);
  await page.getByLabel("按平台筛选").selectOption({ label: "网易云" });
  assert.deepEqual(await indices(), ["1"]);
  await page.getByLabel("按歌手筛选").fill("不存在");
  await page.getByText(/没有匹配的歌曲/).waitFor();
  assert.ok(await page.getByRole("checkbox", { name: /全选/ }).isDisabled());
  await page.getByRole("button", { name: "清空筛选" }).click();
  assert.deepEqual(await indices(), ["1", "2", "3", "4"]);
  await page.getByRole("button", { name: "清空搜索" }).click();
  assert.equal(await page.locator(".song-row").count(), 5);
});

test("排序筛选后全选只作用于可见曲目，跨结果保留勾选并按原行下载", async t => {
  const page = await openTracks(t);
  await page.locator(".track-check input").first().check();
  await page.getByRole("button", { name: /按歌手排序/ }).click();
  await page.getByLabel("按平台筛选").selectOption({ label: "QQ音乐" });
  await page.getByText("含未显示的 1 首").waitFor();
  await page.getByRole("checkbox", { name: "全选筛选结果" }).check();
  await page.getByRole("button", { name: "清空筛选" }).click();
  assert.deepEqual(await page.locator(".track-check span").allTextContents(), ["2", "1", "3"]);
  assert.deepEqual(await page.locator(".is-picked .track-check span").allTextContents(), ["2", "1"]);
  await page.getByRole("button", { name: /下载所选/ }).click();
  assert.deepEqual(await page.evaluate(() => window.submitted.map(s => s.meta.songId)), [11, 22]);
});

test("排序筛选在最小窗口遇到长平台名时不挤掉操作按钮，恢复原序保留筛选", async t => {
  const platform = "模拟平台".repeat(30);
  const page = await openTracks(t, [
    { id: "1", name: "合成2", singer: "测试", source: platform },
    { id: "2", name: "合成1", singer: "测试", source: platform },
    { id: "3", name: "合成3", singer: "测试", source: "wy" },
  ]);
  await page.getByRole("searchbox", { name: "歌单内搜索" }).fill("测试");
  await page.getByLabel("按平台筛选").selectOption({ label: platform });
  await page.getByRole("button", { name: /按歌名排序/ }).click();
  await page.getByRole("checkbox", { name: "全选筛选结果" }).check();
  assert.deepEqual(await page.locator(".track-check span").allTextContents(), ["2", "1"]);
  const overflow = await page.locator(".song-panel, .track-search, .track-actions, .track-filters, .track-table, .song-row")
    .evaluateAll(nodes => nodes.filter(n => n.scrollWidth > n.clientWidth + 1).map(n => n.className));
  assert.deepEqual(overflow, []);
  await page.getByRole("button", { name: "恢复原序" }).click();
  assert.deepEqual(await page.locator(".track-check span").allTextContents(), ["1", "2"]);
  assert.equal(await page.locator(".track-check input:checked").count(), 2);
});

test("排序筛选不改变整单的下载范围和顺序，缺失歌手、未知平台仍可展示和筛选", async t => {
  const page = await openTracks(t, [
    { id: "2", name: "B", singer: "乙", source: "kw" },
    { id: "1", name: "A", singer: "", source: "" },
  ]);
  await page.getByRole("button", { name: /按歌名排序/ }).click();
  assert.deepEqual(await page.locator(".song-name").allTextContents(), ["A", "B"]);
  await page.getByLabel("按平台筛选").selectOption({ label: "未知" });
  assert.deepEqual(await page.locator(".song-name").allTextContents(), ["A"]);
  await page.getByRole("button", { name: "下载整张歌单" }).click();
  assert.deepEqual(await page.evaluate(() => window.submitted.map(s => s.id)), ["2", "1"]);
});

test("排序筛选在同步歌单中保留单曲原始标识，重新展开会重置条件", async t => {
  const page = await start(t, { version: "1.2.2" });
  const code = await openSync(page);
  await code.fill("fixture");
  await code.press("Enter");
  const card = page.locator(".playlist-card").last();
  await card.click();
  await page.getByRole("button", { name: /按歌名排序/ }).click();
  const platform = page.getByLabel("按平台筛选");
  await platform.selectOption({ label: "QQ音乐" });
  assert.deepEqual(await page.locator(".track-check span").allTextContents(), ["2"]);
  await page.getByRole("button", { name: "收起", exact: true }).click();
  await card.click();
  assert.deepEqual(await page.locator(".track-check span").allTextContents(), ["1", "2"]);
  await page.getByRole("button", { name: /按歌名排序/ }).click();
  await page.getByLabel("按歌名筛选").fill("第二");
  await page.getByTitle("下载这首").click();
  assert.deepEqual(await page.evaluate(() => window.submitted.map(s => [s.id, s.songmid])), [["tx_mid", "mid"]]);
});
