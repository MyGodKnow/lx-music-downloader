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
  await page.addInitScript(({ version, fallback, result, retry, savePath, downloadError, holdDownload, pickedDb, holdAuto, holdSongs, holdStart, holdSync, missingDb }) => {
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
            (window.songJobs ??= []).push(args);
            window.taskBusy = true;
            return "started";
          case "list_songs":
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
          case "get_source_order": return [];
          case "count_failed": return 0;
          case "read_settings": return {};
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
    await page.waitForFunction(n => window.songJobs?.length === n, n);
  }
  assert.deepEqual(await page.evaluate(() => window.songJobs.map(j => j.songs.map(s => [s.id, s.songmid]))),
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
