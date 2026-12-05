"""一键成片后端测试：cd studio && python3 -m unittest test_edits

- 剪辑单校验 / 版本备份 / autocut / render 全部用假 runner，绝不调用 claude、也不花钱。
- 最后一条是真合成的小测试：只在项目自带 .venv 存在时跑，素材全部用 ffmpeg 现场生成在临时目录。
"""
import json
import re
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import autocut
import edits
import render
import server
from server import make_server

DOC = """# 第 1 集 测试

## 第二部分：分镜

#### 第一场：战火

##### S01｜0:00–0:04｜开场
- **画面**：小城远景。
- **台词**：Hallo Welt.

##### S02｜0:04–0:08｜街道
- **画面**：街道空镜。

##### 卡 1｜0:08–0:10｜书名字卡
- 黑底白字，后期做。
"""


def make_project(root):
    p = Path(root) / "demo"
    (p / "docs").mkdir(parents=True)
    (p / "docs/第1集-测试.md").write_text(DOC, encoding="utf-8")
    (p / "segments/S01").mkdir(parents=True)
    (p / "segments/S01/take1.mp4").write_bytes(b"0123")
    (p / "segments/S02").mkdir(parents=True)
    (p / "segments/S02/take2.mp4").write_bytes(b"4567")
    (p / "segments/P1/画面").mkdir(parents=True)
    (p / "segments/P1/画面/照片.png").write_bytes(b"png")
    (p / "assets/music").mkdir(parents=True)
    (p / "assets/music/loop.mp3").write_bytes(b"mp3")
    (p / "assets/sfx").mkdir(parents=True)
    (p / "assets/sfx/boom.wav").write_bytes(b"wav")
    (p / "project.json").write_text(json.dumps({
        "title": "演示",
        "segments": [
            {"id": "S01", "title": "开场", "status": "done", "chosen": "take1.mp4", "episode": 1},
            {"id": "S02", "title": "街道", "status": "done", "chosen": "take2.mp4", "episode": 1},
        ],
    }, ensure_ascii=False), encoding="utf-8")
    return p


def fake_duration(_path):
    return 4.0


def valid_edit():
    return {
        "episode": 1,
        "video": [
            {"segment": "S01", "file": "segments/S01/take1.mp4", "in": 0, "out": 4,
             "transition": {"type": "cut", "duration": 0}, "audio_lead": 0, "gain_db": 0},
            {"segment": "S02", "file": "segments/S02/take2.mp4", "in": 0.2, "out": 3.4,
             "transition": {"type": "dissolve", "duration": 0.4}},
        ],
        "cards": [{"segment": "卡 1", "after": "S02", "seconds": 2,
                   "lines": ["示例短剧"], "sub": "本剧纯属虚构"}],
        "stills": [{"segment": "P1", "after": "S02", "image": "segments/P1/画面/照片.png",
                    "seconds": 2, "zoom_to": 1.15}],
        "music": [
            {"file": "assets/music/loop.mp3", "start": 0, "duration": 3, "gain_db": -18,
             "label": "低频鼓点，越来越密", "fade_in": 0.5, "fade_out": 0.5},
            {"file": None, "start": 4, "duration": 2, "gain_db": -14, "label": "二胡，很轻"},
        ],
        "sfx": [{"file": "assets/sfx/boom.wav", "start": 2, "gain_db": -6, "label": "炮响"}],
        "subs": [
            {"start": 0.5, "end": 2, "text": "某年某月·某座小城", "kind": "place"},
            {"start": 1.5, "end": 2.5, "text": "我们还有多少时间？", "kind": "dialogue"},
            {"start": 0, "end": 10, "text": "本片由 AI 生成", "kind": "ai"},
        ],
        "report": "开头 3 秒钩子：有；结尾 6 秒悬念：有；还缺：音乐",
    }


def edit_block(data):
    return "先说一句思路。\n```edit\n" + json.dumps(data, ensure_ascii=False) + "\n```\n"


class EditValidationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = make_project(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def check(self, data, expect_ok=True, contains=None):
        clean, err = edits.validate_edit(self.p, data, duration_fn=fake_duration)
        if expect_ok:
            self.assertIsNone(err)
            self.assertIsNotNone(clean)
        else:
            self.assertIsNone(clean, data)
            self.assertTrue(err)
            if contains:
                self.assertIn(contains, err)
        return clean, err

    def test_valid_edit_is_normalized(self):
        clean, _ = self.check(valid_edit())
        self.assertEqual(clean["episode"], 1)
        self.assertEqual(clean["source"], "auto")
        self.assertEqual(len(clean["video"]), 2)
        self.assertEqual(clean["video"][1]["transition"], {"type": "dissolve", "duration": 0.4})
        self.assertEqual(clean["video"][0]["audio_lead"], 0)
        self.assertEqual(clean["music"][0]["gain_db"], -18)
        self.assertIsNone(clean["music"][1]["file"])
        self.assertEqual(clean["cards"][0]["after"], "S02")
        self.assertEqual(clean["stills"][0]["zoom_to"], 1.15)
        self.assertEqual([s["kind"] for s in clean["subs"]], ["place", "dialogue", "ai"])

    def test_bad_video_items_are_rejected(self):
        cases = []
        data = valid_edit(); data["video"] = []; cases.append((data, "至少要有"))
        data = valid_edit(); data["video"][0]["file"] = "segments/S01/nope.mp4"; cases.append((data, "不存在"))
        data = valid_edit(); data["video"][0]["file"] = "/etc/passwd"; cases.append((data, "相对路径"))
        data = valid_edit(); data["video"][0]["file"] = "../S01/take1.mp4"; cases.append((data, "跳出"))
        data = valid_edit(); data["video"][0]["file"] = "docs/第1集-测试.md"; cases.append((data, "格式"))
        data = valid_edit(); data["video"][0]["in"] = 3; data["video"][0]["out"] = 3; cases.append((data, "小于"))
        data = valid_edit(); data["video"][0]["in"] = -1; cases.append((data, "不能小于"))
        data = valid_edit(); data["video"][0]["out"] = 9; cases.append((data, "超出素材时长"))
        data = valid_edit(); data["video"][1]["segment"] = "S01"; cases.append((data, "重复"))
        data = valid_edit(); data["video"][0]["transition"] = {"type": "wipe", "duration": 0.3}
        cases.append((data, "转场类型"))
        data = valid_edit(); data["video"][0]["transition"] = {"type": "dissolve", "duration": 2}
        cases.append((data, "不能大于"))
        data = valid_edit(); data["video"][0]["gain_db"] = "大声"; cases.append((data, "必须是数字"))
        for data, contains in cases:
            self.check(data, expect_ok=False, contains=contains)

    def test_bad_cards_stills_and_subs_are_rejected(self):
        cases = []
        data = valid_edit(); data["cards"][0]["after"] = "S99"; cases.append((data, "after"))
        data = valid_edit(); data["cards"][0]["lines"] = "示例短剧"; cases.append((data, "lines"))
        data = valid_edit(); data["cards"][0]["seconds"] = 0; cases.append((data, "seconds"))
        data = valid_edit(); data["stills"][0]["image"] = "segments/P1/照片.jpg"
        cases.append((data, "不存在"))
        data = valid_edit(); data["stills"][0]["zoom_to"] = 3; cases.append((data, "不能大于"))
        data = valid_edit(); data["music"][1]["label"] = ""; cases.append((data, "label"))
        data = valid_edit(); data["music"][0]["duration"] = 0; cases.append((data, "duration"))
        data = valid_edit(); data["sfx"][0]["file"] = "assets/sfx/nope.wav"; cases.append((data, "不存在"))
        data = valid_edit(); data["subs"][0]["end"] = data["subs"][0]["start"]; cases.append((data, "end"))
        data = valid_edit(); data["subs"][0]["kind"] = "shout"; cases.append((data, "kind"))
        data = valid_edit(); data["subs"][0]["text"] = "字" * 41; cases.append((data, "40"))
        for data, contains in cases:
            self.check(data, expect_ok=False, contains=contains)

    def test_audio_tail_audio_in_music_src_start_and_voice_are_valid(self):
        data = valid_edit()
        data["video"][1]["audio_tail"] = 0.5
        data["video"][1]["audio_in"] = 0.0
        data["music"][0]["src_start"] = 1.5
        data["music"][0]["loop"] = True
        data["sfx"][0]["kind"] = "voice"
        data["sfx"][0]["duration"] = 1.0
        clean, _ = self.check(data)
        self.assertEqual(clean["video"][1]["audio_tail"], 0.5)
        self.assertEqual(clean["video"][1]["audio_in"], 0.0)
        self.assertEqual(clean["video"][0]["audio_tail"], 0)     # 默认 0
        self.assertEqual(clean["video"][0]["audio_in"], 0.0)     # 默认等于 in
        self.assertEqual(clean["music"][0]["src_start"], 1.5)
        self.assertTrue(clean["music"][0]["loop"])
        self.assertFalse(clean["music"][1]["loop"])
        self.assertEqual(clean["sfx"][0]["kind"], "voice")
        self.assertEqual(clean["sfx"][0]["duration"], 1.0)

    def test_new_audio_fields_are_rejected(self):
        cases = []
        data = valid_edit(); data["video"][1]["audio_tail"] = 5
        cases.append((data, "不能大于 4"))
        data = valid_edit(); data["video"][1]["audio_tail"] = 1.0
        cases.append((data, "超出了素材"))
        data = valid_edit(); data["video"][1]["audio_in"] = 3.4
        cases.append((data, "早于 out"))
        data = valid_edit(); data["video"][1]["audio_in"] = -0.5
        cases.append((data, "不能小于"))
        data = valid_edit(); data["video"][0]["audio_tail"] = "一点"
        cases.append((data, "必须是数字"))
        data = valid_edit(); data["music"][0]["src_start"] = 9
        cases.append((data, "不能超过音乐文件时长"))
        data = valid_edit(); data["music"][0]["src_start"] = -1
        cases.append((data, "不能小于"))
        data = valid_edit(); data["music"][0]["loop"] = "是"
        cases.append((data, "true 或 false"))
        data = valid_edit(); data["sfx"][0]["kind"] = "music"
        cases.append((data, "sfx / voice"))
        data = valid_edit(); data["sfx"][0]["duration"] = 0
        cases.append((data, "不能小于"))
        for data, contains in cases:
            self.check(data, expect_ok=False, contains=contains)

    def test_two_segments_talking_too_long_is_rejected(self):
        data = valid_edit()
        data["video"].append({"segment": "S03", "file": "segments/S01/take1.mp4", "in": 0, "out": 4,
                              "transition": {"type": "cut", "duration": 0}, "audio_lead": 4.0})
        data["video"][1]["audio_tail"] = 0.5
        _clean, err = edits.validate_edit(self.p, data, duration_fn=fake_duration)
        self.assertIn("超过 4 秒", err)
        self.assertIn("声音延续", err)
        # 把提前量收到 3 秒：0.5 + 3.0 = 3.5 秒，允许
        data["video"][2]["audio_lead"] = 3.0
        clean, err = edits.validate_edit(self.p, data, duration_fn=fake_duration)
        self.assertIsNone(err, clean)

    def test_black_card_without_text_is_allowed(self):
        data = valid_edit()
        data["cards"].append({"segment": "卡 2", "after": "S01", "seconds": 1, "lines": []})
        clean, _ = self.check(data)
        self.assertEqual(clean["cards"][1]["lines"], [])

    def test_episode_must_match(self):
        data = valid_edit()
        data["episode"] = 2
        _clean, err = edits.validate_edit(self.p, data, episode=1, duration_fn=fake_duration)
        self.assertIn("对不上", err)

    def test_too_long_subtitle_is_rejected(self):
        data = valid_edit()
        data["subs"][0]["text"] = "这是一条超过四十个字的字幕" * 4
        _clean, err = edits.validate_edit(self.p, data, duration_fn=fake_duration)
        self.assertIn("40", err)

    def test_save_is_atomic_and_sets_source_and_time(self):
        saved, err = edits.save_edit(self.p, valid_edit(), source="auto", duration_fn=fake_duration)
        self.assertIsNone(err)
        self.assertEqual(saved["source"], "auto")
        self.assertTrue(saved["updated"])
        on_disk = json.loads((self.p / "edits/第1集.json").read_text(encoding="utf-8"))
        self.assertEqual(on_disk["subs"], saved["subs"])
        _data, err = edits.read_edit(self.p, 1)
        self.assertIsNone(err)
        self.assertEqual(edits.read_edit(self.p, 2), (None, None))

    def test_backups_keep_at_most_twenty(self):
        for i in range(26):
            data = valid_edit()
            data["report"] = f"第 {i} 版"
            _saved, err = edits.save_edit(self.p, data, duration_fn=fake_duration)
            self.assertIsNone(err)
        old = edits.backups(self.p, 1)
        self.assertEqual(len(old), edits.MAX_BACKUPS)
        self.assertTrue(all(p.name.startswith("第1集.") for p in old))
        latest = json.loads((self.p / "edits/第1集.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["report"], "第 25 版")


class AutocutTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = make_project(self.tmp.name)
        autocut._tasks.clear()

    def tearDown(self):
        autocut._tasks.clear()
        self.tmp.cleanup()

    def start(self, reply, events=None, whisper=None):
        events = events if events is not None else []

        def runner(project_dir, target, message, sid, model):
            events.append(("claude", sid, message, model))
            if callable(reply):
                return reply(len([e for e in events if e[0] == "claude"]), message, sid)
            return reply, "s1", None

        def whisper_runner(project_dir, rel_file, start, end):
            events.append(("whisper", rel_file))
            return whisper if whisper is not None else [("Hallo", 1.2, 2.0), ("Welt", 2.0, 2.8)]

        def render_runner(cmd):
            events.append(("render", cmd))
            return True, "ok"

        status, err = autocut.start_autocut(
            self.p, 1, runner=runner, whisper_runner=whisper_runner, render_runner=render_runner,
            background=False, duration_fn=fake_duration, sheet_fn=lambda *a: None)
        return status, err, events

    def test_autocut_writes_edit_aligns_subs_and_renders(self):
        status, err, events = self.start(edit_block(valid_edit()))
        self.assertIsNone(err)
        self.assertFalse(status["running"])
        self.assertIsNone(status["error"])
        self.assertEqual(status["edit"], "edits/第1集.json")
        self.assertEqual(status["output"], "cuts/第1集-v1.mp4")
        # 顺序：Claude → 对字幕（whisper）→ 合成
        kinds = [e[0] for e in events]
        self.assertEqual(kinds[0], "claude")
        self.assertEqual(kinds[-1], "render")
        self.assertIn("whisper", kinds)
        # 新开一次会话，不 resume 本集聊天；固定用 Claude
        self.assertIsNone(events[0][1])
        self.assertEqual(events[0][3], "claude")
        self.assertIn("```edit", events[0][2])
        self.assertIn("声音和音乐总表", events[0][2])
        self.assertIn("assets/music/loop.mp3", events[0][2])
        # 剪辑单存成 auto，字幕按实际说话时间校准
        data = json.loads((self.p / "edits/第1集.json").read_text(encoding="utf-8"))
        self.assertEqual(data["source"], "auto")
        dialogue = next(s for s in data["subs"] if s["kind"] == "dialogue")
        self.assertAlmostEqual(dialogue["start"], 1.2, places=1)
        self.assertAlmostEqual(dialogue["end"], 2.8, places=1)
        self.assertIn("字幕对齐", data["report"])
        self.assertIn("待配乐：二胡，很轻", data["report"])
        # 成片的剪辑单副本
        self.assertTrue((self.p / "cuts/第1集-v1.json").is_file())

    def test_bad_reply_is_sent_back_once_then_succeeds(self):
        calls = []

        def reply(n, _message, _sid):
            calls.append(n)
            if n == 1:
                return edit_block({"episode": 1, "video": []}), "s1", None
            return edit_block(valid_edit()), "s1", None

        status, err, events = self.start(reply)
        self.assertIsNone(err)
        self.assertIsNone(status["error"])
        self.assertEqual(len(calls), 2)
        second = [e for e in events if e[0] == "claude"][1]
        self.assertEqual(second[1], "s1")     # 同一次会话 resume
        self.assertIn("程序检查没通过", second[2])
        self.assertIn("至少要有", second[2])

    def test_two_bad_replies_fail_the_task(self):
        calls = []

        def reply(n, _message, _sid):
            calls.append(n)
            return "这次忘了给代码块", "s1", None

        status, err, _events = self.start(reply)
        self.assertIsNone(err)
        self.assertFalse(status["running"])
        self.assertIn("两次", status["error"])
        self.assertEqual(len(calls), 1 + autocut.MAX_FIX_ROUNDS)
        self.assertIsNone(status["output"])
        self.assertFalse((self.p / "edits/第1集.json").exists())

    def test_second_autocut_is_rejected_while_running(self):
        gate = threading.Event()

        def slow(*_args):
            gate.wait(5)
            return edit_block(valid_edit()), "s1", None

        status, err = autocut.start_autocut(
            self.p, 1, runner=slow, whisper_runner=lambda *a: [],
            render_runner=lambda cmd: (True, "ok"), background=True,
            duration_fn=fake_duration, sheet_fn=lambda *a: None)
        self.assertIsNone(err)
        self.assertTrue(status["running"])
        _status, err = autocut.start_autocut(
            self.p, 1, runner=slow, whisper_runner=lambda *a: [],
            render_runner=lambda cmd: (True, "ok"), background=True,
            duration_fn=fake_duration, sheet_fn=lambda *a: None)
        self.assertTrue(err)
        self.assertIn("已有", err)
        gate.set()
        for _ in range(300):
            if not autocut.autocut_status(self.p)["running"]:
                break
            time.sleep(0.02)
        self.assertFalse(autocut.autocut_status(self.p)["running"])

    def test_collect_episode_uses_storyboard_order_and_lists_missing(self):
        pack = autocut.collect_episode(self.p, 1, duration_fn=fake_duration, sheet_fn=lambda *a: None)
        self.assertEqual([v["segment"] for v in pack["videos"]], ["S01", "S02"])
        self.assertEqual([p["segment"] for p in pack["posts"]], ["卡 1"])
        self.assertEqual(pack["missing"], [])
        self.assertEqual(pack["music"], ["assets/music/loop.mp3"])
        self.assertEqual(pack["sfx"], ["assets/sfx/boom.wav"])
        # 用户调过顺序 / 移出轨道
        meta = json.loads((self.p / "project.json").read_text(encoding="utf-8"))
        meta["timelines"] = {"1": {"order": ["S02", "S01"], "hidden": ["S01"]}}
        (self.p / "project.json").write_text(json.dumps(meta), encoding="utf-8")
        pack = autocut.collect_episode(self.p, 1, duration_fn=fake_duration, sheet_fn=lambda *a: None)
        self.assertEqual([v["segment"] for v in pack["videos"]], ["S02"])
        self.assertEqual(pack["missing"], [])   # 用户主动移出轨道，不算“没选中视频”

    def test_parse_edit_reply(self):
        data, err = autocut.parse_edit_reply(edit_block(valid_edit()))
        self.assertIsNone(err)
        self.assertEqual(data["episode"], 1)
        data, err = autocut.parse_edit_reply("没有代码块")
        self.assertIsNone(data)
        self.assertIn("edit", err)
        data, err = autocut.parse_edit_reply("```edit\n不是 JSON\n```")
        self.assertIsNone(data)
        self.assertIn("JSON", err)


class RenderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = make_project(self.tmp.name)
        saved, err = edits.save_edit(self.p, valid_edit(), source="auto", duration_fn=fake_duration)
        self.assertIsNone(err)
        render._render.clear()

    def tearDown(self):
        render._render.clear()
        self.tmp.cleanup()

    def test_render_command_and_version_increment(self):
        (self.p / "cuts").mkdir()
        (self.p / "cuts/第1集-v1.mp4").write_bytes(b"old")
        calls = []

        def fake(cmd):
            calls.append(cmd)
            # 假 runner 不真合成，但要留下文件，下一版才会递增
            Path(cmd[4]).parent.mkdir(parents=True, exist_ok=True)
            Path(cmd[4]).write_bytes(b"fake")
            return True, "ok"

        status, err = render.start_render(self.p, 1, runner=fake, background=False)
        self.assertIsNone(err)
        self.assertFalse(status["running"])
        self.assertIsNone(status["error"])
        self.assertEqual(status["output"], "cuts/第1集-v2.mp4")
        cmd = calls[0]
        self.assertTrue(cmd[0].endswith("/.venv/bin/python"), cmd[0])
        self.assertEqual(Path(cmd[1]).name, "render_episode.py")
        self.assertEqual(cmd[2], str(self.p))
        self.assertEqual(cmd[3], "1")
        self.assertTrue(cmd[4].endswith("cuts/第1集-v2.mp4"))
        self.assertEqual((self.p / "cuts/第1集-v1.mp4").read_bytes(), b"old")
        self.assertTrue((self.p / "cuts/第1集-v2.json").is_file())
        # 再合成一次：v3，旧版本不动
        status, err = render.start_render(self.p, 1, runner=fake, background=False)
        self.assertIsNone(err)
        self.assertEqual(status["output"], "cuts/第1集-v3.mp4")
        status, err = render.start_render(self.p, 1, runner=fake, background=False)
        self.assertEqual(status["output"], "cuts/第1集-v4.mp4")

    def test_missing_venv_gives_clear_hint(self):
        with mock.patch.object(render, "venv_ready", lambda: False):
            status, err = render.start_render(self.p, 1, runner=lambda cmd: (True, "ok"), background=False)
        self.assertIsNone(status)
        self.assertIn(".venv", err)

    def test_render_needs_an_edit(self):
        (self.p / "edits/第1集.json").unlink()
        _status, err = render.start_render(self.p, 1, runner=lambda cmd: (True, "ok"), background=False)
        self.assertIn("还没有剪辑单", err)

    def test_second_render_is_rejected_while_running(self):
        gate = threading.Event()

        def slow(_cmd):
            gate.wait(5)
            return True, "ok"

        status, err = render.start_render(self.p, 1, runner=slow, background=True)
        self.assertIsNone(err)
        self.assertTrue(status["running"])
        _status, err = render.start_render(self.p, 1, runner=slow, background=True)
        self.assertIn("已有", err)
        gate.set()
        for _ in range(300):
            if not render.render_status(self.p)["running"]:
                break
            time.sleep(0.02)
        self.assertFalse(render.render_status(self.p)["running"])


class EditHttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.p = make_project(cls.root)
        cls.server = make_server(cls.root, 0)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.tmp.cleanup()

    def request(self, path, payload=None, method="GET"):
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_get_put_and_post_edit(self):
        status, body = self.request("/api/projects/demo/edit?episode=1")
        self.assertEqual(status, 200)
        self.assertEqual((body["episode"], body["exists"], body["edit"]), (1, False, None))
        self.assertIn("media", body)
        self.assertIn("versions", body)
        with mock.patch("edits.probe_duration", fake_duration):
            status, saved = self.request("/api/projects/demo/edit", valid_edit(), "PUT")
            self.assertEqual(status, 200, saved)
            self.assertEqual(saved["source"], "user")
            status, body = self.request("/api/projects/demo/edit?episode=1")
            self.assertEqual(status, 200)
            self.assertTrue(body["exists"])
            self.assertEqual(body["edit"]["video"][0]["segment"], "S01")
            # POST 也收（有的前端只会 POST）
            status, saved = self.request("/api/projects/demo/edit", valid_edit(), "POST")
            self.assertEqual(status, 200)
            self.assertEqual(len(edits.backups(self.p, 1)), 1)
            bad = valid_edit()
            bad["video"][0]["file"] = "segments/S01/nope.mp4"
            status, body = self.request("/api/projects/demo/edit", bad, "PUT")
            self.assertEqual(status, 400)
            self.assertIn("不存在", body["error"])

    def test_status_endpoints_default_to_idle(self):
        for name in ("autocut", "render"):
            status, body = self.request(f"/api/projects/demo/{name}")
            self.assertEqual(status, 200)
            self.assertFalse(body["running"])
        status, body = self.request("/api/projects/demo/edit?episode=x")
        self.assertEqual(status, 400)

    def test_render_post_without_edit_is_rejected(self):
        status, body = self.request("/api/projects/demo/render", {"episode": 3}, "POST")
        self.assertEqual(status, 400)
        self.assertIn("剪辑单", body["error"])


class EditInfoHttpTest(unittest.TestCase):
    """剪辑台的 GET /edit：除了剪辑单，还要给素材清单、素材时长、排布和成片版本。"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.p = make_project(cls.root)
        cls.server = make_server(cls.root, 0)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.tmp.cleanup()

    def request(self, path, payload=None, method="GET"):
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_get_edit_includes_media_durations_layout_and_versions(self):
        saved, err = edits.save_edit(self.p, valid_edit(), source="auto", duration_fn=fake_duration)
        self.assertIsNone(err)
        cuts = self.p / "cuts"
        cuts.mkdir(exist_ok=True)
        for name in ("第1集-v2.mp4", "第1集-v1.mp4", "第2集-v1.mp4", "not-a-cut.mp4"):
            (cuts / name).write_bytes(b"x")
        with mock.patch("edits.probe_duration", fake_duration):
            status, body = self.request("/api/projects/demo/edit?episode=1")
        self.assertEqual(status, 200, body)
        self.assertTrue(body["exists"])
        self.assertEqual(body["edit"]["video"][0]["segment"], "S01")
        self.assertEqual(body["media"], {"music": ["assets/music/loop.mp3"],
                                         "sfx": ["assets/sfx/boom.wav"]})
        self.assertEqual(body["durations"], {"segments/S01/take1.mp4": 4.0,
                                             "segments/S02/take2.mp4": 4.0})
        # 同一段后面：静帧在前、字卡在后（2026-11-19：P1 照片要在"下一集"黑场之前）
        self.assertEqual([e["kind"] for e in body["layout"]], ["video", "video", "still", "card"])
        self.assertEqual(body["layout"][0]["start"], 0)
        self.assertEqual(body["layout"][1]["start"], 3.6)   # dissolve 重叠 0.4 秒
        self.assertEqual(body["layout"][1]["overlap"], 0.4)
        self.assertEqual(body["versions"], ["cuts/第1集-v1.mp4", "cuts/第1集-v2.mp4"])

    def test_get_edit_without_edit_still_has_editor_fields(self):
        status, body = self.request("/api/projects/demo/edit?episode=9")
        self.assertEqual(status, 200)
        self.assertFalse(body["exists"])
        self.assertIsNone(body["edit"])
        self.assertEqual(body["media"]["music"], ["assets/music/loop.mp3"])
        self.assertEqual(body["durations"], {})
        self.assertEqual(body["layout"], [])
        self.assertEqual(body["versions"], [])

    def test_put_invalid_edit_returns_chinese_400(self):
        bad = valid_edit()
        bad["video"][0]["out"] = 99
        with mock.patch("edits.probe_duration", fake_duration):
            status, body = self.request("/api/projects/demo/edit", bad, "PUT")
        self.assertEqual(status, 400)
        self.assertIn("超出素材时长", body["error"])


def make_sine_clip(path, seconds, freq, color="blue"):
    """现场生成一段带纯正弦声的测试视频（画面用纯色）。"""
    res = subprocess.run(
        ["ffmpeg", "-y", "-v", "error",
         "-f", "lavfi", "-i", f"color=c={color}:size=480x854:rate=24:duration={seconds}",
         "-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=48000:duration={seconds}",
         "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path)],
        capture_output=True, text=True, timeout=180)
    if res.returncode != 0:
        raise RuntimeError(res.stderr[-500:])
    return path


def make_sine_audio(path, seconds, freq):
    res = subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
         "-i", f"sine=frequency={freq}:sample_rate=48000:duration={seconds}", str(path)],
        capture_output=True, text=True, timeout=180)
    if res.returncode != 0:
        raise RuntimeError(res.stderr[-500:])
    return path


def band_rms_db(path, start, seconds, freq):
    """成片里某一段时间、某个频率附近有多响（带通 + astats，dBFS 近似值）。"""
    res = subprocess.run(
        ["ffmpeg", "-v", "info", "-ss", f"{start:.3f}", "-t", f"{seconds:.3f}", "-i", str(path),
         "-af", (f"bandpass=f={freq}:width_type=q:w=6,bandpass=f={freq}:width_type=q:w=6,"
                 "astats=metadata=0:reset=0"),
         "-f", "null", "-"], capture_output=True, text=True, timeout=120)
    tail = res.stderr.split("Overall")[-1]
    found = re.findall(r"RMS level dB:\s*(-?inf|-?[\d.]+)", tail)
    if not found:
        found = re.findall(r"RMS level dB:\s*(-?inf|-?[\d.]+)", res.stderr)
    for value in reversed(found):
        if value.endswith("inf"):
            return -120.0
        return float(value)
    return -120.0


@unittest.skipUnless(render.venv_ready(), "项目自带 .venv 不存在，跳过真合成测试")
class RealRenderTest(unittest.TestCase):
    """真合成：ffmpeg 现场生成两段 2 秒测试视频，跑 render_episode.py 检查输出。"""

    def render_edit(self, p, tmp, edit):
        """写剪辑单、跑一次真合成，返回 (成片路径, 合成输出)。"""
        (p / "edits").mkdir(parents=True, exist_ok=True)
        (p / "edits/第1集.json").write_text(json.dumps(edit, ensure_ascii=False), encoding="utf-8")
        out = p / "cuts/第1集-v1.mp4"
        cmd = [str(render.venv_python()), str(render.SCRIPT), str(p), "1", str(out), str(Path(tmp) / "w")]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        self.assertEqual(res.returncode, 0, (res.stderr or res.stdout)[-1500:])
        self.assertTrue(out.is_file())
        return out, res

    def test_render_two_clips_with_dissolve_subtitle_and_ai_badge(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "real"
            (p / "segments/A").mkdir(parents=True)
            (p / "segments/B").mkdir(parents=True)
            (p / "edits").mkdir()
            sources = {"A": "testsrc=size=480x854:rate=24:duration=2",
                       "B": "color=c=red:size=480x854:rate=24:duration=2"}
            for name, source in sources.items():
                out = p / f"segments/{name}/take.mp4"
                cmd = ["ffmpeg", "-y", "-v", "error",
                       "-f", "lavfi", "-i", source,
                       "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=2",
                       "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(out)]
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
                self.assertEqual(res.returncode, 0, res.stderr[-400:])
            edit = {
                "episode": 1, "source": "user",
                "video": [
                    {"segment": "A", "file": "segments/A/take.mp4", "in": 0, "out": 2,
                     "transition": {"type": "cut", "duration": 0}},
                    {"segment": "B", "file": "segments/B/take.mp4", "in": 0, "out": 2,
                     "transition": {"type": "dissolve", "duration": 0.4}},
                ],
                "subs": [
                    {"start": 0.3, "end": 1.5, "text": "测试字幕", "kind": "dialogue"},
                    {"start": 0, "end": 3.6, "text": "本片由 AI 生成", "kind": "ai"},
                ],
                "report": "测试",
            }
            (p / "edits/第1集.json").write_text(json.dumps(edit, ensure_ascii=False), encoding="utf-8")
            out = p / "cuts/第1集-v1.mp4"
            tmp_dir = Path(tmp) / "work"
            cmd = [str(render.venv_python()), str(render.SCRIPT), str(p), "1", str(out), str(tmp_dir)]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
            self.assertEqual(res.returncode, 0, (res.stderr or res.stdout)[-1500:])
            self.assertTrue(out.is_file())
            self.assertTrue(out.with_suffix(".json").is_file())
            dur = edits.probe_duration(out)
            self.assertIsNotNone(dur)
            self.assertAlmostEqual(dur, 3.6, delta=0.3)   # dissolve 吃掉 0.4 秒重叠
            probe = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
                 "-of", "csv=p=0", str(out)], capture_output=True, text=True, timeout=60)
            self.assertTrue(probe.stdout.strip(), "成片里要有音轨")

    def test_render_cards_stills_music_sfx_and_black(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "full"
            for folder in ("segments/A", "segments/B", "assets/music", "assets/sfx", "edits"):
                (p / folder).mkdir(parents=True, exist_ok=True)
            for name, color in (("A", "blue"), ("B", "red")):
                res = subprocess.run(
                    ["ffmpeg", "-y", "-v", "error",
                     "-f", "lavfi", "-i", f"color=c={color}:size=480x854:rate=24:duration=2",
                     "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=2",
                     "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                     str(p / f"segments/{name}/take.mp4")], capture_output=True, text=True, timeout=120)
                self.assertEqual(res.returncode, 0, res.stderr[-400:])
            subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=green:size=480x854",
                 "-frames:v", "1", str(p / "still.png")], capture_output=True, text=True, timeout=120)
            for path, freq, seconds in ((p / "assets/music/loop.mp3", 220, 4),
                                        (p / "assets/music/soft.wav", 330, 4),
                                        (p / "assets/sfx/boom.wav", 880, 1)):
                subprocess.run(
                    ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                     "-i", f"sine=frequency={freq}:sample_rate=48000:duration={seconds}", str(path)],
                    capture_output=True, text=True, timeout=120)
            edit = {
                "episode": 1, "source": "user",
                "video": [
                    {"segment": "A", "file": "segments/A/take.mp4", "in": 0, "out": 2,
                     "transition": {"type": "cut", "duration": 0}},
                    {"segment": "B", "file": "segments/B/take.mp4", "in": 0, "out": 2,
                     "transition": {"type": "black", "duration": 0.3}, "audio_lead": 0.3},
                ],
                "cards": [{"segment": "卡 1", "after": "A", "seconds": 1,
                           "lines": ["示例短剧"], "sub": "本剧纯属虚构"}],
                "stills": [{"segment": "P1", "after": "B", "image": "still.png",
                            "seconds": 1, "zoom_to": 1.1}],
                "music": [
                    {"file": "assets/music/loop.mp3", "start": 0, "duration": 3,
                     "gain_db": -20, "label": "鼓点", "fade_in": 0.5, "fade_out": 0.5},
                    {"file": "assets/music/soft.wav", "start": 2, "duration": 2,
                     "gain_db": -22, "label": "二胡", "fade_in": 0.3, "fade_out": 0.3},
                ],
                "sfx": [{"file": "assets/sfx/boom.wav", "start": 2, "gain_db": -6, "label": "炮响"}],
                "subs": [
                    {"start": 0.5, "end": 1.5, "text": "有人吗？", "kind": "dialogue"},
                    {"start": 0, "end": 5.7, "text": "本片由 AI 生成", "kind": "ai"},
                    {"start": 0.2, "end": 2, "text": "小雨", "kind": "name"},
                    {"start": 2.2, "end": 3.4, "text": "某年某月·某座小城", "kind": "place"},
                    {"start": 3.6, "end": 5.2, "text": "示例短剧", "kind": "title"},
                ],
                "report": "测试",
            }
            (p / "edits/第1集.json").write_text(json.dumps(edit, ensure_ascii=False), encoding="utf-8")
            out = p / "cuts/第1集-v1.mp4"
            cmd = [str(render.venv_python()), str(render.SCRIPT), str(p), "1", str(out), str(Path(tmp) / "w")]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
            self.assertEqual(res.returncode, 0, (res.stderr or res.stdout)[-1500:])
            dur = edits.probe_duration(out)
            self.assertAlmostEqual(dur, 5.7, delta=0.3)   # 2 + 1 + 2 - 0.3 + 1

    def test_render_l_cut_keeps_previous_voice_over_next_picture(self):
        """第一段 audio_tail=1：第二段画面开头 1 秒里，仍是第一段的声音在说。"""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "lcut"
            for folder in ("segments/A", "segments/B", "edits"):
                (p / folder).mkdir(parents=True, exist_ok=True)
            make_sine_clip(p / "segments/A/take.mp4", 3, 440, "blue")
            make_sine_clip(p / "segments/B/take.mp4", 2, 880, "red")
            edit = {
                "episode": 1, "source": "user",
                "video": [
                    {"segment": "A", "file": "segments/A/take.mp4", "in": 0, "out": 2,
                     "transition": {"type": "cut", "duration": 0}, "audio_tail": 1.0},
                    {"segment": "B", "file": "segments/B/take.mp4", "in": 0, "out": 2,
                     "transition": {"type": "cut", "duration": 0}},
                ],
                "report": "L-cut 测试",
            }
            out, _res = self.render_edit(p, tmp, edit)
            self.assertAlmostEqual(edits.probe_duration(out), 4.0, delta=0.3)
            # 第二段画面的第 1 秒：第一段的 440Hz 仍占主导（下一段自己的 880Hz 让到 -18dB）
            first, nxt = band_rms_db(out, 2.1, 0.7, 440), band_rms_db(out, 2.1, 0.7, 880)
            self.assertGreater(first, nxt + 6, (first, nxt))
            # 第一段的声音结束以后：第二段自己的 880Hz 接管
            tail, own = band_rms_db(out, 3.2, 0.6, 440), band_rms_db(out, 3.2, 0.6, 880)
            self.assertGreater(own, tail + 6, (tail, own))

    def test_render_j_cut_audio_in_starts_early(self):
        """audio_in < in：这一段的声音提前进来，盖在上一段画面末尾（J-cut）。"""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "jcut"
            for folder in ("segments/A", "segments/B", "edits"):
                (p / folder).mkdir(parents=True, exist_ok=True)
            make_sine_clip(p / "segments/A/take.mp4", 2, 440, "blue")
            make_sine_clip(p / "segments/B/take.mp4", 3, 880, "red")
            edit = {
                "episode": 1, "source": "user",
                "video": [
                    {"segment": "A", "file": "segments/A/take.mp4", "in": 0, "out": 2,
                     "transition": {"type": "cut", "duration": 0}, "gain_db": -40},
                    {"segment": "B", "file": "segments/B/take.mp4", "in": 1, "out": 3,
                     "transition": {"type": "cut", "duration": 0}, "audio_in": 0.5},
                ],
                "report": "J-cut 测试",
            }
            out, _res = self.render_edit(p, tmp, edit)
            self.assertAlmostEqual(edits.probe_duration(out), 4.0, delta=0.3)
            before = band_rms_db(out, 0.6, 0.4, 880)    # 只有第一段画面：还没有第二段的声音
            early = band_rms_db(out, 1.6, 0.3, 880)     # 第一段画面末尾：第二段的声音已经进来
            self.assertGreater(early, before + 20, (early, before))
            self.assertGreater(early, -50, early)

    def test_render_l_cut_wins_over_dissolve(self):
        """有叠化转场时，audio_tail 的声音不被交叉淡化掉（L-cut 优先）。"""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "ldissolve"
            for folder in ("segments/A", "segments/B", "edits"):
                (p / folder).mkdir(parents=True, exist_ok=True)
            make_sine_clip(p / "segments/A/take.mp4", 3, 440, "blue")
            make_sine_clip(p / "segments/B/take.mp4", 2, 880, "red")
            edit = {
                "episode": 1, "source": "user",
                "video": [
                    {"segment": "A", "file": "segments/A/take.mp4", "in": 0, "out": 2,
                     "transition": {"type": "cut", "duration": 0}, "audio_tail": 0.6},
                    {"segment": "B", "file": "segments/B/take.mp4", "in": 0, "out": 2,
                     "transition": {"type": "dissolve", "duration": 0.4}},
                ],
                "report": "叠化 + L-cut",
            }
            out, _res = self.render_edit(p, tmp, edit)
            self.assertAlmostEqual(edits.probe_duration(out), 3.6, delta=0.3)   # 叠化重叠 0.4 秒
            around = band_rms_db(out, 1.9, 0.4, 440)
            next_voice = band_rms_db(out, 1.9, 0.4, 880)
            self.assertGreater(around, -50, around)          # 叠化那一刻第一段的声音没有掉下去
            self.assertGreater(around, next_voice + 6, (around, next_voice))

    def test_render_music_truncate_and_loop(self):
        """配乐文件比块短：不循环就按实际长度收尾、淡出提前完成；循环就补足到块长。"""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "music"
            for folder in ("segments/A", "assets/music", "edits"):
                (p / folder).mkdir(parents=True, exist_ok=True)
            make_sine_clip(p / "segments/A/take.mp4", 4, 440, "blue")
            make_sine_audio(p / "assets/music/short.wav", 1.5, 120)
            edit = {
                "episode": 1, "source": "user",
                "video": [{"segment": "A", "file": "segments/A/take.mp4", "in": 0, "out": 4,
                           "transition": {"type": "cut", "duration": 0}}],
                "music": [{"file": "assets/music/short.wav", "start": 0, "duration": 4,
                           "gain_db": -10, "label": "短配乐", "fade_in": 0.1, "fade_out": 0.5,
                           "src_start": 0, "loop": False}],
                "report": "配乐测试",
            }
            # loop: false —— 文件只有 1.5 秒，块按 1.5 秒收尾，淡出在结束前完成（没有硬断）
            out, res = self.render_edit(p, tmp, edit)
            self.assertIn("块安排了", res.stdout)   # 合成日志里也要有这一句
            start_db = band_rms_db(out, 0.2, 0.3, 120)
            end_db = band_rms_db(out, 1.2, 0.27, 120)
            self.assertGreater(start_db, end_db + 6, (start_db, end_db))
            truncated_late = band_rms_db(out, 2.5, 1.2, 120)
            saved = json.loads(out.with_suffix(".json").read_text(encoding="utf-8"))
            self.assertIn("只有", saved["report"])
            self.assertIn("块安排了", saved["report"])
            # loop: true —— 循环拼到 4 秒，块尾还有音乐（接缝也补上了）
            edit["music"][0]["loop"] = True
            out, _res = self.render_edit(p, tmp, edit)
            self.assertAlmostEqual(edits.probe_duration(out), 4.0, delta=0.3)
            self.assertGreater(band_rms_db(out, 1.35, 0.4, 120), -50)   # 接缝
            looped_late = band_rms_db(out, 3.0, 0.7, 120)
            self.assertGreater(looped_late, -50, looped_late)
            self.assertGreater(looped_late, truncated_late + 15, (looped_late, truncated_late))

    def test_render_narration_ducks_music(self):
        """sfx kind=voice：旁白说话时音乐再压低 8 dB，旁白本身照常响。"""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "voice"
            for folder in ("segments/A", "assets/music", "assets/sfx", "edits"):
                (p / folder).mkdir(parents=True, exist_ok=True)
            make_sine_clip(p / "segments/A/take.mp4", 4, 440, "blue")
            make_sine_audio(p / "assets/music/bed.wav", 4, 120)
            make_sine_audio(p / "assets/sfx/voice.wav", 1.0, 700)
            edit = {
                "episode": 1, "source": "user",
                "video": [{"segment": "A", "file": "segments/A/take.mp4", "in": 0, "out": 4,
                           "transition": {"type": "cut", "duration": 0}}],
                "music": [{"file": "assets/music/bed.wav", "start": 0, "duration": 4,
                           "gain_db": -10, "label": "垫乐", "fade_in": 0.1, "fade_out": 0.3}],
                "sfx": [{"file": "assets/sfx/voice.wav", "start": 1.5, "gain_db": -6,
                         "label": "旁白", "kind": "voice", "duration": 1.0}],
                "report": "旁白测试",
            }
            out, _res = self.render_edit(p, tmp, edit)
            before = band_rms_db(out, 0.5, 0.7, 120)     # 旁白之前
            during = band_rms_db(out, 1.8, 0.5, 120)     # 旁白中间
            after = band_rms_db(out, 2.8, 0.7, 120)      # 旁白之后
            self.assertGreater(before, during + 5, (before, during))
            self.assertGreater(after, during + 5, (after, during))
            self.assertGreater(band_rms_db(out, 1.8, 0.5, 700), -50)   # 旁白本身没被压掉


if __name__ == "__main__":
    unittest.main()

