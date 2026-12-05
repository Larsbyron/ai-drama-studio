"""卡在"生成中"的方案补记：cd studio && python3 -m unittest test_reconcile"""
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

import chat
import reconcile


def thread_with_running(p, out, started):
    target = "segments/S01/a.mp4"
    (p / "segments/S01").mkdir(parents=True, exist_ok=True)
    (p / target).write_bytes(b"0")
    t = {"target": target, "sessions": {}, "busy": False, "messages": [
        {"role": "user", "text": "重拍", "time": started},
        {"role": "assistant", "text": "方案", "time": started,
         "plans": [{"kind": "video", "out": out, "prompt": "x"}], "plan_statuses": ["running"]},
        {"role": "system", "text": f"开始生成 {out}，预计约 3 元", "time": started}]}
    chat.save_thread(p, t)
    return target


class ReconcileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_file_exists_marks_done(self):
        target = thread_with_running(self.p, "segments/S01/b.mp4", chat.now())
        (self.p / "segments/S01/b.mp4").write_bytes(b"1")
        self.assertEqual(reconcile.reconcile_project(self.p), 1)
        t = chat.load_thread(self.p, target)
        self.assertEqual(t["messages"][1]["plan_statuses"], ["done"])
        self.assertEqual(t["messages"][-1]["file"], "segments/S01/b.mp4")
        self.assertEqual(reconcile.reconcile_project(self.p), 0)   # 补记一次就够

    def test_recent_without_file_stays_running(self):
        target = thread_with_running(self.p, "segments/S01/c.mp4", chat.now())
        self.assertEqual(reconcile.reconcile_project(self.p), 0)
        self.assertEqual(chat.load_thread(self.p, target)["messages"][1]["plan_statuses"], ["running"])

    def test_old_without_file_marks_failed(self):
        old = (datetime.now() - timedelta(seconds=reconcile.GRACE_SECONDS + 60)).isoformat(timespec="seconds")
        target = thread_with_running(self.p, "segments/S01/d.mp4", old)
        self.assertEqual(reconcile.reconcile_project(self.p), 1)
        t = chat.load_thread(self.p, target)
        self.assertEqual(t["messages"][1]["plan_statuses"], ["failed"])
        self.assertEqual(t["messages"][-1]["role"], "error")


if __name__ == "__main__":
    unittest.main()


class GeneratedImagesTest(unittest.TestCase):
    """镜头卡"分镜画面"要显示后来生成的新图（镜头聊天里的、参考图自己聊天里的）。"""

    def test_new_images_follow_their_reference(self):
        import server
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            for rel in ("assets/scenes/a.png", "assets/characters/将军/母版-5.0.png", "assets/characters/群演/新版.png"):
                (p / rel).parent.mkdir(parents=True, exist_ok=True)
                (p / rel).write_bytes(b"png")
            chat.save_thread(p, {"target": "assets/scenes/a.png", "messages": [
                {"role": "system", "text": "已生成", "file": "assets/characters/群演/新版.png"}]})
            refs = [{"path": "assets/scenes/a.png", "role": "ref", "exists": True}]
            shot_msgs = [{"role": "system", "text": "已生成", "file": "assets/characters/将军/母版-5.0.png"},
                         {"role": "system", "text": "已生成", "file": "segments/S08/画面/首帧-1.png"},
                         {"role": "system", "text": "已生成", "file": "assets/characters/将军/母版-5.0.png"}]
            got = server.with_generated_images(p, refs, shot_msgs)
            self.assertEqual([(r["path"], r["role"]) for r in got], [
                ("assets/scenes/a.png", "ref"),
                ("assets/characters/群演/新版.png", "new"),
                ("assets/characters/将军/母版-5.0.png", "new")])
            self.assertEqual(got[1]["from"], "assets/scenes/a.png")


class CharacterImageModelTest(unittest.TestCase):
    """人物图必须用 Seedream 5.0 pro 纯文生图（2026-11-18 发现聊天里出的将军母版用了 5.5，过不了真人检测）。"""

    def test_character_image_uses_50_pro(self):
        cmd = chat.build_ark_cmd(Path("/tmp/p"), {"kind": "image", "prompt": "x", "out": "assets/characters/将军/母版-5.0.png"})
        self.assertIn("--model", cmd)
        self.assertEqual(cmd[cmd.index("--model") + 1], chat.CHARACTER_IMAGE_MODEL)
        scene = chat.build_ark_cmd(Path("/tmp/p"), {"kind": "image", "prompt": "x", "out": "segments/S08/画面/首帧-1.png"})
        self.assertNotIn("--model", scene)

    def test_character_image_with_refs_is_sent_back(self):
        import chat_context
        problems = chat_context.check_plan({"kind": "image", "prompt": "画面中不要出现任何文字。",
                                            "out": "assets/characters/将军/新.png", "ref": ["assets/scenes/a.png"]})
        self.assertTrue(any("纯文字" in p for p in problems))


class SeenAndHandledTest(unittest.TestCase):
    """2026-11-19：已看过存到服务器；选用之后之前的聊天动态算处理过了。"""

    def test_mark_seen_saved_in_thread(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            (p / "segments/S01").mkdir(parents=True)
            (p / "segments/S01/a.mp4").write_bytes(b"0")
            chat.save_thread(p, {"target": "segments/S01/a.mp4", "messages": [
                {"role": "assistant", "text": "好", "time": "2026-11-18T10:00:00"}]})
            seen, err = chat.mark_seen(p, "segments/S01/a.mp4")
            self.assertIsNone(err)
            self.assertEqual(seen["seen_at"], "2026-11-18T10:00:00")
            import server
            self.assertTrue(server.chat_status_for(p, "segments/S01/a.mp4")["seen"])

    def test_handled_after_choosing(self):
        import server
        seg = {"candidates": [{"chat_status": {"state": "ready", "updated": "2026-11-18T09:00:00", "file": "segments/S01/b.mp4"}},
                              {"chat_status": {"state": "decide", "updated": "2026-11-18T12:00:00"}}],
               "frames": [], "chat_status": {"state": "decide", "updated": "2026-11-18T08:00:00"}}
        server.mark_handled(seg, "S01", "b.mp4", "2026-11-18T10:00:00")
        self.assertTrue(seg["candidates"][0]["chat_status"]["handled"])      # 生成的就是选用的那条
        self.assertNotIn("handled", seg["candidates"][1]["chat_status"])     # 选用之后的新动态照常提醒
        self.assertTrue(seg["chat_status"]["handled"])                       # 选用之前的动态算处理过


class FirstFrameAndRefsTest(unittest.TestCase):
    def test_first_frame_with_refs_sent_back(self):
        import chat_context
        plan = {"kind": "video", "prompt": "画面中不要出现任何文字。", "out": "segments/S13b/take2.mp4",
                "first": "segments/S13b/画面/首帧-1.png", "ref": ["segments/S13b/画面/首帧-1.png"]}
        self.assertTrue(any("不允许首帧" in p for p in chat_context.check_plan(plan)))
        plan.pop("first")
        self.assertFalse(any("不允许首帧" in p for p in chat_context.check_plan(plan)))

    def test_stuck_reply_from_before_restart_is_cleared(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            (p / "segments/S01").mkdir(parents=True)
            (p / "segments/S01/a.mp4").write_bytes(b"0")
            chat.save_thread(p, {"target": "segments/S01/a.mp4", "busy": True, "busy_since": "2000-01-01T00:00:00",
                                 "messages": [{"role": "user", "text": "改一下", "time": "2000-01-01T00:00:00"}]})
            self.assertEqual(reconcile.reconcile_project(p), 1)
            t = chat.load_thread(p, "segments/S01/a.mp4")
            self.assertFalse(t["busy"])
            self.assertEqual(t["messages"][-1]["role"], "error")
