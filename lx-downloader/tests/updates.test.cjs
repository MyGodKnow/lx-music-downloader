const test = require('node:test');
const assert = require('node:assert/strict');
const { spawnSync } = require('node:child_process');
const path = require('node:path');

// 在独立进程中运行真实更新检查入口，所有请求只读取本地夹具。
function fixture() {
  const https = require('node:https');
  const { EventEmitter } = require('node:events');
  const { Readable } = require('node:stream');
  const { head, tag, asset, html } = JSON.parse(process.argv[1]);
  https.request = (url, options, callback) => {
    const req = new EventEmitter();
    req.setTimeout = () => req;
    req.end = () => {
      let body = '';
      let statusCode = 200;
      const headers = {};
      if (url.hostname === 'api.github.com') {
        const release = head ? 'tags/' + head : 'latest';
        if (!url.pathname.endsWith('/releases/' + release)) process.exit(2);
        if (!tag) statusCode = 403;
        else body = JSON.stringify({
          tag_name: tag, assets: [{
            name: 'Demo.exe', size: 59042304,
            browser_download_url: 'https://github.com/demo/test/releases/download/' + asset + '/Demo.exe',
          }],
        });
      } else if (url.pathname.endsWith('/latest')) {
        statusCode = 302;
        if (head) headers.location = '/demo/test/releases/tag/' + head;
      } else if (url.pathname.endsWith('/expanded_assets/' + head)) body = html || '';
      else process.exit(3);
      callback(Object.assign(Readable.from([Buffer.from(body)]), { statusCode, headers }));
    };
    return req;
  };
  https.get = () => process.exit(4);
  process.argv.push('--update-only');
  require('./lx_url_server.js');
}

function check(options = {}) {
  const params = { head: 'v1.2.0', tag: 'v1.2.0', asset: 'v1.2.0', ...options };
  const child = spawnSync(process.execPath, ['-e', '(' + fixture.toString() + ')()', JSON.stringify(params)], {
    cwd: path.resolve(__dirname, '..'), encoding: 'utf8', timeout: 5000,
    input: JSON.stringify({ id: 1, cmd: 'checkUpdate', repo: 'demo/test' }) + '\n',
  });
  assert.equal(child.status, 0, child.stderr);
  const info = child.stdout.trim().split(/\r?\n/).map(line => JSON.parse(line)).find(row => row.id === 1);
  assert.ok(info);
  assert.equal(info.ok, true);
  assert.equal(info.latest, '1.2.0');
  assert.equal(info.pageUrl, 'https://github.com/demo/test/releases/tag/v1.2.0');
  return info;
}

test('标签明确时按标签查询，重定向缺失时以 API 标签为准', () => {
  for (const info of [check(), check({ head: '' })]) {
    assert.equal(info.assetSize, 59042304);
    assert.match(info.downloadUrl, /\/v1\.2\.0\/Demo\.exe$/);
  }
});

test('发布信息或附件属于其他标签时只展示详情', () => {
  assert.equal(check({ tag: 'v1.1.2', asset: 'v1.1.2' }).downloadUrl, '');
  assert.equal(check({ asset: 'v1.1.2' }).downloadUrl, '');
});

test('HTML 兜底按标签选附件且不把舍入的 MB 数当作精确值', () => {
  const html = '<a href="/demo/test/releases/download/v1.1.2/Old.exe"></a>' +
    '<a href="/demo/test/releases/download/v1.2.0/Demo.exe"></a><span>56.3 MB</span>';
  const info = check({ tag: '', html });
  assert.equal(info.assetName, 'Demo.exe');
  assert.equal(info.assetSize, 0);
  assert.equal(check({ tag: '', html: html.split('</a>')[0] }).downloadUrl, '');
});
