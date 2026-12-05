"""准备画面 / 多方案 / 首尾帧 / 整集批量的测试：cd studio && python3 -m unittest test_chat test_server test_shots

测试里一律用假的 runner，绝不调用 claude、也不调用 tools/ark.py。
"""
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import chat
import server
import shots
from server import make_server

DOC = """# 第 1 集 测试

## 第二部分：分镜

#### 第一场：战火

##### S01｜0:00–0:05｜有视频
- **画面**：小城远景。

##### S02｜0:05–0:10｜街道空镜
- **画面**：街道上空无一人。

##### S03｜0:10–0:15｜人脸
- **画面**：士兵的近景。

##### S04｜0:15–0:20｜城市模型
- **画面**：桌上的城市模型。

##### 卡 1｜0:20–0:24｜书名字卡
- 黑底白字，后期做。
"""


def make_project(root):
    p = Path(root) / "demo"
    (p / "docs").mkdir(parents=True)
    (p / "docs/第1集-测试.md").write_text(DOC, encoding="utf-8")
    (p / "segments/S01").mkdir(parents=True)
    (p / "segments/S01/take1.mp4").write_bytes(b"0123")
    (p / "segments/S02/画面").mkdir(parents=True)
    (p / "segments/S02/画面/首帧-1.png").write_bytes(b"png")
    (p / "segments/S04/画面").mkdir(parents=True)
    (p / "segments/S04/画面/首帧-1.png").write_bytes(b"png")
    (p / "assets/scenes/第1集").mkdir(parents=True)
    (p / "assets/scenes/第1集/01-街道.png").write_bytes(b"png")
    (p / "assets/characters/阿明").mkdir(parents=True)
    (p / "assets/characters/阿明/母版-5.0.png").write_bytes(b"png")
    (p / "project.json").write_text(json.dumps({
        "title": "演示",
        "segments": [
            {"id": "S01", "title": "有视频", "status": "done", "chosen": "take1.mp4", "episode": 1},
            {"id": "S02", "title": "街道空镜", "status": "todo", "episode": 1},
            {"id": "S03", "title": "人脸", "status": "todo", "episode": 1},
        ],
    }, ensure_ascii=False), encoding="utf-8")
    return p


IMAGE_PLAN = {"kind": "image", "prompt": "写实电影剧照，竖构图。画面中不要出现任何文字。",
              "out": "segments/S02/画面/首帧-2.png", "ref": ["assets/scenes/第1集/01-街道.png"]}
IMAGE_PLAN_2 = {**IMAGE_PLAN, "out": "segments/S02/画面/尾帧-1.png", "prompt": "写实电影剧照，尾帧。画面中不要出现任何文字。"}


def block(raw):
    return "```generate\n" + json.dumps(raw, ensure_ascii=False) + "\n```"


def fake_reply(text, sid="s1"):
    return lambda *a: (text, sid, None)


class ShotFolderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = make_project(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_shot_folder_is_allowed_and_created(self):
        thread, err = chat.send_message(self.p, "segments/S03", "先看看这个镜头",
                                        runner=fake_reply("好"), background=False)
        self.assertIsNone(err)
        self.assertTrue((self.p / "segments/S03").is_dir())
        self.assertEqual(thread["messages"][0]["role"], "user")
        self.assertEqual(chat.load_thread(self.p, "segments/S03")["target"], "segments/S03")

    def test_storyboard_only_shot_is_allowed(self):
        _thread, err = chat.send_message(self.p, "segments/S04", "你好",
                                         runner=fake_reply("好"), background=False)
        self.assertIsNone(err)

    def test_unknown_and_escaping_targets_are_rejected(self):
        for bad in ("segments/S99", "segments/../S02", "segments/S02/画面", "segments", "../S02"):
            _thread, err = chat.send_message(self.p, bad, "你好", runner=fake_reply("好"), background=False)
            self.assertTrue(err, bad)
            self.assertIn("不存在", err, bad)

    def test_shot_system_prompt_lists_assets(self):
        text = chat.system_prompt(self.p, "segments/S02", None)
        self.assertIn("segments/S02", text)
        self.assertIn("首帧-1.png", text)
        self.assertIn("01-街道.png", text)
        self.assertIn("assets/characters/阿明/母版-5.0.png", text)
        self.assertIn("分镜里这一镜的原文", text)

    def test_inside_allows_only_known_shot_folder(self):
        self.assertIsNotNone(chat._inside(self.p, "segments/S02", must_exist=True))
        self.assertIsNone(chat._inside(self.p, "segments/S99", must_exist=True))
        self.assertIsNone(chat._inside(self.p, "assets", must_exist=True))

    def test_segment_id_works_for_two_and_three_part_paths(self):
        import chat_context
        self.assertEqual(chat_context.segment_id("segments/S07"), "S07")
        self.assertEqual(chat_context.segment_id("segments/S07/take1.mp4"), "S07")
        self.assertIsNone(chat_context.segment_id("assets/scenes/a.png"))


class MultiPlanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = make_project(self.tmp.name)
        self.target = "segments/S02"

    def tearDown(self):
        self.tmp.cleanup()

    def test_array_reply_stores_plans_and_confirms_one(self):
        text = "首帧和尾帧各给一个方案。\n" + block([IMAGE_PLAN, IMAGE_PLAN_2])
        thread, err = chat.send_message(self.p, self.target, "准备画面", runner=fake_reply(text), background=False)
        self.assertIsNone(err)
        msg = thread["messages"][-1]
        self.assertEqual(len(msg["plans"]), 2)
        self.assertEqual(msg["plan_statuses"], ["pending", "pending"])
        self.assertNotIn("plan", msg)
        self.assertEqual(chat.thread_status(thread)["state"], "decide")
        self.assertTrue(chat.thread_status(thread)["pending"])
        self.assertEqual(chat.latest_pending_plan(self.p, self.target)["out"], IMAGE_PLAN["out"])

        calls = []
        fake_ark = lambda cmd: (calls.append(cmd) or (True, "ok"))
        thread, err = chat.confirm_generate(self.p, self.target, 1, plan_index=1, runner=fake_ark, background=False)
        self.assertIsNone(err)
        msg = thread["messages"][1]
        self.assertEqual(msg["plan_statuses"], ["pending", "done"])
        self.assertEqual(thread["messages"][-1]["file"], IMAGE_PLAN_2["out"])
        self.assertEqual(len(calls), 1)
        # 第一个方案还能单独确认；重复确认第二个会被拒绝
        _thread, err = chat.confirm_generate(self.p, self.target, 1, plan_index=1, runner=fake_ark, background=False)
        self.assertTrue(err)
        self.assertEqual(len(calls), 1)

    def test_old_single_plan_still_works(self):
        thread, _ = chat.send_message(self.p, self.target, "重拍", runner=fake_reply(block(IMAGE_PLAN)),
                                      background=False)
        msg = thread["messages"][-1]
        self.assertEqual(msg["plan"]["out"], IMAGE_PLAN["out"])
        self.assertEqual(msg["plan_status"], "pending")
        thread, err = chat.confirm_generate(self.p, self.target, 1,
                                            runner=lambda cmd: (True, "ok"), background=False)
        self.assertIsNone(err)
        self.assertEqual(thread["messages"][1]["plan_status"], "done")

    def test_one_bad_plan_in_array_is_sent_back(self):
        bad = {**IMAGE_PLAN_2, "out": "cuts/不能.png"}
        replies = [block([IMAGE_PLAN, bad]), block([IMAGE_PLAN, IMAGE_PLAN_2])]
        asked = []

        def fake(project_dir, target, message, sid, model):
            asked.append(message)
            return replies[len(asked) - 1], "s", None

        thread, _ = chat.send_message(self.p, self.target, "准备画面", runner=fake, background=False)
        self.assertEqual(len(asked), 2)
        self.assertIn("方案 2", asked[1])
        self.assertIn("程序检查没通过", asked[1])
        self.assertEqual(len(thread["messages"][-1]["plans"]), 2)

    def test_extract_plan_returns_list_for_both_formats(self):
        _rest, plans, err = chat.extract_plan(self.p, block(IMAGE_PLAN))
        self.assertIsNone(err)
        self.assertIsInstance(plans, list)
        self.assertFalse(plans.multi)
        self.assertEqual(plans["out"], IMAGE_PLAN["out"])
        _rest, plans, err = chat.extract_plan(self.p, block([IMAGE_PLAN, IMAGE_PLAN_2]))
        self.assertIsNone(err)
        self.assertTrue(plans.multi)
        self.assertEqual(len(plans), 2)
        _rest, plans, err = chat.extract_plan(self.p, block([]))
        self.assertIsNone(plans)
        self.assertTrue(err)
        _rest, plans, err = chat.extract_plan(self.p, block([IMAGE_PLAN] * 5))
        self.assertIsNone(plans)
        self.assertIn("最多", err)

    def test_video_plan_last_frame_goes_into_command(self):
        plan, err = chat.validate_plan(self.p, {
            "kind": "video", "prompt": "写实。画面中不要出现任何文字。",
            "out": "segments/S02/take1.mp4",
            "first": "segments/S02/画面/首帧-1.png", "last": "segments/S04/画面/首帧-1.png", "duration": 6,
        })
        self.assertIsNone(err)
        cmd = chat.build_ark_cmd(self.p, plan)
        self.assertIn("--first", cmd)
        self.assertIn("--last", cmd)
        self.assertEqual(cmd[cmd.index("--last") + 1], str(self.p / "segments/S04/画面/首帧-1.png"))
        bad, err = chat.validate_plan(self.p, {
            "kind": "video", "prompt": "写实。画面中不要出现任何文字。",
            "out": "segments/S02/take2.mp4", "last": "assets/scenes/没有.png", "duration": 5,
        })
        self.assertIsNone(bad)
        self.assertIn("尾帧", err)


class FrameApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.p = make_project(cls.tmp.name)
        cls.server = make_server(cls.tmp.name, 0)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.tmp.cleanup()

    def post(self, payload):
        req = urllib.request.Request(self.base + "/api/projects/demo/frame",
                                     data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def meta(self):
        return json.loads((self.p / "project.json").read_text(encoding="utf-8"))

    def test_select_and_cancel_first_frame(self):
        status, seg = self.post({"segment": "S02", "role": "first", "file": "首帧-1.png"})
        self.assertEqual(status, 200)
        self.assertEqual(seg["first_frame"], "首帧-1.png")
        self.assertEqual(self.meta()["segments"][1]["first_frame"], "首帧-1.png")
        status, seg = self.post({"segment": "S02", "role": "first", "file": None})
        self.assertEqual(status, 200)
        self.assertNotIn("first_frame", seg)
        self.assertNotIn("first_frame", self.meta()["segments"][1])

    def test_creates_entry_for_unshot_storyboard_shot(self):
        status, seg = self.post({"segment": "S04", "role": "last", "file": "首帧-1.png"})
        self.assertEqual(status, 200)
        self.assertEqual(seg["id"], "S04")
        self.assertEqual(seg["title"], "城市模型")
        self.assertEqual(seg["status"], "todo")
        self.assertEqual(seg["episode"], 1)
        self.assertEqual(seg["last_frame"], "首帧-1.png")
        saved = next(x for x in self.meta()["segments"] if x["id"] == "S04")
        self.assertEqual(saved["last_frame"], "首帧-1.png")

    def test_rejects_file_outside_frame_folder(self):
        for payload in (
            {"segment": "S02", "role": "first", "file": "take1.mp4"},
            {"segment": "S02", "role": "first", "file": "../S01/take1.mp4"},
            {"segment": "S02", "role": "middle", "file": "首帧-1.png"},
            {"segment": "S99", "role": "first", "file": "首帧-1.png"},
        ):
            status, body = self.post(payload)
            self.assertEqual(status, 400, payload)
            self.assertTrue(body.get("error"))

    def test_batch_status_is_idle_when_nothing_runs(self):
        with urllib.request.urlopen(self.base + "/api/projects/demo/batch") as r:
            data = json.load(r)
        self.assertFalse(data["running"])
        self.assertIsNone(data["step"])
        self.assertEqual(data["errors"], [])

    def test_scan_segments_has_frames_and_selected(self):
        self.post({"segment": "S02", "role": "first", "file": "首帧-1.png"})
        data = server.scan_project(self.p, {})
        seg = next(s for s in data["segments"] if s["id"] == "S02")
        self.assertEqual(seg["first_frame"], "首帧-1.png")
        self.assertIsNone(seg["last_frame"])
        self.assertEqual([f["name"] for f in seg["frames"]], ["首帧-1.png"])
        self.assertEqual(seg["frames"][0]["path"], "segments/S02/画面/首帧-1.png")
        self.assertIn("chat_status", seg["frames"][0])
        # 原来的 candidates 只放视频
        self.assertEqual(seg["candidates"], [])
        self.assertIn("chat_status", seg)
        self.assertEqual(seg["pending_plans"], [])


class ApproachTest(unittest.TestCase):
    """scan_segments 里的 approach：从最近一条 Claude 回复第一行“做法：……”解析。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = make_project(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_approach_comes_from_first_line_of_reply(self):
        chat.send_message(self.p, "segments/S03", shots.PREPARE_MESSAGE,
                          runner=fake_reply("**做法：只用参考图（母版+场景图）**\n理由：有人脸，不做首帧。"),
                          background=False)
        data = server.scan_project(self.p, {})
        approaches = {s["id"]: s["approach"] for s in data["segments"]}
        self.assertEqual(approaches["S03"], "只用参考图（母版+场景图）")
        # 还没聊过的镜头没有做法
        self.assertIsNone(approaches["S01"])

    def test_approach_ignores_plan_block_and_later_lines(self):
        chat.send_message(self.p, "segments/S02", "准备画面",
                          runner=fake_reply("做法：首帧+尾帧\n" + block([IMAGE_PLAN])), background=False)
        seg = next(s for s in server.scan_project(self.p, {})["segments"] if s["id"] == "S02")
        self.assertEqual(seg["approach"], "首帧+尾帧")

    def test_no_approach_when_first_line_is_not_fangfa(self):
        chat.send_message(self.p, "segments/S02", "准备画面",
                          runner=fake_reply("我先看看这个镜头。\n做法：首帧"), background=False)
        seg = next(s for s in server.scan_project(self.p, {})["segments"] if s["id"] == "S02")
        self.assertIsNone(seg["approach"])


class RefImagesTest(unittest.TestCase):
    """scan_segments 里的 ref_images：这一镜用哪些画面（参考图 / 已有场景首帧）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = make_project(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def scan(self):
        return {s["id"]: s for s in server.scan_project(self.p, {})["segments"]}

    def reply(self, text, sid="S02"):
        chat.send_message(self.p, f"segments/{sid}", "准备画面",
                          runner=fake_reply(text), background=False)

    def test_paths_inside_and_outside_backticks_and_missing_assets_prefix(self):
        self.reply("做法：只用参考图（母版+场景图）\n"
                   "参考图：`assets/characters/阿明/母版-5.0.png`、scenes/第1集/01-街道.png")
        seg = self.scan()["S02"]
        self.assertEqual([r["path"] for r in seg["ref_images"]],
                         ["assets/characters/阿明/母版-5.0.png", "assets/scenes/第1集/01-街道.png"])
        self.assertEqual([r["role"] for r in seg["ref_images"]], ["ref", "ref"])
        self.assertTrue(all(r["exists"] for r in seg["ref_images"]))

    def test_first_frame_line_is_marked_first(self):
        self.reply("做法：首帧（用已有场景图）\n"
                   "首帧用：assets/scenes/第1集/01-街道.png\n"
                   "参考：`assets/characters/阿明/母版-5.0.png`")
        refs = self.scan()["S02"]["ref_images"]
        self.assertEqual([(r["path"], r["role"]) for r in refs],
                         [("assets/scenes/第1集/01-街道.png", "first"),
                          ("assets/characters/阿明/母版-5.0.png", "ref")])

    def test_missing_files_are_dropped_and_duplicates_keep_order(self):
        self.reply("做法：只用参考图\n"
                   "参考：assets/scenes/第1集/01-街道.png、assets/scenes/第1集/99-没有.png\n"
                   "再写一遍：`scenes/第1集/01-街道.png` 和 `assets/characters/阿明/母版-5.0.png`")
        paths = [r["path"] for r in self.scan()["S02"]["ref_images"]]
        self.assertEqual(paths, ["assets/scenes/第1集/01-街道.png",
                                 "assets/characters/阿明/母版-5.0.png"])

    def test_latest_reply_with_approach_wins(self):
        self.reply("做法：只用参考图\n参考：assets/scenes/第1集/01-街道.png")
        self.reply("做法：只用参考图（母版+场景图）\n参考：`assets/characters/阿明/母版-5.0.png`")
        # 后来又回了一条没写“做法”的，不算
        self.reply("好的，我看看这个镜头。")
        paths = [r["path"] for r in self.scan()["S02"]["ref_images"]]
        self.assertEqual(paths, ["assets/characters/阿明/母版-5.0.png"])

    def test_pending_image_plans_still_returned_with_refs(self):
        self.reply("做法：首帧（用已有场景图）\n首帧用：assets/scenes/第1集/01-街道.png\n" + block([IMAGE_PLAN]))
        seg = self.scan()["S02"]
        self.assertEqual([p["kind"] for p in seg["pending_plans"]], ["image"])
        self.assertEqual(seg["pending_plans"][0]["out"], IMAGE_PLAN["out"])
        # 方案里引用的场景图也在参考图里（和“首帧用：”那行是同一张，去重后只留一次）
        self.assertEqual([(r["path"], r["role"]) for r in seg["ref_images"]],
                         [("assets/scenes/第1集/01-街道.png", "first")])

    def test_shot_without_approach_has_empty_ref_images(self):
        self.reply("我先看看这个镜头。\n参考：assets/scenes/第1集/01-街道.png")
        segments = self.scan()
        self.assertEqual(segments["S02"]["ref_images"], [])
        # 没聊过的镜头也是空列表
        self.assertEqual(segments["S01"]["ref_images"], [])


class BatchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = make_project(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()
        # 清掉可能还在跑的任务，免得影响别的测试
        for task in list(shots._tasks.values()):
            task["running"] = False

    def test_video_message_includes_selected_frames_and_rules(self):
        shots.set_frame(self.p, {"segment": "S02", "role": "first", "file": "首帧-1.png"})
        shots.set_frame(self.p, {"segment": "S02", "role": "last", "file": "首帧-1.png"})
        text = shots.video_message(self.p, "S02")
        self.assertIn("segments/S02/画面/首帧-1.png", text)
        self.assertIn("7.1", text)
        self.assertIn("4–15", text)
        self.assertIn("不要出现任何文字", text)
        self.assertIn("分镜", text)
        self.assertIn("7.2", shots.PREPARE_MESSAGE)
        self.assertIn("只用参考图", shots.PREPARE_MESSAGE)

    def test_send_shot_message_uses_claude(self):
        seen = []

        def fake(project_dir, target, message, sid, model):
            seen.append((target, model))
            return "做法：首帧。", "c", None

        _thread, err = shots.send_shot_message(self.p, "S03", "prepare", runner=fake, background=False)
        self.assertIsNone(err)
        self.assertEqual(seen, [("segments/S03", "claude")])

    def test_prepare_picks_only_shots_without_video(self):
        ids = shots.batch_segments(self.p, 1, "prepare")
        # S01 有视频、卡 1 后期做、S02/S04 已经有画面（准备过了），都不挑
        self.assertEqual(ids, ["S03"])

    def test_write_video_needs_selected_frame_or_only_ref(self):
        self.assertEqual(shots.batch_segments(self.p, 1, "write_video"), [])
        # S02 选定首帧
        shots.set_frame(self.p, {"segment": "S02", "role": "first", "file": "首帧-1.png"})
        # S03 的准备画面回复里写了"只用参考图"
        chat.send_message(self.p, "segments/S03", shots.PREPARE_MESSAGE,
                          runner=fake_reply("做法：只用参考图（母版+场景图）。理由：有人脸。"), background=False)
        ids = shots.batch_segments(self.p, 1, "write_video")
        self.assertEqual(ids, ["S02", "S03"])

    def test_batch_prepare_runs_in_order_one_by_one(self):
        calls = []

        def fake(project_dir, target, message, sid, model):
            calls.append(target)
            # 轮到下一个镜头时，前一个必须已经回复完（busy 已清掉，消息已存盘）
            for earlier in calls[:-1]:
                self.assertFalse(chat.load_thread(project_dir, earlier)["busy"], earlier)
                self.assertEqual(chat.load_thread(project_dir, earlier)["messages"][-1]["role"], "assistant")
            return "做法：首帧。理由：空镜。", "s", None

        status, err = shots.start_batch(self.p, 1, "prepare", segments=["S02", "S03", "S04"],
                                        runner=fake, background=False)
        self.assertIsNone(err)
        self.assertEqual(calls, ["segments/S02", "segments/S03", "segments/S04"])
        self.assertEqual((status["done"], status["total"], status["running"]), (3, 3, False))
        self.assertEqual(status["errors"], [])
        for sid in ("S02", "S03", "S04"):
            self.assertTrue((self.p / "segments" / sid).is_dir())

    def test_second_batch_is_rejected_while_running(self):
        gate = threading.Event()

        def slow(*a):
            gate.wait(5)
            return "好", "s", None

        status, err = shots.start_batch(self.p, 1, "prepare", runner=slow, background=True)
        self.assertIsNone(err)
        self.assertTrue(status["running"])
        _status, err = shots.start_batch(self.p, 1, "prepare", runner=slow, background=True)
        self.assertEqual(err, "已有批量任务在进行")
        gate.set()
        for _ in range(200):
            if not shots.batch_status(self.p)["running"]:
                break
            time.sleep(0.02)
        self.assertFalse(shots.batch_status(self.p)["running"])

    def make_plan(self, target="segments/S02"):
        chat.send_message(self.p, target, "准备画面", runner=fake_reply(block(IMAGE_PLAN)), background=False)
        return {"target": target, "index": 1, "plan_index": 0}

    def test_dry_run_returns_total_without_generating(self):
        item = self.make_plan()
        calls = []

        def fake_ark(cmd):
            calls.append(cmd)
            return True, "ok"

        result, err = shots.batch_generate(self.p, 1, "image", [item], dry_run=True, runner=fake_ark)
        self.assertIsNone(err)
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["total"], chat.IMAGE_PRICE)
        self.assertEqual(result["items"][0]["out"], IMAGE_PLAN["out"])
        self.assertEqual(calls, [])
        # 方案还是待确认
        self.assertEqual(chat.load_thread(self.p, "segments/S02")["messages"][1]["plan_status"], "pending")

    def test_batch_generate_executes_in_order(self):
        first = self.make_plan()
        second = self.make_plan(target="segments/S03")
        calls = []

        def fake_ark(cmd):
            calls.append(cmd)
            return True, "ok"

        result, err = shots.batch_generate(self.p, 1, "image", [first, second],
                                           dry_run=False, runner=fake_ark, background=False)
        self.assertIsNone(err)
        self.assertEqual(result["done"], 2)
        self.assertFalse(result["running"])
        self.assertEqual(len(calls), 2)
        self.assertIn("首帧-2.png", " ".join(calls[0]))
        for target in ("segments/S02", "segments/S03"):
            self.assertEqual(chat.load_thread(self.p, target)["messages"][1]["plan_status"], "done")

    def test_batch_generate_rejects_wrong_kind_and_repeat(self):
        item = self.make_plan()
        _res, err = shots.batch_generate(self.p, 1, "video", [item], dry_run=True)
        self.assertIn("不是视频方案", err)
        _res, err = shots.batch_generate(self.p, 1, "image", [item, item], dry_run=True)
        self.assertIn("重复", err)
        _res, err = shots.batch_generate(self.p, 1, "image", [{"target": "assets/scenes/第1集/01-街道.png",
                                                               "index": 0}], dry_run=True)
        self.assertTrue(err)


SCENE = "assets/scenes/第1集/01-街道.png"
MASTER = "assets/characters/阿明/母版-5.0.png"
VIDEO_PROMPT = "写实电影质感，35mm胶片颗粒。白天下午，左上方柔光。画面中不要出现任何文字。"


def video_plan(refs, first=None, last=None, out="segments/S03/take1.mp4"):
    plan = {"kind": "video", "prompt": VIDEO_PROMPT, "out": out, "ref": refs, "duration": 5}
    if first:
        plan["first"] = first
    if last:
        plan["last"] = last
    return plan


class RefsApiTest(unittest.TestCase):
    """/refs 接口：保存选定参考图、去重、最多 4 张、文件必须存在。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = make_project(self.tmp.name)
        for name in ("02-房.png", "03-门.png"):
            (self.p / "assets/scenes/第1集" / name).write_bytes(b"png")
        self.server = make_server(self.tmp.name, 0)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def post(self, payload):
        req = urllib.request.Request(self.base + "/api/projects/demo/refs",
                                     data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def meta(self):
        return json.loads((self.p / "project.json").read_text(encoding="utf-8"))

    def test_save_and_dedupe(self):
        status, seg = self.post({"segment": "S02", "refs": [SCENE, MASTER, SCENE]})
        self.assertEqual(status, 200)
        self.assertEqual(seg["refs"], [SCENE, MASTER])
        self.assertTrue(seg["refs_updated"])
        saved = next(x for x in self.meta()["segments"] if x["id"] == "S02")
        self.assertEqual(saved["refs"], [SCENE, MASTER])
        self.assertTrue(saved["refs_updated"])
        # scan_segments 里也带上选定的参考图和更新时间
        row = next(s for s in server.scan_project(self.p, {})["segments"] if s["id"] == "S02")
        self.assertEqual(row["refs"], [SCENE, MASTER])
        self.assertEqual(row["refs_updated"], saved["refs_updated"])

    def test_scan_drops_missing_files(self):
        self.post({"segment": "S02", "refs": [SCENE, MASTER]})
        (self.p / MASTER).unlink()
        row = next(s for s in server.scan_project(self.p, {})["segments"] if s["id"] == "S02")
        self.assertEqual(row["refs"], [SCENE])

    def test_more_than_four_is_rejected(self):
        refs = [SCENE, MASTER, "assets/scenes/第1集/02-房.png",
                "assets/scenes/第1集/03-门.png", "segments/S02/画面/首帧-1.png"]
        status, body = self.post({"segment": "S02", "refs": refs})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "参考图最多 4 张，先取消一张")

    def test_missing_or_bad_files_are_rejected(self):
        for refs in (["assets/scenes/第1集/99-没有.png"], ["../project.json"], ["docs/第1集-测试.md"]):
            status, body = self.post({"segment": "S02", "refs": refs})
            self.assertEqual(status, 400, refs)
            self.assertTrue(body.get("error"), refs)

    def test_creates_entry_for_unshot_storyboard_shot(self):
        status, seg = self.post({"segment": "S04", "refs": [SCENE]})
        self.assertEqual(status, 200)
        self.assertEqual(seg["id"], "S04")
        self.assertEqual(seg["title"], "城市模型")
        self.assertEqual(seg["status"], "todo")
        self.assertEqual(seg["episode"], 1)
        saved = next(x for x in self.meta()["segments"] if x["id"] == "S04")
        self.assertEqual(saved["refs"], [SCENE])


class SelectedRefsTest(unittest.TestCase):
    """选定的参考图：视频提示词要列出来，方案 ref 必须和选定一致，选定变了标记过期。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = make_project(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def scan(self, sid="S03"):
        return next(s for s in server.scan_project(self.p, {})["segments"] if s["id"] == sid)

    def test_video_message_lists_selected_refs(self):
        shots.set_refs(self.p, {"segment": "S03", "refs": [MASTER, SCENE]})
        text = shots.video_message(self.p, "S03")
        self.assertIn(MASTER, text)
        self.assertIn("人物「阿明」", text)
        self.assertIn("场景「01-街道」", text)
        self.assertIn("必须正好是这几张", text)
        self.assertIn("不能增删、不能换成别的图", text)
        self.assertIn("方案本身仍按用户选的写", text)

    def test_video_message_without_refs_does_not_demand_them(self):
        text = shots.video_message(self.p, "S03")
        self.assertNotIn("必须正好是这几张", text)
        self.assertIn("还没有选定参考图", text)

    def test_mismatched_refs_are_sent_back(self):
        shots.set_refs(self.p, {"segment": "S03", "refs": [MASTER, SCENE]})
        replies = [block(video_plan([MASTER])), block(video_plan([SCENE, MASTER]))]
        asked = []

        def fake(project_dir, target, message, sid, model):
            asked.append(message)
            return replies[len(asked) - 1], "s", None

        thread, err = chat.send_message(self.p, "segments/S03", "写视频提示词",
                                        runner=fake, background=False)
        self.assertIsNone(err)
        self.assertEqual(len(asked), 2)
        self.assertIn("用户选定的参考图是", asked[1])
        self.assertIn("方案里写的是", asked[1])
        self.assertEqual(thread["messages"][-1]["plan"]["ref"], [SCENE, MASTER])
        self.assertNotIn("plan_warnings", thread["messages"][-1])

    def test_matching_refs_pass_without_rounds(self):
        shots.set_refs(self.p, {"segment": "S03", "refs": [MASTER, SCENE]})
        asked = []

        def fake(project_dir, target, message, sid, model):
            asked.append(message)
            return block(video_plan([SCENE, MASTER])), "s", None

        thread, _err = chat.send_message(self.p, "segments/S03", "写视频提示词",
                                         runner=fake, background=False)
        self.assertEqual(len(asked), 1)
        self.assertNotIn("fix_rounds", thread["messages"][-1])

    def test_selected_first_frame_must_match(self):
        (self.p / "segments/S03/画面").mkdir(parents=True)
        (self.p / "segments/S03/画面/首帧-1.png").write_bytes(b"png")
        (self.p / "segments/S03/画面/别的.png").write_bytes(b"png")
        shots.set_frame(self.p, {"segment": "S03", "role": "first", "file": "首帧-1.png"})
        # 首帧选的是 首帧-1.png，方案里写成“别的.png”会被打回
        wrong = video_plan([], first="segments/S03/画面/别的.png")
        replies = [block(wrong), block(video_plan([], first="segments/S03/画面/首帧-1.png"))]
        asked = []

        def fake(project_dir, target, message, sid, model):
            asked.append(message)
            return replies[len(asked) - 1], "s", None

        chat.send_message(self.p, "segments/S03", "写视频提示词", runner=fake, background=False)
        self.assertEqual(len(asked), 2)
        self.assertIn("用户选定的首帧是", asked[1])

    def test_snapshot_saved_and_stale_after_change(self):
        shots.set_refs(self.p, {"segment": "S03", "refs": [MASTER, SCENE]})
        thread, _err = chat.send_message(self.p, "segments/S03", "写视频提示词",
                                         runner=fake_reply(block(video_plan([MASTER, SCENE]))),
                                         background=False)
        plan = thread["messages"][-1]["plan"]
        self.assertEqual(plan["refs_snapshot"],
                         {"refs": [MASTER, SCENE], "first": None, "last": None})
        pending = next(p for p in self.scan()["pending_plans"] if p["kind"] == "video")
        self.assertFalse(pending["stale"])
        self.assertEqual(pending["refs_count"], 2)

        shots.set_refs(self.p, {"segment": "S03", "refs": [SCENE]})
        pending = next(p for p in self.scan()["pending_plans"] if p["kind"] == "video")
        self.assertTrue(pending["stale"])

    def test_old_plan_without_snapshot_is_not_stale(self):
        chat.send_message(self.p, "segments/S03", "写视频提示词",
                          runner=fake_reply(block(video_plan([SCENE]))), background=False)
        path = chat.chat_path(self.p, "segments/S03")
        thread = json.loads(path.read_text(encoding="utf-8"))
        thread["messages"][-1]["plan"].pop("refs_snapshot", None)
        path.write_text(json.dumps(thread, ensure_ascii=False, indent=2), encoding="utf-8")
        shots.set_refs(self.p, {"segment": "S03", "refs": [MASTER]})
        pending = next(p for p in self.scan()["pending_plans"] if p["kind"] == "video")
        self.assertFalse(pending["stale"])

    def test_batch_write_video_includes_selected_refs(self):
        self.assertEqual(shots.batch_segments(self.p, 1, "write_video"), [])
        shots.set_refs(self.p, {"segment": "S03", "refs": [SCENE]})
        self.assertEqual(shots.batch_segments(self.p, 1, "write_video"), ["S03"])


if __name__ == "__main__":
    unittest.main()
