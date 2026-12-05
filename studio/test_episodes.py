"""新增集、本集聊天、Codex 检查的测试：cd studio && python3 -m unittest test_episodes

测试里一律用假的 runner，绝不调用 claude、codex。
"""
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import chat
import episodes
import server
from server import make_server

DOC1 = """# 第 1 集《起点》

## 第一部分：剧本

#### 片头（0:00–0:10）

**镜 1｜0:00–0:05｜开场**
- 画面：剧本里的内容。

## 第二部分：分镜

#### 片头

##### S01｜0:00–0:04｜开场
- **画面**：小城远景。

##### S02｜0:04–0:08｜街道
- **画面**：街道空镜。

## 第三部分：改动记录
"""

DOC2 = """# 第 2 集《意外的访客》（剧本 v2）

### 第一场：面包房（0:00–0:20）

- 画面：面包房。

### 第二场：敲门（0:20–0:32）

- 画面：敲门。
"""

DOC7 = """# 第 7 集《还没有分镜》

## 第一部分：剧本

（还没写）

## 第二部分：分镜

（剧本定稿后再写。）

## 第三部分：改动记录
"""


def make_project(root):
    p = Path(root) / "demo"
    (p / "docs/旧版").mkdir(parents=True)
    (p / "docs/第1集-起点.md").write_text(DOC1, encoding="utf-8")
    (p / "docs/第2集-意外的访客.md").write_text(DOC2, encoding="utf-8")
    (p / "docs/第7集-还没有分镜.md").write_text(DOC7, encoding="utf-8")
    (p / "docs/旧版/第9集-旧版.md").write_text("# 第 9 集 旧版\n", encoding="utf-8")
    (p / "segments/S01").mkdir(parents=True)
    (p / "segments/S01/take1.mp4").write_bytes(b"0123")
    (p / "project.json").write_text(json.dumps({
        "title": "演示",
        "segments": [
            {"id": "S01", "title": "开场", "status": "done", "episode": 1},
            {"id": "X1", "title": "第四集的镜头", "status": "todo", "episode": 4},
        ],
    }, ensure_ascii=False), encoding="utf-8")
    return p


class EpisodeListTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.p = make_project(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_docs_segments_and_storyboard_are_merged(self):
        items = episodes.list_episodes(self.p)
        self.assertEqual([e["n"] for e in items], [1, 2, 4, 7])
        by_n = {e["n"]: e for e in items}
        self.assertEqual(by_n[1]["title"], "起点")
        self.assertEqual(by_n[1]["doc"], "docs/第1集-起点.md")
        self.assertEqual(by_n[1]["shots"], 2)
        self.assertIn("片头", by_n[1]["scenes"])
        # 第 2、7 集只有文档、没有分镜，也要在；标题取自文件名
        self.assertEqual(by_n[2]["title"], "意外的访客")
        self.assertEqual(by_n[2]["shots"], 0)
        self.assertEqual(by_n[2]["scenes"], ["第一场：面包房（0:00–0:20）", "第二场：敲门（0:20–0:32）"])
        self.assertEqual(by_n[7]["title"], "还没有分镜")
        self.assertEqual(by_n[7]["shots"], 0)
        # 第 4 集只有 segments 里的 episode，没有文档；标题兜底用 project.json 里的
        self.assertIsNone(by_n[4]["doc"])
        self.assertEqual(by_n[4]["title"], "第四集的镜头")
        self.assertEqual(by_n[4]["shots"], 0)
        # 旧版/ 里的不算
        self.assertNotIn(9, by_n)
        for entry in items:
            self.assertEqual(set(entry), {"n", "title", "doc", "shots", "scenes", "updated", "chat_status"})

    def test_scan_project_includes_episodes_and_chat_status(self):
        data = server.scan_project(self.p, {})
        self.assertEqual([e["n"] for e in data["episodes"]], [1, 2, 4, 7])
        first = data["episodes"][0]
        self.assertEqual(first["chat_status"]["state"], "idle")
        self.assertEqual(first["chat_status"]["count"], 0)
        self.assertIsNone(data["episodes"][2]["chat_status"])


class NewEpisodeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.p = make_project(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_creates_template_and_lists_it(self):
        item, err = episodes.new_episode(self.p, 3, " 新的故事 ")
        self.assertIsNone(err)
        self.assertEqual(item["n"], 3)
        self.assertEqual(item["title"], "新的故事")
        self.assertEqual(item["doc"], "docs/第3集-新的故事.md")
        self.assertEqual(item["shots"], 0)
        text = (self.p / "docs/第3集-新的故事.md").read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# 第 3 集《新的故事》\n"))
        for piece in ("## 第一部分：剧本", "（还没写）", "## 第二部分：分镜",
                      "##### S01｜0:00–0:04｜……", "## 第三部分：改动记录",
                      '在 Studio 的"本集聊天"里和 Claude 定剧本'):
            self.assertIn(piece, text)
        self.assertEqual([e["n"] for e in episodes.list_episodes(self.p)], [1, 2, 3, 4, 7])

    def test_rejects_duplicate_episode(self):
        before = (self.p / "docs/第1集-起点.md").read_text(encoding="utf-8")
        _item, err = episodes.new_episode(self.p, 1, "另一个名字")
        self.assertIn("已经有文档", err)
        self.assertEqual((self.p / "docs/第1集-起点.md").read_text(encoding="utf-8"), before)
        self.assertEqual(sorted(p.name for p in (self.p / "docs").glob("第1集-*.md")), ["第1集-起点.md"])

    def test_refuses_to_overwrite_existing_file(self):
        path = self.p / "docs/第8集-新名字.md"
        path.write_text("原来的内容", encoding="utf-8")
        _item, err = episodes.new_episode(self.p, 8, "新名字")
        self.assertTrue(err)
        self.assertEqual(path.read_text(encoding="utf-8"), "原来的内容")

    def test_rejects_bad_titles(self):
        for title in ("", "   ", "字" * 21, "a/b", "a:b", "a*b", "a?b", "a..b", 'a"b', "a<b", "a|b"):
            item, err = episodes.new_episode(self.p, 6, title)
            self.assertIsNone(item, title)
            self.assertTrue(err, title)

    def test_rejects_bad_numbers(self):
        for n in (0, -1, 1.5, "3", True, 1000, None):
            item, err = episodes.new_episode(self.p, n, "好的名字")
            self.assertIsNone(item, n)
            self.assertTrue(err, n)


class EpisodeChatTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.p = make_project(self.root)
        self.target = "docs/第2集-意外的访客.md"

    def tearDown(self):
        self.tmp.cleanup()

    def test_system_prompt_is_the_writer_one(self):
        text = chat.system_prompt(self.p, self.target, None)
        self.assertIn("第 2 集", text)
        self.assertIn("意外的访客", text)
        for piece in ("先剧本后分镜", "开头 3 秒", "最后 6 秒", "等用户说可以再写",
                      "docs/项目总览.md", "docs/剧集设定.md", "docs/创作方法.md",
                      "docs/大纲.md", "上一集的文档",
                      "场景参考", "卡 N", "P N", "本集聊天不出", "generate"):
            self.assertIn(piece, text)
        # 不是镜头聊天那一套提示词
        self.assertNotIn("用户正在看的镜头", text)

    def test_default_model_is_claude_only_for_episode_docs(self):
        self.assertEqual(chat.default_model(self.p, self.target), "claude")
        self.assertEqual(chat.load_thread(self.p, self.target)["model"], "claude")
        self.assertEqual(chat.default_model(self.p, "segments/S01/take1.mp4"), "deepseek")
        seen = []

        def fake(project_dir, target, message, sid, model):
            seen.append((target, model))
            return "好，先说剧本。", "s", None

        _thread, err = chat.send_message(self.p, self.target, "开始写剧本", runner=fake, background=False)
        self.assertIsNone(err)
        self.assertEqual(seen, [(self.target, "claude")])

    def test_episode_chat_accepts_long_internal_message(self):
        seen = []
        chat.send_message(self.p, self.target, "长" * 6000,
                          runner=lambda *a: (seen.append(1) or ("好", "s", None)),
                          background=False, model="claude", limit=20000)
        self.assertEqual(len(seen), 1)
        _thread, err = chat.send_message(self.p, self.target, "长" * 6000,
                                         runner=lambda *a: ("好", "s", None), background=False)
        self.assertIn("不能超过", err)


class CodexReviewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.p = make_project(self.root)
        self.reviews = self.root / "docs" / "评审"
        episodes._reviews.clear()

    def tearDown(self):
        episodes._reviews.clear()
        self.tmp.cleanup()

    def fake_claude(self, seen, reply="逐条说明：第一条我同意。"):
        def fake(project_dir, target, message, sid, model):
            seen.append({"target": target, "message": message, "model": model})
            return reply, "s", None
        return fake

    def test_success_saves_review_and_asks_claude(self):
        calls = []
        opinion = "1. 严重：开头 3 秒没有钩子。\n2. 建议：S02 拆成两个镜头。"

        def fake_codex(cmd, env, cwd, timeout):
            calls.append({"cmd": cmd, "env": env, "cwd": cwd, "timeout": timeout})
            Path(cmd[cmd.index("-o") + 1]).write_text(opinion, encoding="utf-8")
            return 0, ""

        claude_seen = []
        paid_env = {"OPENAI_API_KEY": "sk-paid", "OPENAI_BASE_URL": "https://api.openai.com"}
        with mock.patch.dict(os.environ, paid_env):
            status, err = episodes.start_review(
                self.p, 2, runner=fake_codex, background=False, root=self.root,
                reviews_dir=self.reviews, claude_runner=self.fake_claude(claude_seen))
        self.assertIsNone(err)
        self.assertFalse(status["running"])
        self.assertIsNone(status["error"])
        # 命令是只读的、工作目录是仓库根目录、超时 20 分钟
        self.assertEqual(calls[0]["cmd"][:5],
                         ["codex", "exec", "-s", "read-only", "--skip-git-repo-check"])
        self.assertIn("-C", calls[0]["cmd"])
        self.assertEqual(calls[0]["cwd"], self.root)
        self.assertEqual(calls[0]["timeout"], 20 * 60)
        # 只走 ChatGPT 订阅登录：按量付费的变量都删掉，PATH 补上 codex 的安装目录
        self.assertNotIn("OPENAI_API_KEY", calls[0]["env"])
        self.assertNotIn("OPENAI_BASE_URL", calls[0]["env"])
        self.assertIn(os.path.expanduser("~/.bun/bin"), calls[0]["env"]["PATH"].split(os.pathsep))
        # 意见原文存到 docs/评审/，开头有来源说明
        files = list(self.reviews.glob("*-codex-第2集-剧本分镜.md"))
        self.assertEqual(len(files), 1)
        self.assertRegex(files[0].name, r"^\d{4}-\d{2}-\d{2}-codex-第2集-剧本分镜\.md$")
        saved = files[0].read_text(encoding="utf-8")
        self.assertTrue(saved.startswith("> 来源："))
        self.assertIn("docs/第2集-意外的访客.md", saved)
        self.assertIn(opinion, saved)
        self.assertEqual(status["file"], files[0].relative_to(self.root).as_posix())
        # 聊天里先有一条 system（附意见全文），再自动用 Claude 逐条说明
        thread = chat.load_thread(self.p, "docs/第2集-意外的访客.md")
        self.assertEqual([m["role"] for m in thread["messages"]], ["system", "user", "assistant"])
        system = thread["messages"][0]
        self.assertIn("Codex 检查完了", system["text"])
        self.assertEqual(system["review_file"], status["file"])
        self.assertIn(opinion, system["detail"])
        self.assertEqual(claude_seen[0]["target"], "docs/第2集-意外的访客.md")
        self.assertEqual(claude_seen[0]["model"], "claude")
        self.assertIn("逐条", claude_seen[0]["message"])
        self.assertIn(opinion, claude_seen[0]["message"])

    def test_second_review_file_gets_suffix(self):
        def fake_codex(cmd, env, cwd, timeout):
            Path(cmd[cmd.index("-o") + 1]).write_text("意见", encoding="utf-8")
            return 0, ""

        for _ in range(2):
            _status, err = episodes.start_review(
                self.p, 2, runner=fake_codex, background=False, root=self.root,
                reviews_dir=self.reviews, claude_runner=self.fake_claude([]))
            self.assertIsNone(err)
        names = sorted(p.name for p in self.reviews.glob("*-codex-第2集-剧本分镜*.md"))
        self.assertEqual(len(names), 2)
        self.assertTrue(any(name.endswith("-2.md") for name in names))

    def test_quota_error_stops_without_cost(self):
        claude_seen = []
        status, err = episodes.start_review(
            self.p, 2, runner=lambda *a: (1, "Error: usage limit reached (429)"),
            background=False, root=self.root, reviews_dir=self.reviews,
            claude_runner=self.fake_claude(claude_seen))
        self.assertIsNone(err)
        self.assertFalse(status["running"])
        self.assertIn("额度", status["error"])
        self.assertEqual(list(self.reviews.glob("*")) if self.reviews.exists() else [], [])
        self.assertEqual(claude_seen, [])
        thread = chat.load_thread(self.p, "docs/第2集-意外的访客.md")
        self.assertEqual(thread["messages"][-1]["role"], "error")
        self.assertIn("额度", thread["messages"][-1]["text"])
        self.assertIn("没有产生任何费用", thread["messages"][-1]["text"])

    def test_other_failure_shows_error_tail(self):
        status, err = episodes.start_review(
            self.p, 2, runner=lambda *a: (2, "很长的错误" * 100), background=False,
            root=self.root, reviews_dir=self.reviews, claude_runner=self.fake_claude([]))
        self.assertIsNone(err)
        self.assertEqual(status["running"], False)
        self.assertIn("Codex 检查失败", status["error"])
        self.assertLessEqual(len(status["error"]), 320)

    def test_missing_codex_command_is_reported(self):
        def missing(*a):
            raise FileNotFoundError("codex")

        status, err = episodes.start_review(
            self.p, 2, runner=missing, background=False, root=self.root,
            reviews_dir=self.reviews, claude_runner=self.fake_claude([]))
        self.assertIsNone(err)
        self.assertIn("找不到 codex", status["error"])

    def test_second_review_is_rejected_while_running(self):
        gate = threading.Event()

        def slow(cmd, env, cwd, timeout):
            gate.wait(5)
            Path(cmd[cmd.index("-o") + 1]).write_text("意见", encoding="utf-8")
            return 0, ""

        status, err = episodes.start_review(
            self.p, 2, runner=slow, background=True, root=self.root,
            reviews_dir=self.reviews, claude_runner=self.fake_claude([]))
        self.assertIsNone(err)
        self.assertTrue(status["running"])
        _status, err = episodes.start_review(
            self.p, 2, runner=slow, background=True, root=self.root,
            reviews_dir=self.reviews, claude_runner=self.fake_claude([]))
        self.assertTrue(err)
        self.assertIn("已经有一个", err)
        self.assertTrue(episodes.review_status(self.p)["running"])
        gate.set()
        for _ in range(300):
            if not episodes.review_status(self.p)["running"]:
                break
            time.sleep(0.02)
        self.assertFalse(episodes.review_status(self.p)["running"])

    def test_needs_existing_episode_doc(self):
        _status, err = episodes.start_review(self.p, 6, runner=lambda *a: (0, ""),
                                             background=False, root=self.root,
                                             reviews_dir=self.reviews)
        self.assertIn("还没有文档", err)
        _status, err = episodes.start_review(self.p, 0, runner=lambda *a: (0, ""),
                                             background=False, root=self.root,
                                             reviews_dir=self.reviews)
        self.assertTrue(err)


class HttpEpisodeTest(unittest.TestCase):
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

    def post(self, path, body):
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_post_episode_and_get_codex_status(self):
        status, item = self.post("/api/projects/demo/episode", {"n": 5, "title": "第五集"})
        self.assertEqual(status, 201)
        self.assertEqual(item["doc"], "docs/第5集-第五集.md")
        self.assertTrue((self.p / item["doc"]).is_file())
        status, body = self.post("/api/projects/demo/episode", {"n": 5, "title": "第五集"})
        self.assertEqual(status, 400)
        self.assertIn("已经有文档", body["error"])
        with urllib.request.urlopen(self.base + "/api/projects/demo") as r:
            data = json.load(r)
        self.assertIn(5, [e["n"] for e in data["episodes"]])
        with urllib.request.urlopen(self.base + "/api/projects/demo/codex-review") as r:
            state = json.load(r)
        self.assertEqual(state, {"running": False, "episode": None, "started": None,
                                 "file": None, "error": None})


if __name__ == "__main__":
    unittest.main()
