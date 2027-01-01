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
  await page.addInitScript(({ version, fallback, result, retry, savePath, downloadError }) => {
    let id = 0;
    let checks = 0;
    window.__TAURI_INTERNALS__ = {
      transformCallback: () => ++id,
      invoke: async (cmd, args) => {
        switch (cmd) {
          case "plugin:event|listen": return args.handler;
          case "plugin:app|version":
            if (version === null) throw new Error("version unavailable");
            return version;
          case "app_version": return fallback;
          case "check_update":
            if (checks++ && retry) return retry;
            if (result === null) throw new Error("检查超时");
            return result;
          case "plugin:dialog|save": return savePath ?? null;
          case "download_update":
            if (downloadError) throw new Error(downloadError);
            return args.path;
          case "engine_status": return { ok: true };
          case "engine_progress": return { active: false };
          case "list_playlists":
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
