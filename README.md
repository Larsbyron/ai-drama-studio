# AI Drama Studio

[中文](#中文) · [English](#english)

---

## 中文

一个在本机运行的网页工具，用来做 AI 竖屏短剧：浏览一部剧的全部素材和分镜，给每个镜头生成、挑选候选视频，和 AI 聊天改提示词，按剪辑单一键合成成片（配乐、音效、字幕），在成片上打时间标记写意见。

### 能做什么

- **分段 / 镜头**：按集、按场列出分镜里的每个镜头，每个镜头的候选视频并排看，选一条进成片；一键打开镜头文件夹。
- **聊天**：针对某条视频或某个镜头和本机的 Claude（或 DeepSeek）聊。AI 只能写"生成方案"，**你点"确认生成"才会真正花钱**调用火山方舟生图 / 生视频。
- **本集聊天**：和 AI 一起写某一集的剧本和分镜（文档在 `projects/<项目>/docs/第N集-标题.md`）。
- **剪辑台和一键成片**：剪辑单（JSON）管理画面、配乐、音效、旁白、字幕、字卡、转场，本机用 ffmpeg 合成。
- **成片与意见**：多个成片版本切换着看，在某个时间点记下意见。

### 怎么启动

需要：macOS 或 Linux、Python 3.10+、`ffmpeg`/`ffprobe`。

```bash
git clone <这个仓库>
cd ai-drama-studio
python3 studio/server.py          # 打开 http://localhost:8777
```

服务器本身只用 Python 标准库。打开后会看到自带的**示例项目**（`projects/example/`，全是纯色占位素材）。

一键成片和字幕对齐还需要一个项目自带的虚拟环境：

```bash
python3 -m venv .venv
.venv/bin/pip install pillow faster-whisper
```

macOS 上也可以做一个双击启动的 App：`osacompile -s -o Studio.app studio/Studio.applescript`（App 要放在仓库根目录）。

### 需要哪些密钥 / 账号

把 `.env.example` 复制成 `.env` 再填，或者直接设成同名环境变量（环境变量优先）。`.env` 不会被提交。

| 用途 | 变量 | 必需？ |
|---|---|---|
| 火山方舟：Seedream 生图、Seedance 生视频 | `ARK_API_KEY` | 要生成时必需 |
| ElevenLabs：声音设计、配音 | `ELEVENLABS_API_KEY` | 可选 |
| 豆包语音合成：中文 / 方言配音 | `DOUBAO_APP_ID`、`DOUBAO_ACCESS_TOKEN` | 可选 |
| DeepSeek：聊天里的省钱模型 | `DEEPSEEK_API_KEY` | 可选 |
| 本机 Claude 命令行：聊天、看片、写剧本 | 运行 `claude` 并 `/login` | 聊天必需 |

可选：本机的 `codex` 命令行，用来"让 Codex 检查本集"。

### 目录

```
studio/      网页服务器（server.py）、前端（ui/）、测试（test_*.py）、详细说明（README.md）
tools/       生成和合成脚本：ark.py（火山方舟）、compose.py（剪辑合成）、elevenlabs.py、doubao_tts.py
projects/    每个项目一个文件夹；仓库里只带 example/
```

### 测试

```bash
cd studio
python3 -m unittest test_chat test_server test_shots test_episodes test_edits test_reconcile
```

真合成的测试需要上面的 `.venv`，没有就自动跳过。

### 注意

- 生成会产生费用，费用由你自己的火山方舟账号承担；Studio 每次花钱前都要你手动确认。
- 使用生成的图片、视频、声音时，请遵守各平台的服务条款和当地法规（例如 AI 生成内容标识）。

---

## English

A local web tool for making AI-generated vertical (9:16) short dramas. Browse a project's assets and storyboard, generate and pick candidate videos per shot, chat with an AI to refine prompts, render an episode from an edit list (music, sound effects, subtitles) in one click, and leave time-coded notes on rendered cuts.

### Features

- **Shots**: every shot of the storyboard, grouped by episode and scene, with its candidate videos side by side; pick one for the cut; open the shot folder in Finder.
- **Chat**: talk to your local Claude (or DeepSeek) about a video or a shot. The AI can only propose a "generation plan"; **nothing is paid for until you click "confirm"**, which then calls Volcengine Ark for images/videos.
- **Episode chat**: write an episode's script and storyboard together with the AI (`projects/<project>/docs/第N集-<title>.md`).
- **Editor & one-click render**: a JSON edit list for picture, music, SFX, narration, subtitles, title cards and transitions, rendered locally with ffmpeg.
- **Cuts & notes**: switch between rendered versions and pin notes to timestamps.

### Getting started

Requirements: macOS or Linux, Python 3.10+, `ffmpeg`/`ffprobe`.

```bash
git clone <this repo>
cd ai-drama-studio
python3 studio/server.py          # then open http://localhost:8777
```

The server uses only the Python standard library. A bundled **example project** (`projects/example/`, solid-colour placeholder media) shows up on first launch.

Rendering and subtitle alignment need a project-local virtualenv:

```bash
python3 -m venv .venv
.venv/bin/pip install pillow faster-whisper
```

On macOS you can build a double-click launcher: `osacompile -s -o Studio.app studio/Studio.applescript` (keep the app in the repo root).

### Keys and accounts

Copy `.env.example` to `.env` and fill it in, or export the same names as environment variables (environment wins). `.env` is git-ignored.

| Purpose | Variable | Required? |
|---|---|---|
| Volcengine Ark: Seedream images, Seedance videos | `ARK_API_KEY` | for generation |
| ElevenLabs: voice design / TTS | `ELEVENLABS_API_KEY` | optional |
| Doubao TTS: Chinese & dialect voices | `DOUBAO_APP_ID`, `DOUBAO_ACCESS_TOKEN` | optional |
| DeepSeek: cheaper chat model | `DEEPSEEK_API_KEY` | optional |
| Local Claude Code CLI: chat, reviewing frames, script writing | run `claude` and `/login` | for chat |

Optional: a local `codex` CLI for the read-only "ask Codex to check this episode" button.

### Layout

```
studio/      web server (server.py), front end (ui/), tests (test_*.py), detailed notes in Chinese (README.md)
tools/       generation & compositing scripts: ark.py, compose.py, elevenlabs.py, doubao_tts.py
projects/    one folder per project; only example/ is tracked
```

### Tests

```bash
cd studio
python3 -m unittest test_chat test_server test_shots test_episodes test_edits test_reconcile
```

Real rendering tests need the `.venv` above and are skipped without it.

### Notes

- Generation costs money on your own Volcengine Ark account; Studio asks for confirmation before every paid call.
- Follow each provider's terms and your local rules (e.g. labelling AI-generated content) when publishing generated media.

## License

MIT — see [LICENSE](LICENSE).
