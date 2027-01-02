# -*- coding: utf-8 -*-
"""落雪下载引擎单元测试。

运行：cd lx-downloader && python -m unittest discover -s tests -v
覆盖纯逻辑部分（不联网、不依赖音源脚本）：
  - 音质档位与降级序列
  - 文件名归一化 / 模糊匹配
  - 时长解析与校验
  - 版本词拦截、歌手标签匹配
  - 配置自愈（乱码路径）
  - 音频格式魔数探测
"""
import contextlib
import io
import os
import sys
import json
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import lx_music_downloader as eng  # noqa: E402

# MPEG1 Layer3 帧头第三个字节的码率索引（高 4 位）
_BITRATE_IDX = {320: 0xE0, 192: 0xA0, 160: 0x80, 128: 0x90, 64: 0x50}


def make_mp3_bytes(seconds=4, bitrate_kbps=320):
    """返回一段合法的 MP3 字节流（同 make_mp3，但用于喂给 mock 的网络响应）。"""
    sample_rate = 44100
    frame_len = int(144 * bitrate_kbps * 1000 / sample_rate)
    n_frames = max(1, int(seconds * sample_rate / 1152))
    header = bytes([0xFF, 0xFB, _BITRATE_IDX[bitrate_kbps], 0x00])
    frame = header + b'\x00' * max(0, frame_len - len(header))
    return frame * n_frames


def make_mp3(path, seconds=4, bitrate_kbps=320):
    """写一个带有效帧头序列的 MP3，让 mutagen 能解析出时长与码率。

    帧头 0xFF 0xFB <br_idx> 0x00 = MPEG1 Layer3 / <br>kbps / 44100Hz，
    帧长 144*bitrate/采样率，逐帧重复即可被 mutagen 正确识别。
    """
    sample_rate = 44100
    frame_len = int(144 * bitrate_kbps * 1000 / sample_rate)
    n_frames = max(1, int(seconds * sample_rate / 1152))
    header = bytes([0xFF, 0xFB, _BITRATE_IDX[bitrate_kbps], 0x00])
    with open(path, 'wb') as f:
        for _ in range(n_frames):
            f.write(header + b'\x00' * max(0, frame_len - len(header)))


class QualityTierTest(unittest.TestCase):
    """音质档位：请求什么档位就按什么门槛验收，且绝不因“更好”而拒收。"""

    def test_min_bitrate_mapping(self):
        self.assertEqual(eng.quality_min_bitrate('128k'), 128000)
        self.assertEqual(eng.quality_min_bitrate('192k'), 192000)
        self.assertEqual(eng.quality_min_bitrate('320k'), 320000)
        self.assertIsNone(eng.quality_min_bitrate('flac'))
        self.assertIsNone(eng.quality_min_bitrate('flac24bit'))

    def test_unknown_quality_defaults_to_320k(self):
        # 拼写错误不能把门槛放低
        self.assertEqual(eng.quality_min_bitrate('hires'), 320000)
        self.assertEqual(eng.quality_min_bitrate(''), 320000)
        self.assertEqual(eng.quality_min_bitrate(None), 320000)

    def test_lower_quality_options_from_lossless(self):
        self.assertEqual(
            eng.lower_quality_options('flac', '192k'),
            ['flac', '320k', '192k'],
        )

    def test_lower_quality_options_default_floor_is_128k(self):
        # 默认底线 128k（1.1.1 之后从 320k 调整）：目标是「能听就行」，
        # 320k 起降级经常直接失败收场。显式传 min_quality 仍可收紧到 320k。
        self.assertEqual(
            eng.lower_quality_options('flac'),
            ['flac', '320k', '192k', '128k'],
        )

    def test_lower_quality_options_128k(self):
        self.assertEqual(eng.lower_quality_options('128k', '128k'), ['128k'])
        self.assertEqual(eng.lower_quality_options('192k', '128k'), ['192k', '128k'])

    def test_lower_quality_options_hi_res(self):
        self.assertEqual(
            eng.lower_quality_options('flac24bit', '320k'),
            ['flac24bit', 'flac', '320k'],
        )

    def test_lower_quality_options_unknown_quality(self):
        self.assertEqual(eng.lower_quality_options('weird'), ['weird'])


class NameMatchTest(unittest.TestCase):
    def test_norm_song_key_strips_brackets_and_punct(self):
        self.assertEqual(eng.norm_song_key('Hello, World! (Live)'), 'helloworld')
        # 全角括号连同内容一并剥离（版本后缀场景依赖此行为）
        self.assertEqual(eng.norm_song_key('モニタリング（高阶）'), 'モニタリング')

    def test_norm_song_key_keeps_japanese(self):
        # 回归：早期版本用 [^\w\u4e00-\u9fa5] 过滤，会把日文假名整段删掉
        self.assertEqual(eng.norm_song_key('モニタリング'), 'モニタリング')

    def test_norm_song_key_match_exact(self):
        self.assertTrue(eng.norm_song_key_match('晴天', '晴天'))

    def test_norm_song_key_match_version_suffix(self):
        self.assertTrue(eng.norm_song_key_match('萌妹进行曲', '萌妹进行曲（高阶萌妹成长指南）'))

    def test_norm_song_key_match_rejects_different(self):
        self.assertFalse(eng.norm_song_key_match('晴天', '七里香'))
        self.assertFalse(eng.norm_song_key_match('Cherry Pop', 'GHOST'))

    def test_norm_song_key_match_empty_is_permissive(self):
        # 空值不做判断（避免误杀无标题的候选）
        self.assertTrue(eng.norm_song_key_match('', '晴天'))


class DurationTest(unittest.TestCase):
    def test_interval_to_seconds(self):
        self.assertAlmostEqual(eng.interval_to_seconds('03:45'), 225.0)
        self.assertAlmostEqual(eng.interval_to_seconds('02:56.5'), 176.5)
        self.assertAlmostEqual(eng.interval_to_seconds('01:02:03'), 3723.0)
        self.assertIsNone(eng.interval_to_seconds(''))
        self.assertIsNone(eng.interval_to_seconds(None))
        self.assertIsNone(eng.interval_to_seconds('abc'))

    def test_verify_duration_no_expectation(self):
        self.assertTrue(eng.verify_duration('nonexistent.mp3', None))

    def test_verify_duration_unparsable_expected(self):
        # 预期值无法解析时放行，不误杀
        self.assertTrue(eng.verify_duration('nonexistent.mp3', 'xx:yy'))


class FilenameTest(unittest.TestCase):
    def test_sanitize_strips_control_chars(self):
        """控制字符必须清掉：Windows 上会报 [Errno 22] Invalid argument。

        真实工单：某首歌音源元数据里带控制字符，落盘时报 errno 22，
        日志看着像音源问题，实际是文件名非法。
        """
        dirty = 'a\x00b\x01c\x1fd\x7fe'
        out = eng.sanitize_filename(dirty)
        self.assertFalse(any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in out),
                         f'不应残留控制字符: {out!r}')
        self.assertEqual(out, 'abcde')
        # 正常名字不受影响
        self.assertEqual(eng.sanitize_filename('晴天'), '晴天')
        self.assertEqual(eng.sanitize_filename('Mr.Chu'), 'Mr.Chu')

    def test_sanitize_strips_illegal_chars(self):
        self.assertEqual(eng.sanitize_filename('a/b:c*d?e"f<g>h|i'), 'a_b_c_d_e_f_g_h_i')

    def test_sanitize_strips_newlines(self):
        self.assertEqual(eng.sanitize_filename('line1\nline2'), 'line1_line2')

    def test_sanitize_keeps_chinese(self):
        self.assertEqual(eng.sanitize_filename('周杰伦 - 晴天'), '周杰伦 - 晴天')

    def test_sanitize_empty_falls_back(self):
        self.assertEqual(eng.sanitize_filename('   '), 'untitled')
        self.assertEqual(eng.sanitize_filename(''), 'untitled')

    def test_path_with_ext_keeps_dots_in_name(self):
        # 歌名本身含点时不能被当成扩展名切掉
        base = Path('D:/Music/Mr.Chu')
        self.assertEqual(eng._path_with_ext(base, '.flac').name, 'Mr.Chu.flac')

    # ===== 路径穿越防护（歌名/歌手来自不可信音源脚本）=====

    def test_sanitize_never_yields_dot_dot(self):
        for raw in ('..', '.', '...', '  ..  ', ' . . '):
            got = eng.sanitize_filename(raw)
            self.assertNotIn(got, ('.', '..'), f'{raw!r} 派生出目录语义 {got!r}')
            self.assertTrue(got)

    def test_sanitize_collapses_dot_runs(self):
        # 连续点折叠成一个，避免 "..." 被某些系统当成 ".." 处理
        self.assertNotIn('..', eng.sanitize_filename('a..b'))

    def test_sanitize_truncates_long_names(self):
        self.assertLessEqual(len(eng.sanitize_filename('x' * 500)), 120)

    def test_safe_join_rejects_escape(self):
        with tempfile.TemporaryDirectory() as td:
            for bad in ('../../evil.mp3', '..\\..\\evil.mp3', 'sub/../../evil.mp3'):
                with self.assertRaises(RuntimeError):
                    eng.safe_join(td, bad)

    def test_safe_join_accepts_normal(self):
        with tempfile.TemporaryDirectory() as td:
            p = eng.safe_join(td, '周杰伦 - 晴天.mp3')
            self.assertTrue(str(p).startswith(str(Path(td).resolve())))


class SandboxEnvTest(unittest.TestCase):
    """传给 Node 音源进程的环境变量必须是最小集合。

    音源脚本可通过 vm 逃逸读到 process.env，若继承全部变量，
    用户的 API key / 许可证路径会直接暴露给第三方脚本。
    """

    def test_keeps_runtime_essentials(self):
        env = eng.build_sandbox_env()
        upper = {k.upper() for k in env}
        for need in ('SYSTEMROOT', 'APPDATA', 'PATH'):
            self.assertIn(need, upper, f'{need} 必须保留，否则 Node 无法正常启动')

    def test_drops_secrets(self):
        # 构造一个含敏感变量的环境，确认不会被带过去
        fake = {
            'APPDATA': r'C:\Users\x\AppData\Roaming',
            'SYSTEMROOT': r'C:\Windows',
            'PATH': r'C:\Windows\System32',
            'MY_API_TOKEN': 'sk-secret',
            'GITHUB_TOKEN': 'ghp_secret',
            'AWS_SECRET_ACCESS_KEY': 'secret',
            'SOME_LICENSE': r'C:\ProgramData\x\a.lic',
        }
        with mock.patch.dict(os.environ, fake, clear=True):
            env = eng.build_sandbox_env()
        upper = {k.upper() for k in env}
        self.assertIn('APPDATA', upper)
        self.assertNotIn('MY_API_TOKEN', upper)
        self.assertNotIn('GITHUB_TOKEN', upper)
        self.assertNotIn('AWS_SECRET_ACCESS_KEY', upper)
        self.assertNotIn('SOME_LICENSE', upper)

    def test_case_insensitive_matching(self):
        # Windows 环境变量名不区分大小写：小写 systemroot 也应被保留。
        # （早期按大小写敏感比较，导致 SYSTEMROOT 被过滤，Node 直接起不来。）
        #
        # 注意：Windows 上 os.environ 本身会把键名归一化成大写，
        # 所以这里用大小写无关的方式断言，不依赖键的字面形式。
        fake = {'systemroot': r'C:\Windows', 'appdata': r'C:\Users\x\AppData\Roaming'}
        with mock.patch.dict(os.environ, fake, clear=True):
            env = eng.build_sandbox_env()
        upper = {k.upper(): v for k, v in env.items()}
        self.assertEqual(len(env), 2, f'小写形式的系统变量也应保留，实际 {env}')
        self.assertEqual(upper['SYSTEMROOT'], r'C:\Windows')

    def test_result_is_plain_dict(self):
        # 返回必须是普通 dict（subprocess 的 env 参数要求），且值都是 str
        env = eng.build_sandbox_env()
        self.assertIsInstance(env, dict)
        for k, v in env.items():
            self.assertIsInstance(k, str)
            self.assertIsInstance(v, str)


class UrlSafetyTest(unittest.TestCase):
    """候选 URL 来自第三方音源脚本，必须限制协议与目标主机。"""

    def test_accepts_public_http(self):
        self.assertTrue(eng.is_safe_http_url('https://music.163.com/a.mp3'))
        self.assertTrue(eng.is_safe_http_url('http://kw-bj.kuwo.cn/x.flac'))

    def test_rejects_non_http_schemes(self):
        # file:// 会让 urlopen 直接读本地文件，等同于给音源脚本任意读文件能力
        for bad in ('file:///C:/Windows/win.ini', 'ftp://a.com/x',
                    'javascript:alert(1)', 'data:audio/mp3;base64,AAA'):
            self.assertFalse(eng.is_safe_http_url(bad), bad)

    def test_rejects_loopback_and_private(self):
        for bad in ('http://127.0.0.1:8080/x', 'http://localhost/x',
                    'http://[::1]/x', 'http://10.0.0.5/x',
                    'http://192.168.1.1/x', 'http://172.16.0.1/x',
                    'http://169.254.1.1/x', 'http://evil.local/x'):
            self.assertFalse(eng.is_safe_http_url(bad), bad)

    def test_rejects_malformed(self):
        for bad in ('', None, 'https://'):
            self.assertFalse(eng.is_safe_http_url(bad), bad)

    def test_download_file_rejects_file_scheme(self):
        # 纵深防御：即使调用方漏检，download_file 自己也要拒绝
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(RuntimeError):
                eng.download_file('file:///C:/Windows/win.ini',
                                  Path(td) / 'x.mp3', retries=0)


class AudioMagicTest(unittest.TestCase):
    def _write(self, data):
        fd, path = tempfile.mkstemp(suffix='.bin')
        os.close(fd)
        with open(path, 'wb') as f:
            f.write(data)
        self.addCleanup(lambda: os.path.exists(path) and os.unlink(path))
        return path

    def test_detect_flac(self):
        self.assertEqual(eng.detect_audio_ext(self._write(b'fLaC' + b'\x00' * 60)), '.flac')

    def test_detect_ogg(self):
        self.assertEqual(eng.detect_audio_ext(self._write(b'OggS' + b'\x00' * 60)), '.ogg')

    def test_detect_wav(self):
        self.assertEqual(eng.detect_audio_ext(self._write(b'RIFF' + b'\x00' * 4 + b'WAVE')), '.wav')

    def test_detect_m4a(self):
        self.assertEqual(eng.detect_audio_ext(self._write(b'\x00\x00\x00\x20ftypM4A ')), '.m4a')

    def test_detect_mp3_id3(self):
        self.assertEqual(eng.detect_audio_ext(self._write(b'ID3\x04\x00\x00' + b'\x00' * 58)), '.mp3')

    def test_detect_mp3_frame_sync(self):
        self.assertEqual(eng.detect_audio_ext(self._write(b'\xff\xfb' + b'\x00' * 62)), '.mp3')

    def test_detect_unknown_falls_back_to_mp3(self):
        self.assertEqual(eng.detect_audio_ext(self._write(b'\x00' * 64)), '.mp3')


class ConfigSelfHealTest(unittest.TestCase):
    """历史脏配置（乱码路径 / 失效临时目录）应被自愈，而不是凭空建出乱码目录。"""

    def test_mojibake_detected(self):
        self.assertTrue(eng._looks_mojibake(r'C:\Users\x\WorkBuddy\钀介洩闊充箰涓嬭浇\lx-downloader'))
        self.assertFalse(eng._looks_mojibake(r'C:\Users\x\WorkBuddy\落雪音乐下载\lx-downloader'))
        self.assertFalse(eng._looks_mojibake(''))
        self.assertFalse(eng._looks_mojibake(None))

    def test_unusable_dir_rejected(self):
        self.assertFalse(eng._dir_is_usable(''))
        self.assertFalse(eng._dir_is_usable(None))
        self.assertFalse(eng._dir_is_usable(r'C:\Users\x\钀介洩闊充箰涓嬭浇\dl'))

    def test_mojibake_dir_is_rejected_even_if_creatable(self):
        """回归：早期实现先 mkdir 再判乱码，乱码目录被成功创建后就被误判为“可用”。

        现在乱码检测必须先于任何文件系统操作，且不得因为“目录能被创建”而放行。
        """
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / '钀介洩闊充箰涓嬭浇' / 'downloads'
            self.assertFalse(eng._dir_is_usable(str(bad)))
            # 判定过程本身不能顺手把乱码目录建出来
            self.assertFalse(bad.exists(), '可用性检查不应创建乱码目录')

    def test_missing_dir_under_existing_parent_is_usable(self):
        # 首次下载允许自动创建（父目录存在）
        with tempfile.TemporaryDirectory() as td:
            self.assertTrue(eng._dir_is_usable(str(Path(td) / 'new-downloads')))

    def test_missing_nested_dir_is_created(self):
        with tempfile.TemporaryDirectory() as td:
            nested = Path(td) / 'a' / 'b' / 'c'
            self.assertTrue(eng._dir_is_usable(str(nested)))
            self.assertTrue(nested.is_dir())

    def test_missing_drive_is_rejected(self):
        self.assertFalse(eng._dir_is_usable(r'Q:\definitely-not-a-drive\dl'))

    def test_usable_dir_accepted(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertTrue(eng._dir_is_usable(td))

    def test_load_config_heals_mojibake_dir(self):
        original = eng.CONFIG_PATH
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / 'cfg.json'
            cfg.write_text(
                '{"dir": "C:\\\\Users\\\\x\\\\钀介洩闊充箰涓嬭浇\\\\dl", "quality": "flac"}',
                encoding='utf-8',
            )
            eng.CONFIG_PATH = cfg
            try:
                loaded = eng.load_config()
                self.assertEqual(loaded['dir'], eng.DOWNLOAD_DIR)
                self.assertEqual(loaded['quality'], 'flac')  # 其他字段保留

                # 自愈结果应写回配置文件。
                # 注意：不要断言路径里包含「落雪」——开发模式与 CI 上的
                # DOWNLOAD_DIR 是 `<repo>/lx-downloader/downloads`，并不含这两个字；
                # 真正该验证的是「写回的目录可用」且「不再是乱码路径」。
                written = json.loads(cfg.read_text(encoding='utf-8'))
                self.assertEqual(written['dir'], eng.DOWNLOAD_DIR)
                self.assertFalse(eng._looks_mojibake(written['dir']))
                self.assertTrue(eng._dir_is_usable(written['dir']))
            finally:
                eng.CONFIG_PATH = original


class StopFileTest(unittest.TestCase):
    """GUI 优雅停止：信号文件出现即置位停止事件。"""

    def test_pause_freezes_transfer_then_resumes_without_restarting(self):
        import threading

        class Stream(io.BytesIO):
            headers = {'Content-Length': '6144'}
            status = 200

            def read(self, size):
                block = super().read(3072)
                if self.tell() == 3072:
                    eng.DOWNLOAD_GATE.set_paused(True)
                return block

        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / 'part'
            stream = Stream(b'abcdef' * 1024)
            worker = threading.Thread(target=eng._download_sequential,
                                      args=('https://example.org/file', dest, 1, {}),
                                      kwargs={'response': stream})
            worker.start()
            try:
                self.assertTrue(eng.DOWNLOAD_GATE.paused.wait(2))
                worker.join(0.15)
                self.assertTrue(worker.is_alive())
                self.assertEqual(stream.tell(), 3072)
            finally:
                eng.DOWNLOAD_GATE.set_paused(False)
                worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertEqual(dest.read_bytes(), b'abcdef' * 1024)

    def test_pause_ack_resume_and_stop_while_paused(self):
        import threading

        def until(condition):
            for _ in range(200):
                if condition():
                    return
                time.sleep(0.01)
            self.fail('等待暂停信号超时')

        with tempfile.TemporaryDirectory() as td:
            stop, pause, ack = [Path(td) / name for name in ('stop.flag', 'pause.flag', 'paused.ack')]
            eng.DOWNLOAD_STOP_EVENT.clear()
            watcher = eng.watch_stop_file(stop, interval=0.01)
            try:
                pause.touch()
                until(ack.exists)
                self.assertTrue(eng.DOWNLOAD_GATE.paused.is_set())
                pause.unlink()
                until(lambda: not ack.exists() and not eng.DOWNLOAD_GATE.paused.is_set())
                pause.touch()
                until(ack.exists)
                worker = threading.Thread(target=eng.DOWNLOAD_GATE.wait)
                worker.start()
                stop.touch()
                worker.join(2)
                watcher.join(2)
                self.assertFalse(worker.is_alive())
                self.assertFalse(eng.DOWNLOAD_GATE.paused.is_set())
                self.assertFalse(ack.exists())
                self.assertTrue(eng.DOWNLOAD_STOP_EVENT.is_set())
            finally:
                eng.DOWNLOAD_STOP_EVENT.set()
                watcher.join(2)
                eng.DOWNLOAD_STOP_EVENT.clear()

    def test_watch_stop_file_sets_event(self):
        import threading
        import time

        eng.DOWNLOAD_STOP_EVENT.clear()
        with tempfile.TemporaryDirectory() as td:
            flag = Path(td) / 'stop.flag'
            eng.watch_stop_file(flag, interval=0.05)
            self.assertFalse(eng.DOWNLOAD_STOP_EVENT.is_set())
            flag.write_text('stop\n', encoding='utf-8')
            for _ in range(60):
                if eng.DOWNLOAD_STOP_EVENT.is_set():
                    break
                time.sleep(0.05)
            self.assertTrue(eng.DOWNLOAD_STOP_EVENT.is_set())
            # 信号文件被消费掉，避免下一次启动误判
            self.assertFalse(flag.exists())
        eng.DOWNLOAD_STOP_EVENT.clear()
        _ = threading  # 保持导入显式


class SongFileTest(unittest.TestCase):
    """GUI 单曲下载：--song-file 的解析。"""

    def _write(self, payload):
        import json
        fd, path = tempfile.mkstemp(suffix='.json')
        os.close(fd)
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(payload, f, ensure_ascii=False)
        self.addCleanup(lambda: os.path.exists(path) and os.unlink(path))
        return path

    def test_song_file_result_preserves_original_position_across_reordering_and_retry(self):
        p = self._write([{'name': '同名', 'id': 'a'}, {}, {'name': '同名', 'id': 'b'}])
        first, last = eng.load_song_file(p)
        for phase in ('primary', 'retry'):
            result = eng.TaskTrace('0-' + phase, last, 'flac', phase).snapshot('success')
            self.assertEqual(result['inputIndex'], 2)
        self.assertEqual(eng.TaskTrace('1-primary', first, 'flac').snapshot('fail')['inputIndex'], 0)
        self.assertNotIn('inputIndex', json.loads(first['meta']))

    def test_single_song_object(self):
        p = self._write({'name': '晴天', 'singer': '周杰伦', 'source': 'kw', 'id': '123'})
        songs = eng.load_song_file(p)
        self.assertEqual(len(songs), 1)
        self.assertEqual(songs[0]['name'], '晴天')
        self.assertEqual(songs[0]['singer'], '周杰伦')
        self.assertEqual(songs[0]['source'], 'kw')
        meta = json.loads(songs[0]['meta'])
        self.assertEqual(meta['id'], '123')
        self.assertEqual(meta['songId'], '123')

    def test_songs_array(self):
        p = self._write({'songs': [
            {'name': 'A', 'singer': 'X', 'source': 'wy', 'id': '1'},
            {'name': 'B', 'singer': 'Y', 'source': 'tx', 'id': '2'},
        ]})
        songs = eng.load_song_file(p)
        self.assertEqual([s['name'] for s in songs], ['A', 'B'])

    def test_bare_list(self):
        p = self._write([{'name': 'A', 'singer': 'X', 'source': 'kw', 'id': '1'}])
        self.assertEqual(len(eng.load_song_file(p)), 1)

    def test_skips_entries_without_name(self):
        p = self._write({'songs': [
            {'name': '', 'singer': 'X'},
            {'name': 'B', 'singer': 'Y', 'source': 'kw', 'id': '2'},
        ]})
        songs = eng.load_song_file(p)
        self.assertEqual(len(songs), 1)
        self.assertEqual(songs[0]['name'], 'B')

    def test_tx_gets_songmid(self):
        p = self._write({'name': 'A', 'singer': 'X', 'source': 'tx', 'id': 'abc'})
        meta = json.loads(eng.load_song_file(p)[0]['meta'])
        self.assertEqual(meta['songmid'], 'abc')

    def test_interval_preserved(self):
        p = self._write({'name': 'A', 'singer': 'X', 'source': 'kw', 'id': '1', 'interval': 269})
        self.assertEqual(eng.load_song_file(p)[0]['interval'], 269)

    def test_invalid_json_raises(self):
        fd, path = tempfile.mkstemp(suffix='.json')
        os.close(fd)
        with open(path, 'w', encoding='utf-8') as f:
            f.write('not json')
        self.addCleanup(lambda: os.path.exists(path) and os.unlink(path))
        with self.assertRaises(Exception):
            eng.load_song_file(path)


class ProbeStatusLogicTest(unittest.TestCase):
    """音源体检的状态判定逻辑。

    这段逻辑在 lx_url_server.js 里（JS），Python 测试无法直接调用，
    所以这里用等价实现做「规则回归」：确保规则本身没被改错。

    历史 bug：原判定用 `okCount === samples.length`，但 samples 只装成功样本，
    该条件恒为真，会把「3 个样本只成功 1 个」误判成 ok。
    """

    @staticmethod
    def judge(ok_count, total):
        """与 lx_url_server.js 中 probeSources 的判定保持一致。"""
        if ok_count > 0 and ok_count == total:
            return 'ok'
        if ok_count > 0:
            return 'flaky'
        return 'dead'

    def test_all_success_is_ok(self):
        self.assertEqual(self.judge(3, 3), 'ok')

    def test_partial_success_is_flaky(self):
        # 这是历史 bug 的核心场景：部分成功必须判 flaky，不能判 ok
        for ok_n, total in ((1, 3), (2, 3), (1, 2), (2, 5)):
            self.assertEqual(self.judge(ok_n, total), 'flaky', f'{ok_n}/{total} 应为 flaky')

    def test_none_success_is_dead(self):
        for total in (1, 2, 3):
            self.assertEqual(self.judge(0, total), 'dead', f'0/{total} 应为 dead')

    def test_never_ok_unless_all_passed(self):
        # 不变量：只有 100% 成功才是 ok
        for total in range(1, 6):
            for ok_n in range(total):
                self.assertNotEqual(self.judge(ok_n, total), 'ok',
                                    f'{ok_n}/{total} 不应判为 ok')


class SearchApiTest(unittest.TestCase):
    """搜索/列歌相关的纯逻辑（不联网）。"""

    def test_url_server_has_search_songs(self):
        self.assertTrue(hasattr(eng.UrlServer, 'search_songs'))

    def test_list_songs_flag_requires_playlist(self):
        # 仅确认参数存在，实际执行需要数据库
        import inspect
        src = inspect.getsource(eng.run)
        self.assertIn('--list-songs', src)
        self.assertIn('--search', src)
        self.assertIn('--song-file', src)

    def test_probe_and_update_flags_exist(self):
        """新增的 --probe-sources / --check-update 必须注册（GUI 依赖它们）。"""
        import inspect
        src = inspect.getsource(eng.run)
        self.assertIn('--probe-sources', src)
        self.assertIn('--check-update', src)

    def test_probe_samples_are_complete(self):
        """探测样本必须字段齐全，否则体检会把好音源误判为失活。"""
        self.assertGreaterEqual(len(eng._PROBE_SAMPLES), 2)
        for sample in eng._PROBE_SAMPLES:
            self.assertEqual(len(sample), 4, f'样本字段不完整: {sample}')
            src, name, singer, song_id = sample
            self.assertIn(src, ('kw', 'wy', 'tx', 'kg', 'mg'))
            self.assertTrue(name and singer and song_id)

    def test_probe_samples_cover_multiple_platforms(self):
        """样本要跨平台，否则「只支持某平台」的音源会被误判为失活。"""
        platforms = {s[0] for s in eng._PROBE_SAMPLES}
        self.assertGreaterEqual(len(platforms), 2, f'样本平台过于单一: {platforms}')


class StrictMatchTest(unittest.TestCase):
    """严格匹配：歌名必须完全相同，绝不把「出山」和「出山 (DJ版)」当同一首。"""

    def test_identical_names_match(self):
        self.assertTrue(eng.strict_song_key_match('晴天', '晴天'))
        self.assertTrue(eng.strict_song_key_match('出山', '出山'))

    def test_version_suffix_does_not_match(self):
        # 核心回归：真实库 773 首里有 35 组这样的同键冲突
        self.assertFalse(eng.strict_song_key_match('出山', '出山 (DJ版)'))
        self.assertFalse(
            eng.strict_song_key_match('高阶萌妹成长指南', '高阶萌妹成长指南 (消音伴奏)')
        )
        self.assertFalse(
            eng.strict_song_key_match('萌妹进行曲', '萌妹进行曲（高阶萌妹成长指南）')
        )

    def test_whitespace_and_case_normalized(self):
        self.assertTrue(eng.strict_song_key_match('  晴天  ', '晴天'))
        self.assertTrue(eng.strict_song_key_match('Hello  World', 'hello world'))
        self.assertTrue(eng.strict_song_key_match('ＳＵＮ', 'SUN'))  # 全角 → 半角

    def test_brackets_content_is_significant(self):
        self.assertFalse(eng.strict_song_key_match('歌 (Live)', '歌 (Remix)'))
        self.assertTrue(eng.strict_song_key_match('歌 (Live)', '歌 （Live）'))

    def test_empty_never_matches(self):
        self.assertFalse(eng.strict_song_key_match('', '晴天'))
        self.assertFalse(eng.strict_song_key_match('晴天', ''))
        self.assertFalse(eng.strict_song_key_match('', ''))

    def test_loose_key_still_strips_brackets(self):
        # 宽松版本保留给「已下载文件扫描」，行为不变
        self.assertEqual(eng.norm_song_key('歌 (Live)'), '歌')
        self.assertEqual(eng.norm_song_key('歌 （Live）'), '歌')

    def test_strict_key_handles_none(self):
        self.assertEqual(eng.strict_song_key(None), '')


class DirUnwritablePropagationTest(unittest.TestCase):
    """_DirUnwritable 必须能穿透到批量调度层。

    真实缺陷（审查发现）：这个异常是 RuntimeError 子类，而调用链上有多层
    except Exception 会把它降级成普通字符串。一旦被降级，批量层的
    except _DirUnwritable 永远收不到，结果是「目录不可写」时每首歌各跑
    多轮、日志刷满 [失败]，却永远不中止。
    这里逐层断言：任一层的 except Exception 都不能把它吞掉。
    """

    def test_exception_is_runtime_error_subclass(self):
        self.assertTrue(issubclass(eng._DirUnwritable, RuntimeError))

    def test_describe_dir_unwritable_is_user_readable(self):
        msg = eng.describe_dir_unwritable(Path('D:/x'))
        self.assertIn('下载目录不可写', msg)
        self.assertIn('信任区', msg)

    def test_app_dir_concat_is_path_not_str(self):
        """APP_DIR 是 str，回退候选必须包成 Path（曾因 TypeError 被静默吞掉）。"""
        self.assertIsInstance(eng.APP_DIR, str)
        p = Path(eng.APP_DIR) / 'downloads'
        self.assertIsInstance(p, Path)

    def test_find_produced_target_handles_any_audio_ext(self):
        """并发胜出者写的是 .flac，猜扩展名会找不到（曾少认）。"""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / '歌手 - 歌'
            real = Path(str(base) + '.flac')
            real.write_bytes(b'fLaC' + b'\x00' * 2048)
            found = eng.find_produced_target(base)
            self.assertIsNotNone(found, '必须能找到 .flac 成品')
            self.assertEqual(found, real)

    def test_find_produced_target_ignores_tiny_files(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / '歌手 - 歌'
            Path(str(base) + '.mp3').write_bytes(b'x')   # 只有 1 字节：不算成品
            self.assertIsNone(eng.find_produced_target(base))

class CwdSelfHealTest(unittest.TestCase):
    """工作目录失效时的自愈。

    真实故障：引擎进程继承的 CWD 指向一个已被删除的目录时，
    所有相对路径与 tempfile 探测全失败，报出来的却是极具误导性的
      [Errno 2] No usable temporary directory found in [...]
      [Errno 13] Permission denied / [WinError 5] 拒绝访问
    看起来像「下载目录没权限」，实际是 CWD 废了。
    """

    def test_self_heal_switches_away_when_cwd_broken(self):
        # Windows 不允许删「当前」工作目录（WinError 32），所以不真删，
        # 改为让 CWD 探测报错，验证自愈会切到一个真实存在的可用目录。
        chdir_calls = []
        real_chdir = os.chdir
        def spy_chdir(p):
            chdir_calls.append(p)
            return real_chdir(p)
        def broken_getcwd():
            raise FileNotFoundError(2, 'No such file or directory')
        old = os.getcwd()
        try:
            with mock.patch.object(eng.os, 'getcwd', broken_getcwd), \
                 mock.patch.object(eng.os, 'chdir', spy_chdir):
                eng._ensure_usable_cwd()
        finally:
            os.chdir(old)
        self.assertGreaterEqual(len(chdir_calls), 1, 'CWD 失效时必须切换')
        self.assertTrue(os.path.isdir(chdir_calls[0]), '切到的目录必须真实存在')
        with tempfile.TemporaryFile() as fp:
            fp.write(b'x')

    def test_self_heal_noop_when_cwd_fine(self):
        before = os.getcwd()
        eng._ensure_usable_cwd()
        self.assertEqual(os.getcwd(), before, 'CWD 正常时不得乱动')


class WritePermissionTest(unittest.TestCase):
    """下载目录写不进去时的行为。

    背景（真实工单）：用户机器上整批歌都报
      [Errno 13] Permission denied: 'C:\\...\\水手 - p.h. (cover).part.part0'
    两种成因：
      1. 安全软件拦截未签名程序写入「音乐」等受保护目录（目录 ACL 看起来完全正常）；
      2. 同一首歌被并发处理，两个线程抢同一个 .part 文件句柄——
         Windows 上第二个 open(..., 'wb') 抛的就是 PermissionError(errno 13)。
    对应两道防线：临时文件按「每次尝试唯一」命名；目录不可写时一次说清并中止整批。
    """

    def test_download_leaves_other_tasks_and_similarly_named_files_alone(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / 'artist - song'
            others = [Path(str(base) + suffix) for suffix in
                      ('.1-2-3.part', '.1-2-3.part0', '.live.part2.mp3', '.notes.partial')]
            for path in others:
                path.write_bytes(b'other')
            with mock.patch.object(eng, 'download_file', side_effect=RuntimeError('断流')):
                with self.assertRaisesRegex(RuntimeError, '断流'):
                    eng.download_with_candidates([{'url': 'https://test.invalid/x'}], base)
            self.assertCountEqual(Path(td).iterdir(), others)
            self.assertTrue(all(path.read_bytes() == b'other' for path in others))

    def test_locked_low_quality_file_does_not_count_as_upgrade(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / 'artist - song'
            old = base.with_suffix('.mp3')
            make_mp3(old, bitrate_kbps=128)
            expected = old.read_bytes()
            with mock.patch.object(eng, 'download_file', lambda url, dest, **kw: make_mp3(dest)), \
                    mock.patch.object(eng.os, 'replace', side_effect=PermissionError(13, 'locked')):
                with self.assertRaises(RuntimeError):
                    eng.download_with_candidates([{'url': 'https://test.invalid/x'}], base,
                                                 requested_quality='320k')
            self.assertEqual(old.read_bytes(), expected)
            self.assertEqual(list(Path(td).iterdir()), [old])

    def test_locked_destination_returns_the_verified_file_that_really_exists(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / 'artist - song'
            produced = base.with_suffix('.m4a')
            make_mp3(produced)
            with mock.patch.object(eng, 'download_file', lambda url, dest, **kw: make_mp3(dest)), \
                    mock.patch.object(eng.os, 'replace', side_effect=PermissionError(13, 'locked')):
                quality, path = eng.download_with_candidates(
                    [{'url': 'https://test.invalid/x'}], base, requested_quality='320k')
            self.assertEqual(Path(path), produced)
            self.assertEqual(quality, '320k')
            self.assertEqual(list(Path(td).iterdir()), [produced])

    def test_transient_permission_error_is_not_dir_failure(self):
        """目录明明可写时，单次 PermissionError 不能误报「目录不可写」。

        否则像「文件恰好被杀软扫描锁住」这种偶发情况会整批中止，
        把可用环境判成坏环境。
        """
        with tempfile.TemporaryDirectory() as td:
            dest_base = Path(td) / 'singer - song'

            def boom(*a, **k):
                raise PermissionError(13, 'Permission denied')

            with mock.patch.object(eng, 'download_file', boom):
                with self.assertRaises(RuntimeError) as ctx:
                    eng.download_with_candidates(
                        [{'url': 'https://example.test/a.mp3', 'quality': '320k'}],
                        dest_base, expected_interval=None, expected_singer=None,
                        requested_quality='320k')
            self.assertNotIsInstance(ctx.exception, eng._DirUnwritable)
            self.assertNotIn('下载目录不可写', str(ctx.exception))

    def test_failed_list_write_survives_transient_permission_error(self):
        """失败清单写入要能扛过「文件被短暂占用」（杀软扫描/索引服务）。

        真实工单：目录里写入 failed.txt.tmp 报 Errno 13，清单丢失，
        用户没法「重试失败的歌」。这里模拟前两次 os.replace 失败、第三次成功。
        """
        import os as _os
        with tempfile.TemporaryDirectory() as td:
            items = [{'name': '歌A', 'singer': '歌手A', 'source': 'kw', 'error': 'x'}]
            real_replace = _os.replace
            calls = {'n': 0}
            def flaky_replace(src, dst):
                calls['n'] += 1
                if calls['n'] <= 2:
                    raise PermissionError(13, 'Permission denied')
                return real_replace(src, dst)
            with mock.patch.object(eng.os, 'replace', flaky_replace), \
                 mock.patch.object(eng.time, 'sleep', lambda *a: None):
                eng.write_failed_file(Path(td), items)
            out = (Path(td) / 'failed.txt').read_text(encoding='utf-8')
            self.assertIn('歌A', out, '重试后必须成功写入清单')

    def test_failed_list_write_falls_back_to_direct_write(self):
        """原子替换一直失败时，退回直接写也要把清单保住。"""
        import os as _os
        with tempfile.TemporaryDirectory() as td:
            items = [{'name': '歌B', 'singer': '歌手B', 'source': 'wy', 'error': 'y'}]
            def always_fail(src, dst):
                raise PermissionError(13, 'Permission denied')
            with mock.patch.object(eng.os, 'replace', always_fail), \
                 mock.patch.object(eng.time, 'sleep', lambda *a: None):
                eng.write_failed_file(Path(td), items)
            self.assertTrue((Path(td) / 'failed.txt').exists(), '清单文件必须存在')
            self.assertIn('歌B', (Path(td) / 'failed.txt').read_text(encoding='utf-8'))

    def test_unique_part_suffix_is_unique(self):
        seen = {eng.unique_part_suffix() for _ in range(200)}
        self.assertEqual(len(seen), 200, '后缀必须唯一，否则并发仍会抢同一文件')
        # 线程 id 参与命名：两个线程拿到的一定不同
        import threading
        outs = []
        def grab():
            outs.append(eng.unique_part_suffix())
        t = threading.Thread(target=grab)
        t.start(); t.join()
        self.assertNotEqual(outs[0], eng.unique_part_suffix())

    def test_is_permission_error(self):
        self.assertTrue(eng._is_permission_error(PermissionError(13, 'denied')))
        self.assertTrue(eng._is_permission_error(OSError(13, 'denied')))
        self.assertTrue(eng._is_permission_error(OSError(5, 'denied')))
        self.assertFalse(eng._is_permission_error(RuntimeError('内容不合格')))
        self.assertFalse(eng._is_permission_error(TimeoutError('slow')))

    def test_config_probe_preserves_existing_file(self):
        with tempfile.TemporaryDirectory() as td:
            original = Path(td) / '.lx-write-probe'
            original.write_bytes(b'keep')
            self.assertTrue(eng._dir_is_usable(td))
            self.assertTrue(original.is_file())
            self.assertEqual(original.read_bytes(), b'keep')

    def test_write_probe_never_truncates_or_removes_collisions(self):
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(eng, 'unique_part_suffix', return_value='-fixed'):
            root = Path(td)
            names = ['lx-writetest-fixed.part', 'lx-write-probe-fixed.tmp', '.lx-write-probe-fixed']
            for i, name in enumerate(names):
                (root / name).write_bytes(b'keep')
                ok, reason = eng.check_dir_writable(root)
                self.assertEqual(ok, i < 2, reason)
                self.assertEqual({p.name: p.read_bytes() for p in root.iterdir()},
                                 {n: b'keep' for n in names[:i + 1]})

    def test_check_dir_writable_uses_realistic_probe_name(self):
        """探针文件名必须与真实下载同类（不能用点开头的隐藏名）。

        真实故障：探针用 .lx-write-probe... 这种隐藏式名字，被安全软件的
        反勒索启发式拦下，于是把「有 150+ 首成功下载」的目录误判成不可写，
        整批下载被拦死。这里断言：即使点开头名字不可用，只要 .part 类
        名字可用，就应判为可写。
        """
        with tempfile.TemporaryDirectory() as td:
            real_open = open
            def selective_open(path, mode='r', *a, **k):
                # 模拟安全软件：拒绝创建点开头的文件，其余放行
                if str(path).rsplit('\\', 1)[-1].startswith('.lx-write-probe'):
                    raise PermissionError(13, 'Permission denied', str(path))
                return real_open(path, mode, *a, **k)
            with mock.patch('builtins.open', selective_open):
                ok, reason = eng.check_dir_writable(Path(td))
            self.assertTrue(ok, f'不该误判为不可写: {reason}')

    def test_pick_writable_dir_falls_back_when_requested_unusable(self):
        """指定目录建不了时，必须自动退到可写目录，而不是整批失败。

        真实故障：安全软件单独拦截引擎进程创建目录（WinError 5），
        而目录本身对别的程序是可写的。用户要的是「能下到歌」，
        所以这里要求：拿不到原目录就用备选，并通过提示告知实际落点。
        """
        with tempfile.TemporaryDirectory() as td:
            # 用一个「普通文件」当目录，mkdir 必然失败
            blocker = Path(td) / 'blocker'
            blocker.write_text('x')
            requested = blocker / 'downloads'
            chosen, reason = eng.pick_writable_download_dir(requested)
            self.assertNotEqual(chosen, requested, '不应继续用不可用目录')
            self.assertIsNotNone(reason, '必须给出切换原因')
            self.assertTrue(chosen.is_dir(), f'备选目录必须真的存在: {chosen}')
            ok, why = eng.check_dir_writable(chosen)
            self.assertTrue(ok, f'备选目录必须可写: {why}')

    def test_pick_writable_dir_keeps_requested_when_usable(self):
        """目录本身可用时，不能擅自换目录。"""
        with tempfile.TemporaryDirectory() as td:
            wanted = Path(td) / 'my_music'
            chosen, reason = eng.pick_writable_download_dir(wanted)
            self.assertEqual(chosen, wanted)
            self.assertIsNone(reason)

    def test_location_marker_normal_run(self):
        """未回退时也要发落点标记，且 fallback=false。

        真实故障：GUI 只认「已自动改用可写目录」这句警告，上一批的告警
        横幅就无法复位——用户换好目录重下，界面还挂着旧路径。
        """
        line = eng.build_location_marker('D:/Music', Path('D:/Music'))
        self.assertTrue(line.startswith('##LOCATION## '), '前缀是 GUI 的解析锚点，不能改')
        payload = json.loads(line[len('##LOCATION## '):])
        # 用户原样填的字符串（requested）与 Path 归一化后的字符串（actual）
        # 可能只在分隔符上不同：Windows 上 Path("D:/Music") 会变成 "D:\\Music"。
        # 这正是界面侧必须做「写法差异不算换目录」归一化的原因——
        # 否则每次正常下载都会弹一条「文件没有存到你设置的目录」的假告警。
        self.assertEqual(payload['requested'], 'D:/Music')
        self.assertEqual(payload['actual'], 'D:\\Music')
        self.assertFalse(payload['fallback'], '这种写法差异不算回退')
        self.assertFalse(payload['fallback'])
        self.assertEqual(payload['reason'], '')

    def test_location_marker_flags_fallback_and_reason(self):
        with tempfile.TemporaryDirectory() as td:
            fallback_dir = Path(td) / 'downloads'
            fallback_dir.mkdir()
            line = eng.build_location_marker(
                'C:/Users/x/Music/落雪音乐下载', fallback_dir, '[WinError 5] 拒绝访问。'
            )
            payload = json.loads(line[len('##LOCATION## '):])
            self.assertTrue(payload['fallback'], '回退时必须标记，否则界面不会告警')
            self.assertEqual(payload['actual'], str(fallback_dir))
            self.assertIn('拒绝访问', payload['reason'])
            # 中文路径必须原样可读（ensure_ascii=False），否则界面显示成 \u 转义
            self.assertIn('落雪音乐下载', line)

    def test_location_marker_flags_temp_dir(self):
        """落到临时目录必须能被识别：%TEMP% 会被定期清理。"""
        with tempfile.TemporaryDirectory() as td:
            line = eng.build_location_marker(td, td, '其它目录不可写')
            payload = json.loads(line[len('##LOCATION## '):])
            self.assertTrue(payload['inTemp'], '临时目录必须标记，界面要提示文件可能被清理')
            line2 = eng.build_location_marker(td, td)
            payload2 = json.loads(line2[len('##LOCATION## '):])
            self.assertFalse(payload2['fallback'])
            self.assertTrue(payload2['inTemp'])

    def test_check_dir_writable_positive(self):
        with tempfile.TemporaryDirectory() as td:
            ok, reason = eng.check_dir_writable(td)
            self.assertTrue(ok, reason)
            # 探针文件必须被清掉，不能污染下载目录
            leftovers = [p for p in Path(td).iterdir() if p.name.startswith('.lx-write-probe')]
            self.assertEqual(leftovers, [])

    def test_check_dir_writable_negative(self):
        with tempfile.TemporaryDirectory() as td:
            # 用一个「普通文件」当下载目录：mkdir 必然失败
            blocker = Path(td) / 'blocker'
            blocker.write_text('x')
            ok, reason = eng.check_dir_writable(blocker)
            self.assertFalse(ok)
            self.assertTrue(reason)

    def test_describe_dir_unwritable_is_actionable(self):
        msg = eng.describe_dir_unwritable(Path('D:/Music'))
        self.assertIn('下载目录不可写', msg)
        self.assertIn('D:\\Music', msg.replace('/', '\\'))
        self.assertIn('信任区', msg)

    def test_concurrent_same_song_does_not_collide(self):
        """并发下载同一首歌：两边都应成功，最终只留一个文件、无临时残留。

        这是原 bug 的回归测试，模拟 Windows 的独占语义——
        同名临时文件被两个线程同时写时，第二个 open 抛 PermissionError；
        最终 os.replace 到同一目标时也可能抛 WinError 5。
        旧实现（临时名固定为 <目标>.part）在这里必然失败；
        新实现（每次尝试唯一后缀 + 落盘容忍同名赢家）必须两边都成功。
        """
        busy = set()
        busy_lock = __import__('threading').Lock()
        payload = make_mp3_bytes(seconds=4, bitrate_kbps=320)

        def fake_sequential(url, dest_path, timeout, headers, preloaded=b'', response=None):
            key = str(dest_path)
            with busy_lock:
                if key in busy:
                    # 忠实模拟 Windows：文件被另一句柄占着 -> errno 13
                    raise PermissionError(13, 'Permission denied', key)
                busy.add(key)
            try:
                time.sleep(0.05)   # 拉长重叠窗口，确保真的并发
                with open(dest_path, 'wb') as fp:
                    fp.write(preloaded + payload)
            finally:
                with busy_lock:
                    busy.discard(key)

        with tempfile.TemporaryDirectory() as td:
            dest_base = Path(td) / 'singer - song'
            barrier = __import__('threading').Barrier(2)
            results, errors = [], []

            def run():
                try:
                    barrier.wait(timeout=5)
                    _q, p = eng.download_with_candidates(
                        [{'url': 'https://example.test/a.mp3', 'quality': '320k'}],
                        dest_base, expected_interval=None, expected_singer=None,
                        requested_quality='320k')
                    results.append(p)
                except Exception as e:  # noqa: BLE001 - 失败原因要能出现在断言里
                    errors.append(e)

            with mock.patch.object(eng, '_download_sequential', fake_sequential), \
                 mock.patch.object(eng, 'verify_duration', lambda *a, **k: True), \
                 mock.patch.object(eng, 'artist_matches_downloaded', lambda *a, **k: True), \
                 mock.patch.object(eng, 'verify_quality', lambda *a, **k: True), \
                 mock.patch.object(eng, 'is_rejected_version', lambda *a, **k: False), \
                 mock.patch.object(eng, 'is_encrypted_audio_file', lambda *a, **k: False), \
                 mock.patch.object(eng, 'detect_audio_ext', lambda *a, **k: '.mp3'), \
                 mock.patch.object(eng, 'detect_actual_quality', lambda *a, **k: '320k'), \
                 mock.patch.object(eng, '_choose_parts', lambda *a, **k: 1), \
                 mock.patch.object(eng, '_open_probe', lambda *a, **k: (0, 0, b'', None)):
                threads = [__import__('threading').Thread(target=run) for _ in range(2)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=30)

            self.assertEqual(errors, [], f'并发下载同一首歌不应报错: {errors}')
            self.assertEqual(len(results), 2)
            files = [p for p in Path(td).iterdir() if not p.name.startswith('.')]
            self.assertEqual(len(files), 1, f'最终只应留一个正式文件，实际: {files}')
            leftovers = [p.name for p in Path(td).iterdir()
                         if '.part' in p.name or '.reuse' in p.name]
            self.assertEqual(leftovers, [], f'不应残留临时文件: {leftovers}')



    def test_permission_error_becomes_dir_unwritable(self):
        """目录真的写不进去时，抛专用异常并给出可照做的说明。

        注意：单次 PermissionError 不足以判「目录不可写」（可能只是文件被占着），
        所以实现里会先实测目录可写性。这里把 check_dir_writable 打成 False，
        模拟「安全软件拦截写入受保护文件夹」那种真实情况。
        """
        with tempfile.TemporaryDirectory() as td:
            dest_base = Path(td) / 'singer - song'

            def boom(*a, **k):
                raise PermissionError(13, 'Permission denied')

            with mock.patch.object(eng, 'download_file', boom), \
                 mock.patch.object(eng, 'check_dir_writable', lambda *a, **k: (False, 'denied')):
                with self.assertRaises(eng._DirUnwritable) as ctx:
                    eng.download_with_candidates(
                        [{'url': 'https://example.test/a.mp3', 'quality': '320k'}],
                        dest_base, expected_interval=None, expected_singer=None,
                        requested_quality='320k')
            self.assertIn('下载目录不可写', str(ctx.exception))
            self.assertIn('信任区', str(ctx.exception))

            self.assertFalse([p for p in Path(td).iterdir() if '.part' in p.name],
                             '失败时不该残留临时文件')


class FailedListTest(unittest.TestCase):
    """failed.txt 的 v2 格式与 v1 向后兼容。

    重点：旧格式是「歌手 - 歌名: 原因」，本身有歧义（歌名/原因里都可能有冒号），
    只要求「尽力解析」，绝不要求 100% 还原；新格式必须完全可逆。
    """

    def test_parse_v2_jsonl(self):
        text = '\n'.join([
            eng.FAILED_HEADER_V2,
            '# 2026-10-18 15:30',
            json.dumps({'name': '晴天', 'singer': '周杰伦', 'source': 'kw',
                        'interval': '04:29', 'error': '音质不达标'}, ensure_ascii=False),
            json.dumps({'name': '出山', 'singer': '花粥', 'source': 'wy',
                        'interval': '03:20', 'error': '按名搜索无候选'}, ensure_ascii=False),
        ])
        songs = eng.parse_failed_txt(text)
        self.assertEqual(len(songs), 2)
        self.assertEqual(songs[0]['name'], '晴天')
        self.assertEqual(songs[0]['singer'], '周杰伦')
        self.assertEqual(songs[0]['source'], 'kw')
        self.assertEqual(songs[0]['interval'], '04:29')
        self.assertEqual(songs[1]['name'], '出山')

    # ===== v1 切分边界（真实错误串里几乎每行都含多个 ": "）=====

    def test_v1_splits_on_error_prefix_not_first_colon(self):
        # 引擎的错误来自 f'{source}: {异常}'，若按第一个 ": " 切，
        # 会把 "kw: flac: ..." 整段错误吃进歌名，重试时按名搜索必然失败。
        r = eng._parse_v1_line('周杰伦 - 晴天: kw: flac: 时长校验失败(预期04:29)')
        self.assertEqual(r['singer'], '周杰伦')
        self.assertEqual(r['name'], '晴天')
        self.assertIn('时长校验失败', r['error'])

    def test_v1_handles_semicolon_joined_errors(self):
        r = eng._parse_v1_line(
            '郑智化 - 水手: kw: flac: socket hang up; 320k: 音质不达标(低于 flac)')
        self.assertEqual(r['singer'], '郑智化')
        self.assertEqual(r['name'], '水手')

    def test_v1_handles_search_error_prefix(self):
        r = eng._parse_v1_line('周杰伦 - 晴天: 按名搜索: 按名搜索失败: 周杰伦 - 晴天')
        self.assertEqual(r['singer'], '周杰伦')
        self.assertEqual(r['name'], '晴天')

    def test_v1_name_without_singer(self):
        r = eng._parse_v1_line('只有歌名')
        self.assertEqual(r['singer'], '')
        self.assertEqual(r['name'], '只有歌名')

    def test_v1_no_error_part(self):
        r = eng._parse_v1_line('Unknown - Song')
        self.assertEqual(r['singer'], 'Unknown')
        self.assertEqual(r['name'], 'Song')
        self.assertEqual(r['error'], '')

    def test_v1_never_puts_error_text_into_name(self):
        # 核心不变量：歌名里绝不能出现错误文案
        bad_tokens = ('socket hang up', '音质不达标', '时长校验失败', '按名搜索')
        for line in (
            '周杰伦 - 晴天: kw: flac: 时长校验失败(预期04:29)',
            'A - B: 音质不达标(低于 flac)',
            'A - B: 按名搜索: 按名搜索失败: A - B',
        ):
            r = eng._parse_v1_line(line)
            for tok in bad_tokens:
                self.assertNotIn(tok, r['name'], f'{line} -> name={r["name"]!r}')

    def test_parse_v1_legacy(self):
        text = '\n'.join([
            '',
            '--- 2026-10-18 15:30 ---',
            '周杰伦 - 晴天: 音质不达标(低于 320k)',
            '花粥 - 出山: 按名搜索无候选',
        ])
        songs = eng.parse_failed_txt(text)
        self.assertEqual([s['name'] for s in songs], ['晴天', '出山'])
        self.assertEqual([s['singer'] for s in songs], ['周杰伦', '花粥'])
        self.assertEqual(songs[0]['error'], '音质不达标(低于 320k)')

    def test_v1_name_with_colon_is_best_effort(self):
        # v1 有歧义，只要求「尽量拿到正确的歌手 + 一个非空歌名」，不要求完美还原。
        # 这里取第一个 ': ' 切开：错误原因里几乎必有 ': '，歌名里有则很少。
        songs = eng.parse_failed_txt('A - 歌: 副标题: 失败原因: 细节')
        self.assertEqual(len(songs), 1)
        self.assertEqual(songs[0]['singer'], 'A')
        self.assertEqual(songs[0]['name'], '歌')
        self.assertEqual(songs[0]['error'], '副标题: 失败原因: 细节')

    def test_v1_real_engine_error_text(self):
        # 引擎真实写出的错误串形如 "kw: 音源未返回任何链接; 按名搜索: 无候选"，
        # 必须整体留在 error 里，不能污染歌名（否则重试按名搜索必然失败）
        songs = eng.parse_failed_txt('周杰伦 - 晴天: kw: 音源未返回任何链接; 按名搜索: 无候选')
        self.assertEqual(songs[0]['name'], '晴天')
        self.assertEqual(songs[0]['singer'], '周杰伦')
        self.assertEqual(songs[0]['error'], 'kw: 音源未返回任何链接; 按名搜索: 无候选')

    def test_mixed_v1_and_v2(self):
        text = '\n'.join([
            '--- 2026-10-18 15:30 ---',
            '周杰伦 - 晴天: 音质不达标',
            eng.FAILED_HEADER_V2,
            json.dumps({'name': '出山', 'singer': '花粥', 'source': 'wy'}, ensure_ascii=False),
        ])
        songs = eng.parse_failed_txt(text)
        self.assertEqual([s['name'] for s in songs], ['晴天', '出山'])
        # v1 没有 source/interval，应给空串而不是缺字段
        self.assertEqual(songs[0]['source'], '')
        self.assertEqual(songs[0]['interval'], '')

    def test_duplicate_songs_are_merged(self):
        # 同一首歌失败多次（不同批次）只应出现一次，否则会重复下载
        text = '\n'.join([
            json.dumps({'name': '晴天', 'singer': '周杰伦'}, ensure_ascii=False),
            json.dumps({'name': '晴天 ', 'singer': '周杰伦'}, ensure_ascii=False),
        ])
        self.assertEqual(len(eng.parse_failed_txt(text)), 1)

    def test_garbage_lines_are_skipped(self):
        text = '\n'.join([
            '这不是任何已知格式',
            json.dumps({'singer': '没有歌名'}, ensure_ascii=False),
            json.dumps({'name': '有效', 'singer': 'X'}, ensure_ascii=False),
        ])
        songs = eng.parse_failed_txt(text)
        # 「这不是任何已知格式」会被 v1 兜底成无歌手的歌名，这是可接受的尽力解析；
        # 但没有 name 字段的 JSON 必须被丢弃
        self.assertNotIn('没有歌名', [s['name'] for s in songs])
        self.assertIn('有效', [s['name'] for s in songs])

    def test_empty_input(self):
        self.assertEqual(eng.parse_failed_txt(''), [])
        self.assertEqual(eng.parse_failed_txt(None), [])

    def test_write_and_reload_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            items = [{
                'name': '晴天', 'singer': '周杰伦', 'source': 'kw',
                'interval': '04:29', 'error': '音质不达标(低于 320k)',
            }]
            eng.write_failed_file(td, items)
            path = Path(td) / eng.FAILED_FILE_NAME
            self.assertTrue(path.is_file())
            raw = path.read_text(encoding='utf-8')
            self.assertIn(eng.FAILED_HEADER_V2, raw)
            self.assertEqual(eng.load_failed_songs(td), items)

    def test_write_empty_removes_file(self):
        with tempfile.TemporaryDirectory() as td:
            eng.write_failed_file(td, [{'name': 'A', 'singer': 'B'}])
            path = Path(td) / eng.FAILED_FILE_NAME
            self.assertTrue(path.is_file())
            # 全部成功时必须删掉文件，否则 GUI 会一直显示「重试」按钮
            eng.write_failed_file(td, [])
            self.assertFalse(path.exists())

    def test_load_missing_file_returns_empty(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(eng.load_failed_songs(td), [])

    def test_failed_to_song_shape(self):
        song = eng.failed_to_song({
            'name': '晴天', 'singer': '周杰伦', 'source': 'kw',
            'interval': '04:29', 'error': 'x',
        })
        # 必须与 run_download 期望的字段完全一致，否则 process_song 会 KeyError
        for key in ('id', 'name', 'singer', 'source', 'interval', 'meta'):
            self.assertIn(key, song)
        self.assertEqual(song['name'], '晴天')
        self.assertEqual(json.loads(song['meta']), {})

    def test_failed_to_song_carries_id_and_meta(self):
        """新版清单会存 id/meta，重试时可直接命中原平台记录。"""
        song = eng.failed_to_song({
            'name': '晴天', 'singer': '周杰伦', 'source': 'kw', 'interval': '04:29',
            'error': '加密格式', 'id': 'kw_186016', 'meta': '{"songId":"186016"}',
        })
        self.assertEqual(song['id'], 'kw_186016')
        self.assertEqual(json.loads(song['meta']), {'songId': '186016'})

    def test_write_reload_keeps_id_and_meta(self):
        with tempfile.TemporaryDirectory() as td:
            eng.write_failed_file(td, [{
                'name': '晴天', 'singer': '周杰伦', 'source': 'kw', 'interval': '04:29',
                'error': '加密格式', 'id': 'kw_186016', 'meta': '{"songId":"186016"}',
            }])
            items = eng.load_failed_songs(td)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['id'], 'kw_186016')
        self.assertEqual(json.loads(items[0]['meta']), {'songId': '186016'})

    def test_old_list_without_id_still_works(self):
        """老清单没有 id/meta，必须保持兼容（退化为按名搜索）。"""
        with tempfile.TemporaryDirectory() as td:
            Path(td, eng.FAILED_FILE_NAME).write_text(
                eng.FAILED_HEADER_V2 + '\n'
                + '{"name":"晴天","singer":"周杰伦","source":"kw","interval":"04:29","error":"x"}\n',
                encoding='utf-8')
            items = eng.load_failed_songs(td)
        self.assertEqual(len(items), 1)
        self.assertNotIn('id', items[0])
        song = eng.failed_to_song(items[0])
        self.assertEqual(song['id'], '')
        self.assertEqual(json.loads(song['meta']), {})


class EncryptedContainerTest(unittest.TestCase):
    """平台加密容器（酷我 .mgg/.mflac、QQ .qmc*）必须被识别出来。

    这类文件头是自定义加密容器，mutagen 解析不出时长与码率，
    四重校验必然失败。此前不识别会让每首歌白下载几十 MB 后
    才以「时长校验失败 / 音质不达标」这种误导性原因失败。
    """

    def test_url_suffix_detected(self):
        cases = [
            'http://car-er.kuwo.cn/x/resource/30106/trackmedia/Q0M3004Loxf.mgg',
            'http://a.b/c/abc.mflac',
            'http://a.b/c/abc.mflac0',
            'http://a.b/c/abc.mgg1',
            'http://a.b/c/abc.mgg?token=abc',
        ]
        for url in cases:
            with self.subTest(url=url):
                self.assertTrue(eng.is_encrypted_audio_url(url))

    def test_query_string_suffix_not_flagged(self):
        """只按 URL **路径**判断：查询参数里出现 .mgg 不代表资源本身加密。"""
        self.assertFalse(eng.is_encrypted_audio_url('https://a.b/x.flac?fname=y.mgg'))

    def test_plain_audio_url_not_flagged(self):
        cases = [
            'http://a.b/c/abc.mp3',
            'http://a.b/c/F000001ziKgJ3o5Ipp.flac',
            'https://music.163.com/song/media/outer/url?id=1.mp3',
            'http://a.b/c/abc.m4a',
        ]
        for url in cases:
            with self.subTest(url=url):
                self.assertFalse(eng.is_encrypted_audio_url(url))

    def test_empty_url_not_flagged(self):
        self.assertFalse(eng.is_encrypted_audio_url(''))
        self.assertFalse(eng.is_encrypted_audio_url(None))

    def test_file_magic_detected(self):
        fd, path = tempfile.mkstemp(suffix='.part')
        os.close(fd)
        self.addCleanup(lambda: os.path.exists(path) and os.unlink(path))
        # 实测酷我 .mgg 容器头：0x29 0x01 + "Uap1P4q75f72"
        with open(path, 'wb') as f:
            f.write(b')\x01Uap1P4q75f72' + b'\x00' * 20)
        self.assertTrue(eng.is_encrypted_audio_file(path))

    def test_normal_audio_file_not_flagged(self):
        for head in (b'ID3\x04\x00\x00', b'fLaC\x00\x00\x00\x22',
                     b'OggS', b'\xff\xfb\x90\x00', b'RIFF\x00\x00\x00\x00WAVE'):
            fd, path = tempfile.mkstemp(suffix='.part')
            os.close(fd)
            self.addCleanup(lambda p=path: os.path.exists(p) and os.unlink(p))
            with open(path, 'wb') as f:
                f.write(head + b'\x00' * 40)
            with self.subTest(head=head):
                self.assertFalse(eng.is_encrypted_audio_file(path))

    def test_encrypted_candidate_is_skipped_before_download(self):
        """下载前的后缀判断要生效：加密候选不该触发任何网络请求。"""
        with mock.patch.object(eng, 'download_file') as dl:
            with self.assertRaises(RuntimeError) as ctx:
                eng.download_with_candidates(
                    [{'url': 'http://a.b/c/abc.mgg', 'quality': '320k'}],
                    Path(tempfile.gettempdir()) / '_never_written',
                    requested_quality='320k')
        dl.assert_not_called()
        self.assertIn('加密格式', str(ctx.exception))


class AlternativeSourceTest(unittest.TestCase):
    """替代源查询：换平台 + 同名，两个条件必须能同时成立。

    曾经写成 `WHERE source != ? AND name != ?`，而 Python 侧又要求
    name 完全等于当前歌名——两个条件互斥，替代源永远返回空。
    """

    def _make_db(self):
        import sqlite3
        fd, path = tempfile.mkstemp(suffix='.db')
        os.close(fd)
        self.addCleanup(lambda: os.path.exists(path) and os.unlink(path))
        conn = sqlite3.connect(path)
        conn.execute("""CREATE TABLE my_list_music_info (
            id TEXT, name TEXT, singer TEXT, source TEXT, interval TEXT, meta TEXT)""")
        conn.executemany(
            "INSERT INTO my_list_music_info VALUES (?,?,?,?,?,?)",
            [
                ('kw_6739985', '私の言葉', '久保ユリカ', 'kw', '03:38', '{"songId":"6739985"}'),
                ('wy_30070747', '私の言葉', '久保ユリカ', 'wy', '03:38', '{"songId":30070747}'),
                ('kw_1', '晴天', '周杰伦', 'kw', '04:29', '{}'),
                ('wy_2', '晴天 (Live)', '周杰伦', 'wy', '04:30', '{}'),
            ])
        conn.commit()
        conn.close()
        return path

    def test_returns_same_name_from_other_platform(self):
        db = self._make_db()
        rows = eng.get_alternative_sources(db, {
            'name': '私の言葉', 'singer': '久保ユリカ', 'source': 'kw', 'id': 'kw_6739985'})
        self.assertEqual([r['source'] for r in rows], ['wy'])

    def test_does_not_return_current_source(self):
        db = self._make_db()
        rows = eng.get_alternative_sources(db, {
            'name': '私の言葉', 'singer': '久保ユリカ', 'source': 'kw', 'id': 'kw_6739985'})
        self.assertNotIn('kw', [r['source'] for r in rows])

    def test_version_suffix_is_not_alternative(self):
        """「晴天 (Live)」不是「晴天」的替代源——名字必须严格一致。"""
        db = self._make_db()
        rows = eng.get_alternative_sources(db, {
            'name': '晴天', 'singer': '周杰伦', 'source': 'kw', 'id': 'kw_1'})
        self.assertEqual(rows, [])

    def test_no_database_returns_empty(self):
        """单曲下载没有数据库上下文，不能崩。"""
        self.assertEqual(eng.get_alternative_sources(
            str(Path(tempfile.gettempdir()) / 'nope.db'),
            {'name': 'x', 'singer': 'y', 'source': 'kw'}), [])


class ReuseAcrossQualitiesTest(unittest.TestCase):
    """降级序列里同一个候选不该被重复下载。

    flac 档位把 320k 文件判「音质不达标」后，降到 320k 档位时如果整首重下，
    等于同一份内容下两遍。reuse 缓存让内容校验通过的文件跨档位复用。
    """

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.dir = Path(self.td.name)
        # 造两个真实可解析的 MP3：320k 与 128k，避免依赖网络。
        self.audio = self.dir / 'src320.mp3'
        self._make_mp3(self.audio, bitrate_kbps=320)
        self.low = self.dir / 'src128.mp3'
        self._make_mp3(self.low, bitrate_kbps=128)

    # MPEG1 Layer3 帧头第三个字节的码率索引（高 4 位）
    _BITRATE_IDX = {320: 0xE0, 192: 0xA0, 160: 0x80, 128: 0x90, 64: 0x50}

    def _make_mp3(self, path, seconds=4, bitrate_kbps=320):
        make_mp3(path, seconds=seconds, bitrate_kbps=bitrate_kbps)

    def test_quality_rejection_keeps_file_for_lower_tier(self):
        """高档位因音质被拒时，文件要留在 reuse 里供低档位复用。"""
        reuse = {}
        with mock.patch.object(eng, 'download_file') as dl:
            def fake_download(url, dest, **kw):
                import shutil
                shutil.copyfile(self.low, dest)   # 128k
            dl.side_effect = fake_download
            dest_base = self.dir / 'song'
            with self.assertRaises(RuntimeError) as ctx:
                eng.download_with_candidates(
                    [{'url': 'https://a.b/c.mp3', 'quality': '320k'}],
                    dest_base, expected_interval='00:04', expected_singer='',
                    requested_quality='320k', reuse=reuse)
            self.assertIn('音质不达标', str(ctx.exception))
        self.assertEqual(dl.call_count, 1)
        self.assertEqual(len(reuse), 1, '音质不达标时应保留文件供降级复用')
        kept = Path(next(iter(reuse.values())))
        self.assertTrue(kept.exists(), f'复用文件应真实存在: {kept}')
        # 不该把最终文件写出来（.reuse 缓存文件是预期存在的临时产物）
        self.assertFalse([p for p in self.dir.glob('song.*') if not p.name.endswith('.reuse')])

    def test_lower_tier_reuses_without_second_download(self):
        reuse = {}
        calls = []

        def fake_download(url, dest, **kw):
            import shutil
            calls.append(url)
            shutil.copyfile(self.low, dest)   # 128k：320k 档位会被拒

        with mock.patch.object(eng, 'download_file', side_effect=fake_download):
            with self.assertRaises(RuntimeError):
                eng.download_with_candidates(
                    [{'url': 'https://a.b/c.mp3', 'quality': '320k'}],
                    self.dir / 's1', expected_interval='00:04', expected_singer='',
                    requested_quality='320k', reuse=reuse)
            # 降到 128k 档位：应复用，不再下载
            quality, saved = eng.download_with_candidates(
                [{'url': 'https://a.b/c.mp3', 'quality': '320k'}],
                self.dir / 's1', expected_interval='00:04', expected_singer='',
                requested_quality='128k', reuse=reuse)
        self.assertEqual(calls, ['https://a.b/c.mp3'], '第二次不应再下载')
        # 返回的是**实测**音质（文件确实是 128k），不是候选自报的 320k
        self.assertEqual(quality, '128k')
        self.assertTrue(Path(saved).exists())
        self.assertEqual(reuse, {}, '成功后应清空复用缓存')

    def test_distinct_candidates_keep_their_own_bytes(self):
        reuse = {}
        urls = ['https://test.invalid/high', 'https://test.invalid/low']

        def download(url, dest, **kwargs):
            shutil.copyfile(self.audio if url == urls[0] else self.low, dest)

        with mock.patch.object(eng, 'download_file', download):
            with self.assertRaisesRegex(RuntimeError, '音质不达标'):
                eng.download_with_candidates([{'url': u} for u in urls], self.dir / 'song',
                                             requested_quality='flac', reuse=reuse)
        self.assertEqual(Path(reuse[urls[0]]).read_bytes(), self.audio.read_bytes())
        self.assertEqual(Path(reuse[urls[1]]).read_bytes(), self.low.read_bytes())

    def test_bad_content_drops_reuse_entry(self):
        """内容不合格（时长不符）时，不能把它留在缓存里反复失败。"""
        bad = self.dir / 'bad.mp3'
        self._make_mp3(bad, seconds=1)
        reuse = {'https://a.b/bad.mp3': str(bad)}
        with self.assertRaises(RuntimeError):
            eng.download_with_candidates(
                [{'url': 'https://a.b/bad.mp3', 'quality': '320k'}],
                self.dir / 's2', expected_interval='05:00', expected_singer='',
                requested_quality='320k', reuse=reuse)
        self.assertEqual(reuse, {}, '坏候选必须从缓存剔除')


class ActualQualityTest(unittest.TestCase):
    """日志里的音质标签必须是实测的，不能照抄音源自报值。

    实测样本：音源把 16bit/44.1kHz 的普通 FLAC 报成 flac24bit，
    直接把自报值打到日志里会误导用户以为下到了 Hi-Res。
    """

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.dir = Path(self.td.name)

    def test_320k_mp3(self):
        p = self.dir / 'a.mp3'
        make_mp3(p, bitrate_kbps=320)
        self.assertEqual(eng.detect_actual_quality(p), '320k')

    def test_128k_mp3(self):
        p = self.dir / 'b.mp3'
        make_mp3(p, bitrate_kbps=128)
        self.assertEqual(eng.detect_actual_quality(p), '128k')

    def test_unparsable_file_returns_empty(self):
        p = self.dir / 'c.bin'
        p.write_bytes(b'\x00' * 128)
        self.assertEqual(eng.detect_actual_quality(p), '')

    def test_missing_file_returns_empty(self):
        self.assertEqual(eng.detect_actual_quality(self.dir / 'nope.mp3'), '')


class QualityHashTest(unittest.TestCase):
    """酷狗等平台每个音质档有各自的 hash，必须按请求档位挑选。

    曾经的 bug：固定按 320k→128k→flac 取第一个 hash，请求 320k/flac
    时仍把 128k 的 hash 传给音源，音源返回 128k 后被判「音质不达标」，
    表现成「这个源什么音质都下不了」。
    """

    def _row(self, **over):
        row = {
            'name': '水手', 'singer': '郑智化', 'source': 'kg', 'interval': '04:52',
            'meta': json.dumps({
                'songId': 338293,
                # 真实数据里顶层 hash 固定是 128k 那个，必须被档位专属值覆盖
                'hash': 'TOPHASH128',
                '_qualitys': {
                    '128k': {'hash': 'HASH128'},
                    '320k': {'hash': 'HASH320'},
                    'flac': {'hash': 'HASHFLAC'},
                },
            }),
        }
        row.update(over)
        return row

    def test_picks_hash_for_requested_quality(self):
        self.assertEqual(eng.get_music_info(self._row(), '320k')['hash'], 'HASH320')
        self.assertEqual(eng.get_music_info(self._row(), 'flac')['hash'], 'HASHFLAC')
        self.assertEqual(eng.get_music_info(self._row(), '128k')['hash'], 'HASH128')

    def test_top_level_hash_is_overridden(self):
        """顶层 hash 是 128k 的，必须被请求档位的 hash 覆盖。

        这是「kg 源什么音质都下不了」的根因：之前只在 hash 缺失时才补，
        顶层那个 128k hash 一直生效，请求 flac 也返回 128k。
        """
        info = eng.get_music_info(self._row(), 'flac')
        self.assertEqual(info['hash'], 'HASHFLAC')
        self.assertNotEqual(info['hash'], 'TOPHASH128')

    def test_falls_back_to_higher_then_lower(self):
        """请求 flac 但只声明了 320k 时，用 320k 的 hash（而不是 128k）。"""
        row = self._row(meta=json.dumps({
            'songId': 1,
            '_qualitys': {'128k': {'hash': 'H128'}, '320k': {'hash': 'H320'}},
        }))
        self.assertEqual(eng.get_music_info(row, 'flac')['hash'], 'H320')
        self.assertEqual(eng.get_music_info(row, 'flac24bit')['hash'], 'H320')

    def test_without_quality_keeps_existing_hash(self):
        """不传 quality 时保持旧行为（用 meta 里的 hash），供 scan_sources 等外部脚本使用。"""
        self.assertEqual(eng.get_music_info(self._row())['hash'], 'TOPHASH128')

    def test_array_qualitys_supported(self):
        row = self._row(meta=json.dumps({
            'songId': 2,
            'qualitys': [
                {'type': '128k', 'hash': 'A128'},
                {'type': '320k', 'hash': 'A320'},
                {'type': 'flac', 'hash': 'AFLAC'},
            ],
        }))
        self.assertEqual(eng.get_music_info(row, 'flac')['hash'], 'AFLAC')
        self.assertEqual(eng.get_music_info(row, '320k')['hash'], 'A320')


class DirIndexTest(unittest.TestCase):
    """已下载判断走目录索引，不能每首歌都扫一遍目录。

    实测（500 首 / 500 文件）：逐首扫描 31.8s，建索引后 0.12s。
    这里主要保证语义与刷新时机正确，不测绝对耗时。
    """

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.dir = Path(self.td.name)
        eng.reset_dir_index()
        self.addCleanup(eng.reset_dir_index)

    def _touch(self, name, ext='.flac'):
        p = self.dir / f'{name}{ext}'
        p.write_bytes(b'x' * 2048)
        return p

    def test_finds_existing_song(self):
        self._touch('周杰伦 - 晴天')
        self.assertIsNotNone(eng.song_exists_in_dir(self.dir, '周杰伦', '晴天'))

    def test_missing_song_returns_none(self):
        self._touch('周杰伦 - 晴天')
        self.assertIsNone(eng.song_exists_in_dir(self.dir, '周杰伦', '七里香'))

    def test_version_suffix_is_not_a_match(self):
        """「晴天 (Live)」不能被当成「晴天」——否则用户永远拿不到原版。"""
        self._touch('周杰伦 - 晴天 (Live)')
        self.assertIsNone(eng.song_exists_in_dir(self.dir, '周杰伦', '晴天'))

    def test_any_supported_extension_matches(self):
        for ext in ('.mp3', '.m4a', '.flac', '.aac', '.wav', '.ogg', '.ape'):
            with self.subTest(ext=ext):
                eng.reset_dir_index()
                d = Path(tempfile.mkdtemp())
                self.addCleanup(lambda p=d: shutil.rmtree(p, ignore_errors=True))
                (d / f'歌手 - 歌名{ext}').write_bytes(b'x' * 2048)
                self.assertIsNotNone(eng.song_exists_in_dir(d, '歌手', '歌名'))

    def test_non_audio_file_ignored(self):
        self._touch('周杰伦 - 晴天', ext='.txt')
        self.assertIsNone(eng.song_exists_in_dir(self.dir, '周杰伦', '晴天'))

    def test_external_addition_is_detected(self):
        """索引是快照，但目录变化（用户手动放文件进来）必须能发现。"""
        self._touch('周杰伦 - 晴天')
        self.assertIsNone(eng.song_exists_in_dir(self.dir, '其他', '歌'))
        time.sleep(0.02)   # 确保目录 mtime 变化可辨
        self._touch('其他 - 歌')
        self.assertIsNotNone(eng.song_exists_in_dir(self.dir, '其他', '歌'))

    def test_remember_downloaded_is_visible_immediately(self):
        """索引已建好后，登记的文件要立刻可见（不依赖目录 mtime 变化）。"""
        self._touch('占位 - 文件')
        eng.song_exists_in_dir(self.dir, '占位', '文件')   # 建索引并缓存签名
        p = self._touch('新歌 - 标题')
        # 目录 mtime 变了，正常情况下下次查询也会重建索引；
        # 这里直接登记，验证索引路径本身可用（不依赖重建）。
        eng.remember_downloaded(self.dir, p)
        self.assertIsNotNone(eng.song_exists_in_dir(self.dir, '新歌', '标题'))

    def test_accepts_str_and_path_alike(self):
        self._touch('歌手 - 歌名')
        self.assertIsNotNone(eng.song_exists_in_dir(str(self.dir), '歌手', '歌名'))
        self.assertIsNotNone(eng.song_exists_in_dir(self.dir, '歌手', '歌名'))


class ProbeMergeTest(unittest.TestCase):
    """总大小与测速合并成一次请求；探测读到的头部不再重复下载。

    原来分两次探测（bytes=0-0 取大小、bytes=0-256K 测速），
    每首歌多一次 DNS/TLS/首包往返（实测 139ms → 67ms）。
    探测读到的 256KB 若在正式下载时重下，等于白传。
    """

    def _serve(self, body, range_ok=True, requests=None):
        """起一个本地 HTTP 服务，返回 (url, shutdown)。这里不联网。"""
        import http.server
        import threading

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                rng = self.headers.get('Range')
                if requests is not None:
                    requests.append(rng)
                data = body
                status = 200
                if rng and range_ok:
                    m = re.match(r'bytes=(\d+)-(\d*)', rng)
                    if m:
                        start = int(m.group(1))
                        end = int(m.group(2)) if m.group(2) else len(body) - 1
                        end = min(end, len(body) - 1)
                        data = body[start:end + 1]
                        status = 206
                self.send_response(status)
                self.send_header('Content-Type', 'audio/mpeg')
                self.send_header('Content-Length', str(len(data)))
                if status == 206:
                    self.send_header('Content-Range', f'bytes {start}-{end}/{len(body)}')
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(('127.0.0.1', 0), Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f'http://127.0.0.1:{srv.server_port}/f.mp3'

    def test_probe_returns_size_speed_and_head(self):
        body = bytes(range(256)) * 4000   # ~1MB
        url = self._serve(body)
        size, speed, head = eng._probe_size_and_speed(
            url, {'User-Agent': 't'}, 10, sample_bytes=65536)
        self.assertEqual(size, len(body))
        self.assertIsNotNone(speed)
        self.assertEqual(len(head), 65536)
        self.assertEqual(head, body[:65536])

    def test_download_with_preloaded_matches_full_download(self):
        """带 preloaded 的下载结果必须与一次性完整下载字节相同。"""
        body = bytes(range(256)) * 4000
        url = self._serve(body)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'a.part'
            # 测试用本地回环地址，而 is_safe_http_url 正确地拒绝本机/内网
            # （SSRF 防护，另有测试覆盖）。这里只放行这一项校验。
            with mock.patch.object(eng, 'is_safe_http_url', return_value=True):
                eng.download_file(url, p, retries=0)
            self.assertEqual(p.read_bytes(), body)

    def test_falls_back_when_server_ignores_range(self):
        """服务器忽略 Range（回 200）时不能把 preloaded 拼进去，否则文件损坏。"""
        body = bytes(range(256)) * 4000
        url = self._serve(body, range_ok=False)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'b.part'
            with mock.patch.object(eng, 'is_safe_http_url', return_value=True):
                eng.download_file(url, p, retries=0)
            self.assertEqual(p.read_bytes(), body,
                             '忽略 Range 的服务器必须回退为完整下载')

    def test_single_stream_reuses_first_response(self):
        body = bytes(range(256)) * 3000
        for ranges in (True, False):
            with self.subTest(ranges=ranges), tempfile.TemporaryDirectory() as td:
                requests = []
                url = self._serve(body, range_ok=ranges, requests=requests)
                path = Path(td) / 'song.part'
                with mock.patch.object(eng, 'is_safe_http_url', return_value=True):
                    eng.download_file(url, path, retries=0)
                self.assertEqual(path.read_bytes(), body)
                self.assertEqual(len(requests), 1)

    def test_probe_tolerates_html_error_page(self):
        """返回 HTML 错误页时不能当音频测速（speed 为 None）。"""
        import http.server
        import threading

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                payload = b'<html>error</html>'
                self.send_response(200)
                self.send_header('Content-Type', 'text/html')
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(('127.0.0.1', 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        url = f'http://127.0.0.1:{srv.server_port}/x'
        size, speed, head = eng._probe_size_and_speed(url, {'User-Agent': 't'}, 10)
        self.assertIsNone(speed)


class TruncatedDownloadTest(unittest.TestCase):
    """CDN 中途断流必须被发现，不能落一个「播放到一半就断」的残损文件。

    resp.read() 在连接提前关闭时只是返回空，循环正常结束、不报错。
    若不校验字节数，分片会变短，而合并后的文件头部（含时长信息）往往完好，
    四重校验因此照常通过——这是最隐蔽的一类数据损坏。
    """

    BODY = bytes(range(256)) * 4000   # ~1MB

    def _server(self, truncate=False):
        import http.server
        import threading

        body = self.BODY
        proto = http.server.BaseHTTPRequestHandler

        class H(proto):
            protocol_version = 'HTTP/1.1'

            def do_GET(self):
                rng = self.headers.get('Range')
                m = re.match(r'bytes=(\d+)-(\d*)', rng) if rng else None
                if m:
                    s = int(m.group(1))
                    e = int(m.group(2)) if m.group(2) else len(body) - 1
                    e = min(e, len(body) - 1)
                    data, code = body[s:e + 1], 206
                else:
                    s, e, data, code = 0, len(body) - 1, body, 200
                self.send_response(code)
                self.send_header('Content-Type', 'audio/mpeg')
                self.send_header('Content-Range', f'bytes {s}-{e}/{len(body)}')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                try:
                    self.wfile.write(data[:len(data) // 2] if truncate else data)
                    self.wfile.flush()
                except Exception:
                    pass
                if truncate:
                    self.close_connection = True

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(('127.0.0.1', 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f'http://127.0.0.1:{srv.server_port}/f.mp3'

    def test_truncated_single_stream_is_not_a_success(self):
        url = self._server(truncate=True)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'song.part'
            with mock.patch.object(eng, 'is_safe_http_url', return_value=True):
                with self.assertRaisesRegex(RuntimeError, '不完整'):
                    eng.download_file(url, path, retries=0)
            self.assertFalse(path.exists())

    def test_interrupted_stream_resumes_at_first_missing_byte(self):
        import io
        calls = []

        def open_stream(req, timeout):
            calls.append(req.get_header('Range'))
            data = self.BODY
            if len(calls) == 1:
                resp = io.BytesIO(data[:300000])
                resp.status, resp.headers = 200, {'Content-Length': str(len(data))}
            else:
                resp = io.BytesIO(data[300000:])
                resp.status = 206
                resp.headers = {'Content-Range': f'bytes 300000-{len(data)-1}/{len(data)}'}
            return resp

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'song.part'
            with mock.patch.object(eng, 'open_audio_url', open_stream), mock.patch.object(eng.time, 'sleep'):
                eng.download_file('https://test.invalid/resume', path, retries=1)
            self.assertEqual(calls, ['bytes=0-', 'bytes=300000-'])
            self.assertEqual(path.read_bytes(), self.BODY)

    def test_definitive_http_error_after_plain_get_skips_backoff(self):
        requests = []

        def missing(req, timeout):
            requests.append(req.get_header('Range'))
            raise eng.HTTPError(req.full_url, 404, 'Gone', {}, None)

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'song.part'
            with mock.patch.object(eng, 'open_audio_url', missing), mock.patch.object(eng.time, 'sleep') as sleep:
                with self.assertRaisesRegex(RuntimeError, '404'):
                    eng.download_file('https://test.invalid/old', path, retries=2)
            self.assertEqual(requests, ['bytes=0-', None])
            sleep.assert_not_called()

    def test_wrong_range_is_never_appended(self):
        import io
        resp = io.BytesIO(self.BODY[5000:])
        resp.status = 206
        resp.headers = {'Content-Range': f'bytes 5000-{len(self.BODY)-1}/{len(self.BODY)}'}
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'song.part'
            path.write_bytes(self.BODY[:2000])
            with mock.patch.object(eng, 'open_audio_url', return_value=resp):
                with self.assertRaises(RuntimeError):
                    eng._download_sequential('https://test.invalid/range', path, 1, {})
            self.assertFalse(path.exists())

    def test_truncated_parts_are_rejected(self):
        url = self._server(truncate=True)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'a.part'
            with mock.patch.object(eng, 'is_safe_http_url', return_value=True):
                with self.assertRaises(RuntimeError) as ctx:
                    eng.download_file(url, p, retries=0, parts=4)
            self.assertIn('分片不完整', str(ctx.exception))
            self.assertFalse(p.exists(), '失败后不能留下残损文件')
            self.assertFalse(list(Path(td).glob('*.part[0-9]')), '分片临时文件要清干净')

    def test_tls_failure_in_one_worker_reduces_parallelism(self):
        url = self._server()
        original = eng._download_part
        calls = []

        def flaky(url, start, end, *args, **kwargs):
            calls.append((start, end))
            if start == 0 and end + 1 == (len(self.BODY) + 5) // 6:
                raise eng.ssl.SSLEOFError('TLS EOF')
            return original(url, start, end, *args, **kwargs)

        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(eng, 'is_safe_http_url', return_value=True), \
                mock.patch.object(eng, '_MULTIPART_HOST_FAILURES', {}), \
                mock.patch.object(eng, '_download_part', flaky):
            path = Path(td) / 'song.part'
            eng.download_file(url, path, retries=0, parts=6)
            self.assertEqual(path.read_bytes(), self.BODY)
            self.assertEqual(eng._parts_ceiling_for_host(url), 4)
            self.assertEqual(len(calls), 10)
            self.assertEqual(list(Path(td).iterdir()), [path])

    def test_wrong_part_offset_or_ignored_range_falls_back_to_full_get(self):
        import io
        body = b'A' * 5000 + b'B' * 5000
        for mode in ('offset', 'ignored'):
            calls = []

            def response(req, timeout):
                rng = req.get_header('Range')
                calls.append(rng)
                if rng == 'bytes=0-0':
                    data, content_range = body[:1], 'bytes 0-0/10000'
                elif not rng or mode == 'ignored':
                    data, content_range = body, None
                else:
                    data, content_range = body[:5000], 'bytes 0-4999/10000'
                resp = io.BytesIO(data)
                resp.status = 206 if content_range else 200
                resp.headers = {'Content-Length': str(len(data))}
                if content_range:
                    resp.headers['Content-Range'] = content_range
                return resp

            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as td, \
                    mock.patch.object(eng, 'open_audio_url', response):
                path = Path(td) / 'song.part'
                eng.download_file('https://test.invalid/parts', path, retries=0, parts=2)
                self.assertEqual(calls[-1], None)
                self.assertEqual(path.read_bytes(), body)
                self.assertEqual(list(Path(td).iterdir()), [path])

    def test_explicit_parts_actually_uses_multipart(self):
        """显式传 parts 时必须真的分片，不能静默退化成顺序下载。

        这里曾有一个重构引入的 bug：parts 分支里直接调用了
        _download_sequential，把 n_parts 完全忽略，
        导致「分片」名存实亡，截断检测也随之失效。
        """
        url = self._server()
        calls = []
        real = eng._multipart_download

        def spy(*a, **k):
            calls.append(a)
            return real(*a, **k)

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'b.part'
            with mock.patch.object(eng, 'is_safe_http_url', return_value=True),                     mock.patch.object(eng, '_multipart_download', side_effect=spy):
                eng.download_file(url, p, retries=0, parts=4)
            self.assertEqual(len(calls), 1, 'parts=4 必须走分片路径')
            self.assertEqual(p.read_bytes(), self.BODY)

    def test_auto_decision_matches_full_bytes(self):
        url = self._server()
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'c.part'
            with mock.patch.object(eng, 'is_safe_http_url', return_value=True):
                eng.download_file(url, p, retries=0)
            self.assertEqual(p.read_bytes(), self.BODY)


class DbConnectionLeakTest(unittest.TestCase):
    """只读数据库连接必须在异常路径也关闭。

    原写法 `conn = _connect_db_ro(...)` ... `conn.close()` 一旦中间抛异常
    就泄漏连接，每个连接持有文件句柄，批量下载几百首可能耗尽句柄。
    这里用包装对象记录 close 是否被调用（sqlite3.Connection 的实例属性
    不可写，故不能直接打补丁）。
    """

    def _make_db(self):
        import sqlite3
        fd, path = tempfile.mkstemp(suffix='.db')
        os.close(fd)
        self.addCleanup(lambda: os.path.exists(path) and os.unlink(path))
        conn = sqlite3.connect(path)
        conn.execute("""CREATE TABLE my_list_music_info (
            id TEXT, name TEXT, singer TEXT, source TEXT, interval TEXT, meta TEXT)""")
        conn.execute("""CREATE TABLE my_list_music_info_order (
            listId TEXT, musicInfoId TEXT, "order" INTEGER)""")
        conn.execute("CREATE TABLE my_list (id TEXT, name TEXT, position INTEGER)")
        conn.commit()
        conn.close()
        return path

    def test_closes_on_exception(self):
        db = self._make_db()
        state = {'closed': 0}
        real = sqlite3.connect

        def fake_connect(*a, **k):
            conn = real(*a, **k)
            state['closed'] += 0

            class Wrapper:
                row_factory = None

                def cursor(self):
                    return conn.cursor()

                def execute(self, *aa):
                    return conn.execute(*aa)

                def close(self):
                    state['closed'] += 1
                    return conn.close()

            return Wrapper()

        with mock.patch.object(eng.sqlite3, 'connect', side_effect=fake_connect):
            with self.assertRaises(RuntimeError):
                with eng._db_ro(db) as conn:
                    conn.execute('SELECT 1')
                    raise RuntimeError('boom inside')
        self.assertEqual(state['closed'], 1, '异常路径也必须 close')

    def test_closes_on_success(self):
        db = self._make_db()
        state = {'closed': 0}
        real = sqlite3.connect

        def fake_connect(*a, **k):
            conn = real(*a, **k)

            class Wrapper:
                row_factory = None

                def cursor(self):
                    return conn.cursor()

                def execute(self, *aa):
                    # _connect_db_ro 现在会做一次 SELECT 1 探活（见其注释），
                    # 包装对象必须转发 execute，否则测试会偏离真实连接的行为。
                    return conn.execute(*aa)

                def close(self):
                    state['closed'] += 1
                    return conn.close()

            return Wrapper()

        with mock.patch.object(eng.sqlite3, 'connect', side_effect=fake_connect):
            with eng._db_ro(db) as conn:
                conn.cursor().execute('SELECT 1').fetchone()
        self.assertEqual(state['closed'], 1)

    def test_row_factory_is_set(self):
        db = self._make_db()
        with eng._db_ro(db) as conn:
            cur = conn.cursor()
            cur.execute('SELECT 1 AS v')
            self.assertEqual(cur.fetchone()['v'], 1)


class StopRecordsUnfinishedTest(unittest.TestCase):
    """用户主动停止后，未完成的歌必须留在失败清单里。

    原先「停止」的歌既不算 success 也不进 fail_list。若这首歌本来不在
    清单里（首次下载），它就彻底消失了——用户下次点「重试上次失败的歌」
    看不到它，只能自己回忆还差哪些。
    """

    def _make_args(self, td):
        args = type('A', (), {})()
        args.node = None
        args.api = None
        args.api_dir = os.path.join(os.environ.get('APPDATA', td), 'lx-downloader-sources')
        args.dir = td
        args.quality = '320k'
        args.fallback_quality = False
        args.min_quality = '320k'
        args.workers = 2
        args.exclude = ''
        args.max = 0
        return args

    def test_stopped_songs_land_in_failed_txt(self):
        eng.reset_dir_index()
        eng.DOWNLOAD_STOP_EVENT.clear()
        with tempfile.TemporaryDirectory() as td:
            args = self._make_args(td)
            songs = [
                {'id': '', 'name': '不存在的歌A', 'singer': '歌手A',
                 'source': 'kw', 'interval': '03:00', 'meta': '{}'},
                {'id': '', 'name': '不存在的歌B', 'singer': '歌手B',
                 'source': 'kw', 'interval': '03:00', 'meta': '{}'},
            ]

            # 不联网：把音源服务替换成一个「永远不返回」的桩，
            # 然后立刻置停止位，模拟用户点了停止。
            class _DeadServer:
                def get_urls(self, *a, **k):
                    eng.DOWNLOAD_STOP_EVENT.set()
                    raise InterruptedError('用户请求停止')

                def search_by_name_list(self, *a, **k):
                    eng.DOWNLOAD_STOP_EVENT.set()
                    raise InterruptedError('用户请求停止')

                def close(self):
                    pass

            with mock.patch.object(eng, 'UrlServer') as srv_cls,                     mock.patch.object(eng, 'check_sources', return_value=None),                     mock.patch.object(eng, 'find_node', return_value='node'),                     mock.patch.object(eng, 'detect_database', return_value=None):
                srv_cls.return_value.start.return_value = _DeadServer()
                try:
                    eng.run_download(args, songs, db_path=None, title=None)
                finally:
                    eng.DOWNLOAD_STOP_EVENT.clear()

            items = eng.load_failed_songs(td)
            names = {it['name'] for it in items}
            self.assertIn('不存在的歌A', names, '停止后未完成的歌必须记入失败清单')
            self.assertIn('不存在的歌B', names)
            for it in items:
                self.assertTrue(it['error'], '必须有明确原因，便于用户判断')


class CrossSourceCandidateTest(unittest.TestCase):
    """跨源兜底：候选匹配、缓存、以及「逐个试到成功即停」。

    背景（作者 2026-11-28 的要求）：一首歌下载失败后要跨音源搜索，只收
    「歌名+歌手符合、时长只差 ±1 秒」的候选，暂存链接后挨个尝试，直到成功。
    """

    def test_title_normalization_matches_across_sources(self):
        """全半角/空格/大小写/括号后缀差异不该漏掉真命中。"""
        ok, why = eng.candidate_matches(
            'A歌曲', 'Singer', 'A歌曲（电视剧版）', 'Singer', 200)
        self.assertTrue(ok, why)
        ok2, _ = eng.candidate_matches(
            'A歌曲', 'Singer', 'ａ歌曲 ', 'SINGER', 200)
        self.assertTrue(ok2, '全角与大小写差异应视为同一首')

    def test_version_noise_is_rejected(self):
        """伴奏/翻唱/Live/remix 一律不收（作者明确要求排除）。"""
        for bad in ['A歌曲 (Live)', 'A歌曲 伴奏', 'A歌曲 翻唱', 'A歌曲 remix']:
            ok, why = eng.candidate_matches('A歌曲', 'Singer', bad, 'Singer', 200)
            self.assertFalse(ok, f'{bad} 不该被接受')
            self.assertIn('版本', why)

    def test_duration_tolerance_is_one_second(self):
        """时长差 1 秒内收，超过就丢（±1s 是作者口径）。"""
        self.assertTrue(eng.candidate_matches('A歌曲', 'S', 'A歌曲', 'S', 200.9, 200)[0])
        self.assertTrue(eng.candidate_matches('A歌曲', 'S', 'A歌曲', 'S', 199.0, 200)[0])
        ok, why = eng.candidate_matches('A歌曲', 'S', 'A歌曲', 'S', 202, 200)
        self.assertFalse(ok)
        self.assertIn('时长', why)
        # 候选压根没带时长时不因此判死：交给下载后的实测时长校验兜底
        self.assertTrue(eng.candidate_matches('A歌曲', 'S', 'A歌曲', 'S', None, 200)[0])

    def test_singer_mismatch_is_rejected(self):
        ok, why = eng.candidate_matches('A歌曲', '原唱', 'A歌曲', '别人', 200)
        self.assertFalse(ok)
        self.assertIn('歌手', why)

    def test_filter_drops_malformed_entries(self):
        cands = [
            {'url': 'http://a/1.mp3', 'name': 'A歌曲', 'singer': 'S', 'interval': 200},
            {'name': '没有 url'},
            '不是字典',
            {'url': 'http://a/2.mp3', 'name': '别的歌', 'singer': 'S', 'interval': 200},
            {'url': 'http://a/3.mp3', 'name': 'A歌曲 (Live)', 'singer': 'S', 'interval': 200},
        ]
        kept, dropped = eng.filter_cross_source_candidates(cands, 'A歌曲', 'S', 200)
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]['url'], 'http://a/1.mp3')
        self.assertEqual(dropped, 4)

    def test_candidate_cache_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(eng.cached_candidates_for(td, 'A歌曲', 'S'), [])
            eng.store_candidates_for(td, 'A歌曲', 'S', [
                {'url': 'http://a/1.mp3', 'name': 'A歌曲', 'singer': 'S', 'interval': 200},
            ])
            got = eng.cached_candidates_for(td, 'A歌曲', 'S')
            self.assertEqual(len(got), 1)
            self.assertEqual(got[0]['url'], 'http://a/1.mp3')
            # 同一 URL 重复写入不该重复累积
            eng.store_candidates_for(td, 'A歌曲', 'S', [
                {'url': 'http://a/1.mp3', 'name': 'A歌曲', 'singer': 'S', 'interval': 200},
            ])
            self.assertEqual(len(eng.cached_candidates_for(td, 'A歌曲', 'S')), 1)

    def test_stale_candidate_cache_is_ignored(self):
        with tempfile.TemporaryDirectory() as td:
            eng.store_candidates_for(td, 'A歌曲', 'S', [
                {'url': 'http://a/old.mp3', 'name': 'A歌曲', 'singer': 'S', 'interval': 200},
            ])
            self.assertEqual(len(eng.cached_candidates_for(td, 'A歌曲', 'S')), 1)
            cache = eng.load_candidate_cache(td)
            for entry in cache.values():
                entry['ts'] -= eng.CANDIDATE_CACHE_TTL + 1
            eng.save_candidate_cache(td, cache)
            self.assertEqual(eng.cached_candidates_for(td, 'A歌曲', 'S'), [],
                             '过期候选直链（签名有时效）必须丢弃并重新搜索')
            # 新结果写回时不能把过期旧候选再合并复活
            eng.store_candidates_for(td, 'A歌曲', 'S', [
                {'url': 'http://a/new.mp3', 'name': 'A歌曲', 'singer': 'S', 'interval': 200},
            ])
            cands = eng.cached_candidates_for(td, 'A歌曲', 'S')
            self.assertEqual([c['url'] for c in cands], ['http://a/new.mp3'])

    def test_corrupt_candidate_cache_degrades_to_empty(self):
        """缓存文件损坏必须当作「没有缓存」，不能把整首歌搞崩。"""
        with tempfile.TemporaryDirectory() as td:
            path = eng.candidate_cache_path(td)
            path.write_text('{不是合法 json', encoding='utf-8')
            self.assertEqual(eng.cached_candidates_for(td, 'A歌曲', 'S'), [])
            # 版本不匹配也不复用（避免旧格式误导）
            path.write_text(json.dumps({'version': 999, 'songs': {'x': {}}}), encoding='utf-8')
            self.assertEqual(eng.cached_candidates_for(td, 'A歌曲', 'S'), [])

    def test_fallback_tries_candidates_until_success(self):
        """第 1 个候选失败后必须继续试第 2 个，成功后立刻停手。"""
        eng.reset_dir_index()
        eng.DOWNLOAD_STOP_EVENT.clear()
        with tempfile.TemporaryDirectory() as td:
            args = type('A', (), {})()
            args.node = None
            args.api = None
            args.api_dir = os.path.join(td, 'sources')
            args.dir = td
            args.quality = '320k'
            args.fallback_quality = False
            args.min_quality = '320k'
            args.workers = 1
            args.exclude = ''
            args.max = 0
            songs = [{'id': '', 'name': 'A歌曲', 'singer': 'S', 'source': 'kw',
                      'interval': '03:20', 'meta': '{}'}]
            cands = [
                {'url': 'http://a/1.mp3', 'quality': '320k', 'via': '源A',
                 'name': 'A歌曲', 'singer': 'S', 'interval': 200},
                {'url': 'http://a/2.mp3', 'quality': '320k', 'via': '源B',
                 'name': 'A歌曲', 'singer': 'S', 'interval': 200},
                {'url': 'http://a/3.mp3', 'quality': '320k', 'via': '源C',
                 'name': 'A歌曲', 'singer': 'S', 'interval': 200},
            ]

            class _Stub:
                def get_urls(self, *a, **k):
                    raise RuntimeError('所有音源均未返回可用链接')

                def search_by_name_list(self, *a, **k):
                    return list(cands)

                def close(self):
                    pass

            tried = []

            def fake_dl(candidates, dest_base, *a, **k):
                url = candidates[0]['url']
                tried.append(url)
                if url.endswith('1.mp3'):
                    raise RuntimeError('时长校验失败')
                p = str(dest_base) + '.mp3'
                with open(p, 'wb') as fp:
                    fp.write(b'ok')
                return ('320k', p)

            with mock.patch.object(eng, 'UrlServer') as srv_cls, \
                    mock.patch.object(eng, 'check_sources', return_value=None), \
                    mock.patch.object(eng, 'find_node', return_value='node'), \
                    mock.patch.object(eng, 'detect_database', return_value=None), \
                    mock.patch.object(eng, 'download_with_candidates', side_effect=fake_dl):
                srv_cls.return_value.start.return_value = _Stub()
                eng.run_download(args, songs, db_path=None, title=None)

            self.assertEqual(tried, ['http://a/1.mp3', 'http://a/2.mp3'],
                             '必须逐个试，且成功后立刻停下，不能继续消耗第 3 个候选')
            self.assertEqual(eng.load_failed_songs(td), [], '最终成功就不该进失败清单')
            self.assertTrue(eng.cached_candidates_for(td, 'A歌曲', 'S'),
                            '搜过的候选必须落盘，供「重试失败的歌」复用')


def make_playlist_schema(conn):
    conn.executescript("""
        CREATE TABLE my_list (id TEXT, name TEXT, position INTEGER);
        CREATE TABLE my_list_music_info_order (listId TEXT, musicInfoId TEXT, "order" INTEGER);
        CREATE TABLE my_list_music_info (id TEXT, name TEXT, singer TEXT, source TEXT, interval TEXT, meta TEXT);
    """)


class DatabaseProbeTest(unittest.TestCase):
    """数据库探测必须「真打开一次」，并把每个候选的失败原因说清楚。

    真实故障（2026-11-28）：用户点「读取歌单」只看到
    「未能解析到歌单。若数据库已更换，请在上传歌单处导入。」，
    而引擎 crash log 里其实是 sqlite3 unable to open database file。
    原因是「存在即认为可用」+ 崩溃后退出码为 0，真正原因被两层吃掉。
    """

    def test_probe_rejects_missing_file(self):
        ok, reason = eng.probe_db_readable(os.path.join(tempfile.gettempdir(), 'no-such-db-xyz.db'))
        self.assertFalse(ok)
        self.assertIn('不存在', reason)

    def test_probe_rejects_zero_byte_file(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'empty.db'
            p.write_bytes(b'')
            ok, reason = eng.probe_db_readable(str(p))
            self.assertFalse(ok)
            self.assertIn('0 字节', reason)

    def test_probe_rejects_garbage_file(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'garbage.db'
            p.write_bytes(b'this is not a sqlite database' * 10)
            ok, reason = eng.probe_db_readable(str(p))
            self.assertFalse(ok)
            self.assertTrue(reason, '必须给出具体原因')

    def test_probe_accepts_real_database(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'ok.db'
            conn = sqlite3.connect(str(p))
            conn.execute('CREATE TABLE t (a INTEGER)')
            conn.commit()
            conn.close()
            ok, reason = eng.probe_db_readable(str(p))
            self.assertTrue(ok, reason)

    def test_db_open_retries_transient_failure(self):
        """瞬时打不开要重试；成功一次就够（引擎刚解压完时的真实故障）。"""
        calls = {'n': 0}
        real_connect = sqlite3.connect

        def flaky_connect(*a, **k):
            calls['n'] += 1
            if calls['n'] < 3:
                raise sqlite3.OperationalError('unable to open database file')
            return real_connect(*a, **k)

        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'r.db'
            c = real_connect(str(db))
            c.execute('CREATE TABLE t (a INTEGER)')
            c.commit()
            c.close()
            with mock.patch.object(eng.sqlite3, 'connect', side_effect=flaky_connect), \
                    mock.patch.object(eng, 'DB_OPEN_RETRY_DELAY', 0):
                conn = eng._connect_db_ro(str(db))
                conn.close()
            self.assertEqual(calls['n'], 3, '应当重试到成功为止')

    def test_db_open_raises_after_retries_exhausted(self):
        def always_fail(*a, **k):
            raise sqlite3.OperationalError('unable to open database file')

        with mock.patch.object(eng.sqlite3, 'connect', side_effect=always_fail), \
                mock.patch.object(eng, 'DB_OPEN_RETRY_DELAY', 0):
            with self.assertRaises(sqlite3.OperationalError):
                eng._connect_db_ro('C:/nope/x.db')

    def test_report_marks_usable_and_skips_missing_candidates(self):
        with tempfile.TemporaryDirectory() as td:
            good = Path(td) / 'good.db'
            conn = sqlite3.connect(str(good))
            make_playlist_schema(conn)
            conn.commit()
            conn.close()
            bad = Path(td) / 'bad.db'
            bad.write_bytes(b'not a db')
            with mock.patch.object(eng, 'DB_PATH_CANDIDATES', [str(bad), str(good)]):
                path, report = eng.detect_database_with_report(None)
            self.assertEqual(path, str(good), '必须跳过打不开的候选，选中可用的')
            self.assertEqual(len(report), 2)
            self.assertFalse(report[0]['ok'])
            self.assertTrue(report[1]['ok'])

    def test_skip_readable_sqlite_without_playlist_columns(self):
        with tempfile.TemporaryDirectory() as td:
            bad, good = [str(Path(td) / name) for name in ('other.db', 'songs.db')]
            with contextlib.closing(sqlite3.connect(bad)) as conn:
                conn.execute("CREATE TABLE my_list (id TEXT)")
            with contextlib.closing(sqlite3.connect(good)) as conn:
                make_playlist_schema(conn)
            self.assertTrue(eng.probe_db_readable(bad)[0])
            with mock.patch.object(eng, 'DB_PATH_CANDIDATES', [bad, good]):
                path, report = eng.detect_database_with_report()
            self.assertEqual(path, good)
            self.assertFalse(report[0]['ok'])
            self.assertIn('name', report[0]['reason'])

    def test_failed_list_uses_original_report(self):
        with mock.patch.object(eng, 'detect_database_with_report', return_value=(None, [])) as detect, \
                mock.patch.object(sys, 'argv', ['engine', '--db=', '--list']), \
                mock.patch('signal.signal'), contextlib.redirect_stdout(io.StringIO()), \
                self.assertRaises(SystemExit) as result:
            eng.run()
        self.assertEqual(result.exception.code, 1)
        detect.assert_called_once_with('')

    def test_list_songs_omits_counts_and_prints_only_json(self):
        with tempfile.TemporaryDirectory() as td:
            db, exported = Path(td) / 'test.db', Path(td) / 'list.json'
            with contextlib.closing(sqlite3.connect(db)) as conn:
                make_playlist_schema(conn)
            exported.write_text('[{"id":"love","list":[{"id":1,"name":"demo"}]}]', encoding='utf-8')
            for path, count in [(db, 0), (exported, 1)]:
                with mock.patch.object(sys, 'argv', ['engine', '--db', str(path), '--list-songs', '--playlist', 'love']), \
                        mock.patch.object(eng, 'list_playlists') as lists, \
                        mock.patch.object(eng, 'load_lxmc_playlists') as imported, \
                        mock.patch('signal.signal'), contextlib.redirect_stdout(io.StringIO()) as out:
                    eng.run()
                self.assertEqual(len(json.loads(out.getvalue())), count)
                lists.assert_not_called()
                imported.assert_not_called()

    def test_report_explains_when_all_unusable(self):
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / 'bad.db'
            bad.write_bytes(b'not a db')
            with mock.patch.object(eng, 'DB_PATH_CANDIDATES', [str(bad)]):
                path, report = eng.detect_database_with_report(None)
            self.assertIsNone(path)
            text = eng.format_db_report(report)
            self.assertIn('不可用', text)
            self.assertIn(str(bad), text)


class SpeedTuningTest(unittest.TestCase):
    """提速改动的可量化验证：分片策略、主机降级记忆、探测缓存、进度字段。

    背景（2026-11-28）：用户反馈下载慢。实测瓶颈之一是「并发窗口掉到 4 就爬不回来」，
    以及大文件被限速时只分 4 片。这里把新策略钉住，避免以后被改回去。
    """

    def test_slow_large_file_uses_six_parts(self):
        """被限速（<3MB/s）且 >20MB 的无损文件应分 6 片。"""
        big = 30 * 1024 * 1024
        slow = 1 * 1024 * 1024
        self.assertEqual(eng._choose_parts(big, slow, 'http://cdn.example/a.flac'), 6)

    def test_slow_small_file_keeps_four_parts(self):
        """小文件分 6 片会让固定开销占比过高，仍然只分 4 片。"""
        small = 5 * 1024 * 1024
        slow = 1 * 1024 * 1024
        self.assertEqual(eng._choose_parts(small, slow, 'http://cdn.example/a.mp3'), 4)

    def test_fast_connection_does_not_split(self):
        """单连接够快（>=3MB/s）时分片只是多付握手开销。"""
        fast = 5 * 1024 * 1024
        self.assertEqual(eng._choose_parts(30 * 1024 * 1024, fast, 'http://cdn.example/a.flac'), 1)

    def test_host_with_ssl_failure_falls_back_to_four(self):
        """分片 SSL 失败过的主机，后续最大只给 4 片（不再每次先失败一遍）。"""
        url = 'http://breakable.example/a.flac'
        big = 30 * 1024 * 1024
        slow = 1 * 1024 * 1024
        self.assertEqual(eng._choose_parts(big, slow, url), 6)
        eng._note_parts_failure(url)
        try:
            self.assertEqual(eng._choose_parts(big, slow, url), 4,
                             '失败过的主机必须降回 4 片')
        finally:
            with eng._MULTIPART_HOST_LOCK:
                eng._MULTIPART_HOST_FAILURES.pop('breakable.example', None)

    def test_probe_cache_avoids_repeat_probe(self):
        """同一 URL 的探测结果要能复用，避免每次重试都付一次 DNS/TLS 往返。"""
        url = 'http://cache.example/a.flac'
        eng._PROBE_CACHE.clear()
        eng._probe_cache_put(url, 12345, 999)
        hit = eng._probe_cache_get(url)
        self.assertEqual(hit, (12345, 999))

    def test_probe_cache_expires(self):
        """过期条目不能被复用：CDN 会换节点，旧速度会误导分片决策。"""
        url = 'http://expire.example/a.flac'
        eng._PROBE_CACHE.clear()
        eng._PROBE_CACHE[url] = (time.time() - eng._PROBE_CACHE_TTL - 5, 100, 50)
        self.assertIsNone(eng._probe_cache_get(url))

    def test_downloaded_bytes_counter(self):
        """实时速率依赖字节计数，必须线程安全地累加与清零。"""
        eng.reset_downloaded_bytes()
        self.assertEqual(eng.get_downloaded_bytes(), 0)
        eng.add_downloaded_bytes(100)
        eng.add_downloaded_bytes(50)
        self.assertEqual(eng.get_downloaded_bytes(), 150)
        eng.add_downloaded_bytes(-10)
        self.assertEqual(eng.get_downloaded_bytes(), 150, '负数不应改变计数')
        eng.reset_downloaded_bytes()
        self.assertEqual(eng.get_downloaded_bytes(), 0)


class PrefetchPipelineTest(unittest.TestCase):
    """取链流水线：预取缓存与搜索缓存的行为。

    背景（2026-11-29 实测）：取链 23–154s/首，下载只要 1.4–22s。
    千兆带宽空转在「等链接」上，所以把取链提前到后台线程。
    这两层缓存是提速的核心，必须有测试钉住——缓存失效或永不过期都会出问题：
      * 永不过期 → 音源直链带签名，几小时后 403，表现为「下载全部失败」；
      * 取用后不删 → 同一批失效链接被反复消费，重试永远打在同一批坏链上。
    """

    def setUp(self):
        eng.prefetch_clear()

    def tearDown(self):
        eng.prefetch_clear()

    def test_prefetch_roundtrip_and_consume_once(self):
        song = {'name': 'A', 'singer': 'S', 'source': 'kw'}
        key = eng.prefetch_cache_key(song, 'kw', 'flac')
        eng.prefetch_store(key, [{'url': 'http://x/1.flac'}])
        got = eng.prefetch_take(key)
        self.assertEqual(got, [{'url': 'http://x/1.flac'}])
        # 用过即取走：同一批链接不能被第二个 worker 再消费一次
        self.assertIsNone(eng.prefetch_take(key))

    def test_prefetch_expires(self):
        song = {'name': 'B', 'singer': 'S', 'source': 'kw'}
        key = eng.prefetch_cache_key(song, 'kw', 'flac')
        eng.prefetch_store(key, [{'url': 'http://x/2.flac'}])
        # 手工把时间戳挪到过期之外
        with eng._PREFETCH_LOCK:
            ts, cands = eng._PREFETCH[key]
            eng._PREFETCH[key] = (ts - eng.PREFETCH_TTL - 1, cands)
        self.assertIsNone(eng.prefetch_take(key), '过期直链必须丢弃（签名会失效）')

    def test_prefetch_key_separates_quality_and_source(self):
        song = {'name': 'C', 'singer': 'S', 'source': 'kw'}
        k1 = eng.prefetch_cache_key(song, 'kw', 'flac')
        k2 = eng.prefetch_cache_key(song, 'kw', '320k')
        k3 = eng.prefetch_cache_key(song, 'wy', 'flac')
        self.assertEqual(len({k1, k2, k3}), 3, '不同音质/音源不能共用一份缓存')

    def test_search_cache_roundtrip(self):
        eng.search_cache_store('D', 'S', [{'url': 'http://x/3.mp3', 'name': 'D', 'singer': 'S'}])
        got = eng.search_cache_take('D', 'S')
        self.assertEqual(len(got), 1)
        # 搜索结果可重复取用（与预取不同：它代表「搜过这件事」，可复用一段时间）
        self.assertIsNotNone(eng.search_cache_take('D', 'S'))

    def test_search_cache_expires(self):
        eng.search_cache_store('E', 'S', [{'url': 'http://x/4.mp3'}])
        with eng._PREFETCH_LOCK:
            ts, cands = eng._SEARCH_CACHE[('E', 'S')]
            eng._SEARCH_CACHE[('E', 'S')] = (ts - eng._SEARCH_TTL - 1, cands)
        self.assertIsNone(eng.search_cache_take('E', 'S'))

    def test_prefetch_clear_empties_both(self):
        song = {'name': 'F', 'singer': 'S', 'source': 'kw'}
        eng.prefetch_store(eng.prefetch_cache_key(song, 'kw', 'flac'), [{'url': 'http://x/5.flac'}])
        eng.search_cache_store('G', 'S', [{'url': 'http://x/6.mp3'}])
        eng.prefetch_clear()
        self.assertIsNone(eng.prefetch_take(eng.prefetch_cache_key(song, 'kw', 'flac')))
        self.assertIsNone(eng.search_cache_take('G', 'S'))

    def test_song_budget_shortened_to_90(self):
        """单首预算 150s → 90s（作者要求：冷门歌更快判失败进清单）。"""
        self.assertEqual(eng.SONG_TIME_BUDGET, 90)


class Round3SpeedTest(unittest.TestCase):
    """第三轮提速的四项改动（2026-11-29）。

    作者实测：233 首歌单、16 并发，取链 40–99s/首，且大量 502/SSL 失败
    把并发窗口从 16 压到 8。本轮针对：代理、退避、档位串行、并发误降。
    """

    def test_audio_download_bypasses_proxy(self):
        """音频直链必须走忽略代理的 opener（Clash 系统代理是 502 的来源）。

        断言的是**效果**而不是实现细节：opener 里不能存在任何会生效的代理配置。
        实测结论（Python 3.13）：build_opener(ProxyHandler({})) 产出的 opener
        handlers 里根本没有 ProxyHandler —— 没有代理处理器 = 请求直连，
        正是我们要的；而标准 urlopen 会带上 ProxyHandler(getproxies())。
        """
        import os
        old = {k: os.environ.get(k) for k in ('http_proxy', 'https_proxy',
                                              'HTTP_PROXY', 'HTTPS_PROXY')}
        try:
            # 关键：把代理变量设上，验证直连 opener 不受影响
            for k in old:
                os.environ[k] = 'http://127.0.0.1:7896'
            opener = eng._direct_opener()
            active = [h for h in opener.handlers
                      if getattr(h, 'proxies', None)]
            self.assertEqual(active, [],
                             '不带生效的代理处理器，才说明语音下载会直连')
            # 对照：标准 opener 在这种情况下会带上代理配置
            import urllib.request
            std = urllib.request.build_opener()
            std_active = [h for h in std.handlers if getattr(h, 'proxies', None)]
            self.assertTrue(std_active, '标准 opener 应当带代理处理器（说明测试环境有效）')
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_direct_opener_is_reused(self):
        """opener 要复用，不要每次下载都重建（每首歌会建很多连接）。"""
        self.assertIs(eng._direct_opener(), eng._direct_opener())

    def test_url_retry_backoff_is_short(self):
        """取链重试不再睡 3s/8s：用极短退避。"""
        import inspect
        src = inspect.getsource(eng.UrlServer.get_urls)
        self.assertNotIn('time.sleep(3 if attempt == 0 else 8)', src,
                         '旧的 3s/8s 固定睡眠必须已被移除')
        self.assertIn('time.sleep(0.15 if attempt == 0 else 0.4)', src)

    def test_easy_songs_come_first(self):
        """难点歌（版本词/上次失败过）排到队尾，其余保持原顺序。"""
        with tempfile.TemporaryDirectory() as td:
            songs = [
                {'name': '普通歌A', 'singer': 'S', 'source': 'kw'},
                {'name': '歌B (消音伴奏)', 'singer': 'S', 'source': 'kw'},
                {'name': '普通歌C', 'singer': 'S', 'source': 'kw'},
            ]
            ordered = eng.order_songs_easy_first(songs, td)
            self.assertEqual([s['name'] for s in ordered],
                             ['普通歌A', '普通歌C', '歌B (消音伴奏)'],
                             '带版本词的难歌要排到队尾，且稳定排序不打乱其余顺序')

    def test_previously_failed_song_goes_last(self):
        with tempfile.TemporaryDirectory() as td:
            # 写一份失败清单，模拟「上次失败过」
            eng.write_failed_file(td, [{'name': '难歌X', 'singer': 'S',
                                        'source': 'kw', 'error': 'boom'}])
            songs = [
                {'name': '难歌X', 'singer': 'S', 'source': 'kw'},
                {'name': '普通歌Y', 'singer': 'S', 'source': 'kw'},
            ]
            ordered = eng.order_songs_easy_first(songs, td)
            self.assertEqual([s['name'] for s in ordered], ['普通歌Y', '难歌X'],
                             '失败过的歌应排到最后')

    def test_order_is_noop_on_clean_list(self):
        with tempfile.TemporaryDirectory() as td:
            songs = [{'name': f'歌{i}', 'singer': 'S'} for i in range(5)]
            self.assertEqual([s['name'] for s in eng.order_songs_easy_first(songs, td)],
                             [s['name'] for s in songs])

    def test_concurrency_not_throttled_by_cdn_failures(self):
        """失败率 37–40% 时不应把并发窗口压到 8（502/SSL 不是拥塞信号）。"""
        import inspect
        src = inspect.getsource(eng.run_download)
        self.assertNotIn('if fail_rate > 0.35:', src,
                         '旧的 0.35 阈值会把窗口一路压到下限')
        self.assertIn('if fail_rate > 0.6:', src)
        self.assertIn('max(8, cur_window - 2)', src)


class FailureReasonClassifyTest(unittest.TestCase):
    """失败原因归类（作者要求：失败要知道为什么、该怎么办）。

    实测依据（2026-11-29，233 首歌单，22 首失败）：约 14 首是音源超时
    （二次重试后多数成功），其余是网关超时与内容校验不符。
    这三类处置方式完全不同，混在一句「失败」里用户无法行动。
    """

    def test_source_timeout(self):
        err = ('wy: flac: 所有音源均未返回可用链接（helloworld.js: 平台排队超时; '
               'K×H测试.js: 取链接超时）')
        self.assertEqual(eng.classify_failure_reason(err), 'source_timeout')

    def test_gateway_timeout_wins_over_word_timeout(self):
        """「HTTP Error 504: Gateway Time-out」里也有「超时/Time-out」字样，
        必须先判成网关超时，否则归类会被吃掉。"""
        err = 'kw: flac: 下载失败: 分片下载失败: HTTP Error 504: Gateway Time-out'
        self.assertEqual(eng.classify_failure_reason(err), 'gateway_timeout')

    def test_bad_gateway(self):
        err = 'kg: flac: 下载失败: 分片下载失败: HTTP Error 502: Bad Gateway'
        self.assertEqual(eng.classify_failure_reason(err), 'gateway_timeout')

    def test_ssl_eof_is_gateway(self):
        err = ('分片下载失败: <urlopen error [SSL: UNEXPECTED_EOF_WHILE_READING] '
               'EOF occurred in violation of protocol>')
        self.assertEqual(eng.classify_failure_reason(err), 'gateway_timeout')

    def test_content_mismatch(self):
        self.assertEqual(
            eng.classify_failure_reason('flac: 时长校验失败(预期04:29，容差±1.0s)'),
            'content_mismatch')
        self.assertEqual(
            eng.classify_failure_reason('flac: 歌手不符(疑似翻唱版)'),
            'content_mismatch')

    def test_quality_low(self):
        self.assertEqual(eng.classify_failure_reason('tx: flac: 音质不达标(低于 flac)'),
                         'quality_low')

    def test_no_candidate(self):
        self.assertEqual(
            eng.classify_failure_reason('按名搜索: 跨源无合格候选（丢弃 2 条：…）'),
            'no_candidate')

    def test_budget(self):
        self.assertEqual(eng.classify_failure_reason('单曲时间预算耗尽'), 'budget')

    def test_empty_is_other(self):
        self.assertEqual(eng.classify_failure_reason(''), 'other')
        self.assertEqual(eng.classify_failure_reason(None), 'other')

    def test_summarize_groups_and_sorts(self):
        items = [
            ('A', 'S', '取链接超时'),
            ('B', 'S', '取链接超时'),
            ('C', 'S', 'HTTP Error 502: Bad Gateway'),
            ('D', 'S', '时长校验失败(预期03:00，容差±15s)'),
        ]
        buckets = eng.summarize_failures(items)
        self.assertEqual(list(buckets.keys())[0], 'source_timeout',
                         '数量最多的原因要排第一')
        self.assertEqual(len(buckets['source_timeout']), 2)

    def test_format_summary_is_human_readable(self):
        lines = eng.format_failure_summary([
            ('歌一', 'S', '取链接超时'),
            ('歌二', 'S', 'HTTP Error 504: Gateway Time-out'),
        ])
        self.assertTrue(lines[0].startswith('失败原因归类（共 2 首）'))
        self.assertTrue(any('音源侧不可用' in line for line in lines))
        self.assertTrue(any('网关超时' in line for line in lines))

    def test_format_summary_empty(self):
        self.assertEqual(eng.format_failure_summary([]), [])


class TempDirDetectionTest(unittest.TestCase):
    """落点是否在系统临时目录——判定必须准，否则横幅会误导。

    作者实测的截图：实际落点是仓库目录，横幅却两次提示
    「在临时目录下，清理磁盘时可能被删除」。来源有两个（引擎 reason +
    前端按 inTemp 渲染），已经统一成单一来源；这里锁住判定本身。
    """

    def test_repo_dir_is_not_temp(self):
        """仓库里的下载目录不是临时目录（截图里的真实路径）。"""
        self.assertFalse(eng._is_under_temp(
            r"C:\Users\God Know\Documents\code\lx-music-download\落雪下载数据\engine\downloads"))

    def test_real_temp_dir_is_temp(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertTrue(eng._is_under_temp(td))

    def test_sibling_with_shared_prefix_is_not_temp(self):
        """C:\\TempX 不能因为 startswith('C:\\Temp') 被判成临时目录。"""
        root = os.path.join(tempfile.gettempdir())
        sibling = root.rstrip('\\/') + 'XYZ'
        self.assertFalse(eng._is_under_temp(sibling))

    def test_temp_subdir_is_temp(self):
        with tempfile.TemporaryDirectory() as td:
            sub = os.path.join(td, 'a', 'b')
            os.makedirs(sub, exist_ok=True)
            self.assertTrue(eng._is_under_temp(sub))

    def test_location_marker_uses_real_temp_flag(self):
        """marker 的 inTemp 必须来自实际落点，而不是用户设置的目录。"""
        with tempfile.TemporaryDirectory() as td:
            in_tmp = json.loads(
                eng.build_location_marker('D:/Music', td, '指定的下载目录不可写')
                .split(' ', 1)[1])
            self.assertTrue(in_tmp['inTemp'])
            not_tmp = json.loads(
                eng.build_location_marker(r'C:\Users\x\Music', r'C:\Users\x\Music')
                .split(' ', 1)[1])
            self.assertFalse(not_tmp['inTemp'])

    def test_reason_no_longer_claims_temp(self):
        """引擎 reason 里不该再自带「备用位置在临时目录下」——
        那句话只能由前端按 inTemp 渲染，否则两处来源会打架。"""
        import inspect
        src = inspect.getsource(eng.pick_writable_download_dir)
        self.assertNotIn('备用位置在临时目录下', src)


class DbTempCopyFallbackTest(unittest.TestCase):
    """数据库被占用时的「复制到临时目录再打开」兜底。

    背景（2026-11-29 作者实测）：打包版报 lx.data.db
    「打不开（unable to open database file）」，同一份库用系统 Python
    跑同一个引擎却正常，几分钟后再试也正常 → 是**瞬时独占占用**，
    不是文件损坏。复制一份再读能绕开占用。
    """

    def _make_db(self, path):
        import sqlite3 as s
        conn = s.connect(path)
        conn.execute('CREATE TABLE t (v TEXT)')
        conn.execute("INSERT INTO t VALUES ('hi')")
        conn.commit()
        conn.close()

    def test_temp_copy_is_readable_and_cached(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, 'lx.data.db')
            self._make_db(src)
            copy1 = eng.db_temp_copy(src)
            self.assertTrue(os.path.exists(copy1))
            import sqlite3 as s
            conn = s.connect(copy1)
            try:
                self.assertEqual(conn.execute('SELECT v FROM t').fetchone()[0], 'hi')
            finally:
                conn.close()
            # 同一源只复制一次（否则每次读歌单都复制几十 MB）
            self.assertEqual(eng.db_temp_copy(src), copy1)

    def test_copy_removed_on_process_exit_only_for_own_directory(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / 'input.db'
            self._make_db(str(src))
            neighbor = Path(td) / 'lx-db-other'
            neighbor.mkdir()
            subprocess.run([sys.executable, '-c', (
                'import sys, tempfile, lx_music_downloader as eng; '
                'tempfile.tempdir=sys.argv[1]; eng.db_temp_copy(sys.argv[2])'
            ), td, str(src)], cwd=Path(eng.__file__).parent, check=True)
            self.assertEqual(set(Path(td).iterdir()), {neighbor, src})

    def test_copy_failure_removes_partial_directory(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.object(tempfile, 'tempdir', td):
            with self.assertRaises(OSError):
                eng.db_temp_copy(Path(td) / 'missing.db')
            self.assertEqual(list(Path(td).iterdir()), [])

    def test_connect_falls_back_to_copy_when_direct_open_fails(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, 'blocked.db')
            self._make_db(src)
            real_connect = eng.sqlite3.connect
            calls = {'n': 0}

            def fake_connect(target, *a, **kw):
                # 前 3 次（直连重试）全部失败，模拟被独占占用
                if 'blocked.db' in str(target) and 'lx-db-' not in str(target):
                    calls['n'] += 1
                    raise eng.sqlite3.OperationalError('unable to open database file')
                return real_connect(target, *a, **kw)

            eng.sqlite3.connect = fake_connect
            try:
                conn = eng._connect_db_ro(src, retries=2)
                try:
                    self.assertEqual(conn.execute('SELECT v FROM t').fetchone()[0], 'hi')
                finally:
                    conn.close()
                self.assertGreaterEqual(calls['n'], 2, '应当先走过直连重试')
            finally:
                eng.sqlite3.connect = real_connect

    def test_probe_reports_ok_via_copy(self):
        """probe_db_readable 在直连失败时也应判为可用（走副本）。"""
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, 'x.db')
            self._make_db(src)
            real_connect = eng.sqlite3.connect

            def fake_connect(target, *a, **kw):
                if 'lx-db-' not in str(target):
                    raise eng.sqlite3.OperationalError('unable to open database file')
                return real_connect(target, *a, **kw)

            eng.sqlite3.connect = fake_connect
            try:
                ok, reason = eng.probe_db_readable(src)
                self.assertTrue(ok, f'应通过副本判定可用，实际: {reason}')
            finally:
                eng.sqlite3.connect = real_connect


class IntervalSecondsTest(unittest.TestCase):
    """时长解析必须同时认「MM:SS」与「秒数」。

    GUI 搜索页的 interval 是秒数（Rust 侧 Option<f64>），单曲下载时原样
    传给引擎。旧实现只认冒号格式，遇到数字返回 None，
    而 verify_duration 在 expected 为 None 时**直接放行**——
    等于时长校验静默失效，翻唱版与错歌能混过第一关。
    """

    def test_colon_formats(self):
        self.assertEqual(eng.interval_to_seconds('04:29'), 269.0)
        self.assertEqual(eng.interval_to_seconds('3:45.5'), 225.5)
        self.assertEqual(eng.interval_to_seconds('00:03:45'), 225.0)

    def test_plain_numbers_are_seconds(self):
        for v in (269, 269.0, '269', '269.0'):
            with self.subTest(v=v):
                self.assertEqual(eng.interval_to_seconds(v), 269.0)

    def test_invalid_inputs_return_none(self):
        for v in ('', None, 'abc', 0, -5, '0', True, False):
            with self.subTest(v=v):
                self.assertIsNone(eng.interval_to_seconds(v))

    def test_verify_duration_actually_runs_for_numeric_interval(self):
        """传数字时校验必须真的执行，而不是走「无法校验就放行」。"""
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'song.mp3'
            make_mp3(p, seconds=4, bitrate_kbps=320)
            # 期望 4 秒（数字形态）：应通过
            self.assertTrue(eng.verify_duration(p, 4))
            # 期望 60 秒：必须拒绝。旧实现这里会返回 True（放行）
            self.assertFalse(eng.verify_duration(p, 60),
                             '数字 interval 也必须参与校验')


class MultiArtistMatchTest(unittest.TestCase):
    """多歌手标签必须按分隔符拆开比对。

    很多文件把多位歌手放进同一个 artist 字段（"水瀬いのり、久保ユリカ"）。
    若只拆预期、不拆标签，两个单人都匹配不上，同一首歌会因
    「标签里歌手顺序不同」被判成翻唱版而拒收。
    """

    def _match(self, tag, expected):
        with mock.patch.object(eng, 'read_artist_tag', return_value=[tag]):
            return eng.artist_matches_downloaded('x', expected)

    def test_single_artist(self):
        self.assertTrue(self._match('久保ユリカ', '久保ユリカ'))

    def test_composite_tag_either_order(self):
        for tag in ('久保ユリカ、水瀬いのり', '水瀬いのり、久保ユリカ'):
            with self.subTest(tag=tag):
                self.assertTrue(self._match(tag, '久保ユリカ、水瀬いのり'))

    def test_different_separators(self):
        self.assertTrue(self._match('水瀬いのり/久保ユリカ', '久保ユリカ、水瀬いのり'))
        self.assertTrue(self._match('水瀬いのり, 久保ユリカ', '久保ユリカ、水瀬いのり'))

    def test_collab_with_single_main_artist_tag_is_accepted(self):
        """合作曲只标主唱一人应通过。

        实测样本：预期「林俊杰、G.E.M. 邓紫棋」，FLAC 文件标签只有「林俊杰」，
        时长 280.1s 与预期 280s 完全吻合——内容正确，此前却因
        「少一位歌手」被判成翻唱版而被拒。
        """
        self.assertTrue(self._match('林俊杰', '林俊杰、G.E.M. 邓紫棋'))

    def test_han_variants_are_tolerated(self):
        """日文汉字与简体异体字是同一人，不能判成翻唱。

        实测 `平野綾` vs `平野绫`：文件时长 279.1s 与预期 04:38 完全吻合，
        内容正确，却因字形不同被拒。
        """
        self.assertTrue(self._match('平野綾', '平野绫'))
        self.assertTrue(self._match('平野绫', '平野綾'))

    def test_trailing_punctuation_is_tolerated(self):
        """实测 `吐息.` vs `吐息`：同一歌手，尾随句点不该影响判断。"""
        self.assertTrue(self._match('吐息.', '吐息'))
        self.assertTrue(self._match('吐息', '吐息.'))

    def test_unrelated_artist_is_rejected(self):
        """与预期毫无交集仍要拒绝（真翻唱）。"""
        self.assertFalse(self._match('RyaVocal', '周杰伦'))
        self.assertFalse(self._match('某某翻唱', '久保ユリカ、水瀬いのり'))

    def test_completely_different_is_rejected(self):
        self.assertFalse(self._match('邓紫棋', '周杰伦'))

    def test_extra_guest_is_accepted(self):
        """标签多了嘉宾但包含预期歌手 -> 应通过（否则会误杀大量正常歌曲）。"""
        self.assertTrue(self._match('周杰伦、费玉清', '周杰伦'))

    def test_no_tags_is_permissive(self):
        with mock.patch.object(eng, 'read_artist_tag', return_value=[]):
            self.assertTrue(eng.artist_matches_downloaded('x', '周杰伦'))


class ConfigPersistenceTest(unittest.TestCase):
    """GUI 与命令行共用同一份配置文件；min_quality 必须能存能读。

    之前 GUI 的设置全是易失的 useState，重启全部丢失；
    而引擎配置里连 min_quality 这个键都没有，--min-quality 的默认值
    是写死的 320k，用户改完下次启动又回到 320k。
    """

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.cfg = Path(self.td.name) / 'cfg.json'
        self._orig = eng.CONFIG_PATH
        eng.CONFIG_PATH = self.cfg
        self.addCleanup(lambda: setattr(eng, 'CONFIG_PATH', self._orig))

    def test_defaults_include_min_quality(self):
        cfg = eng.load_config()
        self.assertIn('min_quality', cfg)
        self.assertIn(cfg['min_quality'], ('128k', '192k', '320k', 'flac', 'flac24bit'))

    def test_preview_settings_do_not_move_desktop_database(self):
        root = Path(self.td.name)
        preview = root / '落雪下载数据' / 'update-preview'
        roaming = root / 'Roaming'
        db = roaming / 'lx-music-desktop' / 'LxDatas' / 'lx.data.db'
        db.parent.mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(db)) as conn:
            make_playlist_schema(conn)
        env = dict(os.environ, APPDATA=str(roaming), LX_DOWNLOADER_PREVIEW_DIR=str(preview))
        # 新进程会按实际启动顺序从环境中初始化配置和候选目录。
        result = subprocess.run(
            [sys.executable, '-c', (
                'import json, lx_music_downloader as eng; '
                'print(json.dumps([str(eng.CONFIG_PATH), eng.USER_SOURCES_DIR, '
                'eng.detect_database(), eng.DB_PATH_CANDIDATES[0]]))'
            )], cwd=Path(eng.__file__).parent, env=env, capture_output=True, check=True,
        )
        self.assertEqual(json.loads(result.stdout), [
            str(preview / 'lx-downloader-config.json'), str(preview / 'lx-downloader-sources'),
            str(db), str(db),
        ])

    def test_auto_database_ignores_missing_preview_path_and_keeps_manual_path(self):
        self.assertEqual(eng.load_config()['db'], '')
        old = Path(self.td.name) / 'update-preview' / 'lx-music-desktop' / 'LxDatas' / 'lx.data.db'
        eng.save_config({'db': str(old), 'workers': 5})
        config = eng.load_config()
        self.assertEqual(config['db'], '')
        self.assertEqual(config['workers'], 5)
        old.parent.mkdir(parents=True)
        old.touch()
        self.assertEqual(eng.load_config()['db'], str(old))
        eng.save_config({'db': str(self.cfg.with_suffix('.lxmc'))})
        self.assertEqual(eng.load_config()['db'], str(self.cfg.with_suffix('.lxmc')))

    def test_save_and_reload_min_quality(self):
        cfg = eng.load_config()
        cfg['min_quality'] = '192k'
        cfg['workers'] = 5
        eng.save_config(cfg)
        again = eng.load_config()
        self.assertEqual(again['min_quality'], '192k')
        self.assertEqual(again['workers'], 5)

    def test_unknown_keys_are_ignored_on_load(self):
        """配置文件里混入未知键不应影响读取（也便于向前兼容）。"""
        eng.save_config({'quality': 'flac', 'bogus': 1})
        cfg = eng.load_config()
        self.assertEqual(cfg['quality'], 'flac')
        self.assertNotIn('bogus', cfg)

    def test_corrupt_config_falls_back_to_defaults(self):
        self.cfg.write_text('{not json', encoding='utf-8')
        cfg = eng.load_config()
        self.assertIn('quality', cfg)
        self.assertIn('min_quality', cfg)


class UpgradeExistingTest(unittest.TestCase):
    """已有低音质文件时，可选用 --upgrade-existing 触发重新下载。

    默认「存在即跳过」是为了避免重复下载；但用户把音质从 320k 调到 flac 后，
    旧的低码率文件会让这首歌永远不再被下载——想升级也升不了。
    """

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.dir = Path(self.td.name)
        eng.reset_dir_index()
        self.addCleanup(eng.reset_dir_index)

    def test_existing_low_quality_detected_as_insufficient(self):
        p = self.dir / '歌手 - 歌名.mp3'
        make_mp3(p, bitrate_kbps=128)
        eng.reset_dir_index()
        self.assertTrue(eng.verify_quality(p, '128k'))
        self.assertFalse(eng.verify_quality(p, '320k'),
                         '128k 文件不该满足 320k 请求')
        self.assertFalse(eng.verify_quality(p, 'flac'))

    def test_existing_high_quality_satisfies_lower_request(self):
        p = self.dir / '歌手 - 歌名.mp3'
        make_mp3(p, bitrate_kbps=320)
        eng.reset_dir_index()
        # 320k 文件满足 320k 与 128k 的请求（更高音质永远通过）
        self.assertTrue(eng.verify_quality(p, '320k'))
        self.assertTrue(eng.verify_quality(p, '128k'))

    def test_detect_actual_quality_used_for_logging(self):
        p = self.dir / '歌手 - 歌名.mp3'
        make_mp3(p, bitrate_kbps=128)
        self.assertEqual(eng.detect_actual_quality(p), '128k')

    def test_upgrade_flag_exists_in_parser(self):
        """参数必须存在于 CLI（GUI/脚本可直接使用）。"""
        src = Path(eng.__file__).read_text(encoding='utf-8')
        self.assertIn('--upgrade-existing', src)


class ProbeSampleSizeTest(unittest.TestCase):
    """探测读取量必须精确等于 sample_bytes。

    原先固定 read(64KB)，sample_bytes=1（只取 Content-Range 的场合）
    也会把 64KB 整段拉下来，白白浪费带宽——而这是每首歌都要走一次的分支。
    """

    BODY = bytes(range(256)) * 2000

    def setUp(self):
        import http.server
        import threading
        body = self.BODY

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def do_GET(self):
                rng = self.headers.get('Range')
                m = re.match(r'bytes=(\d+)-(\d*)', rng) if rng else None
                s = int(m.group(1))
                e = int(m.group(2)) if m.group(2) else len(body) - 1
                e = min(e, len(body) - 1)
                data = body[s:e + 1]
                self.send_response(206)
                self.send_header('Content-Type', 'audio/mpeg')
                self.send_header('Content-Range', f'bytes {s}-{e}/{len(body)}')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(('127.0.0.1', 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.url = f'http://127.0.0.1:{srv.server_port}/f.mp3'

    def test_reads_exactly_requested_bytes(self):
        for sb in (1, 100, 65536):
            with self.subTest(sample_bytes=sb):
                _, _, head = eng._probe_size_and_speed(
                    self.url, {'User-Agent': 't'}, 10, sample_bytes=sb)
                self.assertEqual(len(head), sb)
                self.assertEqual(head, self.BODY[:sb])

    def test_reports_total_size(self):
        size, _, _ = eng._probe_size_and_speed(self.url, {'User-Agent': 't'}, 10)
        self.assertEqual(size, len(self.BODY))


class NameSearchStaticTest(unittest.TestCase):
    """按名搜索的关键约束（静态检查，避免只靠人工记）。

    这些点都踩过坑：并行化、来源多样性、oiapi 双档位。
    """

    @classmethod
    def setUpClass(cls):
        cls.src = Path(eng.__file__).with_name('lx_url_server.js').read_text(encoding='utf-8')

    def test_quality_fetch_is_parallel(self):
        """音质档取链必须并行；串行会把 15s 搜索预算烧光。"""
        self.assertIn('getUrlsForQualities', self.src)
        # 不应再有「for qi 里 await getUrlFromSourceEntry」的串行写法
        self.assertNotIn('await(getUrlFromSourceEntry(entry, hitSource, musicInfo, q)', self.src)

    def test_candidate_sources_must_be_diverse(self):
        """候选不能全靠同一个音源刷满，否则该源失效时兜底失效。"""
        self.assertIn('seenVia', self.src)
        self.assertIn('diverseEnough', self.src)

    def test_kuwo_fallback_requests_lossless_too(self):
        """oiapi 酷我 br=1 是无损、br=5 是 320k，两档都要请求。"""
        self.assertIn('br=${br}', self.src)
        # 必须同时出现 1 和 5 两档
        self.assertRegex(self.src, r'kwUrl\(1\)')
        self.assertRegex(self.src, r'kwUrl\(5\)')

    def test_encrypted_urls_filtered_in_search(self):
        """搜索兜底也必须过滤加密容器，否则下层必然失败。"""
        self.assertIn('urlLooksEncrypted', self.src)


class InflightDedupTest(unittest.TestCase):
    """同一首歌的多条记录不能并发下载。

    歌单里同一首曲子常有多条平台记录（kw/wy/tx 各一份）。它们会被调度器
    同时派发给不同 worker，而每个 worker 用「磁盘上是否已存在」判重时
    目录里都还没有，于是同一首歌被并行下载多遍。
    实测本机 804 条记录里有 53 组「同名同歌手、id 不同」。
    """

    def test_inflight_set_is_thread_safe_container(self):
        self.assertIsInstance(eng._inflight_songs, set)
        self.assertIsNotNone(eng._inflight_lock)

    def test_same_key_cannot_be_claimed_twice(self):
        """占位语义：同一个键在同一时刻只能被一个任务拿到。"""
        eng._inflight_songs.clear()
        key = eng._failed_key({'name': '水手', 'singer': '郑智化'})
        with eng._inflight_lock:
            first = key not in eng._inflight_songs
            if first:
                eng._inflight_songs.add(key)
        with eng._inflight_lock:
            second = key not in eng._inflight_songs
        self.assertTrue(first, '第一次应能占位')
        self.assertFalse(second, '同键第二次必须拿不到')
        eng._inflight_songs.clear()

    def test_different_songs_do_not_block_each_other(self):
        eng._inflight_songs.clear()
        a = eng._failed_key({'name': '水手', 'singer': '郑智化'})
        b = eng._failed_key({'name': '晴天', 'singer': '周杰伦'})
        self.assertNotEqual(a, b)
        eng._inflight_songs.clear()

    def test_key_normalizes_whitespace_and_case(self):
        """占位键必须用严格归一化，否则「水手」与「水手 」会各占一份。"""
        a = eng._failed_key({'name': 'Smooth Criminal', 'singer': 'Michael Jackson'})
        b = eng._failed_key({'name': 'smooth criminal ', 'singer': 'michael jackson'})
        self.assertEqual(a, b)


class SpeedSampleGuardTest(unittest.TestCase):
    """样本太小时算出的速度不可用于分片决策。

    sample_bytes=1（只为读 Content-Range）时，「1 字节 / 整个往返耗时」
    会把连接建立时间算进分母，得出 6 字节/秒 这种荒谬值。
    这种速度一旦被 _choose_parts 采用，会误判成「被限速」而强制分片。
    """

    BODY = bytes(range(256)) * 4000

    def test_tiny_sample_returns_no_speed(self):
        import http.server
        import threading
        body = self.BODY

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def do_GET(self):
                rng = self.headers.get('Range')
                m = re.match(r'bytes=(\d+)-(\d*)', rng) if rng else None
                s = int(m.group(1))
                e = int(m.group(2)) if m.group(2) else len(body) - 1
                e = min(e, len(body) - 1)
                data = body[s:e + 1]
                self.send_response(206)
                self.send_header('Content-Type', 'audio/mpeg')
                self.send_header('Content-Range', f'bytes {s}-{e}/{len(body)}')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(('127.0.0.1', 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        url = f'http://127.0.0.1:{srv.server_port}/f.mp3'

        size, speed, head = eng._probe_size_and_speed(url, {'User-Agent': 't'}, 10, sample_bytes=1)
        self.assertEqual(size, len(body), '总大小仍然要拿到')
        self.assertIsNone(speed, '1 字节样本不能给出可用速度')
        self.assertEqual(len(head), 1)

    def test_normal_sample_still_reports_speed(self):
        self.assertIsNotNone(eng._choose_parts(10 * 1024 * 1024, None))
        # None 速度时保守取 4 片（原行为不能变）
        self.assertEqual(eng._choose_parts(10 * 1024 * 1024, None), 4)
        self.assertEqual(eng._choose_parts(500 * 1024, None), 1)


class Range416RecoveryTest(unittest.TestCase):
    """残留 .part 比实际内容长时，断点续传会触发 416。

    典型成因：上次下的是另一个更大的文件、链接换成了更短的版本、
    或上次断流写入了超出总长的数据。不处理的话整首歌直接判失败
    （用户日志里反复出现 `HTTP Error 416: Request Range Not Satisfiable`）。
    正确做法：丢掉残留、从 0 重下。
    """

    BODY = bytes(range(256)) * 4000    # ~1MB

    def _server(self):
        import http.server
        import threading
        body = self.BODY

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def do_GET(self):
                rng = self.headers.get('Range')
                m = re.match(r'bytes=(\d+)-(\d*)', rng) if rng else None
                if m:
                    s = int(m.group(1))
                    if s >= len(body):
                        # 起点越界：按 HTTP 规范回 416
                        self.send_response(416)
                        self.send_header('Content-Length', '0')
                        self.end_headers()
                        return
                    e = int(m.group(2)) if m.group(2) else len(body) - 1
                    e = min(e, len(body) - 1)
                    data = body[s:e + 1]
                    self.send_response(206)
                    self.send_header('Content-Type', 'audio/mpeg')
                    self.send_header('Content-Range', f'bytes {s}-{e}/{len(body)}')
                    self.send_header('Content-Length', str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                else:
                    self.send_response(200)
                    self.send_header('Content-Type', 'audio/mpeg')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(('127.0.0.1', 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f'http://127.0.0.1:{srv.server_port}/f.mp3'

    def test_oversized_leftover_recovers(self):
        url = self._server()
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'a.part'
            p.write_bytes(b'Z' * (len(self.BODY) + 5000))   # 残留比实际长
            with mock.patch.object(eng, 'is_safe_http_url', return_value=True):
                eng.download_file(url, p, retries=0)
            self.assertEqual(p.read_bytes(), self.BODY)

    def test_normal_resume_still_works(self):
        url = self._server()
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'b.part'
            p.write_bytes(self.BODY[:300000])               # 正常半成品
            with mock.patch.object(eng, 'is_safe_http_url', return_value=True):
                eng.download_file(url, p, retries=0)
            self.assertEqual(p.read_bytes(), self.BODY)

    def test_fresh_download(self):
        url = self._server()
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'c.part'
            with mock.patch.object(eng, 'is_safe_http_url', return_value=True):
                eng.download_file(url, p, retries=0)
            self.assertEqual(p.read_bytes(), self.BODY)

    def test_server_rejecting_all_ranges_recovers(self):
        """有些 CDN/防盗链节点对**任何** Range 都回 416（哪怕从 0 开始）。

        之前的恢复逻辑限定 `existing > 0`，这种「全新下载也被 416 拒绝」
        的情况仍然直接判整首失败。现在统一去掉 Range 重试。
        """
        import http.server
        import threading
        body = self.BODY

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def do_GET(self):
                if self.headers.get('Range'):
                    self.send_response(416)
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'audio/mpeg')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(('127.0.0.1', 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        url = f'http://127.0.0.1:{srv.server_port}/f.mp3'
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'd.part'
            with mock.patch.object(eng, 'is_safe_http_url', return_value=True):
                eng.download_file(url, p, retries=0)
            self.assertEqual(p.read_bytes(), self.BODY)


class NonRetryableUrlErrorTest(unittest.TestCase):
    """确定性取链失败不该退避重试。

    get_urls 原先对所有错误都重试 3 次并退避（3s+8s），而桥接内部已有
    ~40s 预算，叠加后一首歌光取链接就要近两分钟（用户日志实测 109.8s /
    112.7s）。这些错误重试多少次结果都一样。
    """

    def test_constant_covers_known_deterministic_errors(self):
        for tag in ('加密格式不可用', '缺少 songId', '缺失歌曲标识',
                    '无法获取歌曲ID', 'block ip', '不支持的平台'):
            with self.subTest(tag=tag):
                self.assertIn(tag, eng.NON_RETRYABLE_URL_ERRORS)

    def test_retry_guard_stops_immediately(self):
        """命中确定性错误时，应该只发一次请求就返回。"""
        calls = []

        class FakeServer:
            def request(self, *a, **k):
                calls.append(1)
                return {'ok': False, 'error': '所有音源均未返回可用链接（K×H测试.js: 加密格式不可用）'}

        srv = eng.UrlServer.__new__(eng.UrlServer)
        # 直接借用真实方法，只替换 self.request
        srv.request = FakeServer().request
        with self.assertRaises(RuntimeError) as ctx:
            eng.UrlServer.get_urls(srv, 'kw', {}, 'flac')
        self.assertEqual(len(calls), 1, '确定性错误必须立即失败，不能重试')
        self.assertIn('加密格式', str(ctx.exception))

    def test_auth_error_is_not_retried_same_source(self):
        """鉴权/访问限制重试无意义：命中 retryable=false 时应立刻换源。"""
        calls = []

        class FakeServer:
            def request(self, *a, **k):
                calls.append(1)
                return {'ok': False, 'error': 'HTTP Error 403: Forbidden'}

        srv = eng.UrlServer.__new__(eng.UrlServer)
        srv.request = FakeServer().request
        with self.assertRaises(RuntimeError):
            eng.UrlServer.get_urls(srv, 'kw', {}, 'flac')
        self.assertEqual(len(calls), 1, '鉴权拒绝不能同源重试 3 次')

    def test_transient_error_still_retries(self):
        """瞬时错误（超时/限流）仍要重试，不能一刀切。"""
        calls = []

        class FakeServer:
            def request(self, *a, **k):
                calls.append(1)
                return {'ok': False, 'error': '取链接超时'}

        srv = eng.UrlServer.__new__(eng.UrlServer)
        srv.request = FakeServer().request
        with mock.patch.object(eng.time, 'sleep', return_value=None):
            with self.assertRaises(RuntimeError):
                eng.UrlServer.get_urls(srv, 'kw', {}, 'flac')
        self.assertEqual(len(calls), 3, '瞬时错误应重试满 3 次')


class RetryProgressTest(unittest.TestCase):
    """二次重试阶段也必须推进度事件。

    界面顶部的「成功/失败」数字完全来自 ##PROGRESS## 事件。原先重试阶段
    一次都不发，于是数字停在主循环结束时的值（用户看到「成功 185 失败 46」），
    而引擎最终汇总打印「成功 216 失败 15」——两边对不上，像是统计出错。
    """

    @classmethod
    def setUpClass(cls):
        cls.src = Path(eng.__file__).read_text(encoding='utf-8')

    def test_retry_loop_emits_progress(self):
        # 取出「二次重试」到「总结」之间的代码段
        start = self.src.index('开始二次重试')
        end = self.src.index('收尾时再推一次最终计数')
        block = self.src[start:end]
        self.assertIn('##PROGRESS##', block,
                      '重试循环里必须发进度，否则界面数字不会更新')

    def test_final_progress_after_retry(self):
        self.assertIn('finished', self.src)
        self.assertIn('收尾时再推一次最终计数', self.src)

    def test_progress_payload_has_expected_fields(self):
        # 界面读取 success/fail/skip/total/done
        for field in ("'success'", "'fail'", "'skip'", "'total'", "'done'"):
            with self.subTest(field=field):
                self.assertIn(field, self.src)


class NodeBridgeEnhancedDownloadTest(unittest.TestCase):
    """验证 Node 音源桥接中防假音质与兜底搜索的改进。"""

    @classmethod
    def setUpClass(cls):
        js_path = Path(__file__).resolve().parent.parent / 'lx_url_server.js'
        cls.js = js_path.read_text(encoding='utf-8')

    def test_sub128_url_detection(self):
        """必须能识别 C100/C200/C300 等超低码率流并过滤。"""
        self.assertIn('urlLooksSub128', self.js)

    def test_theme_subtitle_tolerance_in_name_match(self):
        """nameMatch 必须容忍影视/推广副标题，使酷我/网易带后缀的原版歌曲可命中。"""
        self.assertIn('stripThemeSubtitle', self.js)

    def test_qq_search_smartbox_fallback(self):
        """qqSearch 在旧 client_search_cp 接口 500 时必须有 smartbox 兜底。"""
        self.assertIn('smartbox_new.fcg', self.js)


class FailureCategoryV2Test(unittest.TestCase):
    """新的稳定失败错误码：分类要能指导用户「等一等还是换源」。"""

    def test_category_for_each_spec_code(self):
        cases = {
            'source_timeout': '取链接超时（平台排队）',
            'gateway_or_transport': '分片下载失败: HTTP Error 502: Bad Gateway',
            'auth_or_access_denied': 'HTTP Error 403: Forbidden',
            'unsupported_format_or_client_only': '加密格式不可用',
            'no_candidate': '跨源无合格候选（丢弃 0 条）',
            'candidate_rejected': '时长校验失败(预期 3:00)',
            'quality_unavailable': '音质不达标(低于 flac)',
            'expired_url': '直链已过期',
            'local_io': '下载目录不可写：C:\\Music',
            'budget_exhausted': '单曲时间预算耗尽',
            'unknown': '莫名其妙的错误',
        }
        for expected, text in cases.items():
            with self.subTest(expected=expected, text=text):
                self.assertEqual(eng.classify_failure_category(text), expected)

    def test_ordering_keeps_known_pitfalls(self):
        # 504 里也有「超时」二字：必须先判网关
        self.assertEqual(
            eng.classify_failure_category('下载失败: HTTP Error 504: Gateway Time-out'),
            'gateway_or_transport')
        # 外层「未返回可用链接」是套话，括号里「排队超时」才是真因
        self.assertEqual(
            eng.classify_failure_category(
                'wy: 所有音源均未返回可用链接（平台排队超时）'),
            'source_timeout')
        # 仅授权客户端是能力限制，不能算成需要重试的鉴权超时
        self.assertEqual(
            eng.classify_failure_category('仅支持当前已授权客户端'),
            'unsupported_format_or_client_only')
        # 下载阶段 timed out 是传输问题，不是音源排队超时
        self.assertEqual(
            eng.classify_failure_category('下载失败: timed out'),
            'gateway_or_transport')
        # 证书过期属于传输层问题，不能因含 expired 就误判成「下载直链过期」
        self.assertEqual(
            eng.classify_failure_category('hyw.js: certificate has expired'),
            'gateway_or_transport')

    def test_retryable_and_suggestion_are_explicit(self):
        detail = eng.classify_failure_detail('取链接超时')
        self.assertTrue(detail['retryable'])
        self.assertTrue(detail['suggestion'])
        detail = eng.classify_failure_detail('HTTP Error 403: Forbidden')
        self.assertFalse(detail['retryable'])
        self.assertTrue(detail['suggestion'])
        self.assertIn('播放器能播放', eng.PLAYBACK_VS_DOWNLOAD_NOTE)

    def test_empty_is_unknown(self):
        self.assertEqual(eng.classify_failure_category(''), 'unknown')
        self.assertEqual(eng.classify_failure_category(None), 'unknown')

    def test_svip_source_name_is_not_auth_limit(self):
        # 音源名「SVIP音源」里的 vip 不能被当成鉴权限制关键字（真实测试踩过：
        # 聚合错误文本被误判成 auth_or_access_denied，320k 档整个被跳过）。
        msg = ('kg: flac: 所有音源均未返回可用链接（006_[A]裤佬SVIP音源(二改整合版).js: '
               '平台排队超时; xinghai.js: 后端失败: 获取服务器令牌失败）')
        self.assertEqual(eng.classify_failure_category(msg), 'source_timeout')
        self.assertEqual(eng.classify_failure_detail('需要vip才能试听')['category'],
                         'auth_or_access_denied')


class RedactionTest(unittest.TestCase):
    """日志/诊断不能出现完整签名 URL、Cookie、token 或授权头。"""

    def test_signed_url_query_is_removed_but_host_kept(self):
        out = eng.redact_sensitive(
            '下载失败 https://cdn.example.com/a.flac?sign=SECRETSIG&expires=999')
        self.assertIn('cdn.example.com/a.flac', out)
        self.assertNotIn('SECRETSIG', out)
        self.assertNotIn('expires=999', out)
        self.assertIn('?<redacted>', out)

    def test_cookie_and_authorization_headers_are_redacted(self):
        out = eng.redact_sensitive(
            'Cookie: SESS=SECRET1; token=SECRET2\nAuthorization: Bearer SECRETTOKEN')
        self.assertNotIn('SECRET1', out)
        self.assertNotIn('SECRET2', out)
        self.assertNotIn('SECRETTOKEN', out)

    def test_token_query_and_jwt_are_redacted(self):
        out = eng.redact_sensitive('token=SECRET123&x=1 与 eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijklmnop')
        self.assertNotIn('SECRET123', out)
        self.assertNotIn('eyJhbGciOiJIUzI1NiJ9', out)

    def test_plain_error_text_is_unchanged(self):
        text = 'HTTP Error 504: Gateway Time-out'
        self.assertEqual(eng.redact_sensitive(text), text)

    def test_task_trace_records_stage_and_failure_detail(self):
        trace = eng.TaskTrace('1-primary', {'name': '歌', 'singer': 'S', 'source': 'kw'}, 'flac')
        trace.add_stage('linkFetch', 1.25)
        trace.add_candidates(3)
        trace.set_failure('取链接超时')
        data = trace.snapshot('fail')
        self.assertEqual(data['stagesMs']['linkFetch'], 1250.0)
        self.assertEqual(data['candidateCount'], 3)
        self.assertEqual(data['failureCategory'], 'source_timeout')
        self.assertTrue(data['retryable'])
        self.assertEqual(data['outcome'], 'fail')

    def test_percentile_linear_interpolation(self):
        self.assertEqual(eng._percentile([10, 20, 30, 40], 50), 25.0)
        self.assertEqual(eng._percentile([10, 20, 30, 40], 90), 37.0)
        self.assertIsNone(eng._percentile([], 50))


class SourceHealthTest(unittest.TestCase):
    """通过真实的 Python/Node 管道体检，只加载临时目录中的本机桩。"""

    def setUp(self):
        import http.server
        import threading
        self.node = shutil.which('node') or eng.find_node()
        if not self.node:
            self.skipTest('需要 node')
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.hits = []
        self.started = threading.Event()
        self.on_head = lambda path: None
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_HEAD(self):
                outer.hits.append(self.path)
                if self.path == '/waiting':
                    outer.started.set()
                outer.on_head(self.path)
                self.send_response(200)
                self.send_header('Content-Type', 'audio/mpeg')
                self.end_headers()

            def log_message(self, *args):
                pass

        srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.addCleanup(srv.server_close)
        threading.Thread(target=srv.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(srv.shutdown)
        self.base = f'http://127.0.0.1:{srv.server_port}'

    def write_sources(self, *scripts):
        for i, body in enumerate(scripts):
            (self.root / f'{i}.js').write_text(
                f"const base = '{self.base}';\nlx.on('request', async (arg) => {{ {body} }});",
                encoding='utf-8')

    def bridge(self, *scripts):
        self.write_sources(*scripts)
        server = eng.UrlServer(self.node, api_dir=str(self.root)).start()
        self.addCleanup(server.close)
        return server

    def test_managed_order_survives_restart_and_stays_out_of_custom_dirs(self):
        self.write_sources('return null;', 'return null;', 'return null;')
        primary = self.root / '.order.json'
        primary.write_text('["0.js", "1.js"]', encoding='utf-8')
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        backup = work / 'source-order' / '.order.json'
        backup.parent.mkdir(parents=True)
        saved = {'directory': str(self.root), 'order': ['2.js', '2.js', '.probe.json', '../0.js', '1.js']}
        backup.write_text(json.dumps(saved), encoding='utf-8')
        os.utime(primary, (1000, 1000))
        (self.root / '.probe.json').write_text('{}', encoding='utf-8')

        def loaded(managed):
            with mock.patch.object(eng.Path, 'cwd', return_value=work), \
                    mock.patch.object(eng, 'USER_SOURCES_DIR', str(managed)):
                server = eng.UrlServer(self.node, api_dir=str(self.root)).start()
            try:
                if managed == self.root and '--permission' in server.proc.args:
                    self.assertIn(f'--allow-fs-read={backup.resolve()}', server.proc.args)
                    self.assertNotIn(f'--allow-fs-read={work.resolve()}', server.proc.args)
                    self.assertNotIn(f'--allow-fs-read={backup.parent.resolve()}', server.proc.args)
                result = server.request('scanSources', songs=[{}])
                return [item['src'] for item in result['report'][0]['detail']]
            finally:
                server.close()

        self.assertEqual(loaded(self.root), ['2.js', '1.js', '0.js'])
        self.assertEqual(loaded(self.root / 'elsewhere'), ['0.js', '1.js', '2.js'])
        os.utime(backup, (1000, 1000))
        self.assertEqual(loaded(self.root), ['0.js', '1.js', '2.js'])
        saved['directory'] = str(self.root / 'other')
        backup.write_text(json.dumps(saved), encoding='utf-8')
        self.assertEqual(loaded(self.root), ['0.js', '1.js', '2.js'])
        backup.write_text('{', encoding='utf-8')
        self.assertEqual(loaded(self.root), ['0.js', '1.js', '2.js'])

    def test_explicit_order_beats_health_ranking_when_scheduling(self):
        (self.root / '.order.json').write_text('["1.js", "0.js"]', encoding='utf-8')
        (self.root / '.health.json').write_text('{"sources":{"0.js":{"ok":50}}}', encoding='utf-8')
        server = self.bridge("return base + '/zero';", "return base + '/one';")
        result = server.request('url', source='test', quality='320k', progressive=True)
        self.assertEqual(result['candidates'][0]['url'], self.base + '/one')

    def test_fast_source_releases_slot_before_slow_source_finishes(self):
        import threading
        # 前五个校验一直等到第七个源完成。只有第六个能先返回并让出槽位。
        refilled = threading.Event()
        slow_ready = threading.Event()

        def hold_slow(path):
            if path.startswith('/slow'):
                if sum(p.startswith('/slow') for p in self.hits) == 5:
                    slow_ready.set()
                refilled.wait(2)
            elif path == '/fast':
                slow_ready.wait(2)

        self.on_head = hold_slow
        server = self.bridge(*(f"return base + '/{name}';" for name in
                               ('slow0', 'slow1', 'slow2', 'slow3', 'slow4', 'fast', 'next')))
        events = []

        def on_event(line):
            events.append(json.loads(line))
            if events[-1]['name'] == '6.js':
                refilled.set()

        result = server.request('probeSources', probes=[{}], on_event=on_event)
        self.assertEqual(len(events), 7)
        self.assertEqual({e['name'] for e in events}, {f'{i}.js' for i in range(7)})
        self.assertEqual([e['event'] for e in events], ['probeProgress'] * 7)
        self.assertEqual([e['completedSources'] for e in events], list(range(1, 8)))
        self.assertTrue(all(e['totalSources'] == 7 for e in events))
        self.assertEqual([e['name'] for e in events[:2]], ['5.js', '6.js'])
        speeds = [s['speedMs'] for s in result['sources']]
        self.assertEqual(speeds, sorted(speeds))
        self.assertLess(max(speeds), 1400)

    def test_probe_handler_concurrency_stays_at_two_per_platform(self):
        import threading
        lock = threading.Lock()
        active = peak = 0

        def count_handlers(path):
            nonlocal active, peak
            if path != '/handler':
                return
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.15)
            with lock:
                active -= 1

        self.on_head = count_handlers
        script = "await fetch(base + '/handler', {method: 'HEAD'}); return base + '/shared';"
        server = self.bridge(*([script] * 7))
        result = server.request('probeSources', probes=[{'source': 'kw'}])
        self.assertEqual(self.hits.count('/handler'), 7)
        self.assertEqual(peak, 2)
        self.assertEqual([s['status'] for s in result['sources']], ['ok'] * 7)

    def test_probe_speed_excludes_waiting_for_other_handlers(self):
        slow = "await new Promise(r => setTimeout(r, 400)); return base + '/shared';"
        server = self.bridge(slow, slow, "return base + '/shared';")
        result = server.request('probeSources', probes=[{'source': 'kw'}])
        rows = result['sources']
        self.assertEqual([s['status'] for s in rows], ['ok'] * 3)
        self.assertEqual(rows[0]['name'], '2.js')
        self.assertLess(rows[0]['speedMs'], rows[1]['speedMs'] / 2)

    def test_probe_failures_release_slots_to_waiting_handlers(self):
        failing = "throw new Error('offline');"
        server = self.bridge(failing, failing, "return base + '/shared';")
        result = server.request('probeSources', probes=[{}])
        self.assertEqual([(s['name'], s['status']) for s in result['sources']],
                         [('2.js', 'ok'), ('0.js', 'dead'), ('1.js', 'dead')])

    def test_probe_cli_progress_stays_on_stderr_and_cache_matches_report(self):
        self.write_sources("return base + '/shared';", "return null;")
        proc = subprocess.run(
            [sys.executable, eng.__file__, '--probe-sources', '--api-dir', str(self.root),
             '--node', self.node],
            env=dict(os.environ, LX_DOWNLOADER_PREVIEW_DIR=str(self.root)),
            capture_output=True, encoding='utf-8', timeout=10, check=True,
        )
        self.assertEqual(len(proc.stdout.splitlines()), 1)
        report = json.loads(proc.stdout)
        self.assertEqual(report, json.loads((self.root / '.probe.json').read_text(encoding='utf-8')))
        self.assertEqual([s['status'] for s in report['sources']], ['ok', 'dead'])
        counts = re.findall(r'^\[体检\] 进度 (\d+/\d+) · ', proc.stderr, re.MULTILINE)
        self.assertEqual(counts, ['1/2', '2/2'])

    def test_probe_uses_engine_completion_time_when_cache_cannot_be_replaced(self):
        from types import SimpleNamespace
        self.write_sources('return null;')
        cache = self.root / '.probe.json'
        old = {'probedAt': 1792836302000, 'sources': [{'name': 'old.js', 'status': 'dead'}]}
        cache.write_text(json.dumps(old), encoding='utf-8')
        args = SimpleNamespace(node=self.node, api=None, api_dir=str(self.root), probe_quality='320k')
        out, err = io.StringIO(), io.StringIO()
        current = [{'name': '0.js', 'status': 'ok', 'okCount': 3, 'total': 3}]
        fallback = self.root / 'fallback'
        with mock.patch.object(eng, '_probe_cache_fallback_dir', return_value=fallback), \
                mock.patch.object(eng, 'UrlServer') as server, \
                mock.patch.object(eng.os, 'replace', side_effect=PermissionError('locked')), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            server.return_value.request.return_value = dict(ok=True, sources=current,
                                                           probedAt=old['probedAt'])
            start = time.time_ns() // 1_000_000
            self.assertEqual(eng.run_probe_sources(args), 0)
        report = json.loads(out.getvalue())
        self.assertGreaterEqual(report['probedAt'], start)
        self.assertLessEqual(report['probedAt'], time.time_ns() // 1_000_000)
        self.assertEqual(report['sources'], current)
        self.assertFalse(report['cacheSaved'])
        self.assertNotIn('cacheFallback', report)
        self.assertEqual(json.loads(cache.read_text(encoding='utf-8')), old)
        self.assertFalse((fallback / '.probe.json').exists())
        self.assertFalse(list(self.root.rglob('*.tmp')))
        self.assertIn('缓存写入失败', err.getvalue())
        self.assertIn('备用位置', err.getvalue())

    @unittest.skipUnless(os.name == 'nt', 'Windows 只读属性')
    def test_probe_cache_failed_replace_restores_readonly_and_preserves_old_data(self):
        import stat
        cache = self.root / '.probe.json'
        cache.write_text('old', encoding='utf-8')
        cache.chmod(stat.S_IREAD)
        with mock.patch.object(eng.os, 'replace', side_effect=PermissionError('locked')) as replace:
            with self.assertRaises(PermissionError):
                eng._write_probe_cache(cache, {'sources': []})
        self.assertEqual(replace.call_count, 2)
        self.assertFalse(cache.stat().st_mode & stat.S_IWRITE)
        self.assertEqual(cache.read_text(encoding='utf-8'), 'old')
        self.assertFalse(list(self.root.glob('*.tmp')))

    def test_probe_cache_replaces_readonly_target(self):
        from types import SimpleNamespace
        import stat
        self.write_sources('return null;')
        cache = self.root / '.probe.json'
        cache.write_text(json.dumps({'probedAt': 1, 'sources': []}), encoding='utf-8')
        cache.chmod(stat.S_IREAD)
        args = SimpleNamespace(node=self.node, api=None, api_dir=str(self.root), probe_quality='320k')
        current = [{'name': '0.js', 'status': 'dead', 'okCount': 0, 'total': 3}]
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(eng, 'UrlServer') as server, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            server.return_value.request.return_value = dict(ok=True, sources=current)
            self.assertEqual(eng.run_probe_sources(args), 0)
        report = json.loads(out.getvalue())
        self.assertTrue(report['cacheSaved'])
        self.assertNotIn('cacheFallback', report)
        self.assertEqual(json.loads(cache.read_text(encoding='utf-8')), report)

    def test_probe_cache_uses_workdir_fallback_when_primary_is_denied(self):
        from types import SimpleNamespace
        self.write_sources('return null;')
        fallback = self.root / 'fallback' / 'lx-downloader-sources'
        args = SimpleNamespace(node=self.node, api=None, api_dir=str(self.root), probe_quality='320k')
        current = [{'name': '0.js', 'status': 'dead', 'okCount': 0, 'total': 3}]
        out, err = io.StringIO(), io.StringIO()
        real_replace = eng.os.replace
        def deny_primary_then_replace(src, dst):
            if Path(dst).parent == self.root:
                raise PermissionError('locked')
            return real_replace(src, dst)
        with mock.patch.object(eng.Path, 'cwd', return_value=fallback.parent), \
                mock.patch.object(eng.os, 'replace', side_effect=deny_primary_then_replace), \
                mock.patch.object(eng, 'UrlServer') as server, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            server.return_value.request.return_value = dict(ok=True, sources=current)
            self.assertEqual(eng.run_probe_sources(args), 0)
        report = json.loads(out.getvalue())
        self.assertTrue(report['cacheSaved'])
        self.assertTrue(report['cacheFallback'])
        self.assertEqual(json.loads((fallback / '.probe.json').read_text(encoding='utf-8')), report)
        self.assertFalse((self.root / '.probe.json').exists())
        self.assertFalse(list(self.root.rglob('*.tmp')))
        self.assertIn('备用位置', err.getvalue())

    def test_same_url_checked_once_per_run_with_distinct_sample_outcomes(self):
        server = self.bridge("return base + '/shared';",
                             "return arg.source === 'kw' ? base + '/shared' : null;",
                             "throw new Error('offline');")
        for run in (1, 2):
            result = server.request('probeSources', probes=[{'source': s} for s in ('kw', 'wy', 'kw')])
            rows = {s['name']: (s['status'], s['okCount'], s['total']) for s in result['sources']}
            self.assertEqual(rows, {'0.js': ('ok', 3, 3), '1.js': ('flaky', 2, 3), '2.js': ('dead', 0, 3)})
            self.assertEqual(self.hits, ['/shared'] * run)

    def test_probe_tracks_real_file_and_unloaded_entries_even_with_duplicate_names(self):
        import hashlib
        bundle = self.root / '组合.json'
        bundle.write_text(json.dumps({'userApis': [
            {'name': '0.js', 'script': "lx.on('request', async () => null);"},
            {'name': '0.js', 'script': "throw Error('fixture');"},
        ]}), encoding='utf-8')
        server = self.bridge("return base + '/ok';")
        rows = server.request('probeSources', probes=[{}])['sources']
        self.assertEqual([(s['name'], s.get('fileName'), s.get('fileCount'), s['status']) for s in rows],
                         [('0.js', '0.js', 1, 'ok'), ('0.js', '组合.json', 2, 'dead')])
        for row in rows:
            data = (self.root / row['fileName']).read_bytes()
            self.assertEqual(row['fileHash'], hashlib.sha256(data).hexdigest())

    def test_cooldown_is_skipped_in_report_and_progress(self):
        import hashlib
        server = self.bridge('return null;')
        server.request('scanSources', songs=[{}] * 3)
        events = []
        result = server.request('probeSources', probes=[{}, {}],
                                on_event=lambda line: events.append(json.loads(line)))
        row = dict(name='0.js', fileName='0.js', fileCount=1,
                   fileHash=hashlib.sha256((self.root / '0.js').read_bytes()).hexdigest(),
                   status='skipped', okCount=0, total=0, speedMs=None, error='冷却中')
        self.assertEqual(result['sources'], [row])
        self.assertEqual(events, [dict(event='probeProgress', completedSources=1,
                                       totalSources=1, **row)])

    def test_stop_before_first_progress_keeps_stdout_json_and_skips_cache(self):
        waiting = ("await fetch(base + '/waiting', {method: 'HEAD'}); "
                   "await new Promise(r => setTimeout(r, 5000)); return null;")
        self.write_sources(*([waiting] * 7))
        flag = self.root / 'stop'
        with subprocess.Popen(
            [sys.executable, eng.__file__, '--probe-sources', '--api-dir', str(self.root),
             '--node', self.node, '--stop-file', str(flag)],
            env=dict(os.environ, LX_DOWNLOADER_PREVIEW_DIR=str(self.root)),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding='utf-8',
        ) as proc:
            self.assertTrue(self.started.wait(5), '本地音源未进入探测')
            started = time.monotonic()
            flag.touch()
            out, err = proc.communicate(timeout=10)
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(json.loads(out), {'error': '已停止'})
        self.assertIn('取消体检', err)
        self.assertFalse((self.root / '.probe.json').exists())


class SourceProbePoolTest(unittest.TestCase):
    """逐源探测必须是滚动并发池：一个源失败后立刻补下一个源，不能等整批最慢源。

    旧的 raceBatch 按 3 个源一批：两个快失败 + 一个慢超时时，必须干等慢源
    结束才会开始下一批好源。187 个源的实测里，20s 超时源把 40s 预算吃掉
    大半，后面的可用源根本没轮到。这里用假音源 + 本地 HTTP 验证延迟。
    """

    def _make_handler(self):
        import http.server

        class H(http.server.BaseHTTPRequestHandler):
            def do_HEAD(self):
                self.send_response(200)
                self.send_header('Content-Type', 'audio/mpeg')
                self.send_header('Content-Length', '4')
                self.end_headers()

            def do_GET(self):
                self.send_response(200)
                self.send_header('Content-Type', 'audio/mpeg')
                self.send_header('Content-Length', '4')
                self.end_headers()
                self.wfile.write(b'data')

            def log_message(self, *a):
                pass

        return H

    def _local_bridge(self, probes):
        """用本地响应模拟快慢不同的音源，每条只返回测试地址。"""
        import http.server
        import threading
        node = shutil.which('node') or eng.find_node()
        if not node:
            self.skipTest('需要 node')
        srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), self._make_handler())
        self.addCleanup(srv.server_close)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        td = self.enterContext(tempfile.TemporaryDirectory())
        for i, (delay, name) in enumerate(probes):
            Path(td, f'{i}.js').write_text(
                "lx.on('request', async (arg) => {\n"
                f"  await new Promise(r => setTimeout(r, {delay}));\n"
                f"  return 'http://127.0.0.1:{srv.server_port}/{name}-' + arg.info.musicInfo.name + '.mp3';\n"
                "});\n", encoding='utf-8')
        server = eng.UrlServer(node, api_dir=td).start()
        self.addCleanup(server.close)
        return server

    def test_search_deadline_returns_already_found_candidates(self):
        import http.server
        import threading
        node = shutil.which('node') or eng.find_node()
        if not node:
            self.skipTest('需要 node')
        srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), self._make_handler())
        self.addCleanup(srv.server_close)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        td = self.enterContext(tempfile.TemporaryDirectory())
        for i in range(4):
            Path(td, f'{i}.js').write_text(
                "lx.on('request', async (arg) => {\n"
                "  if (arg.action === 'musicSearch') {\n"
                f"    await new Promise(r => setTimeout(r, {2200 if i else 5}));\n"
                "    return [{name:'sample', singer:'artist', interval:210}, {name:'sample', singer:'artist', interval:200}];\n"
                "  }\n"
                f"  return 'http://127.0.0.1:{srv.server_port}/{i}-' + arg.info.type + '.mp3';\n"
                "});\n", encoding='utf-8')
        server = eng.UrlServer(node, api_dir=td).start()
        self.addCleanup(server.close)
        started = time.monotonic()
        candidates = server.search_by_name_list('sample', 'artist', '03:20', timeout=0.65)
        self.assertLess(time.monotonic() - started, 1.6)
        self.assertTrue(candidates)
        self.assertTrue(all(c['interval'] == 200 and '/0-' in c['url'] for c in candidates))

    def test_first_candidate_arrives_before_slow_backup(self):
        server = self._local_bridge([(10, 'first'), (1800, 'backup')])
        started = time.monotonic()
        batch = server.get_urls('kw', {'name': 'a'}, '320k', progressive=True)
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(len(batch), 1)
        self.assertTrue(batch[0]['url'].endswith('/first-a.mp3'))
        more = server.request('urlMore', cursor=batch.cursor)
        self.assertTrue(more['ok'])
        self.assertTrue(more['candidates'][0]['url'].endswith('/backup-a.mp3'))

    def test_next_candidate_does_not_wait_for_slow_tail(self):
        server = self._local_bridge([(10, 'first'), (90, 'second'), (1800, 'last')])
        started = time.monotonic()
        batch = server.get_urls('kw', {'name': 'a'}, '320k', progressive=True)
        backup = eng.remaining_candidates(batch, server, 'kw', time.time() + 5)
        self.assertLess(time.monotonic() - started, 1.2)
        self.assertEqual(len(backup), 1)
        self.assertIn('/second-a', backup[0]['url'])
        self.assertFalse(server.request('urlMore', cursor=batch.cursor)['ok'])
        last = eng.remaining_candidates(backup, server, 'kw', time.time() + 5)
        self.assertEqual(len(last), 1)
        self.assertIn('/last-a', last[0]['url'])

    def test_next_candidate_drains_buffered_hits_once(self):
        server = self._local_bridge([(5, 'one'), (40, 'two'), (60, 'three'), (70, 'four')])
        batch = server.get_urls('kw', {'name': 'b'}, '320k', progressive=True)
        urls = []
        for _ in range(5):
            urls.extend(c['url'] for c in batch)
            if not isinstance(batch, eng._FirstCandidates):
                break
            time.sleep(0.15)  # 前台校验期间，下一条可能已返回
            batch = eng.remaining_candidates(batch, server, 'kw', time.time() + 5)
        self.assertEqual(len(urls), 4)
        self.assertEqual(len(set(urls)), 4)
        self.assertNotIsInstance(batch, eng._FirstCandidates)

    def test_candidate_cursor_never_crosses_requests(self):
        server = self._local_bridge([(10, 'first'), (80, 'backup')])
        first = server.get_urls('kw', {'name': 'a'}, '320k', progressive=True)
        second = server.get_urls('kw', {'name': 'b'}, '320k', progressive=True)
        self.assertFalse(server.request('urlMore', cursor=first.cursor)['ok'])
        more = server.request('urlMore', cursor=second.cursor)
        self.assertTrue(more['ok'])
        self.assertTrue(all(c['url'].endswith('-b.mp3') for c in more['candidates']))
        self.assertFalse(server.request('urlMore', cursor=second.cursor)['ok'])

    def test_recent_winner_cannot_block_a_faster_backup(self):
        server = self._local_bridge([("arg.info.musicInfo.name === 'a' ? 5 : 2200", 'preferred'),
                                     (60, 'backup')])
        first = server.get_urls('kw', {'name': 'a'}, '320k', progressive=True)
        self.assertIn('preferred-a', first[0]['url'])
        started = time.monotonic()
        second = server.get_urls('kw', {'name': 'b'}, '320k', progressive=True)
        self.assertLess(time.monotonic() - started, 1.4)
        self.assertIn('backup-b', second[0]['url'])

    def test_continuation_keeps_original_deadline(self):
        server = self._local_bridge([(10, 'first'), (4500, 'slow')])
        started = time.time()
        first = server.get_urls('kw', {'name': 'a'}, '320k', progressive=True,
                                deadline=started + 1.1)
        more = server.request('urlMore', cursor=first.cursor)
        self.assertTrue(more['ok'])
        self.assertEqual(more['candidates'], [])
        self.assertLess(time.time() - started, 2.5)

    def test_progressive_candidates_keep_cap_dedup_and_exclusions(self):
        server = self._local_bridge([(5, n) for n in ('a', 'b', 'b', 'c', 'd', 'e', 'f')])
        excluded = server.get_urls('kw', {'name': 'x'}, '320k', progressive=True)[0]['url']
        batch = server.get_urls('kw', {'name': 'x'}, '320k',
                                exclude_urls=[excluded], progressive=True)
        more = server.request('urlMore', cursor=batch.cursor)
        urls = [c['url'] for c in batch + more['candidates']]
        self.assertEqual(len(urls), 4)
        self.assertEqual(len(set(urls)), 4)
        self.assertNotIn(excluded, urls)

    def test_rolling_pool_does_not_wait_for_slow_source_before_starting_next(self):
        import http.server
        import threading
        import shutil as _shutil

        node = _shutil.which('node') or eng.find_node()
        if not node:
            self.skipTest('需要 node')
        srv = http.server.HTTPServer(('127.0.0.1', 0), self._make_handler())
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        port = srv.server_port

        def script(name, body):
            return ("/**\n * @name %s\n * @version 1.0.0\n */\n"
                    "lx.on('request', async (arg) => {\n"
                    "  if (arg.action !== 'musicUrl') return null;\n"
                    "%s\n"
                    "});\n") % (name, body)

        with tempfile.TemporaryDirectory() as td:
            names = ['01_fast_fail.js', '02_fast_fail.js', '03_slow_fail.js',
                     '04_good.js', '05_good.js', '06_good.js', '07_good.js']
            bodies = [
                "  throw new Error('快速失败');",
                "  throw new Error('快速失败');",
                "  await new Promise(r => setTimeout(r, 4000));\n  throw new Error('慢失败');",
            ] + [
                "  return 'http://127.0.0.1:%d/ok%d.flac';" % (port, i)
                for i in range(1, 5)
            ]
            for n, b in zip(names, bodies):
                Path(td, n).write_text(script(n, b), encoding='utf-8')
            Path(td, '.order.json').write_text(json.dumps(names), encoding='utf-8')

            us = eng.UrlServer(node, api_dir=td)
            t0 = time.time()
            try:
                us.start()
                got = us.get_urls('wy', {'name': 'x', 'singer': 'y'}, 'flac')
            finally:
                us.close()
            elapsed = time.time() - t0
        self.assertTrue(got, '应拿到候选')
        self.assertLess(elapsed, 2.5,
                        f'旧的分批等待被 4s 慢源卡住（实测 {elapsed:.2f}s）；'
                        f'滚动池应在 2.5s 内收集到候选')
        self.assertGreaterEqual(len(got), 2)


    def test_pool_deadline_returns_promptly_with_slow_source(self):
        """预算到期要立刻结束本次 getMusicUrls，不能等 6s 慢源或 20s callHandler 超时。"""
        import threading
        import shutil as _shutil

        node = _shutil.which('node') or eng.find_node()
        if not node:
            self.skipTest('需要 node')
        with tempfile.TemporaryDirectory() as td:
            Path(td, 'slow.js').write_text(
                "lx.on('request', async () => {\n"
                "  await new Promise(r => setTimeout(r, 6000));\n"
                "  return 'http://127.0.0.1:1/x.flac';\n"
                "});\n", encoding='utf-8')
            us = eng.UrlServer(node, api_dir=td)
            us.start()
            t0 = time.time()
            try:
                with self.assertRaises(RuntimeError):
                    us.get_urls('wy', {'name': 'x', 'singer': 'y'}, 'flac',
                                deadline=time.time() + 1.2)
            finally:
                us.close()
            elapsed = time.time() - t0
        self.assertLess(elapsed, 3.5,
                        f'deadline 未生效：慢源把本次取链拖到 {elapsed:.1f}s')


class UrlServerStartStderrTest(unittest.TestCase):
    """大量音源的加载日志会写满 stderr 管道：start 必须先排空再等 ready。"""

    def test_failed_start_does_not_retry_without_permissions(self):
        import io
        commands = []

        def start(cmd, **kwargs):
            commands.append(cmd)
            proc = mock.Mock()
            proc.stderr = io.StringIO('音源目录不可用\n')
            proc.stdout = io.StringIO('')
            return proc

        server = eng.UrlServer('node', api_dir=os.getcwd())
        with mock.patch.object(eng.subprocess, 'Popen', start), \
                mock.patch.object(eng, '_NODE_PERMISSION_SUPPORTED', None):
            with self.assertRaisesRegex(RuntimeError, '音源服务启动失败'):
                server.start()
        self.assertEqual(len(commands), 1)
        self.assertIn('--permission', commands[0])
        self.assertIsNone(server.proc)

    def test_unsupported_permission_flag_falls_back_once(self):
        import io
        commands = []
        procs = []

        def start(cmd, **kwargs):
            commands.append(cmd)
            proc = mock.Mock()
            procs.append(proc)
            if len(commands) == 1:
                proc.stderr = io.StringIO('node: bad option: --permission\n')
                proc.stdout = io.StringIO('')
            else:
                proc.stderr = io.StringIO('')
                proc.stdout = io.StringIO('{"ready": true}\n')
            return proc

        server = eng.UrlServer('node', api_dir=os.getcwd())
        with mock.patch.object(eng.subprocess, 'Popen', start), \
                mock.patch.object(eng, '_NODE_PERMISSION_SUPPORTED', None):
            server.start()
            self.assertFalse(eng._NODE_PERMISSION_SUPPORTED)
        self.assertEqual(len(commands), 2)
        self.assertIn('--permission', commands[0])
        self.assertNotIn('--permission', commands[1])
        self.assertIs(server.proc, procs[1])

    def test_failed_handshake_is_not_treated_as_ready(self):
        import io
        proc = mock.Mock()
        proc.stderr = io.StringIO('')
        proc.stdout = io.StringIO('{"ready":false}\n')
        server = eng.UrlServer('node', api_dir=os.getcwd())
        with mock.patch.object(eng.subprocess, 'Popen', return_value=proc):
            with self.assertRaises(RuntimeError):
                server.start()
        self.assertIsNone(server.proc)

    def test_node_env_omits_proxy_secrets_and_tls_override(self):
        with mock.patch.dict(os.environ, {
            'HTTPS_PROXY': 'http://user:example@proxy.invalid:8888',
            'HTTP_PROXY': 'http://127.0.0.1:7896',
            'NODE_TLS_REJECT_UNAUTHORIZED': '0',
        }, clear=True):
            self.assertEqual(eng.build_sandbox_env(), {'HTTP_PROXY': 'http://127.0.0.1:7896'})

    def test_start_drains_stderr_while_waiting_for_ready(self):
        import threading
        import sys
        with tempfile.TemporaryDirectory() as td:
            fake = Path(td) / 'fake_node.py'
            fake.write_text(
                "import sys\n"
                "for i in range(4000):\n"
                "    sys.stderr.write('x' * 80 + '\\n')\n"
                "sys.stderr.flush()\n"
                "sys.stdout.write('{\"ready\":true}\\n')\n"
                "sys.stdout.flush()\n"
                "for line in sys.stdin:\n"
                "    break\n",
                encoding='utf-8')
            srv = eng.UrlServer(sys.executable, api_dir=td)
            result = {}

            def run():
                try:
                    result['srv'] = srv.start()
                except Exception as exc:
                    result['err'] = exc

            t = threading.Thread(target=run, daemon=True)
            with mock.patch.object(eng, 'URL_SERVER', str(fake)), \
                    mock.patch.object(eng, '_NODE_PERMISSION_SUPPORTED', False):
                t.start()
                t.join(8.0)
                if t.is_alive():
                    try:
                        srv.proc.kill()
                    except Exception:
                        pass
                    self.fail('UrlServer.start 等待 ready 时没有排空 stderr，被管道缓冲卡死')
            self.assertNotIn('err', result, result.get('err'))
            self.assertIsNotNone(srv.proc)
            srv.close()


class BudgetAwareLinkFetchTest(unittest.TestCase):
    """预算感知：get_urls 不能越过单首 deadline 继续跑满 40s×3。"""

    def test_get_urls_sends_timeout_ms_and_stops_after_deadline(self):
        clock = [1000.0]
        calls = []

        class FakeServer:
            def request(self, *a, **k):
                calls.append(k.get('timeoutMs'))
                clock[0] += 20
                return {'ok': False, 'error': '取链接超时'}

        srv = eng.UrlServer.__new__(eng.UrlServer)
        srv.request = FakeServer().request
        with mock.patch.object(eng.time, 'time', side_effect=lambda: clock[0]), \
                mock.patch.object(eng.time, 'sleep', return_value=None):
            with self.assertRaises(RuntimeError):
                eng.UrlServer.get_urls(srv, 'kw', {}, 'flac', deadline=clock[0] + 45)
        self.assertEqual(calls[0], 40000, '剩余 45s 时单次 timeout 最多 40s')
        self.assertTrue(all(x is not None for x in calls), '每轮都要把剩余预算传给 Node')
        self.assertLessEqual(len(calls), 3, '超过 deadline 后不能再起新的 40s 轮次')

    def test_get_urls_refuses_when_budget_already_gone(self):
        srv = eng.UrlServer.__new__(eng.UrlServer)
        srv.request = lambda *a, **k: self.fail('不应在预算耗尽后还发请求')
        with self.assertRaises(RuntimeError):
            eng.UrlServer.get_urls(srv, 'kw', {}, 'flac', deadline=time.time() - 1)


class StructuredEventIntegrationTest(unittest.TestCase):
    """run_download 要真的发出 ##TASK## / ##STAGE## / ##SUMMARY## 并脱敏。"""

    def _args(self, td):
        args = type('A', (), {})()
        args.node = None
        args.api = None
        args.api_dir = os.path.join(td, 'sources')
        args.dir = td
        args.quality = '320k'
        args.fallback_quality = False
        args.min_quality = '320k'
        args.workers = 1
        args.exclude = ''
        args.max = 0
        return args

    def _song(self):
        return {'id': '', 'name': 'A歌曲', 'singer': 'S', 'source': 'kw',
                'interval': '03:20', 'meta': '{}'}

    def _capture_run(self, td, args, songs, stub, fake_dl):
        import contextlib
        import io
        buf = io.StringIO()
        with mock.patch.object(eng, 'UrlServer') as srv_cls, \
                mock.patch.object(eng, 'check_sources', return_value=None), \
                mock.patch.object(eng, 'find_node', return_value='node'), \
                mock.patch.object(eng, 'detect_database', return_value=None), \
                mock.patch.object(eng, 'start_prefetcher', return_value=__import__('threading').Event()), \
                mock.patch.object(eng, 'download_with_candidates', side_effect=fake_dl), \
                contextlib.redirect_stdout(buf):
            srv_cls.return_value.start.return_value = stub
            eng.run_download(args, songs, db_path=None, title=None)
        return buf.getvalue()

    def test_success_emits_task_stage_and_summary(self):
        eng.reset_dir_index()
        eng.DOWNLOAD_STOP_EVENT.clear()
        with tempfile.TemporaryDirectory() as td:
            args = self._args(td)
            stub = mock.Mock()
            stub.get_urls.return_value = [{'url': 'http://a/1.mp3', 'quality': '320k'}]
            stub.search_by_name_list.return_value = []

            def fake_dl(cands, dest_base, *a, **k):
                p = str(dest_base) + '.mp3'
                with open(p, 'wb') as fp:
                    fp.write(b'ok')
                return ('320k', p)

            out = self._capture_run(td, args, [self._song()], stub, fake_dl)
            tasks = [json.loads(line[len('##TASK## '):]) for line in out.splitlines()
                     if line.startswith('##TASK## ')]
            stages = [json.loads(line[len('##STAGE## '):]) for line in out.splitlines()
                      if line.startswith('##STAGE## ')]
            summaries = [json.loads(line[len('##SUMMARY## '):]) for line in out.splitlines()
                         if line.startswith('##SUMMARY## ')]
            self.assertEqual(len(tasks), 1, '每首任务必须有一条 ##TASK##')
            t = tasks[0]
            self.assertEqual(t['outcome'], 'success')
            self.assertEqual(t['finalQuality'], '320k')
            self.assertEqual(t['counts']['linkRequests'], 1)
            self.assertEqual(t['candidateCount'], 1)
            self.assertIn('linkFetch', t['stagesMs'])
            self.assertIn('total', t['stagesMs'])
            self.assertTrue(any(s['text'] == '等待音源响应' for s in stages),
                            '要有可读的当前阶段文本')
            self.assertEqual(len(summaries), 1)
            s = summaries[0]
            self.assertEqual(s['success'], 1)
            self.assertEqual(s['attemptedSongs'], 1)
            self.assertIn('linkFetch', s['stageP50Ms'])
            self.assertIsNotNone(s['stageP50Ms']['linkFetch'])
            self.assertEqual(s['counts']['linkRequests'], 1)

    def test_rejected_first_candidate_uses_backup_without_restarting(self):
        eng.reset_dir_index()
        eng.DOWNLOAD_STOP_EVENT.clear()
        with tempfile.TemporaryDirectory() as td:
            stub = mock.Mock()
            stub.get_urls.return_value = eng._FirstCandidates([{'url': 'https://test.invalid/a'}], 8)
            stub.request.return_value = {'ok': True, 'candidates': [{'url': 'https://test.invalid/b'}]}
            tried = []

            def fake_dl(cands, dest_base, *a, **kw):
                tried.append(cands[0]['url'])
                self.assertEqual(kw['requested_quality'], '320k')
                if len(tried) == 1:
                    raise RuntimeError('时长校验失败')
                return '320k', str(dest_base) + '.mp3'

            out = self._capture_run(td, self._args(td), [self._song()], stub, fake_dl)
            self.assertIn('[成功]', out)
            self.assertEqual(tried, ['https://test.invalid/a', 'https://test.invalid/b'])
            stub.get_urls.assert_called_once()
            self.assertTrue(stub.get_urls.call_args.kwargs['progressive'])
            stub.request.assert_called_once_with('urlMore', cursor=8, progressive=True)
            stub.search_by_name_list.assert_not_called()
            self.assertEqual(eng.task_traces_snapshot()[0]['candidateCount'], 2)

    def test_stop_during_first_candidate_never_fetches_backup(self):
        eng.reset_dir_index()
        eng.DOWNLOAD_STOP_EVENT.clear()
        self.addCleanup(eng.DOWNLOAD_STOP_EVENT.clear)
        with tempfile.TemporaryDirectory() as td:
            stub = mock.Mock()
            stub.get_urls.return_value = eng._FirstCandidates([{'url': 'https://test.invalid/a'}], 7)

            def stop(*a, **kw):
                eng.DOWNLOAD_STOP_EVENT.set()
                raise InterruptedError()

            self._capture_run(td, self._args(td), [self._song()], stub, stop)
            stub.request.assert_not_called()
            stub.search_by_name_list.assert_not_called()
            self.assertEqual(eng.task_traces_snapshot()[0]['outcome'], 'stopped')

    def test_downgrade_uses_verified_audio_without_a_second_url(self):
        with tempfile.TemporaryDirectory() as td:
            args = self._args(td)
            args.quality, args.fallback_quality = 'flac', True
            song = dict(self._song(), interval='00:04')
            stub = mock.Mock()
            stub.get_urls.side_effect = [[{'url': 'https://test.invalid/audio'}], []] + [[]] * 6
            stub.search_by_name_list.return_value = []
            audio = make_mp3_bytes(bitrate_kbps=320)
            with mock.patch.object(eng, 'download_file',
                                   lambda url, dest, **kw: Path(dest).write_bytes(audio)):
                self._capture_run(td, args, [song], stub, eng.download_with_candidates)
            self.assertEqual(eng.load_failed_songs(td), [])
            self.assertEqual(next(Path(td).glob('*.mp3')).read_bytes(), audio)
            self.assertEqual([c.args[2] for c in stub.get_urls.call_args_list], ['flac', 'flac'])
            self.assertEqual(eng.task_traces_snapshot()[0]['finalQuality'], '320k')
            self.assertFalse(list(Path(td).glob('*.reuse')))

    def test_downgrade_never_accepts_below_minimum_or_wrong_duration(self):
        for seconds, bitrate in [(4, 128), (30, 320)]:
            with self.subTest(seconds=seconds), tempfile.TemporaryDirectory() as td:
                args = self._args(td)
                args.quality, args.fallback_quality = 'flac', True
                stub = mock.Mock()
                stub.get_urls.side_effect = lambda *a, **kw: (
                    [] if kw.get('exclude_urls') else [{'url': 'https://test.invalid/x'}])
                stub.search_by_name_list.return_value = []
                audio = make_mp3_bytes(seconds, bitrate)
                song = dict(self._song(), interval='00:04')
                with mock.patch.object(eng, 'download_file',
                                       lambda url, dest, **kw: Path(dest).write_bytes(audio)):
                    self._capture_run(td, args, [song], stub, eng.download_with_candidates)
                self.assertEqual(len(eng.load_failed_songs(td)), 1)
                self.assertFalse(list(Path(td).glob('*.mp3')))
                self.assertFalse(list(Path(td).glob('*.reuse')))

    def test_failed_cached_urls_refresh_once_and_skip_rejected_duplicates(self):
        with tempfile.TemporaryDirectory() as td:
            args = self._args(td)
            args.quality, args.fallback_quality = 'flac', True
            song = self._song()
            old = dict(song, url='https://test.invalid/stale', interval=200)
            fresh = dict(old, url='https://test.invalid/fresh')
            wrong = dict(old, url='https://test.invalid/wrong', interval=203)
            eng.store_candidates_for(td, song['name'], song['singer'], [old])
            stub = mock.Mock()
            stub.get_urls.return_value = []
            stub.search_by_name_list.return_value = [old, wrong, fresh]
            tried = []

            def download(cands, dest, *a, **kw):
                tried.append(cands[0]['url'])
                if cands[0] != fresh:
                    raise RuntimeError('下载失败: HTTP Error 404')
                return 'flac', str(dest) + '.flac'

            self._capture_run(td, args, [song], stub, download)
            self.assertEqual(tried, [old['url'], fresh['url']])
            self.assertEqual(eng.load_failed_songs(td), [])
            self.assertEqual(stub.search_by_name_list.call_count, 1)
            self.assertEqual(eng.cached_candidates_for(td, song['name'], song['singer']), [fresh])

    def test_retry_does_not_replay_failed_search_results(self):
        with tempfile.TemporaryDirectory() as td:
            song = self._song()
            first = dict(song, url='https://test.invalid/a', interval=200)
            second = dict(first, url='https://test.invalid/b')
            stub = mock.Mock()
            stub.get_urls.return_value = []
            stub.search_by_name_list.side_effect = [[first], [second]]

            def download(cands, dest, *a, **kw):
                if cands[0] != second:
                    raise RuntimeError('时长校验失败')
                return '320k', str(dest) + '.mp3'

            self._capture_run(td, self._args(td), [song], stub, download)
            self.assertEqual(eng.load_failed_songs(td), [])
            self.assertEqual([t['outcome'] for t in eng.task_traces_snapshot()], ['fail', 'success'])

    def test_cached_hit_does_not_start_search(self):
        with tempfile.TemporaryDirectory() as td:
            song = self._song()
            hit = dict(song, url='https://test.invalid/hit', interval=200)
            eng.store_candidates_for(td, song['name'], song['singer'], [hit])
            stub = mock.Mock()
            stub.get_urls.return_value = []
            self._capture_run(td, self._args(td), [song], stub,
                              lambda c, dest, *a, **kw: ('320k', str(dest) + '.mp3'))
            self.assertEqual(eng.load_failed_songs(td), [])
            stub.search_by_name_list.assert_not_called()

    def test_retry_reserves_search_time_when_direct_source_exhausts_its_budget(self):
        with tempfile.TemporaryDirectory() as td:
            song = self._song()
            stub = mock.Mock()
            available = []

            def use_direct_budget(*args, **kwargs):
                remaining = kwargs['deadline'] - time.time()
                available.append(remaining)
                time.sleep(max(0, remaining) + 0.01)
                return [{'url': 'https://test.invalid/rejected'}]

            def download(cands, dest, *a, **kw):
                if cands[0]['url'].endswith('rejected'):
                    raise RuntimeError('音质不达标')
                return '320k', str(dest) + '.mp3'

            stub.get_urls.side_effect = use_direct_budget
            stub.search_by_name_list.return_value = [dict(song, url='https://test.invalid/good', interval=200)]
            with mock.patch.object(eng, 'SONG_TIME_BUDGET', 0.6):
                self._capture_run(td, self._args(td), [song], stub, download)
            self.assertEqual(eng.load_failed_songs(td), [])
            self.assertEqual(len(available), 2)
            self.assertLess(available[1], available[0] - 0.1)
            self.assertEqual(stub.search_by_name_list.call_count, 1)

    def test_quality_budget_is_split_so_320k_gets_a_chance(self):
        """flac 档吃光绝大部分 90s 后，320k 档仍必须有机会被尝试。"""
        eng.reset_dir_index()
        eng.DOWNLOAD_STOP_EVENT.clear()
        with tempfile.TemporaryDirectory() as td:
            args = self._args(td)
            args.quality = 'flac'
            args.fallback_quality = True
            args.min_quality = '320k'
            calls = []

            class Stub:
                def get_urls(self, source, info, quality, exclude_urls=None, deadline=None, progressive=False):
                    calls.append(quality)
                    if quality == 'flac':
                        time.sleep(1.9)
                        raise RuntimeError('音质不达标(低于 flac)')
                    return [{'url': 'http://a/1.mp3', 'quality': '320k'}]

                def search_by_name_list(self, *a, **k):
                    return []

                def close(self):
                    pass

            def fake_dl(cands, dest_base, *a, **k):
                p = str(dest_base) + '.mp3'
                with open(p, 'wb') as fp:
                    fp.write(b'ok')
                return ('320k', p)

            with mock.patch.object(eng, 'SONG_TIME_BUDGET', 3.0):
                out = self._capture_run(td, args, [self._song()], Stub(), fake_dl)
            self.assertIn('flac', calls)
            self.assertIn('320k', calls, 'flac 失败后 320k 仍应尝试（预算不能全被 flac 吃掉）')
            self.assertEqual(eng.load_failed_songs(td), [])

    def test_lower_quality_is_still_tried_after_higher_quality_no_link(self):
        """高音质档「所有音源均未返回可用链接」不能把 128k 档一起跳过。"""
        eng.reset_dir_index()
        eng.DOWNLOAD_STOP_EVENT.clear()
        with tempfile.TemporaryDirectory() as td:
            args = self._args(td)
            args.quality = 'flac'
            args.fallback_quality = True
            args.min_quality = '128k'
            calls = []

            class Stub:
                def get_urls(self, source, info, quality, exclude_urls=None, deadline=None, progressive=False):
                    calls.append(quality)
                    if quality != '128k':
                        raise RuntimeError('所有音源均未返回可用链接（helloworld.js: 平台排队超时; '
                                           '006_[A]裤佬SVIP音源(二改整合版).js: 平台排队超时）')
                    return [{'url': 'http://a/1.mp3', 'quality': '128k'}]

                def search_by_name_list(self, *a, **k):
                    return []

                def close(self):
                    pass

            def fake_dl(cands, dest_base, *a, **k):
                p = str(dest_base) + '.mp3'
                with open(p, 'wb') as fp:
                    fp.write(b'ok')
                return ('128k', p)

            out = self._capture_run(td, args, [self._song()], Stub(), fake_dl)
            self.assertIn('128k', calls, '高音质档没链接后仍须尝试 128k 档')
            self.assertEqual(eng.load_failed_songs(td), [], '128k 成功就不该进失败清单')

    def test_failure_emits_redacted_diagnostic_and_retry_advice(self):
        eng.reset_dir_index()
        eng.DOWNLOAD_STOP_EVENT.clear()
        with tempfile.TemporaryDirectory() as td:
            args = self._args(td)
            stub = mock.Mock()
            secret_url = 'https://cdn.example.com/a.flac?sign=SECRETSIG&expires=999'
            stub.get_urls.side_effect = RuntimeError(
                f'下载失败: 分片下载失败: HTTP Error 502: Bad Gateway {secret_url}')
            stub.search_by_name_list.return_value = []

            out = self._capture_run(td, args, [self._song()], stub, None)
            self.assertNotIn('SECRETSIG', out, '日志/结构化事件不得泄露签名参数')
            tasks = [json.loads(line[len('##TASK## '):]) for line in out.splitlines()
                     if line.startswith('##TASK## ')]
            self.assertEqual(tasks[0]['outcome'], 'fail')
            self.assertEqual(tasks[0]['failureCategory'], 'gateway_or_transport')
            self.assertTrue(tasks[0]['retryable'])
            self.assertTrue(tasks[0]['suggestion'])
            self.assertIn('cdn.example.com/a.flac', tasks[0]['evidence'])
            self.assertNotIn('sign=', tasks[0]['evidence'])
            self.assertTrue(any('失败诊断' in line for line in out.splitlines()))
            self.assertTrue(any('播放器能播放' in line for line in out.splitlines()))
            # failed.txt 里同样不得留下签名 URL（重试失败后落盘的错误文本）
            items = eng.load_failed_songs(td)
            self.assertTrue(items, '失败清单必须落盘')
            self.assertNotIn('SECRETSIG', items[0]['error'])

    def test_summary_keeps_zero_ms_stage_sample(self):
        """极快阶段四舍五入成 0.0 ms 仍是有效样本，不能从分位样本里丢掉。"""
        eng.reset_task_traces()
        try:
            with eng._TASK_TRACES_LOCK:
                eng._TASK_TRACES.append({
                    'phase': 'primary', 'outcome': 'success',
                    'stagesMs': {'linkFetch': 0.0, 'total': 1.0},
                    'counts': {}, 'prefetchHit': False})
            s = eng.build_run_summary(1.0, 1, 0, 0)
            self.assertEqual(s['stageP50Ms']['linkFetch'], 0.0)
            self.assertEqual(s['stageP90Ms']['linkFetch'], 0.0)
        finally:
            eng.reset_task_traces()

    def test_summary_uses_primary_stage_samples_only(self):
        eng.reset_task_traces()
        try:
            with eng._TASK_TRACES_LOCK:
                eng._TASK_TRACES.extend([
                    {'phase': 'primary', 'outcome': 'success',
                     'stagesMs': {'linkFetch': 1000, 'total': 2000},
                     'counts': {'linkRequests': 1}, 'prefetchHit': False},
                    {'phase': 'retry', 'outcome': 'success',
                     'stagesMs': {'linkFetch': 5000, 'retry': 6000, 'total': 6000},
                     'counts': {'linkRequests': 2}, 'prefetchHit': False},
                ])
            s = eng.build_run_summary(3.0, 1, 0, 0)
            self.assertEqual(s['stageP50Ms']['linkFetch'], 1000.0,
                             '阶段分位只应统计首轮，不混入二次重试')
            self.assertEqual(s['retryTotalMs'], 6000.0)
            self.assertEqual(s['retrySongs'], 1)
            self.assertEqual(s['retrySuccess'], 1)
        finally:
            eng.reset_task_traces()

    def test_diagnostics_format_marks_capability_limits(self):
        lines = eng.format_failure_diagnostics([
            ('A', 'S', 'HTTP Error 403: Forbidden'),
            ('B', 'S', '取链接超时'),
        ])
        joined = '\n'.join(lines)
        self.assertIn('鉴权或访问限制', joined)
        self.assertIn('当前条件受限', joined)
        self.assertIn('音源响应超时', joined)
        self.assertIn('可稍后重试', joined)
        self.assertIn('播放器能播放', joined)


class SourceSchedulerTest(unittest.TestCase):
    """音源级闸门：只让 source_timeout 触发退避，不把 502/SSL 当源过载。"""

    def _scheduler(self):
        clock = {'now': 100.0}
        sleeps = []

        def fake_clock():
            return clock['now']

        def fake_sleep(dt):
            sleeps.append(dt)
            clock['now'] += dt

        s = eng.SourceScheduler(max_concurrency=3, min_concurrency=1,
                                base_backoff=1.0, max_backoff=4.0,
                                clock=fake_clock, sleep=fake_sleep)
        return s, clock, sleeps

    def test_timeout_reduces_source_limit_and_backs_off(self):
        s, clock, sleeps = self._scheduler()
        tok = s.acquire('kw', deadline=clock['now'] + 30)
        self.assertFalse(tok['probe'])
        s.finish(tok, '取链接超时')
        st = s._states['kw']
        self.assertEqual(st['limit'], 2)
        self.assertEqual(st['timeout_streak'], 1)
        self.assertAlmostEqual(st['cooldown_until'], 101.0)
        tok2 = s.acquire('kw', deadline=clock['now'] + 30)
        self.assertTrue(tok2['probe'], '退避到期后只放一个恢复探测请求')
        self.assertTrue(sleeps, '必须等过 cooldown 才恢复探测')
        s.finish(tok2, None)
        st = s._states['kw']
        self.assertEqual(st['timeout_streak'], 0)
        self.assertEqual(st['limit'], 3, '恢复探测成功后并发应恢复')

    def test_gateway_error_does_not_penalize_source(self):
        s, clock, sleeps = self._scheduler()
        tok = s.acquire('kw', deadline=clock['now'] + 30)
        s.finish(tok, 'HTTP Error 502: Bad Gateway')
        st = s._states['kw']
        self.assertEqual(st['limit'], 3)
        self.assertEqual(st['timeout_streak'], 0)
        self.assertEqual(st['cooldown_until'], 0.0)
        tok2 = s.acquire('kw', deadline=clock['now'] + 30)
        self.assertFalse(tok2['probe'])
        self.assertEqual(sleeps, [])

    def test_auth_and_format_errors_do_not_penalize_source(self):
        for err in ('HTTP Error 403: Forbidden', '加密格式不可用'):
            with self.subTest(err=err):
                s, clock, _sleeps = self._scheduler()
                tok = s.acquire('kw', deadline=clock['now'] + 30)
                s.finish(tok, err)
                self.assertEqual(s._states['kw']['timeout_streak'], 0)
                self.assertEqual(s._states['kw']['limit'], 3)

    def test_backoff_doubles_and_is_capped(self):
        s, clock, _sleeps = self._scheduler()
        limits = []
        for i in range(4):
            tok = s.acquire('kw', deadline=clock['now'] + 100)
            s.finish(tok, '取链接超时')
            limits.append(s._states['kw']['limit'])
        self.assertEqual(limits, [2, 1, 1, 1], '并发逐次降低，最低 1')
        self.assertEqual(s._states['kw']['timeout_streak'], 4)
        self.assertAlmostEqual(s._states['kw']['cooldown_until'] - clock['now'], 4.0)

    def test_deadline_avoids_waiting_past_budget(self):
        s, clock, sleeps = self._scheduler()
        tok = s.acquire('kw', deadline=clock['now'] + 30)
        s.finish(tok, '取链接超时')
        with self.assertRaises(TimeoutError):
            s.acquire('kw', deadline=clock['now'] + 0.5)
        self.assertEqual(sleeps, [], '剩余预算不够等退避时应立即放弃，不白等')

    def test_source_isolation(self):
        s, clock, sleeps = self._scheduler()
        tok = s.acquire('kw', deadline=clock['now'] + 30)
        s.finish(tok, '取链接超时')
        other = s.acquire('wy', deadline=clock['now'] + 30)
        self.assertFalse(other['probe'], 'kw 的退避不能影响 wy')
        self.assertEqual(sleeps, [])

    def test_concurrency_limit_blocks_until_slot_released(self):
        import threading
        s = eng.SourceScheduler(max_concurrency=1, base_backoff=0.01)
        t1 = s.acquire('kw')
        got = []

        def grab():
            got.append(s.acquire('kw', deadline=time.time() + 2))

        th = threading.Thread(target=grab)
        th.start()
        time.sleep(0.05)
        self.assertTrue(th.is_alive(), '同源并发达到上限时必须等槽位')
        s.finish(t1, None)
        th.join(2)
        self.assertEqual(len(got), 1)
        s.finish(got[0], None)

    def test_source_slot_records_timeout_but_not_gateway(self):
        s, clock, _sleeps = self._scheduler()
        with mock.patch.object(eng, '_SOURCE_SCHEDULER', s):
            with self.assertRaises(RuntimeError):
                with eng.source_slot('kw', deadline=clock['now'] + 30):
                    raise RuntimeError('取链接超时')
            self.assertEqual(s._states['kw']['timeout_streak'], 1)
            with self.assertRaises(RuntimeError):
                with eng.source_slot('wy', deadline=clock['now'] + 30):
                    raise RuntimeError('HTTP Error 502: Bad Gateway')
            self.assertEqual(s._states['wy']['timeout_streak'], 0)


class PrefetchSingleClaimTest(unittest.TestCase):
    """预取 worker 必须共享待办队列：一个歌曲键在一次任务里最多领取一次。

    旧实现里每个预取线程都从歌单头遍历整张歌单：线程 A 还没把结果写进
    预取缓存时，线程 B 也已经看到「缓存里没有」，于是两个线程对同一首
    歌各发一次取链请求——白白消耗音源配额，也拉长了排队。
    """

    def setUp(self):
        # 模拟超时会触发 1 秒退避，不能让下个用例继承上一批的音源状态。
        self.enterContext(mock.patch.object(eng, '_SOURCE_SCHEDULER', eng.SourceScheduler()))
        eng.prefetch_clear()
        self._old_stop = eng.DOWNLOAD_STOP_EVENT.is_set()

    def tearDown(self):
        eng.prefetch_clear()
        if not self._old_stop:
            eng.DOWNLOAD_STOP_EVENT.clear()

    @staticmethod
    def _song(name, source='kw'):
        return {'id': '', 'name': name, 'singer': 'S', 'source': source,
                'interval': '03:00', 'meta': '{}'}

    def _args(self, quality='flac'):
        return type('A', (), {'quality': quality})()

    def _wait_for_calls(self, calls, lock, n, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            with lock:
                if len(calls) >= n:
                    return True
            time.sleep(0.01)
        return False

    def test_prefetch_skips_initial_window_and_already_dispatched(self):
        import threading
        closed = threading.Event()
        songs = [self._song(f'歌{i}') for i in range(5)]
        args = self._args()
        args.workers = 2
        calls = []

        class Server:
            def get_urls(self, source, info, quality, **kwargs):
                calls.append(info['name'])
                return [{'url': 'https://test.invalid/a'}]

            def close(self):
                closed.set()

        eng.prefetch_mark_dispatched(songs[2], args.quality)
        stop = eng.start_prefetcher(songs, args, Server, workers=1)
        self.addCleanup(stop.set)
        self.assertTrue(closed.wait(2))
        self.assertEqual(calls, ['歌3', '歌4'])

    def test_short_playlist_needs_no_prefetch_process(self):
        args = self._args()
        args.workers = 4
        make = mock.Mock()
        self.addCleanup(eng.start_prefetcher([self._song('a')], args, make).set)
        make.assert_not_called()

    def test_existing_files_need_no_warmup_or_prefetch_but_upgrades_do(self):
        args = self._args()
        args.workers = 1
        songs = [self._song('a'), self._song('b')]
        with tempfile.TemporaryDirectory() as td:
            args.dir = td
            for song in songs:
                make_mp3(Path(td, f"S - {song['name']}.mp3"), bitrate_kbps=128)
            self.assertEqual(eng.songs_for_link_fetch(songs, args), [])
            args.upgrade_existing = True
            self.assertEqual(eng.songs_for_link_fetch(songs, args), songs)
            args.upgrade_existing = False
            Path(td, 'S - b.mp3').write_bytes(b'short')
            self.assertEqual(eng.songs_for_link_fetch(songs, args), songs[1:])

    def test_waiting_for_preferred_candidate_honors_stop(self):
        from concurrent.futures import Future
        eng.DOWNLOAD_STOP_EVENT.set()
        self.addCleanup(eng.DOWNLOAD_STOP_EVENT.clear)
        with self.assertRaises(InterruptedError):
            eng._wait_for_prefetch(Future(), time.time() + 2)

    def test_prefetch_failure_releases_foreground_waiter(self):
        import threading
        started, release, closed = (threading.Event() for _ in range(3))
        song = self._song('error')
        key = eng.prefetch_cache_key(song, 'kw', 'flac')

        class Server:
            def get_urls(self, *a, **kw):
                started.set()
                release.wait(2)
                raise RuntimeError('未返回有效链接')

            def close(self):
                closed.set()

        stop = eng.start_prefetcher([song], self._args(), Server, workers=1)
        try:
            self.assertTrue(started.wait(1))
            with eng._PREFETCH_LOCK:
                first = eng._PREFETCH_RUNNING[key]
            release.set()
            self.assertIsNone(first.result(timeout=1))
            self.assertTrue(closed.wait(2))
            self.assertIsNone(eng.prefetch_take(key, deadline=time.time() + 1))
            self.assertIn('未返回有效链接', eng.prefetch_failure_take(key))
        finally:
            release.set()
            stop.set()

    def test_prefetch_joins_first_result_and_preserves_backup(self):
        import threading
        started, release, closed = (threading.Event() for _ in range(3))
        song = self._song('a')
        key = eng.prefetch_cache_key(song, 'kw', 'flac')

        class Server:
            def get_urls(self, source, info, quality, **kwargs):
                started.set()
                return eng._FirstCandidates([{'url': 'https://test.invalid/first'}], 42)

            def request(self, cmd, cursor, progressive=False):
                if cursor == 42:
                    return {'ok': True, 'candidates': [{'url': 'https://test.invalid/second'}],
                            'cursor': 43}
                release.wait(3)
                return {'ok': True, 'candidates': [{'url': 'https://test.invalid/backup'}]}

            def close(self):
                closed.set()

        stop = eng.start_prefetcher([song], self._args(), Server, workers=1)
        try:
            self.assertTrue(started.wait(1))
            batch = eng.prefetch_take(key, deadline=time.time() + 1)
            self.assertEqual(batch[0]['url'], 'https://test.invalid/first')
            batch = eng.remaining_candidates(batch, None, 'kw', time.time() + 1)
            self.assertEqual(batch[0]['url'], 'https://test.invalid/second')
            self.assertIsInstance(batch, eng._FirstCandidates)
            self.assertFalse(batch.backups.done())
            release.set()
            more = eng.remaining_candidates(batch, None, 'kw', time.time() + 1)
            self.assertEqual(more, [{'url': 'https://test.invalid/backup'}])
            self.assertTrue(closed.wait(2))
            self.assertIsNone(eng.prefetch_take(key))
        finally:
            release.set()
            stop.set()

    def test_slow_prefetch_wait_is_bounded_and_late_result_discarded(self):
        import threading
        started, release, closed = (threading.Event() for _ in range(3))
        song = self._song('slow')
        key = eng.prefetch_cache_key(song, 'kw', 'flac')

        class Server:
            def get_urls(self, *a, **kw):
                started.set()
                release.wait(3)
                return [{'url': 'https://test.invalid/late'}]

            def close(self):
                closed.set()

        stop = eng.start_prefetcher([song], self._args(), Server, workers=1)
        try:
            self.assertTrue(started.wait(1))
            begin = time.time()
            self.assertIsNone(eng.prefetch_take(key, deadline=begin + 0.1))
            self.assertLess(time.time() - begin, 0.5)
            release.set()
            self.assertTrue(closed.wait(2))
            self.assertIsNone(eng.prefetch_take(key))
        finally:
            release.set()
            stop.set()

    def test_each_song_key_is_claimed_once_across_workers(self):
        """3 个 worker、6 首歌：每首歌只能被一个 worker 领取一次。"""
        import threading
        calls = []
        lock = threading.Lock()
        seen = threading.Event()
        songs = [self._song(f'歌{i}') for i in range(6)]

        class FakeServer:
            def get_urls(self, source, info, quality, exclude_urls=None, deadline=None, progressive=False):
                key = (info.get('name'), source, quality)
                with lock:
                    calls.append(key)
                    if len(calls) >= len(songs):
                        seen.set()
                # 刻意拉长：旧实现里所有 worker 都会在这段时间里
                # 同时发现「缓存里没有」，从而重复请求同一首。
                time.sleep(0.08)
                return [{'url': f'http://x/{info.get("name")}.flac', 'quality': quality}]

            def close(self):
                pass

        def make_server():
            return FakeServer()

        stop = eng.start_prefetcher(songs, self._args(), make_server, workers=3)
        try:
            self.assertTrue(seen.wait(5.0), '预取没有在 5 秒内跑完')
            # 多等一会儿，让旧实现里重复的请求有机会暴露出来
            time.sleep(0.25)
            with lock:
                snapshot = list(calls)
        finally:
            stop.set()
        self.assertEqual(len(snapshot), len(songs),
                         f'每首歌只能领取一次，实际请求 {len(snapshot)} 次: {snapshot}')
        self.assertEqual(len(set(snapshot)), len(songs),
                         '不同歌曲键必须全部被预取到')

    def test_duplicate_song_keys_are_prefetched_once(self):
        """歌单里同名同歌手同源同音质的重复记录只预取一次。"""
        import threading
        calls = []
        lock = threading.Lock()

        class FakeServer:
            def get_urls(self, source, info, quality, exclude_urls=None, deadline=None, progressive=False):
                with lock:
                    calls.append(info.get('name'))
                time.sleep(0.05)
                return [{'url': 'http://x/dup.mp3', 'quality': quality}]

            def close(self):
                pass

        songs = [self._song('重复歌'), self._song('重复歌'), self._song('重复歌')]
        stop = eng.start_prefetcher(songs, self._args(), lambda: FakeServer(), workers=2)
        try:
            self.assertTrue(self._wait_for_calls(calls, lock, 1, 5.0))
            time.sleep(0.25)
            with lock:
                snapshot = list(calls)
        finally:
            stop.set()
        self.assertEqual(snapshot, ['重复歌'], '重复歌曲键只能领取一次')

    def test_no_source_songs_are_not_claimed(self):
        """没有 source 的歌不该占用预取 worker，也不该发 get_urls。"""
        import threading
        calls = []
        lock = threading.Lock()

        class FakeServer:
            def get_urls(self, source, info, quality, exclude_urls=None, deadline=None, progressive=False):
                with lock:
                    calls.append(source)
                return [{'url': 'http://x/ok.mp3', 'quality': quality}]

            def close(self):
                pass

        songs = [self._song('无源歌', source=''), self._song('有源歌', source='kw')]
        stop = eng.start_prefetcher(songs, self._args(), lambda: FakeServer(), workers=2)
        try:
            self.assertTrue(self._wait_for_calls(calls, lock, 1, 5.0))
            time.sleep(0.2)
            with lock:
                snapshot = list(calls)
        finally:
            stop.set()
        self.assertEqual(snapshot, ['kw'], '没有 source 的条目必须跳过')

    def test_worker_exception_does_not_stop_other_songs(self):
        """一个 worker 取链抛异常不能吞掉队列里其它歌的预取。"""
        import threading
        calls = []
        lock = threading.Lock()

        class FakeServer:
            def get_urls(self, source, info, quality, exclude_urls=None, deadline=None, progressive=False):
                name = info.get('name')
                with lock:
                    calls.append(name)
                if name == '坏歌':
                    raise RuntimeError('取链接超时')
                return [{'url': f'http://x/{name}.flac', 'quality': quality}]

            def close(self):
                pass

        songs = [self._song('坏歌'), self._song('好歌1'), self._song('好歌2')]
        stop = eng.start_prefetcher(songs, self._args(), lambda: FakeServer(), workers=1)
        try:
            self.assertTrue(self._wait_for_calls(calls, lock, 3, 5.0))
            time.sleep(0.2)
        finally:
            stop.set()
        with lock:
            self.assertEqual(set(calls), {'坏歌', '好歌1', '好歌2'},
                             '异常后其余歌曲仍须被处理')
        self.assertIsNone(eng.prefetch_take(
            eng.prefetch_cache_key(songs[0], 'kw', 'flac')))
        self.assertIsNotNone(eng.prefetch_take(
            eng.prefetch_cache_key(songs[1], 'kw', 'flac')))

    def test_prefetch_failure_is_recorded_for_diagnostics(self):
        """预取失败要留证据，不能只静默吞掉——正式流程会实时取链兜底。"""
        import threading
        calls = []
        lock = threading.Lock()

        class FakeServer:
            def get_urls(self, source, info, quality, exclude_urls=None, deadline=None, progressive=False):
                with lock:
                    calls.append(info.get('name'))
                raise RuntimeError('取链接超时（平台排队）')

            def close(self):
                pass

        songs = [self._song('失败歌')]
        key = eng.prefetch_cache_key(songs[0], 'kw', 'flac')
        stop = eng.start_prefetcher(songs, self._args(), lambda: FakeServer(), workers=1)
        try:
            self.assertTrue(self._wait_for_calls(calls, lock, 1, 5.0))
            deadline = time.time() + 2
            msg = None
            while time.time() < deadline:
                msg = eng.prefetch_failure_take(key)
                if msg:
                    break
                time.sleep(0.01)
        finally:
            stop.set()
        self.assertIsNotNone(msg, '预取异常必须记录在预取失败表里')
        self.assertIn('取链接超时', msg)

    def test_stop_event_stops_claiming_new_songs(self):
        """停止后 worker 不再从队列领取新歌（用全局停止事件，避免时序竞态）。"""
        import threading
        calls = []
        lock = threading.Lock()
        eng.DOWNLOAD_STOP_EVENT.clear()

        class FakeServer:
            def get_urls(self, source, info, quality, exclude_urls=None, deadline=None, progressive=False):
                with lock:
                    calls.append(info.get('name'))
                eng.DOWNLOAD_STOP_EVENT.set()
                time.sleep(0.02)
                return [{'url': 'http://x/x.flac', 'quality': quality}]

            def close(self):
                pass

        songs = [self._song(f'歌{i}') for i in range(20)]
        stop = eng.start_prefetcher(songs, self._args(), lambda: FakeServer(), workers=2)
        try:
            time.sleep(0.4)
            with lock:
                snapshot = list(calls)
        finally:
            stop.set()
            eng.DOWNLOAD_STOP_EVENT.clear()
        self.assertLessEqual(len(snapshot), 2,
                             f'停止后不应继续领取，实际请求 {len(snapshot)} 次')
        self.assertLess(len(snapshot), len(songs))


if __name__ == '__main__':
    unittest.main(verbosity=2)
