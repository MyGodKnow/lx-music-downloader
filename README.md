# 落雪音乐下载器 (lx-music-downloader)

> 从落雪音乐（lx-music-desktop）读取本地歌单或同步歌单，支持多音源批量无损下载的 Windows 音乐下载工具（Tauri 图形界面 + Python 引擎）。

[![release](https://img.shields.io/github/v/release/MyGodKnow/lx-music-downloader?label=最新版本&color=2ea44f)](https://github.com/MyGodKnow/lx-music-downloader/releases/latest)
[![downloads](https://img.shields.io/github/downloads/MyGodKnow/lx-music-downloader/total?label=下载量&color=0078d6)](https://github.com/MyGodKnow/lx-music-downloader/releases)
[![stars](https://img.shields.io/github/stars/MyGodKnow/lx-music-downloader?label=Stars&color=e3b341)](https://github.com/MyGodKnow/lx-music-downloader/stargazers)
[![platform](https://img.shields.io/badge/平台-Windows%2010%2F11-0078d6)](#系统要求)
[![license](https://img.shields.io/badge/许可证-GPL--3.0-blue)](LICENSE)

**落雪音乐歌单批量下载器** · 桌面 GUI · 多音源自动取链 · 无损音质 · 免安装单文件 EXE

支持从 [落雪音乐（lx-music-desktop）](https://github.com/lyswhut/lx-music-desktop) 读取歌单，
通过用户自备音源批量下载网易云 / 酷我 / QQ音乐 / 酷狗 / 咪咕的歌曲。

---

## ⚠️ 法律与版权声明（请先阅读）

本项目是一个**音乐下载工具**，本身不包含任何音乐内容，但会借助第三方「音源脚本」从各大音乐平台获取播放链接并下载音频文件。公开托管本仓库存在如下风险，请自行评估后再使用/传播：

- **版权风险**：下载受版权保护的音乐（尤其是用于再分发或商业用途）在绝大多数法域均属侵权。个人学习、自用测试尚在灰色地带，但公开传播、打包分享将显著提高被追责风险。
- **音源由用户自备**：本仓库**不捆绑、不分发**任何第三方音源脚本。音源由使用者在「音源」页自行导入（`%APPDATA%\lx-downloader-sources\`），因此本仓库不涉及对第三方音源脚本的再分发。但导入的音源若用于绕过平台访问控制，相关责任由使用者自行承担。
- **技术措施规避**：部分音源脚本绕过平台访问控制，可能触及《著作权法》关于技术措施的规定或平台 ToS。
- 本项目仅用于**个人学习与研究**。请勿将下载内容用于商业用途或传播；建议试听后删除并支持正版。

> 若介意上述风险，请将仓库保持 **private** 使用。

## 功能特性

- **一键下载**：自动探测本机落雪音乐数据库，列出歌单（默认列表、我的收藏、自定义）
- **搜索单曲**：按「歌手 歌名」搜索全网，勾选后可批量下载，也可单曲直接下载
- **歌单展开**：点歌单卡片即可查看全部歌曲，支持逐首下载或整张下载
- **多平台支持**：酷我(kw)、网易云(wy)、腾讯(tx)、酷狗(kg)、咪咕(mg)
- **音质可选**：Hi-Res / 无损 / 320k / 192k / 128k，按请求档位验收；默认目标 FLAC，降级底线默认 320k
- **一键导入落雪音源**：直接读取落雪音乐 App 里已添加的音源（`user_api.json`），自动解码入库
- **自定义音源**：也可在「音源」页手动导入音源脚本，保存在 `%APPDATA%\lx-downloader-sources\`
- **四重校验**：时长 / 版本词 / 歌手标签 / 音质（按文件内容探测，非扩展名）
- **失败重试**：全部失败歌曲二次重试，仍失败写入 `failed.txt`，可重跑补下
- **免安装 EXE**：内置 Python 引擎 + Node.js，双击即用

## 快速开始

### 方式一：图形界面（推荐）

**直接下载 EXE**：从 [GitHub Releases](https://github.com/MyGodKnow/lx-music-downloader/releases) 下载最新 `lx-music-downloader-*.exe`，双击即用（首次运行自动释放内置引擎，免装 Python / Node）。

> **⚠️ 关于「Windows 已保护你的电脑」提示**
>
> 本程序**未购买代码签名证书**，所以首次运行时 Windows SmartScreen 会拦截并提示
> 「无法识别的应用」。这不是病毒警告，只是「微软没见过这个文件」。
>
> 处理方法：点提示里的 **「更多信息」→「仍要运行」** 即可正常使用。
>
> ### 校验下载完整性（建议）
>
> 每个 Release 的说明里都附有该版本的 **SHA-256**。下载后可以自己核对，
> 确认文件在传输过程中没有被篡改或替换：
>
> ```powershell
> Get-FileHash .\落雪音乐下载器.exe -Algorithm SHA256
> ```
>
> 输出里的 `Hash` 一栏应与 Release 说明中的值**完全一致**。不一致就不要运行。
>
> 如果不想运行来历不明的程序，也可以直接[从源码构建](BUILD.md)——完整步骤都在里面。

**源码运行**（开发者）：

```bash
cd lx-tauri
npm install
npm run tauri dev        # 开发模式运行
```

下载前，请在「音源」页**导入你自己的音源脚本**（.js / .json / user_api.json）。在「我的歌单」中可以选择两种来源。

**本地歌单**　点击「刷新歌单」自动探测落雪数据库，也可以手动选择 `.lxmc` / `.json` 歌单文件。

**同步歌单**　无需本地数据库。请先在落雪音乐桌面版或独立同步服务上开启同步。

1. 在「我的歌单」选择「同步歌单」，填写同步端提供的地址，点击「同步」。
2. 在弹窗中输入连接码，点击「确认同步」。如果连接码有误，可在弹窗内重新输入。
3. 点击歌单卡片展开曲目，选择「下载这首」或「下载整张歌单」。要调整音质和保存目录，可在「下载歌曲」页选择目标歌单后开始下载。

配对时，同步端会登记这台设备。下载器只读取歌单，不上传本地列表，也不保存连接码。同步端的本地音频文件会自动跳过。

### 方式二：命令行引擎

```bash
cd lx-downloader
python lx_music_downloader.py --list                  # 列出歌单
python lx_music_downloader.py --playlist love --quality flac --dir D:/Music --workers 4
```

命令行同样默认从 `%APPDATA%\lx-downloader-sources\` 加载音源；未导入音源时会提示「请先导入音源」。完整参数与说明见 [lx-downloader/README.md](lx-downloader/README.md)。

## 系统要求

| 项目 | 要求 |
| --- | --- |
| 操作系统 | Windows 10 1803+ / Windows 11（64 位） |
| 磁盘空间 | 约 200 MB（程序 54 MB + 临时解压） |
| 网络 | 需要能访问音乐平台与 GitHub（检查更新） |
| 其他 | 无需安装 Python / Node.js，引擎已内置 |

> 更新包下载依赖系统自带 `curl.exe`（Windows 10 1803 起内置）。
> 若系统缺失，仍可手动到 [Releases](https://github.com/MyGodKnow/lx-music-downloader/releases) 下载。

## 音源管理（用户自备）

- 本仓库**不捆绑任何第三方音源**。请在 GUI「音源」页导入你自己的音源脚本（.js / .json / user_api.json），导入后保存在 `%APPDATA%\lx-downloader-sources\`，可随时增删，不随程序更新丢失
- **一键从落雪音乐导入**：「音源」页会探测 `%APPDATA%\lx-music-desktop\LxDatas\user_api.json`，把你在落雪 App 里已添加的音源（`gz_` 压缩格式）逐个解码成独立 `.js` 存入本程序音源目录；探测不到时可用「手动选择文件」
- 也可直接把音源文件放进该目录
- 引擎默认从该目录加载全部音源；未导入任何音源时，下载会提示「请先导入音源」并中止

## 作者与反馈

| 项目     | 信息                                                         |
| -------- | ------------------------------------------------------------ |
| 作者     | 我鬼知道（MyGodKnow）                                        |
| QQ       | 1973490065                                                   |
| 邮箱     | [114514woguizhidaoya@gmail.com](mailto:114514woguizhidaoya@gmail.com) |
| 问题反馈 | [GitHub Issues](https://github.com/MyGodKnow/lx-music-downloader/issues) |

遇到问题欢迎通过**邮箱**或 **GitHub Issues** 反馈。提交时请附上：操作步骤、日志区的报错内容、所用音源名称。

## 关键词

`落雪音乐下载器` · `落雪音乐歌单下载` · `lx-music 下载` · `lx-music-desktop 歌单导出` ·
`音乐歌单批量下载` · `无损音乐下载工具` · `FLAC 批量下载` · `网易云歌单下载` ·
`酷我音乐下载` · `QQ音乐歌单下载` · `酷狗音乐下载` · `多音源音乐下载` ·
`Windows 音乐下载软件` · `免安装音乐下载器` · `Tauri 桌面应用` · `Python 音乐下载脚本`

## 作者的话

这是我第一个Vibe Coding的项目，其中用过GPT5.6 Luna、Sol、DeepSeek-V4-Flash-0731、GLM-5.3-Flash、Deepseek-V4.1-Flash-1017、1214、GPT6.3 Astra（如数家珍ww），以后还会更多，也算是从中学到了点东西吧，虽然无限接近于0就对了

这个软件100%都是AI写的，这个README也是，我现在手动来写下作者的话栏目，DS太坏了居然帮我写了气死我了。当然我也不会拒绝vibe coding的PR，欢迎大家提PR、Issue，我还没收到过呢（）

1.2.0版本以前的下载速度都超慢的，现在用6.3 Astra大人修复了，现在的速度还能够接受，也算是完工了吧，以后可能不太会继续更新了喵

最后希望大家多多star，期待这个项目能够早日达到100stars（）

## 免责声明

本项目仅供个人学习与研究使用。使用者应尊重音乐版权，下载内容请勿用于商业用途或传播，并建议及时删除测试内容、支持正版。因使用本项目产生的任何法律问题由使用者自行承担。
