"""Studio 服务器测试：python3 -m unittest studio/test_server.py"""
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import chat_context
import server
from server import make_server


class StudioServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.root = root
        p = root / "demo"
        (p / "assets/characters/阿青").mkdir(parents=True)
        (p / "assets/characters/阿青/front.png").write_bytes(b"png")
        (p / "assets/scenes").mkdir(parents=True)
        (p / "assets/scenes/住处-黎明.jpg").write_bytes(b"jpg")
        (p / "segments/02/frames/take1").mkdir(parents=True)
        (p / "segments/02/take1.mp4").write_bytes(b"0123456789")
        (p / "segments/02/frames/take1/f01.jpg").write_bytes(b"jpg")
        (p / "segments/01").mkdir(parents=True)
        (p / "cuts").mkdir()
        (p / "cuts/v10.mp4").write_bytes(b"x")
        (p / "cuts/v2.mp4").write_bytes(b"x")
        (p / "docs").mkdir()
        (p / "docs/需求.md").write_text("# 需求", encoding="utf-8")
        (p / "project.json").write_text(json.dumps({
            "title": "演示", "segments": [{"id": "02", "title": "起床", "status": "review"}],
        }), encoding="utf-8")
        (root / "outside.txt").write_text("secret", encoding="utf-8")
        cls.project = p
        cls.server = make_server(root, 0)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.tmp.cleanup()

    def get(self, path, headers=None):
        req = urllib.request.Request(self.base + urllib.request.quote(path), headers=headers or {})
        return urllib.request.urlopen(req)

    def post(self, path, payload):
        req = urllib.request.Request(
            self.base + path, data=json.dumps(payload).encode(), method="POST",
            headers={"Content-Type": "application/json"},
        )
        return urllib.request.urlopen(req)

    def test_reveal_opens_existing_paths_only(self):
        import server
        opened = []
        orig = server.open_in_finder
        server.open_in_finder = opened.append
        try:
            data = json.load(self.post("/api/projects/demo/reveal", {"path": "segments/02"}))
            self.assertEqual(data["path"], "segments/02")
            self.assertEqual(opened, [self.project.resolve() / "segments/02"])
            for bad in ("segments/99", "../outside.txt", ""):
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    self.post("/api/projects/demo/reveal", {"path": bad})
                self.assertEqual(ctx.exception.code, 400)
            self.assertEqual(len(opened), 1)
        finally:
            server.open_in_finder = orig

    def test_lists_projects(self):
        data = json.load(self.get("/api/projects"))
        self.assertEqual([{k: d[k] for k in ("slug", "title")} for d in data], [{"slug": "demo", "title": "演示"}])
        self.assertGreater(data[0]["updated"], 0)

    def test_scans_project_structure(self):
        data = json.load(self.get("/api/projects/demo"))
        self.assertEqual(data["assets"]["characters"][0]["name"], "阿青")
        self.assertEqual(data["assets"]["scenes"][0]["name"], "住处-黎明")
        # 分段：project.json 里的在前，磁盘上多出来的追加且默认 todo
        self.assertEqual([s["id"] for s in data["segments"]], ["02", "01"])
        self.assertEqual(data["segments"][0]["status"], "review")
        self.assertEqual(data["segments"][1]["status"], "todo")
        cand = data["segments"][0]["candidates"][0]
        self.assertEqual(cand["path"], "segments/02/take1.mp4")
        self.assertEqual(cand["frames"][0]["path"], "segments/02/frames/take1/f01.jpg")
        self.assertEqual(cand["chats"], 0)
        self.assertEqual(cand["chat_status"]["state"], "idle")
        self.assertEqual(cand["chat_status"]["count"], 0)
        # 成片按自然顺序排：v2 在 v10 前
        self.assertEqual([c["name"] for c in data["cuts"]], ["v2.mp4", "v10.mp4"])
        self.assertEqual(data["docs"][0]["name"], "需求.md")

    def write_usage_log(self, records):
        path = self.root / "ark_usage_test.jsonl"
        path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8")
        return path

    def test_candidate_carries_chat_status(self):
        data = json.load(self.get("/api/projects/demo"))
        cand = data["segments"][0]["candidates"][0]
        self.assertEqual(cand["chats"], 0)
        self.assertEqual(cand["chat_status"], {
            "state": "idle", "updated": None, "file": None, "pending": False, "count": 0, "seen": False,
        })
        # 成片里能聊天的视频也带上；图片资产不能聊天，不用带
        self.assertEqual(data["cuts"][0]["chat_status"]["state"], "idle")
        self.assertNotIn("chat_status", data["assets"]["scenes"][0]["files"][0])

    def test_candidate_carries_last_generation_record(self):
        target = (self.project / "segments/02/take1.mp4").resolve()
        log = self.write_usage_log([
            {"out": str(target), "prompt": "旧提示词", "model": "旧模型", "duration": 5,
             "resolution": "480p", "time": "2026-11-15T10:00:00"},
            {"out": str(target), "prompt": "新提示词", "model": "seedance-2.5", "duration": 5,
             "resolution": "480p", "time": "2026-11-16T09:30:00"},
        ])
        old = chat_context.USAGE_LOG
        chat_context.USAGE_LOG = log
        try:
            data = json.load(self.get("/api/projects/demo"))
        finally:
            chat_context.USAGE_LOG = old
        cand = data["segments"][0]["candidates"][0]
        self.assertEqual(cand["gen"], {
            "prompt": "新提示词", "model": "seedance-2.5", "duration": 5,
            "resolution": "480p", "time": "2026-11-16T09:30:00",
        })

    def test_candidate_gen_is_null_without_log(self):
        old = chat_context.USAGE_LOG
        chat_context.USAGE_LOG = self.root / "logs" / "not-there.jsonl"
        try:
            data = json.load(self.get("/api/projects/demo"))
        finally:
            chat_context.USAGE_LOG = old
        self.assertIsNone(data["segments"][0]["candidates"][0]["gen"])

    def test_scan_project_matches_relative_and_absolute_log_paths(self):
        log = self.write_usage_log([
            {"out": "projects/demo/segments/02/take1.mp4", "prompt": "相对路径那条",
             "model": "m1", "duration": 5, "resolution": "480p", "time": "2026-11-15T10:00:00"},
            {"out": str((self.project / "segments/02/take1.mp4").resolve()), "prompt": "绝对路径那条",
             "model": "m2", "duration": 5, "resolution": "480p", "time": "2026-11-16T10:00:00"},
        ])
        gens = chat_context.generations_by_path(log, self.root)
        data = server.scan_project(self.project, gens)
        cand = data["segments"][0]["candidates"][0]
        self.assertEqual(cand["gen"]["prompt"], "绝对路径那条")

    def test_range_request_returns_partial_content(self):
        resp = self.get("/media/demo/segments/02/take1.mp4", {"Range": "bytes=2-5"})
        self.assertEqual(resp.status, 206)
        self.assertEqual(resp.headers["Content-Range"], "bytes 2-5/10")
        self.assertEqual(resp.read(), b"2345")

    def test_invalid_range_returns_416(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.get("/media/demo/segments/02/take1.mp4", {"Range": "bytes=50-60"})
        self.assertEqual(ctx.exception.code, 416)

    def test_path_traversal_is_blocked(self):
        for path in ("/media/demo/../outside.txt", "/media/demo/%2e%2e/outside.txt", "/media/../outside.txt"):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(self.base + path)
            self.assertEqual(ctx.exception.code, 404, path)

    def test_feedback_is_appended(self):
        resp = self.post("/api/projects/demo/feedback", {"target": "cuts/v2.mp4", "time": 12.345, "note": " 人物像两个图层 "})
        self.assertEqual(resp.status, 201)
        item = json.load(resp)
        self.assertEqual((item["time"], item["note"], item["status"]), (12.35, "人物像两个图层", "open"))
        data = json.load(self.get("/api/projects/demo"))
        self.assertIn("人物像两个图层", [f["note"] for f in data["feedback"]])

    def test_invalid_feedback_is_rejected(self):
        for payload in ({"note": ""}, {"note": "x", "time": -1}, {"note": "x", "time": True}, {"note": "x" * 2001}):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self.post("/api/projects/demo/feedback", payload)
            self.assertEqual(ctx.exception.code, 400, payload)

    def test_timeline_is_saved_and_read_back(self):
        resp = self.post("/api/projects/demo/timeline", {"episode": 1, "order": ["02"], "hidden": ["01"]})
        self.assertEqual(resp.status, 200)
        self.assertEqual(json.load(resp), {"episode": 1, "order": ["02"], "hidden": ["01"]})
        data = json.load(self.get("/api/projects/demo"))
        self.assertEqual(data["timelines"]["1"], {"order": ["02"], "hidden": ["01"]})
        # 写进 project.json 的顶层 timelines，原有内容不丢
        meta = json.loads((self.project / "project.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["title"], "演示")
        self.assertEqual(meta["segments"][0]["id"], "02")
        self.assertEqual(meta["timelines"]["1"], {"order": ["02"], "hidden": ["01"]})
        # 不写 order/hidden 时存空列表；其他集不受影响
        self.post("/api/projects/demo/timeline", {"episode": 2})
        data = json.load(self.get("/api/projects/demo"))
        self.assertEqual(data["timelines"]["2"], {"order": [], "hidden": []})
        self.assertIn("1", data["timelines"])

    def test_invalid_timeline_is_rejected(self):
        before = (self.project / "project.json").read_text(encoding="utf-8")
        bad = [
            {"episode": 0, "order": [], "hidden": []},
            {"episode": -2, "order": [], "hidden": []},
            {"episode": "1", "order": [], "hidden": []},
            {"episode": 1.5, "order": [], "hidden": []},
            {"episode": True, "order": [], "hidden": []},
            {"order": [], "hidden": []},
            {"episode": 1, "order": "02", "hidden": []},
            {"episode": 1, "order": [], "hidden": {"02": True}},
            {"episode": 1, "order": ["nope"], "hidden": []},
            {"episode": 1, "order": [], "hidden": ["不存在"]},
            {"episode": 1, "order": [1], "hidden": []},
            {"episode": 1, "order": ["02"] * 501, "hidden": []},
        ]
        for payload in bad:
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self.post("/api/projects/demo/timeline", payload)
            self.assertEqual(ctx.exception.code, 400, payload)
        self.assertEqual((self.project / "project.json").read_text(encoding="utf-8"), before)


class GenerationLogTest(unittest.TestCase):
    """日志辅助函数：读不了当空，坏行跳过，不做路径匹配以外的事。"""

    def test_missing_or_unreadable_log_returns_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(chat_context.generations_by_path(root / "missing.jsonl", root), {})
            self.assertEqual(chat_context.generations_by_path(root, root), {})  # 目录读不了

    def test_bad_lines_are_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log = root / "ark_usage.jsonl"
            log.write_text("不是 JSON\n" + json.dumps({"out": "x.mp4"}) + "\n"
                           + json.dumps({"out": "y.mp4", "prompt": "好的"}) + "\n", encoding="utf-8")
            gens = chat_context.generations_by_path(log, root)
            self.assertEqual(list(gens), [str((root / "y.mp4").resolve())])
            self.assertEqual(gens[str((root / "y.mp4").resolve())]["prompt"], "好的")


STORY_DOC = """# 第 1 集 测试

## 第一部分：剧本

#### 片头（0:00–0:10）

**镜 1｜0:00–0:05｜预告闪回**
- 画面：剧本里的画面，不算分镜。

##### X00｜0:00–0:01｜剧本里的五级标题
- **画面**：第一部分里的五级标题也不能算镜头。

## 第二部分：分镜

#### 片头

##### S01a｜0:00–0:03｜刀抵下巴
- **场景参考**：`09-大帐.png`
- **景别 / 运镜**：近景，镜头基本不动。
- **画面**：火把通明的**大帐**，夜。一把刀尖抵住她的下巴。
- **表演**：屏住呼吸。

##### 卡 1｜0:05–0:10｜剧名 + 声明卡（后期）
- 0:05–0:06：剧名 **《示例短剧》**。
- 0:06–0:10：黑底白字。

#### 第一场：战火与仓库

##### S03｜0:10–0:14｜全城远眺
- **景别 / 运镜**：高处大远景，缓慢前推。
- **声音**：成串的尖啸。

##### P1｜1:38–1:42｜定格：照片（静帧，不用视频生成）
- **怎么做**：用 Seedream 生成一张 1940 年代的黑白证件照。

## 第三部分：改动记录

#### 片头

##### Z99｜9:99｜剧本外
- **画面**：这一节在第二部分之外，不能算镜头。
"""

OLD_DOC = """# 第 9 集 旧版

## 第二部分：分镜

#### 片头

##### X01｜0:00–0:01｜旧版不该读
- **画面**：旧版里的镜头。
"""

BAD_DOC = """# 第 2 集 坏格式

## 第二部分：分镜

#### 片头

##### 少了竖线
- **画面**：格式不对，应该整条跳过。
"""


class StoryboardTest(unittest.TestCase):
    """分镜清单：只读 docs/ 这一层的第N集文件，跳过旧版和坏格式。"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        p = root / "story"
        (p / "docs/旧版").mkdir(parents=True)
        (p / "docs/第1集-测试.md").write_text(STORY_DOC, encoding="utf-8")
        (p / "docs/旧版/第9集-旧版.md").write_text(OLD_DOC, encoding="utf-8")
        (p / "docs/第2集-坏格式.md").write_text(BAD_DOC, encoding="utf-8")
        (p / "docs/第3集-坏编码.md").write_bytes(b"\xff\xfe\x00\x01")
        (p / "project.json").write_text(json.dumps({
            "title": "分镜测试",
            "segments": [{"id": "S03", "title": "全城远眺", "status": "done", "episode": 1}],
        }), encoding="utf-8")
        plain = root / "plain"
        plain.mkdir()
        (plain / "project.json").write_text(json.dumps({"title": "没有分镜"}), encoding="utf-8")
        cls.project = p
        cls.server = make_server(root, 0)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.tmp.cleanup()

    def get(self, path, headers=None):
        req = urllib.request.Request(self.base + urllib.request.quote(path), headers=headers or {})
        return urllib.request.urlopen(req)

    def test_scan_storyboard_parses_shots(self):
        data = json.load(self.get("/api/projects/story"))["storyboard"]
        self.assertEqual(list(data), ["1"])
        shots = data["1"]
        self.assertEqual([s["id"] for s in shots], ["S01a", "卡 1", "S03", "P1"])
        self.assertEqual(
            [(s["time"], s["title"]) for s in shots],
            [("0:00–0:03", "刀抵下巴"), ("0:05–0:10", "剧名 + 声明卡（后期）"),
             ("0:10–0:14", "全城远眺"), ("1:38–1:42", "定格：照片（静帧，不用视频生成）")],
        )
        self.assertEqual([s["scene"] for s in shots], ["片头", "片头", "第一场：战火与仓库", "第一场：战火与仓库"])
        self.assertEqual([s["post"] for s in shots], [False, True, False, True])
        self.assertEqual(shots[0]["summary"], "火把通明的大帐，夜。一把刀尖抵住她的下巴。")
        self.assertEqual(shots[1]["summary"], "0:05–0:06：剧名 《示例短剧》。")
        # 没有 **画面** 时退到 **景别 / 运镜**
        self.assertEqual(shots[2]["summary"], "高处大远景，缓慢前推。")
        # 没有前两栏时退到 **怎么做**
        self.assertEqual(shots[3]["summary"], "用 Seedream 生成一张 1940 年代的黑白证件照。")
        self.assertTrue(all("**" not in s["summary"] for s in shots))
        self.assertEqual({s["doc"] for s in shots}, {"docs/第1集-测试.md"})
        lines = STORY_DOC.splitlines()
        self.assertEqual(shots[0]["line"], lines.index("##### S01a｜0:00–0:03｜刀抵下巴") + 1)

    def test_scan_storyboard_skips_old_and_bad_files(self):
        data = json.load(self.get("/api/projects/story"))["storyboard"]
        ids = [s["id"] for s in data.get("1", [])]
        self.assertNotIn("X00", ids)          # 剧本部分的五级标题不算镜头
        self.assertNotIn("X01", ids)          # docs/旧版/ 里的文件不读
        self.assertNotIn("Z99", ids)          # 第二部分之外的标题不算镜头
        self.assertNotIn("2", data)           # 坏格式的文件整条跳过，接口不报错
        self.assertNotIn("3", data)           # 读不了的文件也跳过
        self.assertEqual(json.load(self.get("/api/projects/plain"))["storyboard"], {})

    def test_api_returns_storyboard(self):
        data = json.load(self.get("/api/projects/story"))
        self.assertIn("storyboard", data)
        self.assertEqual(data["storyboard"]["1"][2]["id"], "S03")
        self.assertEqual(data["segments"][0]["id"], "S03")


if __name__ == "__main__":
    unittest.main()
