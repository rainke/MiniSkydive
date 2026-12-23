<div align="center">
  <a href="https://miniskydive.github.io"><img src="assets/banner.png" width="100%" alt="MiniSkydive — An Open-Source Exploration of OpenAI's Skydive" /></a>
  <p><strong>You Speak, I Act</strong> — An open-source Skydive style desktop agent</p>
  <p><strong>macOS · Windows · Linux · Android Phone · MCP/Skill</strong></p>
  <p><sub>💡 <strong>Platform Note:</strong> <strong>macOS</strong> currently delivers the best &amp; complete native experience; other OS builds (<strong>Windows · Linux · Android</strong>) are preview releases for early testing.</sub></p>
  <p>
    <a href="https://arxiv.org/pdf/2612.35593"><img src="https://img.shields.io/badge/arXiv-2612.35593-b31b1b?style=flat-square&logo=arxiv&logoColor=white" alt="arXiv Paper (2612.35593)" /></a>
    <a href="skydive-arena"><img src="https://img.shields.io/badge/Benchmark-Skydive--Arena%20(13%20Tasks)-ea580c?style=flat-square&logo=googlechrome&logoColor=white" alt="Skydive-Arena Benchmark" /></a>
    <br />
    <a href="https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-macOS-arm64.dmg"><img src="https://img.shields.io/badge/macOS-.dmg-0ea5e9?style=flat-square&logo=apple&logoColor=white" alt="macOS App (.dmg)" /></a>
    <a href="docs/windows.md"><img src="https://img.shields.io/badge/Windows-.exe-0078d4?style=flat-square&logo=windows11&logoColor=white" alt="Windows App (.exe)" /></a>
    <a href="docs/linux.md"><img src="https://img.shields.io/badge/Linux-.run-f59e0b?style=flat-square&logo=linux&logoColor=white" alt="Linux App (.run)" /></a>
    <a href="https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Android.apk"><img src="https://img.shields.io/badge/Phone-Android%20(.apk)-65a30d?style=flat-square&logo=android&logoColor=white" alt="Android Phone" /></a>
    <a href="plugin/skydive-computer-use"><img src="https://img.shields.io/badge/Skill-MCP%20%2F%20SKILL.md-7c3aed?style=flat-square" alt="MCP Plugin & Skill" /></a>
    <br />
    <a href="#open-api-configuration-url-model--token"><img src="https://img.shields.io/badge/API-HTTP%20VLM%20%C2%B7%20OpenAI%20Realtime%20%C2%B7%20Gemini%20Live-334155?style=flat-square" alt="HTTP VLM & Realtime API" /></a>
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-Apache%202.0-475569?style=flat-square" alt="Apache-2.0 License" /></a>
    <a href="#community"><img src="https://img.shields.io/badge/WeChat-Group-07c160?style=flat-square&logo=wechat&logoColor=white" alt="Join the MiniSkydive WeChat group" /></a>
  </p>

  <p>
    <strong>English</strong> &nbsp;|&nbsp; <a href="README.zh-CN.md">简体中文</a>
  </p>
</div>

<p align="center">
  [<a href="https://miniskydive.github.io">🌐 Project Homepage</a>] &nbsp;|&nbsp; [<a href="https://arxiv.org/pdf/2612.35593">📄 Paper (arXiv)</a>] &nbsp;|&nbsp; [<a href="skydive-arena">🏟️ Skydive-Arena Benchmark</a>]
  <br />
  [<a href="https://youtu.be/8TUHeB0NAtU">📽️ Demo Video (English)</a>] &nbsp;|&nbsp; [<a href="https://youtu.be/d3icdHYXgNI">📽️ 演示视频（中文）</a>]
</p>
<p align="center">
  
https://github.com/user-attachments/assets/1f8a1316-9ca6-4552-9b19-08eb231611d2

</p>

<p align="center">
  <b>🔊 Sound ON for the full experience!</b>
</p>

<br />

<p align="center">
  <img src="assets/framework.svg" alt="MiniSkydive Core Capabilities" width="100%" />
</p>

<br />

## Method

<p align="center">
  <img src="assets/method.svg" alt="MiniSkydive Method Overview" width="100%" />
</p>

- **Real-Time Streaming (Act Before You Finish)**: Listens to your voice and watches screen changes continuously — starting actions before you finish speaking, reacting automatically when the screen updates, and stopping immediately whenever you interrupt.
- **Fast Action &amp; Deep Planning**: Fast mode executes GUI actions and voice replies immediately without thinking delay; planning mode checks whether the task actually succeeded, recalls past screens, and runs shell tools while new frames keep recording in the background.
- **Computer Memory**: *The boundary of memory is the boundary of your computer* — breaking app silos so anything accessible on your Mac (browsers, local files, docs, chats, terminals, and IDEs) can be remembered and recalled by time range.

<br />

## Skydive-Arena Benchmark

<p align="center">
  <a href="skydive-arena"><img src="assets/skydive-arena-overview.png" alt="Skydive-Arena Overview" width="100%" /></a>
</p>

Existing desktop suites freeze the environment while an agent thinks, whereas streaming dialogue benchmarks exclude GUI control. To bridge this evaluation gap, we introduce [**Skydive-Arena**](skydive-arena) — a controlled real-time desktop benchmark of **13 interactive tasks** across **5 capability categories** (**A: Dynamic Vision**, **B: Audio-Visual Coordination**, **C: Real-Time Collaboration**, **D: Long-Horizon Memory**, and **E: Comprehensive Challenges**). Every task runs under a deterministic **non-blocking world clock** with pre-synthesized bilingual speech/audio streams, a black-box screen/audio + mouse/keyboard interface, manually calibrated multi-level difficulty ladders, and objective **1,000-point programmatic scoring**.

- **Play or Evaluate Locally**: All 13 interactive environments (including WebGL 2 + MuJoCo 3D physics and Univer Sheets) run **100% offline** in any desktop browser (`open skydive-arena/index.html?lang=en`), with built-in standardized agent prompts and programmatic JSON score export in [**`skydive-arena/`**](skydive-arena).

<br />

## Quantitative Results

We evaluate **MiniSkydive** across three core capabilities required for live human–AI desktop collaboration: complex desktop task execution (**OSWorld-Verified**), real-time interactive control ([**Skydive-Arena**](skydive-arena)), and proactive streaming interaction (**OmniInteract**). To isolate system design from model capacity, MiniSkydive, Baseline CUA (turn-based multi-turn pre-action reasoning), Freefall, and Open-Skydive all share the same **DeepSeek-V4.1-Flash** backbone.

### 1. Complex Desktop Task Execution (`OSWorld-Verified`)

*All 360 Ubuntu desktop tasks evaluated at 1920×1080 resolution within a strict 30-step budget (pure screenshot-only GUI control with lightweight DeepSeek-V4.1-Flash), reporting mean task score (Avg), strict binary success rate (SR), and average steps.*

| Method | Category | Avg (%) ↑ | SR (%) ↑ | Avg Steps ↓ |
| :--- | :--- | :---: | :---: | :---: |
| Baseline CUA | System-2-Based CUA | 47.2 | 46.7 | 20.6 |
| GUI-Owl-1.5-32B | System-2-Based CUA | 39.2 | 38.6 | 28.2 |
| OpenCUA-72B | System-2-Based CUA | 30.1 | 29.4 | **16.8** |
| Freefall | Real-Time CUA | 19.4 | 19.2 | 26.4 |
| Open-Skydive | Real-Time CUA | 14.4 | 14.2 | 27.3 |
| Qwen3-Omni-30B | Full-Duplex / Omni-Modal | 5.0 | 5.0 | 28.7 |
| MiniCPM-o 4.5 | Full-Duplex / Omni-Modal | 0.3 | 0.3 | 29.8 |
| **MiniSkydive (Ours)** | **Training-Free Full-Duplex** | **47.5** | **47.2** | **16.8** |

### 2. Real-Time Interactive Control ([`Skydive-Arena`](skydive-arena))

*Scores out of 1,000 per task; bold indicates best open-source performance (see [`skydive-arena/README.md`](skydive-arena/README.md) for all 13 per-task scores).*

| Method | Avg ↑ | A: Vision | B: AV | C: Collab | D: Memory | E: Comp. |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| *Skydive (Closed-Source Proprietary)* | *814.7* | *742.0* | *787.3* | *955.0* | *991.0* | *713.2* |
| Baseline CUA | 342.8 | 316.5 | 47.7 | 594.0 | 589.5 | 328.2 |
| GUI-Owl-1.5-32B | 61.9 | 97.5 | 61.3 | 28.5 | 85.0 | 49.8 |
| OpenCUA-72B | 33.2 | 65.5 | 42.3 | 34.0 | 16.0 | 18.2 |
| Freefall | 200.4 | 202.0 | 3.3 | 538.5 | 208.5 | 174.2 |
| Open-Skydive | 226.8 | 214.0 | 95.3 | 524.0 | 173.5 | 209.8 |
| Qwen3-Omni-30B | 45.8 | 57.5 | 43.3 | 111.0 | 29.5 | 17.5 |
| MiniCPM-o 4.5 | 12.3 | 19.5 | 0.0 | 35.5 | 0.0 | 12.5 |
| **MiniSkydive (Ours)** | **453.0** | **335.5** | **158.3** | **784.5** | **740.0** | **423.5** |

### 3. Proactive Streaming Interaction (`OmniInteract`)

*`†` denotes published reference scores from OmniInteract.*

| Method | Global ↑ | 1Q1A | Proactive | Nested | Multi-Turn | Realtime | NCCS | Latency (ms) ↓ |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| Baseline CUA | 0.4158 | 0.5187 | 0.3450 | 0.5191 | 0.5186 | **0.5733** | 0.0790 | 1,786 |
| Freefall | 0.4023 | 0.5025 | 0.3238 | 0.5254 | 0.4953 | 0.5450 | 0.0802 | 977 |
| Open-Skydive | 0.4911 | 0.6129 | 0.7894 | 0.5736 | 0.6252 | 0.5706 | 0.1107 | 1,001 |
| Qwen3.5-Omni Flash Realtime† | 0.3230 | 0.4010 | 0.1080 | 0.3790 | – | 0.5240 | 0.0120 | – |
| Gemini 2.5 Flash Live† | 0.3440 | 0.4280 | 0.1210 | 0.3980 | – | 0.5530 | 0.0010 | – |
| AURA† | 0.3630 | 0.4670 | 0.5490 | 0.5960 | – | 0.3760 | 0.2700 | – |
| Qwen3-Omni-30B | 0.3649 | 0.4845 | 0.6331 | 0.4678 | 0.4890 | 0.4397 | 0.0739 | 1,875 |
| MiniCPM-o 4.5 | 0.3445 | 0.4209 | 0.6662 | 0.5753 | 0.3695 | 0.2700 | 0.2869 | 897 |
| **MiniSkydive (Ours)** | **0.4940** | **0.6755** | **0.8284** | **0.8072** | **0.6307** | 0.5620 | **0.5309** | **865** |

<br />

## Open API Configuration (URL, Model &amp; Token)

Bring **any OpenAI-compatible HTTP Vision LLM**, **OpenAI Realtime WebSocket API**, or **Google Gemini Live WebSocket API**, plus toggleable **Virtual AI Cursor** (`↖ AI` pointer glide indicator). Configure your **Protocol Mode**, **URL**, **Model**, and **API Token** in whichever way fits your workflow:

| Method | How to Configure |
| :--- | :--- |
| **Desktop App UI (`macOS` / `Windows` / `Linux`)** | Click **`⚙`** on the Floating Bar (or **Settings → API &amp; Model** on macOS) → select **HTTP VLM**, **OpenAI Realtime**, or **Gemini Live**, toggle **Virtual AI Cursor**, enter **URL**, **Model**, and **API Token** → **Save &amp; Apply** (hot-switches live without restart) |
| **Local `.env.local`** | `cp .env.example .env.local` and set `SKYDIVE_API_BASE_URL`, `SKYDIVE_MODEL`, `SKYDIVE_API_TOKEN` *(git-ignored)* |
| **Project [`config.toml`](config.toml)** | Edit `dialect` (`deepseek` / `openai_realtime` / `gemini_live`), `base_url`, `model`, and `virtual_cursor` under `[llm]` and `[agent]` |
| **Runtime HTTP API** | Live-switch without restarting via `GET` / `POST http://127.0.0.1:8790/v1/config` |

```bash
# Example 1: HTTP Vision LLM (/v1/chat/completions) + Virtual AI Cursor
curl -X POST http://127.0.0.1:8790/v1/config \
  -H "Content-Type: application/json" \
  -d '{
    "dialect": "deepseek",
    "url": "https://api.example.com/v1",
    "model": "your-vision-model",
    "token": "sk-your-vision-llm-api-key",
    "virtual_cursor": true,
    "asr": { "mode": "local" }
  }'

# Example 2: Full-duplex OpenAI Realtime API (or dialect="gemini_live" for Gemini Live)
curl -X POST http://127.0.0.1:8790/v1/config \
  -H "Content-Type: application/json" \
  -d '{
    "dialect": "openai_realtime",
    "url": "wss://api.openai.com/v1/realtime",
    "model": "gpt-4o-realtime-preview",
    "token": "sk-your-openai-api-key",
    "virtual_cursor": true
  }'

# Example 3: Qwen-Omni-Realtime (DashScope; 16 kHz PCM + input_image_buffer frames)
curl -X POST http://127.0.0.1:8790/v1/config \
  -H "Content-Type: application/json" \
  -d '{
    "dialect": "qwen_realtime",
    "url": "wss://dashscope.aliyuncs.com/api-ws/v1/realtime",
    "model": "qwen3.5-omni-flash-realtime",
    "token": "sk-your-dashscope-api-key",
    "virtual_cursor": true
  }'

# Example 4: MOSS Live 1.1 (`action` protocol + binary PCM + screenshot items)
curl -X POST http://127.0.0.1:8790/v1/config \
  -H "Content-Type: application/json" \
  -d '{
    "dialect": "moss_live",
    "url": "wss://api.mosi.cn/v1/realtime",
    "model": "moss-live-1.1",
    "token": "your-moss-api-key",
    "virtual_cursor": true
  }'
```

> **Model &amp; Protocol Support:**
> - **HTTP Vision Reasoning LLM (`dialect: "deepseek"`)**: Supports any OpenAI-compatible `/v1/chat/completions` vision model (`image_url`).
> - **Realtime Full-Duplex Streaming (`openai_realtime` / `qwen_realtime` / `moss_live` / `gemini_live`)**: Native bidirectional WebSocket streaming for **OpenAI Realtime API** (`/v1/realtime`), **Qwen-Omni-Realtime** (DashScope `/api-ws/v1/realtime`, 16 kHz audio + `input_image_buffer.append` frames; text-only turns cannot attach screenshots), **MOSS Live 1.1** (`wss://api.mosi.cn/v1/realtime`, `action` events, binary 16 kHz PCM uplink, screenshots sent as `conversation.item.create` image items — no continuous VP8/VP9 video track), and **Google Gemini Live API** (`BidiGenerateContent`, e.g. `gemini-2.0-flash-live-001`, with automatic `contextWindowCompression` and `sessionResumption`), compatible out of the box with Windows System Proxy (Clash / v2rayN).
> - **Speech Recognition (ASR)**: Ships with **built-in on-device streaming ASR (`SenseVoice-Small int8`)** enabled by default (~20 ms partial latency, zero ASR API key required), or switch to **Remote API** anytime (and bypassed automatically when using native Realtime voice streaming).

<br />

## Quick Start

> **Platform Experience Note:** **macOS** currently provides the best and most complete native experience (SwiftUI + ScreenCaptureKit + Metal overlay). **Windows, Linux, and Android** versions are currently preview builds intended for hands-on trial — feedback and community contributions are welcome!

<div align="center">
<table>
  <tr>
    <td align="center" width="20%">
      <img src="assets/platforms/macos.svg" width="38" height="38" alt="macOS" /><br />
      <strong>macOS</strong><br />
      <sub>★ Best Experience</sub><br />
      <a href="https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-macOS-arm64.dmg">Apple Silicon (.dmg)</a> · <a href="https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-macOS-x86_64.dmg">Intel (.dmg)</a>
    </td>
    <td align="center" width="20%">
      <img src="assets/platforms/windows.svg" width="38" height="38" alt="Windows" /><br />
      <strong>Windows</strong><br />
      <sub>Preview (For Trial)</sub><br />
      <a href="https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Windows-x64-Setup.exe">Windows 10/11 (.exe)</a> · <a href="docs/windows.md">Guide</a>
    </td>
    <td align="center" width="20%">
      <img src="assets/platforms/linux.svg" width="38" height="38" alt="Linux" /><br />
      <strong>Linux</strong><br />
      <sub>Preview (For Trial)</sub><br />
      <a href="https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Linux-x86_64.run">Linux x86_64 (.run)</a> · <a href="docs/linux.md">Guide</a>
    </td>
    <td align="center" width="20%">
      <img src="assets/platforms/android.svg" width="38" height="38" alt="Phone" /><br />
      <strong>Phone</strong><br />
      <sub>Preview (Android &amp; ADB)</sub><br />
      <a href="https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Android.apk">Android (.apk)</a> · <a href="docs/phone.md">Guide</a>
    </td>
    <td align="center" width="20%">
      <img src="assets/platforms/plugin.svg" width="38" height="38" alt="Skill & Plugin" /><br />
      <strong>Skill / Plugin</strong><br />
      <sub>✓ MCP &amp; Universal Skill</sub><br />
      <a href="plugin/skydive-computer-use">MCP Server</a> · <a href="plugin/skydive-computer-use/skills/skydive-computer-use/SKILL.md">SKILL.md</a>
    </td>
  </tr>
</table>
</div>

**Option 1 · Native App Installers (macOS `.dmg`, Windows `.exe`, Linux `.run`)**

- **macOS 14+ (Apple Silicon &amp; Intel)**: Download [**`MiniSkydive-macOS-arm64.dmg`**](https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-macOS-arm64.dmg) (Apple Silicon) or [**`MiniSkydive-macOS-x86_64.dmg`**](https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-macOS-x86_64.dmg) (Intel), drag `MiniSkydive.app` into **Applications**, launch it, and configure your model in **Settings → API &amp; Model** (local `SenseVoice-Small int8` ASR runs out of the box).
- **Windows 10/11 (x64)**: Download [**`MiniSkydive-Windows-x64-Setup.exe`**](https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Windows-x64-Setup.exe) (or portable [`.zip`](https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Windows-x64.zip)), double-click to install &amp; launch, then click **`⚙`** on the Floating Bar to pick **HTTP VLM / OpenAI Realtime / Gemini Live**, enter your API Key, and toggle **Virtual AI Cursor** (see [Windows Guide](docs/windows.md)).
- **Linux (x86_64)**: Download [**`MiniSkydive-Linux-x86_64.run`**](https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Linux-x86_64.run) (or portable [`.tar.gz`](https://github.com/MiG-NJU/MiniSkydive/releases/latest/download/MiniSkydive-Linux-x86_64.tar.gz)) and run `chmod +x MiniSkydive-Linux-x86_64.run && ./MiniSkydive-Linux-x86_64.run` (see [Linux Guide](docs/linux.md)).

**Option 2 · Build &amp; Run from Source**

**Requirements:** macOS 14+ (Apple Silicon or Intel), Xcode Command Line Tools (`xcode-select --install`), Python 3.11+ (or `uv`), and any OpenAI-compatible **vision-capable** LLM API.

```bash
git clone https://github.com/MiG-NJU/MiniSkydive.git
cd MiniSkydive

# 1. Install dependencies & build the native macOS app
./install.sh

# 2. Configure your API Base URL, Model & Token (or enter them directly in the App UI)
cp .env.example .env.local

# 3. Launch MiniSkydive
./start_app.sh
```

> On first launch, grant `MiniSkydive` **Microphone**, **Accessibility**, and **Screen Recording** permissions in *System Settings → Privacy &amp; Security*. (For ad-hoc signed `.dmg` builds, drag `MiniSkydive.app` to **Applications** first; if macOS Gatekeeper blocks first launch, click **Open Anyway** in *System Settings → Privacy &amp; Security* or run `xattr -cr /Applications/MiniSkydive.app`.)

<br />

## Shortcuts &amp; Commands

| Shortcut | Action | Command | Purpose |
| :--- | :--- | :--- | :--- |
| `Esc` | Clear screen ink and exit Draw mode, or stop the current task | `./start_app.sh` | Launch agent &amp; menu bar app |
| `Esc × 2` | Pause 7×24 listening | `./start_app.sh doctor` | Check endpoints &amp; permissions |
| `⌃Space` | Mute / unmute mic | `./start_app.sh stop` | Stop app &amp; local runtime |
| `⌥Space` | Toggle control panel | `.venv/bin/pytest -v` | Run test suite |
| `⌥D` | Toggle drawing on screen | `./app/scripts/bundle.sh` | Rebuild the macOS app |

Click the paintbrush on the floating bar (or press `⌥D`) to draw on screen with a Metal pen or marker, change colors, clear ink, or optionally route replies to the bottom caption bar. Explicit `caption` overlays always display in the bottom bar (Liquid Glass on macOS 26, blurred backdrop on macOS 14–15), while standard voice/reply cards keep the default floating bar UX.

Try “Circle this button on screen” for a temporary overlay, or “Draw a circle in Freeform” to draw inside the app. Say “clear ink” to remove the overlay.

<br />

## Community

Scan a group QR code with WeChat to join the MiniSkydive Discussion Group: Group 3 (valid until December 30, 2026) or Group 2 (valid until December 28, 2026). If that doesn't work, add **MiniSkydive群助手** (group assistant) as a friend, and it will invite you in.

<p>
  <a href="assets/wechat-group-3.jpg"><img src="assets/wechat-group-3.jpg" height="280" alt="WeChat QR code for MiniSkydive Discussion Group 3" /></a>
  <a href="assets/wechat-group-2.png"><img src="assets/wechat-group-2.png" height="280" alt="WeChat QR code for MiniSkydive Discussion Group 2" /></a>
  <a href="assets/wechat-assistant.png"><img src="assets/wechat-assistant.png" height="280" alt="WeChat QR code for the MiniSkydive group assistant" /></a>
</p>

<br />

## Citation

If you find **MiniSkydive** or **Skydive-Arena** helpful in your research or applications, please consider citing our [Paper (arXiv:2612.35593)](https://arxiv.org/pdf/2612.35593):

```bibtex
@article{nie2026miniskydive,
  title   = {MiniSkydive: Exploring Open-Source Full-Duplex Agents for Real-Time Computer Use and Interaction},
  author  = {Nie, Chang and Liu, Xiaoyu and Ji, Yuhao and Dong, Shaoqi and Du, Yuxuan and Fu, Chaoyou},
  journal = {arXiv preprint arXiv:2612.35593},
  year    = {2026},
  url     = {https://arxiv.org/pdf/2612.35593}
}
```

## Acknowledgments

We gratefully acknowledge **SkyDive** for its pioneering work and inspiration in macOS computer-use interaction, native overlay design, and desktop agent architecture.

## Contributors

Thanks to everyone who has contributed to **MiniSkydive**! See [CONTRIBUTING.md](CONTRIBUTING.md) to get involved.

<a href="https://github.com/MiG-NJU/MiniSkydive/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=MiG-NJU/MiniSkydive" alt="MiniSkydive Contributors" />
</a>

## Star History

<a href="https://www.star-history.com/#MiG-NJU/MiniSkydive&Date">
 <picture>
   <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/svg?repos=MiG-NJU/MiniSkydive&type=Date&theme=dark" />
   <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/svg?repos=MiG-NJU/MiniSkydive&type=Date" />
   <img alt="Star History Chart" src="https://api.star-history.com/svg?repos=MiG-NJU/MiniSkydive&type=Date" width="100%" />
 </picture>
</a>

## License

This project is released under the [Apache-2.0 License](LICENSE).
