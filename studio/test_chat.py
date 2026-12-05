"""聊天、选用、确认生成的测试：cd studio && python3 -m unittest test_chat test_server"""
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import chat
import chat_context
from server import make_server


def make_project(root):
    p = Path(root) / "demo"
    (p / "segments/S03").mkdir(parents=True)
    (p / "segments/S03/take1.mp4").write_bytes(b"0123")
    (p / "segments/S03/take2.mp4").write_bytes(b"0123")
    (p / "assets/scenes").mkdir(parents=True)
    (p / "assets/scenes/街道.png").write_bytes(b"png")
    (p / "project.json").write_text(json.dumps({"title": "演示", "segments": [{"id": "S03", "status": "review"}]},
                                               ensure_ascii=False), encoding="utf-8")
    return p


GOOD_PLAN = {"kind": "video", "prompt": "白天，小城远景", "out": "segments/S03/take3.mp4",
             "first": "assets/scenes/街道.png", "duration": 6}


class PlanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = make_project(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_good_video_plan_has_cost(self):
        plan, err = chat.validate_plan(self.p, GOOD_PLAN)
        self.assertIsNone(err)
        self.assertEqual(plan["cost"], round(6 * chat.VIDEO_PRICE_PER_SEC, 1))

    def test_rejects_escape_and_overwrite(self):
        for bad in ({**GOOD_PLAN, "out": "../x.mp4"}, {**GOOD_PLAN, "out": "segments/S03/take1.mp4"},
                    {**GOOD_PLAN, "out": "cuts/a.mp4"}, {**GOOD_PLAN, "duration": 40},
                    {**GOOD_PLAN, "first": "assets/scenes/没有.png"}, {**GOOD_PLAN, "kind": "music"}):
            plan, err = chat.validate_plan(self.p, bad)
            self.assertIsNone(plan, bad)
            self.assertTrue(err)

    def test_extract_plan_strips_block(self):
        text = "改成白天。\n```generate\n" + json.dumps(GOOD_PLAN, ensure_ascii=False) + "\n```\n约 4 元。"
        rest, plan, err = chat.extract_plan(self.p, text)
        self.assertIsNone(err)
        self.assertEqual(plan["out"], "segments/S03/take3.mp4")
        self.assertNotIn("```", rest)

    def test_build_cmd_never_runs_shell(self):
        plan, _ = chat.validate_plan(self.p, GOOD_PLAN)
        cmd = chat.build_ark_cmd(self.p, plan)
        self.assertEqual(cmd[2], "video")
        self.assertIn("--first", cmd)
        self.assertIn("6", cmd)


class ThreadStatusTest(unittest.TestCase):
    """卡片上"处理到哪一步了"的判断；优先级：thinking > generating > failed > ready > decide > idle。"""

    def thread(self, messages, **kw):
        return {"target": "segments/S03/take1.mp4", "messages": messages, **kw}

    def msg(self, role, text="内容", time="2026-11-16T10:00:00", **kw):
        return {"role": role, "text": text, "time": time, **kw}

    def test_thinking_when_busy(self):
        status = chat.thread_status(self.thread([self.msg("user")], busy=True, busy_since=chat.now()))
        self.assertEqual(status["state"], "thinking")
        self.assertEqual(status["updated"], "2026-11-16T10:00:00")

    def test_stale_busy_is_not_thinking(self):
        thread = self.thread([self.msg("user")], busy=True, busy_since="2020-01-01T00:00:00")
        self.assertEqual(chat.thread_status(thread)["state"], "idle")

    def test_generating(self):
        plan = {"kind": "video", "prompt": "白天", "out": "segments/S03/take3.mp4"}
        thread = self.thread([self.msg("user"), self.msg("assistant", plan=plan, plan_status="running")])
        self.assertEqual(chat.thread_status(thread)["state"], "generating")

    def test_failed_when_last_reply_is_error(self):
        thread = self.thread([self.msg("user"), self.msg("error", "Claude 命令行没登录")])
        self.assertEqual(chat.thread_status(thread)["state"], "failed")

    def test_failed_when_generation_failed(self):
        plan = {"kind": "video", "prompt": "白天", "out": "segments/S03/take3.mp4"}
        thread = self.thread([
            self.msg("user"),
            self.msg("assistant", plan=plan, plan_status="failed"),
            self.msg("system", "生成失败：超时", file=None, time="2026-11-16T10:05:00"),
        ])
        status = chat.thread_status(thread)
        self.assertEqual(status["state"], "failed")
        self.assertEqual(status["updated"], "2026-11-16T10:05:00")

    def test_ready_after_generation(self):
        plan = {"kind": "video", "prompt": "白天", "out": "segments/S03/take3.mp4"}
        thread = self.thread([
            self.msg("user"),
            self.msg("assistant", plan=plan, plan_status="done"),
            self.msg("system", "已生成", file="segments/S03/take3.mp4", time="2026-11-16T10:05:00"),
        ])
        status = chat.thread_status(thread)
        self.assertEqual(status["state"], "ready")
        self.assertEqual(status["file"], "segments/S03/take3.mp4")

    def test_decide_with_pending_plan(self):
        plan = {"kind": "video", "prompt": "白天", "out": "segments/S03/take3.mp4"}
        thread = self.thread([self.msg("user"), self.msg("assistant", plan=plan, plan_status="pending")])
        status = chat.thread_status(thread)
        self.assertEqual(status["state"], "decide")
        self.assertTrue(status["pending"])

    def test_decide_after_plain_reply(self):
        thread = self.thread([self.msg("user"), self.msg("assistant", "我觉得 take2 更好")])
        status = chat.thread_status(thread)
        self.assertEqual(status["state"], "decide")
        self.assertFalse(status["pending"])

    def test_empty_thread_is_idle(self):
        status = chat.thread_status(self.thread([]))
        self.assertEqual(status, {"state": "idle", "updated": None, "file": None, "pending": False})


class ConversationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = make_project(self.tmp.name)
        self.target = "segments/S03/take1.mp4"

    def tearDown(self):
        self.tmp.cleanup()

    def test_reply_is_saved_and_session_reused(self):
        seen = []

        def fake(project_dir, target, message, sid, model):
            seen.append(sid)
            return f"回复：{message}", "sess-1", None

        chat.send_message(self.p, self.target, "第一句", runner=fake, background=False)
        thread, err = chat.send_message(self.p, self.target, "第二句", runner=fake, background=False)
        self.assertIsNone(err)
        self.assertEqual(seen, [None, "sess-1"])
        self.assertEqual([m["role"] for m in thread["messages"]], ["user", "assistant", "user", "assistant"])
        self.assertFalse(thread["busy"])

    def test_error_reply_shown(self):
        thread, _ = chat.send_message(self.p, self.target, "你好", background=False,
                                      runner=lambda *a: (None, None, "Claude 命令行没登录"))
        self.assertEqual(thread["messages"][-1]["role"], "error")

    def test_busy_blocks_second_message(self):
        gate = threading.Event()

        def slow(*a):
            gate.wait(5)
            return "好", "s", None

        chat.send_message(self.p, self.target, "一", runner=slow)
        _, err = chat.send_message(self.p, self.target, "二", runner=slow)
        self.assertIn("稍等", err)
        gate.set()

    def test_rejects_unknown_target(self):
        _, err = chat.send_message(self.p, "segments/S03/没有.mp4", "你好", runner=lambda *a: ("", "", None))
        self.assertTrue(err)

    def test_confirm_generate_runs_once(self):
        text = "```generate\n" + json.dumps(GOOD_PLAN, ensure_ascii=False) + "\n```"
        chat.send_message(self.p, self.target, "重拍", background=False, runner=lambda *a: (text, "s", None))
        calls = []

        def fake_ark(cmd):
            calls.append(cmd)
            return True, "用时 100 秒"

        thread, err = chat.confirm_generate(self.p, self.target, 1, runner=fake_ark, background=False)
        self.assertIsNone(err)
        self.assertEqual(thread["messages"][1]["plan_status"], "done")
        self.assertEqual(thread["messages"][-1]["file"], "segments/S03/take3.mp4")
        _, err = chat.confirm_generate(self.p, self.target, 1, runner=fake_ark, background=False)
        self.assertTrue(err)
        self.assertEqual(len(calls), 1)


GOOD_PROMPT = "写实电影质感，35mm胶片颗粒。卡车停在街角，先停顿半秒。白天下午，左上方经烟霾过滤的柔光。炮口闪光一次。画面中不要出现任何文字，不要旗帜。"


class CheckPlanTest(unittest.TestCase):
    def plan(self, prompt, **kw):
        return {"kind": "video", "prompt": prompt, "out": "segments/S03/take3.mp4", **kw}

    def test_passes_when_only_one_part_changed(self):
        new = GOOD_PROMPT.replace("炮口闪光一次。", "炮口闪光一次，履带不转、车体不动。")
        self.assertEqual(chat_context.check_plan(self.plan(new), GOOD_PROMPT), [])

    def test_flags_missing_no_text_and_light(self):
        problems = chat_context.check_plan(self.plan("卡车开炮，炮口闪光一次，然后安静下来。"), GOOD_PROMPT)
        joined = "\n".join(problems)
        self.assertIn("文字", joined)
        self.assertIn("柔光", joined)
        self.assertIn("改动太多", joined)

    def test_rewrite_flag_skips_similarity(self):
        problems = chat_context.check_plan(self.plan("换成俯拍。画面中不要出现任何文字。", rewrite=True), GOOD_PROMPT)
        self.assertEqual(problems, [])

    def test_character_ref_must_be_master(self):
        problems = chat_context.check_plan(self.plan(GOOD_PROMPT, ref=["assets/characters/阿明/近景.png"]), None)
        self.assertTrue(any("母版" in p for p in problems))

    def test_original_and_storyboard_lookup(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = make_project(tmp)
            (p / "docs").mkdir()
            (p / "docs/第1集.md").write_text("# 第1集\n##### S03｜远景\n- 画面：小城\n##### S04｜士兵\n- 跑\n", encoding="utf-8")
            unit = chat_context.storyboard_unit(p, "segments/S03/take1.mp4")
            self.assertIn("小城", unit["text"])
            self.assertNotIn("士兵", unit["text"])
            log = Path(tmp) / "usage.jsonl"
            log.write_text(json.dumps({"out": str(p / "segments/S03/take1.mp4"), "prompt": "旧"}) + "\n" +
                           json.dumps({"out": str(p / "segments/S03/take1.mp4"), "prompt": "新"}) + "\n", encoding="utf-8")
            self.assertEqual(chat_context.original_generation(p, "segments/S03/take1.mp4", log)["prompt"], "新")

    def test_deepseek_needs_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text("ARK_API_KEY=x\n", encoding="utf-8")
            env, err = chat_context.deepseek_env({}, env_file)
            self.assertIsNone(env)
            self.assertIn("DEEPSEEK_API_KEY", err)
            env_file.write_text("DEEPSEEK_API_KEY=abc\n", encoding="utf-8")
            env, err = chat_context.deepseek_env({"ANTHROPIC_AUTH_TOKEN": "t"}, env_file)
            self.assertEqual(env["ANTHROPIC_API_KEY"], "abc")
            self.assertNotIn("ANTHROPIC_AUTH_TOKEN", env)


class ModelAndReviewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = make_project(self.tmp.name)
        self.target = "segments/S03/take1.mp4"

    def tearDown(self):
        self.tmp.cleanup()

    def test_bad_plan_sent_back_then_fixed(self):
        bad = {**GOOD_PLAN, "prompt": "白天，小城远景"}
        good = {**GOOD_PLAN, "prompt": "白天，小城远景。画面中不要出现任何文字。"}
        replies = ["```generate\n" + json.dumps(bad, ensure_ascii=False) + "\n```",
                   "```generate\n" + json.dumps(good, ensure_ascii=False) + "\n```"]
        asked = []

        def fake(project_dir, target, message, sid, model):
            asked.append(message)
            return replies[len(asked) - 1], "s1", None

        thread, _ = chat.send_message(self.p, self.target, "重拍", runner=fake, background=False)
        self.assertEqual(len(asked), 2)
        self.assertIn("程序检查没通过", asked[1])
        last = thread["messages"][-1]
        self.assertEqual(last["fix_rounds"], 1)
        self.assertNotIn("plan_warnings", last)

    def test_gives_up_after_two_fixes(self):
        bad = "```generate\n" + json.dumps({**GOOD_PLAN, "prompt": "白天"}, ensure_ascii=False) + "\n```"
        calls = []
        thread, _ = chat.send_message(self.p, self.target, "重拍", background=False,
                                      runner=lambda *a: (calls.append(1) or bad, "s", None))
        self.assertEqual(len(calls), 3)
        self.assertTrue(thread["messages"][-1]["plan_warnings"])

    def test_default_model_and_switch_carries_history(self):
        seen = []

        def fake(project_dir, target, message, sid, model):
            seen.append((model, sid, message))
            return "好", f"{model}-sid", None

        chat.send_message(self.p, self.target, "第一句", runner=fake, background=False)
        thread, _ = chat.send_message(self.p, self.target, "第二句", runner=fake, background=False, model="claude")
        self.assertEqual(seen[0][:2], ("deepseek", None))
        self.assertEqual(seen[1][:2], ("claude", None))
        self.assertIn("第一句", seen[1][2])
        self.assertEqual(thread["sessions"], {"deepseek": "deepseek-sid", "claude": "claude-sid"})
        self.assertEqual(thread["messages"][-1]["model"], "claude")
        _, err = chat.send_message(self.p, self.target, "x", runner=fake, background=False, model="gpt")
        self.assertTrue(err)

    def test_follow_up_edits_pending_plan_not_original(self):
        first = {**GOOD_PLAN, "prompt": GOOD_PROMPT + "街两边各有四名德国士兵往街道深处跑。"}
        chat.send_message(self.p, self.target, "加士兵", background=False, model="claude",
                          runner=lambda *a: ("跑的是士兵还是巡逻队？" + "很长的解释。" * 200 +
                                             "\n```generate\n" + json.dumps(first, ensure_ascii=False) + "\n```", "c", None))
        self.assertEqual(chat.baseline_prompt(self.p, self.target), first["prompt"])
        self.assertTrue(any("上一版还没生成的方案" in l for l in chat.context_lines(self.p, self.target)))
        second = {**first, "out": "segments/S03/take4.mp4", "prompt": first["prompt"].replace("四名", "四名提着枪的")}
        seen = []

        def fake(project_dir, target, message, sid, model):
            seen.append(message)
            return "```generate\n" + json.dumps(second, ensure_ascii=False) + "\n```", "d", None

        thread, _ = chat.send_message(self.p, self.target, "士兵", background=False, model="deepseek", runner=fake)
        self.assertEqual(len(seen), 1)                  # 接着上一版改，检查一次就过，没被打回
        self.assertIn("很长的解释。" * 200, seen[0])     # 换模型时聊天记录没被截短
        self.assertEqual(thread["messages"][-1]["plan"]["out"], "segments/S03/take4.mp4")

    def test_review_uses_fresh_claude_session(self):
        text = "```generate\n" + json.dumps({**GOOD_PLAN, "prompt": "白天。画面中不要出现任何文字。"}, ensure_ascii=False) + "\n```"
        chat.send_message(self.p, self.target, "重拍", background=False, runner=lambda *a: (text, "d", None))
        seen = []

        def fake(project_dir, target, message, sid, model):
            seen.append((model, sid, message))
            return "可以直接生成", "c", None

        thread, err = chat.review_plan(self.p, self.target, 1, runner=fake, background=False)
        self.assertIsNone(err)
        self.assertEqual(seen[0][:2], ("claude", None))
        self.assertIn("待复核的方案", seen[0][2])
        self.assertEqual(thread["messages"][-1]["review_of"], 1)
        _, err = chat.review_plan(self.p, self.target, 0, runner=fake, background=False)
        self.assertTrue(err)


GOOD_CHOICES = {"question": "这一镜用哪个方案？",
                "options": ["做主角母版，约 0.2 元", "直接用现有场景图当首帧"]}


def choices_block(payload):
    """拼一个 ```choices 代码块；payload 是 dict 或原始字符串。"""
    body = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return "```choices\n" + body + "\n```"


class ChoicesTest(unittest.TestCase):
    """AI 让用户选的时候，回复里带 ```choices 块：解析、存消息、系统提示里的规则。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = make_project(self.tmp.name)
        self.target = "segments/S03/take1.mp4"

    def tearDown(self):
        self.tmp.cleanup()

    def test_valid_choices_are_parsed_and_stripped(self):
        text = "两个方案的区别是……\n" + choices_block(
            {"question": "  这一镜用哪个方案？ ", "options": [" 做主角母版，约 0.2 元 ", "直接用现有场景图当首帧"]})
        rest, choices, err = chat.extract_choices(text)
        self.assertIsNone(err)
        self.assertEqual(rest, "两个方案的区别是……")
        self.assertNotIn("```", rest)
        self.assertEqual(choices["question"], "这一镜用哪个方案？")
        self.assertEqual(choices["options"], ["做主角母版，约 0.2 元", "直接用现有场景图当首帧"])

    def test_no_block_is_noop(self):
        rest, choices, err = chat.extract_choices("普通的一句话")
        self.assertEqual((rest, choices, err), ("普通的一句话", None, None))

    def test_bad_counts_are_ignored(self):
        for options in (["只有一个"], ["一", "二", "三", "四", "五"], [""], [1, 2]):
            rest, choices, err = chat.extract_choices(
                "正文还在。\n" + choices_block({"question": "选哪个？", "options": options}))
            self.assertIsNone(choices, options)
            self.assertTrue(err, options)
            self.assertEqual(rest, "正文还在。")
            self.assertNotIn("```", rest)

    def test_too_long_question_or_option_is_ignored(self):
        _, choices, err = chat.extract_choices(
            choices_block({"question": "问" * (chat.MAX_CHOICES_QUESTION + 1), "options": ["一", "二"]}))
        self.assertIsNone(choices)
        self.assertIn("question", err)
        _, choices, err = chat.extract_choices(
            choices_block({"question": "选哪个？", "options": ["一", "选" * (chat.MAX_CHOICE_LEN + 1)]}))
        self.assertIsNone(choices)
        self.assertIn("40", err)

    def test_duplicates_are_removed(self):
        _, choices, err = chat.extract_choices(
            choices_block({"question": "选哪个？", "options": ["做 A", "做 A", "做 B"]}))
        self.assertIsNone(err)
        self.assertEqual(choices["options"], ["做 A", "做 B"])
        _, choices, err = chat.extract_choices(
            choices_block({"question": "选哪个？", "options": ["做 A", "做 A"]}))
        self.assertIsNone(choices)
        self.assertTrue(err)

    def test_broken_json_is_ignored_but_text_kept(self):
        rest, choices, err = chat.extract_choices("解释照常保留。\n" + choices_block('{"question": "选", '))
        self.assertIsNone(choices)
        self.assertIn("choices 格式错误", err)
        self.assertEqual(rest, "解释照常保留。")
        self.assertNotIn("```", rest)

    def test_only_one_block_allowed(self):
        text = choices_block(GOOD_CHOICES) + "\n" + choices_block(GOOD_CHOICES)
        rest, choices, err = chat.extract_choices(text)
        self.assertIsNone(choices)
        self.assertIn("最多一个", err)
        self.assertEqual(rest, "")

    def test_choices_and_plan_coexist(self):
        text = ("改好了一版。\n" + choices_block(GOOD_CHOICES) + "\n```generate\n"
                + json.dumps(GOOD_PLAN, ensure_ascii=False) + "\n```")
        rest, plans, plan_err = chat.extract_plan(self.p, text)
        self.assertIsNone(plan_err)
        rest, choices, choices_err = chat.extract_choices(rest)
        self.assertIsNone(choices_err)
        self.assertEqual(choices["options"], GOOD_CHOICES["options"])
        self.assertEqual(plans[0]["out"], "segments/S03/take3.mp4")
        self.assertEqual(rest, "改好了一版。")

    def test_choices_saved_on_message(self):
        text = "两个方案：\n" + choices_block(GOOD_CHOICES)
        thread, err = chat.send_message(self.p, self.target, "选哪个好？", background=False,
                                        runner=lambda *a: (text, "s", None))
        self.assertIsNone(err)
        msg = thread["messages"][-1]
        self.assertEqual(msg["choices"], GOOD_CHOICES)
        self.assertNotIn("```", msg["text"])
        self.assertNotIn("choices_error", msg)
        self.assertEqual(chat.thread_status(thread)["state"], "decide")

    def test_choices_with_plan_saved_together(self):
        text = ("这版可以了。\n```generate\n" + json.dumps(GOOD_PLAN, ensure_ascii=False) + "\n```\n"
                + choices_block(GOOD_CHOICES))
        thread, _ = chat.send_message(self.p, self.target, "重拍", background=False,
                                      runner=lambda *a: (text, "s", None))
        msg = thread["messages"][-1]
        self.assertEqual(msg["plan"]["out"], "segments/S03/take3.mp4")
        self.assertEqual(msg["choices"], GOOD_CHOICES)
        self.assertEqual(chat.thread_status(thread)["pending"], True)

    def test_bad_choices_error_recorded_on_message(self):
        text = "先解释一下。\n" + choices_block('{"question": "", "options": ["一", "二"]}')
        thread, _ = chat.send_message(self.p, self.target, "选哪个？", background=False,
                                      runner=lambda *a: (text, "s", None))
        msg = thread["messages"][-1]
        self.assertNotIn("choices", msg)
        self.assertIn("question", msg["choices_error"])
        self.assertEqual(msg["text"], "先解释一下。")

    def test_message_choices_ignores_old_and_broken(self):
        self.assertIsNone(chat.message_choices({"role": "assistant", "text": "旧消息"}))
        self.assertIsNone(chat.message_choices({"choices": {"question": "选？", "options": ["一"]}}))
        self.assertIsNone(chat.message_choices({"choices": "坏数据"}))
        self.assertEqual(chat.message_choices({"choices": GOOD_CHOICES}), GOOD_CHOICES)

    def test_choices_rule_in_all_system_prompts(self):
        (self.p / "docs").mkdir()
        (self.p / "docs/第1集-测试.md").write_text("# 第 1 集\n", encoding="utf-8")
        prompts = {
            "视频聊天": chat.system_prompt(self.p, "segments/S03/take1.mp4", None),
            "镜头聊天": chat.system_prompt(self.p, "segments/S03", None),
            "本集聊天": chat.system_prompt(self.p, "docs/第1集-测试.md", None),
        }
        for name, prompt in prompts.items():
            self.assertIn("```choices", prompt, name)
            self.assertIn("自己输入", prompt, name)
            self.assertIn("2–4 个", prompt, name)
            self.assertIn("最多一个 choices 块", prompt, name)


class HttpTest(unittest.TestCase):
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

    def post(self, path, body):
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_choose_writes_project_json(self):
        status, seg = self.post("/api/projects/demo/choose", {"segment": "S03", "file": "take2.mp4"})
        self.assertEqual(status, 200)
        meta = json.loads((self.p / "project.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["segments"][0]["chosen"], "take2.mp4")
        self.assertEqual(meta["segments"][0]["status"], "done")
        status, _ = self.post("/api/projects/demo/choose", {"segment": "S03", "file": None})
        meta = json.loads((self.p / "project.json").read_text(encoding="utf-8"))
        self.assertNotIn("chosen", meta["segments"][0])

    def test_choose_rejects_missing_file(self):
        status, body = self.post("/api/projects/demo/choose", {"segment": "S03", "file": "../../x.mp4"})
        self.assertEqual(status, 400)

    def test_get_empty_chat(self):
        url = self.base + "/api/projects/demo/chat?target=" + urllib.request.quote("segments/S03/take1.mp4")
        with urllib.request.urlopen(url) as r:
            data = json.loads(r.read())
        self.assertEqual(data["messages"], [])


if __name__ == "__main__":
    unittest.main()
