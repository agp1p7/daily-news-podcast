#!/usr/bin/env python3
"""
Daily International News Podcast generator & GitHub Pages RSS publisher.

Workflow:
  1. Synthesizes a single-host Traditional Chinese MP3 via `edge-tts`.
  2. Computes exact file size and MP3 duration (pure Python, no ffmpeg needed).
  3. Updates `docs/episodes/episodes.json` (deduplicated by date, rolling retention).
  4. Regenerates standards-compliant Podcast RSS 2.0 + iTunes XML (`docs/feed.xml`)
     and a clean web player page (`docs/index.html`) for GitHub Pages (`/docs`).
  5. Optionally commits & pushes `docs/` to GitHub (`--push`).
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import email.utils
import html
import json
import subprocess
import sys
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

ROOT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = ROOT_DIR / "podcast_config.json"
DOCS_DIR = ROOT_DIR / "docs"
EPISODES_DIR = DOCS_DIR / "episodes"
EPISODES_META_PATH = EPISODES_DIR / "episodes.json"
FEED_PATH = DOCS_DIR / "feed.xml"
INDEX_PATH = DOCS_DIR / "index.html"

TAIPEI_TZ = dt.timezone(dt.timedelta(hours=8))

# MPEG Layer III bitrate lookup tables (kbps)
BITRATE_MPEG1_L3 = [
    0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0
]
BITRATE_MPEG2_L3 = [
    0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0
]


def load_config() -> dict[str, Any]:
    if not CONFIG_PATH.is_file():
        raise SystemExit(f"ERROR: Config file not found at {CONFIG_PATH}")
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def save_config(cfg: dict[str, Any]) -> None:
    CONFIG_PATH.write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def estimate_mp3_duration_seconds(mp3_path: Path) -> int:
    """Estimate CBR MP3 duration in seconds by parsing the first valid MPEG frame header."""
    data = mp3_path.read_bytes()
    file_size = len(data)
    offset = 0

    # Skip ID3v2 header if present
    if len(data) >= 10 and data[:3] == b"ID3":
        size = (
            ((data[6] & 0x7F) << 21)
            | ((data[7] & 0x7F) << 14)
            | ((data[8] & 0x7F) << 7)
            | (data[9] & 0x7F)
        )
        offset = 10 + size

    bitrate_kbps = 48  # Default fallback for edge-tts (24kHz 48kbps)
    limit = min(len(data) - 4, offset + 4096)
    for i in range(offset, max(offset, limit)):
        b1, b2, b3 = data[i], data[i + 1], data[i + 2]
        if b1 == 0xFF and (b2 & 0xE0) == 0xE0:
            version_bits = (b2 >> 3) & 0x03
            layer_bits = (b2 >> 1) & 0x03
            bitrate_idx = (b3 >> 4) & 0x0F
            if layer_bits == 0x01 and 1 <= bitrate_idx <= 14:  # Layer III
                if version_bits == 0x03:  # MPEG 1
                    bitrate_kbps = BITRATE_MPEG1_L3[bitrate_idx]
                elif version_bits in (0x00, 0x02):  # MPEG 2 / 2.5
                    bitrate_kbps = BITRATE_MPEG2_L3[bitrate_idx]
                break

    audio_bytes = max(0, file_size - offset)
    if bitrate_kbps <= 0:
        return 0
    return max(1, int(round((audio_bytes * 8) / (bitrate_kbps * 1000))))


def format_duration(seconds: int) -> str:
    hrs, rem = divmod(max(0, seconds), 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


async def synthesize_edge_tts(
    text: str, output_path: Path, voice: str, rate: str, pitch: str = "+0Hz"
) -> None:
    try:
        import edge_tts  # type: ignore
    except ImportError as exc:
        raise SystemExit(
            "ERROR: `edge-tts` is not installed. Run `pip install edge-tts` first."
        ) from exc

    output_path.parent.mkdir(parents=True, exist_ok=True)
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            communicate = edge_tts.Communicate(
                text=text, voice=voice, rate=rate, pitch=pitch
            )
            await communicate.save(str(output_path))
            return
        except Exception as exc:
            last_exc = exc
            await asyncio.sleep(1.0 * (attempt + 1))
    assert last_exc is not None
    raise last_exc


def strip_id3v2(mp3_bytes: bytes) -> bytes:
    """Strip leading ID3v2 tag if present so CBR MP3 segments can be concatenated cleanly."""
    if len(mp3_bytes) >= 10 and mp3_bytes[:3] == b"ID3":
        size = (
            ((mp3_bytes[6] & 0x7F) << 21)
            | ((mp3_bytes[7] & 0x7F) << 14)
            | ((mp3_bytes[8] & 0x7F) << 7)
            | (mp3_bytes[9] & 0x7F)
        )
        return mp3_bytes[10 + size :]
    return mp3_bytes


def parse_dialogue_segments(script_text: str) -> list[tuple[str, str]]:
    """
    Parse lines prefixed with A:/B: (or 小雨:/阿哲:, HostA:/HostB:) into (speaker, text) turns.
    Falls back to single-speaker ('A') if no speaker prefixes are used.
    """
    import re

    pattern = re.compile(
        r"^(?:(A|小雨|女|HostA)|(B|曉臻|阿哲|雲哲|男|HostB))\s*[:：]\s*(.+)$",
        re.IGNORECASE,
    )
    turns: list[tuple[str, str]] = []
    has_prefix = False
    for raw_line in script_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = pattern.match(line)
        if m:
            has_prefix = True
            speaker = "A" if m.group(1) else "B"
            text = m.group(3).strip()
        else:
            speaker = turns[-1][0] if turns else "A"
            text = line
        if not text:
            continue
        if turns and turns[-1][0] == speaker:
            turns[-1] = (speaker, f"{turns[-1][1]} {text}")
        else:
            turns.append((speaker, text))
    if not has_prefix:
        return [("A", script_text.strip())]
    return turns


async def synthesize_dialogue_mp3(
    script_text: str,
    output_path: Path,
    voice_a: str,
    voice_b: str,
    rate: str,
) -> None:
    import tempfile

    turns = parse_dialogue_segments(script_text)
    if len(turns) == 1:
        v = voice_a if turns[0][0] == "A" else voice_b
        await synthesize_edge_tts(turns[0][1], output_path, voice=v, rate=rate)
        return

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
        tmp = Path(tmpdir)
        chunks: list[bytes] = []
        for i, (speaker, text) in enumerate(turns):
            seg_path = tmp / f"seg_{i:03d}.mp3"
            voice = voice_a if speaker == "A" else voice_b
            pitch = "+2Hz" if speaker == "A" else "-2Hz"
            await synthesize_edge_tts(text, seg_path, voice=voice, rate=rate, pitch=pitch)
            chunks.append(strip_id3v2(seg_path.read_bytes()))
            if i + 1 < len(turns):
                await asyncio.sleep(0.25)
        output_path.write_bytes(b"".join(chunks))


def load_env_value(key: str) -> str:
    import os

    val = os.environ.get(key, "").strip()
    if val:
        return val
    env_path = ROOT_DIR / ".env"
    if env_path.is_file():
        for raw in env_path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == key:
                return v.strip().strip('"').strip("'")
    return ""


def pcm_to_mp3(
    pcm_bytes: bytes, sample_rate: int = 24000, bit_rate: int = 64, speed: float = 1.0
) -> bytes:
    if abs(speed - 1.0) > 0.01:
        try:
            import imageio_ffmpeg  # type: ignore

            ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
            proc = subprocess.run(
                [
                    ffmpeg_exe,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "s16le",
                    "-ar",
                    str(sample_rate),
                    "-ac",
                    "1",
                    "-i",
                    "pipe:0",
                    "-filter:a",
                    f"atempo={speed:.2f}",
                    "-b:a",
                    f"{bit_rate}k",
                    "-f",
                    "mp3",
                    "pipe:1",
                ],
                input=pcm_bytes,
                capture_output=True,
                check=True,
            )
            if proc.stdout:
                return proc.stdout
        except Exception as exc:
            print(f"WARN: ffmpeg atempo failed ({exc}); falling back to 1.0x lameenc", file=sys.stderr)

    try:
        import lameenc  # type: ignore
    except ImportError as exc:
        raise SystemExit(
            "ERROR: `lameenc` is not installed. Run `pip install lameenc` first."
        ) from exc

    encoder = lameenc.Encoder()
    encoder.set_bit_rate(bit_rate)
    encoder.set_in_sample_rate(sample_rate)
    encoder.set_channels(1)
    encoder.set_quality(2)
    return bytes(encoder.encode(pcm_bytes) + encoder.flush())


def _chunk_dialogue_turns(
    turns: list[tuple[str, str]], max_chars: int = 1200
) -> list[list[tuple[str, str]]]:
    chunks: list[list[tuple[str, str]]] = []
    cur: list[tuple[str, str]] = []
    cur_len = 0
    for spk, txt in turns:
        if cur and cur_len + len(txt) > max_chars:
            chunks.append(cur)
            cur = []
            cur_len = 0
        cur.append((spk, txt))
        cur_len += len(txt)
    if cur:
        chunks.append(cur)
    return chunks


def _chunk_paragraphs(text: str, max_chars: int = 900) -> list[str]:
    paras = [p.strip() for p in text.splitlines() if p.strip()]
    chunks: list[str] = []
    cur: list[str] = []
    cur_len = 0
    for p in paras:
        if cur and cur_len + len(p) > max_chars:
            chunks.append("\n\n".join(cur))
            cur = []
            cur_len = 0
        cur.append(p)
        cur_len += len(p)
    if cur:
        chunks.append("\n\n".join(cur))
    return chunks


def synthesize_gemini_tts(
    script_text: str,
    output_path: Path,
    model: str = "gemini-2.5-flash-preview-tts",
    voice_a: str = "Kore",
    voice_b: str = "Puck",
    mode: str = "single",
    speed: float = 1.15,
) -> None:
    import base64
    import time
    import urllib.error
    import urllib.request

    api_key = load_env_value("GEMINI_API_KEY") or load_env_value("GOOGLE_API_KEY")
    if not api_key:
        raise SystemExit(
            "ERROR: GEMINI_API_KEY is not set. Add `GEMINI_API_KEY=...` to `.env`."
        )

    turns = parse_dialogue_segments(script_text)
    use_dialogue = mode == "dialogue" and len(turns) > 1
    endpoint = (
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        f"?key={api_key}"
    )

    if use_dialogue:
        requests_data: list[tuple[str, dict[str, Any]]] = []
        for chunk in _chunk_dialogue_turns(turns, max_chars=1200):
            dialogue_lines = "\n".join(
                f"{'小雨' if spk == 'A' else '阿哲'}: {txt}" for spk, txt in chunk
            )
            prompt = (
                "請以台灣繁體中文 Podcast 雙人主持人的自然聊天節奏，語速偏快、口氣生動有互動感地唸出以下對話：\n\n"
                + dialogue_lines
            )
            speech_cfg: dict[str, Any] = {
                "multiSpeakerVoiceConfig": {
                    "speakerVoiceConfigs": [
                        {"speaker": "小雨", "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice_a}}},
                        {"speaker": "阿哲", "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice_b}}},
                    ]
                }
            }
            requests_data.append((prompt, speech_cfg))
    else:
        clean_text = "\n\n".join(txt for _, txt in turns)
        requests_data = []
        for para_chunk in _chunk_paragraphs(clean_text, max_chars=3000):
            prompt = (
                "請以台灣專業國際新聞女主播的沉穩、清晰、節奏明快且自然的口吻播報以下新聞內容：\n\n"
                + para_chunk
            )
            speech_cfg = {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice_a}}}
            requests_data.append((prompt, speech_cfg))

    pcm_parts: list[bytes] = []
    for idx, (prompt, speech_cfg) in enumerate(requests_data):
        payload = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": speech_cfg,
            },
        }
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        last_err: Exception | None = None
        for attempt in range(3):
            req = urllib.request.Request(
                endpoint,
                data=data,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=180) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                parts = body["candidates"][0]["content"]["parts"]
                inline = next(
                    (p["inlineData"] for p in parts if "inlineData" in p), None
                )
                if not inline or not inline.get("data"):
                    raise RuntimeError(f"Missing audio data in Gemini response: {body}")
                pcm_parts.append(base64.b64decode(inline["data"]))
                last_err = None
                break
            except (urllib.error.HTTPError, urllib.error.URLError, KeyError, RuntimeError) as exc:
                last_err = exc
                time.sleep(2.0 * (attempt + 1))
        if last_err is not None:
            raise SystemExit(f"ERROR: Gemini TTS failed on chunk {idx + 1}: {last_err}")

    mp3_bytes = pcm_to_mp3(b"".join(pcm_parts), sample_rate=24000, bit_rate=64, speed=speed)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(mp3_bytes)


def synthesize_google_cloud_tts(
    script_text: str,
    output_path: Path,
    voice_name: str = "cmn-TW-Wavenet-A",
    speed: float = 1.15,
) -> None:
    try:
        from google.cloud import texttospeech  # type: ignore
    except ImportError as exc:
        raise SystemExit(
            "ERROR: `google-cloud-texttospeech` is not installed. Run `pip install google-cloud-texttospeech` first."
        ) from exc

    import os

    key_path = ROOT_DIR / "gcp-tts-key.json"
    if key_path.is_file():
        client = texttospeech.TextToSpeechClient.from_service_account_json(str(key_path))
    elif os.environ.get("GOOGLE_APPLICATION_CREDENTIALS"):
        client = texttospeech.TextToSpeechClient()
    else:
        raise SystemExit(
            f"ERROR: Google Cloud TTS key not found at {key_path}."
        )

    turns = parse_dialogue_segments(script_text)
    clean_text = "\n\n".join(txt for _, txt in turns)
    # Google Cloud TTS limit is 5000 bytes per request; ~900 CJK chars is ~2700 bytes.
    chunks = _chunk_paragraphs(clean_text, max_chars=900)

    lang_code = "-".join(voice_name.split("-")[:2]) if "-" in voice_name else "cmn-TW"
    voice_params = texttospeech.VoiceSelectionParams(
        language_code=lang_code,
        name=voice_name,
    )
    # Chirp3-HD voices do not always accept speaking_rate; fallback to 1.0 + ffmpeg if needed
    is_chirp = "Chirp" in voice_name
    audio_config = texttospeech.AudioConfig(
        audio_encoding=texttospeech.AudioEncoding.MP3 if not is_chirp else texttospeech.AudioEncoding.LINEAR16,
        speaking_rate=1.0 if is_chirp else speed,
        sample_rate_hertz=24000,
    )

    if is_chirp:
        pcm_parts: list[bytes] = []
        for chunk in chunks:
            resp = client.synthesize_speech(
                input=texttospeech.SynthesisInput(text=chunk),
                voice=voice_params,
                audio_config=audio_config,
            )
            # Strip 44-byte WAV header if present
            raw = resp.audio_content
            pcm_parts.append(raw[44:] if raw[:4] == b"RIFF" else raw)
        mp3_bytes = pcm_to_mp3(b"".join(pcm_parts), sample_rate=24000, bit_rate=64, speed=speed)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(mp3_bytes)
    else:
        mp3_parts: list[bytes] = []
        for idx, chunk in enumerate(chunks):
            resp = client.synthesize_speech(
                input=texttospeech.SynthesisInput(text=chunk),
                voice=voice_params,
                audio_config=audio_config,
            )
            data = resp.audio_content
            mp3_parts.append(data if idx == 0 else strip_id3v2(data))
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(b"".join(mp3_parts))


def load_episodes() -> list[dict[str, Any]]:
    if not EPISODES_META_PATH.is_file():
        return []
    return json.loads(EPISODES_META_PATH.read_text(encoding="utf-8"))


def save_episodes(episodes: list[dict[str, Any]]) -> None:
    EPISODES_DIR.mkdir(parents=True, exist_ok=True)
    EPISODES_META_PATH.write_text(
        json.dumps(episodes, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def build_rss_xml(cfg: dict[str, Any], episodes: list[dict[str, Any]]) -> str:
    base_url = cfg["base_url"].rstrip("/")
    feed_url = f"{base_url}/feed.xml"
    cover_file = None
    for candidate in ("cover.jpg", "cover.png"):
        if (DOCS_DIR / candidate).is_file():
            cover_file = f"{base_url}/{candidate}"
            break

    now_rfc2822 = email.utils.format_datetime(dt.datetime.now(TAIPEI_TZ))

    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0"',
        '     xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"',
        '     xmlns:atom="http://www.w3.org/2005/Atom">',
        "  <channel>",
        f"    <title>{xml_escape(cfg['podcast_title'])}</title>",
        f"    <link>{xml_escape(base_url)}/</link>",
        f"    <language>{xml_escape(cfg.get('language', 'zh-TW'))}</language>",
        f"    <description>{xml_escape(cfg['podcast_description'])}</description>",
        f"    <lastBuildDate>{now_rfc2822}</lastBuildDate>",
        f'    <atom:link href="{xml_escape(feed_url)}" rel="self" type="application/rss+xml" />',
        f"    <itunes:author>{xml_escape(cfg.get('author', cfg['podcast_title']))}</itunes:author>",
        f"    <itunes:subtitle>{xml_escape(cfg.get('podcast_subtitle', ''))}</itunes:subtitle>",
        f"    <itunes:summary>{xml_escape(cfg['podcast_description'])}</itunes:summary>",
        "    <itunes:explicit>false</itunes:explicit>",
        "    <itunes:type>episodic</itunes:type>",
    ]

    category = cfg.get("category", "News")
    subcategory = cfg.get("subcategory", "Daily News")
    if subcategory:
        lines.append(f'    <itunes:category text="{xml_escape(category)}">')
        lines.append(f'      <itunes:category text="{xml_escape(subcategory)}" />')
        lines.append("    </itunes:category>")
    else:
        lines.append(f'    <itunes:category text="{xml_escape(category)}" />')

    if cover_file:
        lines.append(f'    <itunes:image href="{xml_escape(cover_file)}" />')
        lines.append("    <image>")
        lines.append(f"      <url>{xml_escape(cover_file)}</url>")
        lines.append(f"      <title>{xml_escape(cfg['podcast_title'])}</title>")
        lines.append(f"      <link>{xml_escape(base_url)}/</link>")
        lines.append("    </image>")

    for ep in episodes:
        ver = f"?v={ep['v']}" if ep.get("v") else ""
        audio_url = f"{base_url}/episodes/{ep['filename']}{ver}"
        pub_dt = dt.datetime.fromisoformat(ep["published_at"])
        pub_rfc2822 = email.utils.format_datetime(pub_dt)
        guid = f"daily-news-briefing-{ep['date']}"
        lines.extend(
            [
                "    <item>",
                f"      <title>{xml_escape(ep['title'])}</title>",
                f"      <description>{xml_escape(ep['summary'])}</description>",
                f"      <itunes:summary>{xml_escape(ep['summary'])}</itunes:summary>",
                f'      <guid isPermaLink="false">{xml_escape(guid)}</guid>',
                f"      <pubDate>{pub_rfc2822}</pubDate>",
                f'      <enclosure url="{xml_escape(audio_url)}" length="{ep["bytes"]}" type="audio/mpeg" />',
                f"      <itunes:duration>{xml_escape(ep['duration'])}</itunes:duration>",
                "      <itunes:explicit>false</itunes:explicit>",
                "    </item>",
            ]
        )

    lines.extend(["  </channel>", "</rss>", ""])
    return "\n".join(lines)


def build_index_html(cfg: dict[str, Any], episodes: list[dict[str, Any]]) -> str:
    base_url = cfg["base_url"].rstrip("/")
    feed_url = f"{base_url}/feed.xml"
    cards = []
    for ep in episodes:
        ver = f"?v={ep['v']}" if ep.get("v") else ""
        cards.append(
            f"""
      <article class="card">
        <div class="meta">{html.escape(ep['date'])} · 時長 {html.escape(ep['duration'])}</div>
        <h2>{html.escape(ep['title'])}</h2>
        <p>{html.escape(ep['summary'])}</p>
        <audio controls preload="none" src="./episodes/{html.escape(ep['filename'])}{ver}"></audio>
      </article>"""
        )
    cards_html = "\n".join(cards) if cards else '<p class="empty">尚無已發布集數。</p>'

    return f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{html.escape(cfg['podcast_title'])}</title>
  <link rel="alternate" type="application/rss+xml" title="{html.escape(cfg['podcast_title'])}" href="./feed.xml" />
  <style>
    :root {{ color-scheme: light dark; }}
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Noto Sans TC", sans-serif; max-width: 760px; margin: 0 auto; padding: 32px 20px 64px; line-height: 1.65; }}
    header {{ margin-bottom: 28px; padding-bottom: 20px; border-bottom: 1px solid #8884; }}
    h1 {{ margin: 0 0 8px; font-size: 1.8rem; }}
    .desc {{ color: #666; margin: 0 0 16px; }}
    .rss-box {{ display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }}
    .rss-box code {{ background: #8882; padding: 6px 10px; border-radius: 6px; font-size: 0.9rem; word-break: break-all; }}
    .btn {{ background: #2563eb; color: #fff; border: none; border-radius: 6px; padding: 7px 14px; cursor: pointer; text-decoration: none; font-size: 0.9rem; }}
    .card {{ border: 1px solid #8883; border-radius: 12px; padding: 18px 20px; margin-bottom: 16px; }}
    .meta {{ font-size: 0.85rem; color: #777; margin-bottom: 4px; }}
    .card h2 {{ margin: 0 0 8px; font-size: 1.15rem; }}
    .card p {{ margin: 0 0 12px; font-size: 0.95rem; }}
    audio {{ width: 100%; }}
  </style>
</head>
<body>
  <header>
    <h1>🎙️ {html.escape(cfg['podcast_title'])}</h1>
    <p class="desc">{html.escape(cfg['podcast_description'])}</p>
    <div class="rss-box">
      <a class="btn" href="./feed.xml">RSS Feed</a>
      <code id="rss-url">{html.escape(feed_url)}</code>
      <button class="btn" onclick="navigator.clipboard.writeText(document.getElementById('rss-url').textContent)">複製 RSS 網址</button>
    </div>
  </header>
  <main>
{cards_html}
  </main>
</body>
</html>
"""


def write_feed_and_index(cfg: dict[str, Any], episodes: list[dict[str, Any]]) -> None:
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    FEED_PATH.write_text(build_rss_xml(cfg, episodes), encoding="utf-8")
    INDEX_PATH.write_text(build_index_html(cfg, episodes), encoding="utf-8")


def git_push_docs(date_str: str) -> None:
    subprocess.run(["git", "add", "docs"], cwd=ROOT_DIR, check=True)
    diff = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=ROOT_DIR)
    if diff.returncode == 0:
        return
    subprocess.run(
        ["git", "commit", "-m", f"Podcast: {date_str}"], cwd=ROOT_DIR, check=True
    )
    subprocess.run(["git", "push"], cwd=ROOT_DIR, check=True)


def cmd_publish(args: argparse.Namespace) -> None:
    cfg = load_config()
    script_path = Path(args.script)
    if not script_path.is_file():
        raise SystemExit(f"ERROR: Script file not found: {script_path}")

    script_text = script_path.read_text(encoding="utf-8").strip()
    if not script_text:
        raise SystemExit("ERROR: Script file is empty.")

    engine = args.engine or cfg.get("engine", "edge")
    voice = args.voice or cfg.get("voice", "zh-TW-HsiaoYuNeural")
    voice_b = args.voice_b or cfg.get("voice_b", "zh-TW-HsiaoChenNeural")
    rate = args.rate or cfg.get("rate", "+18%")
    filename = f"{args.date}.mp3"
    mp3_path = EPISODES_DIR / filename

    if engine == "google_tts":
        synthesize_google_cloud_tts(
            script_text,
            mp3_path,
            voice_name=cfg.get("google_tts_voice", "cmn-TW-Wavenet-A"),
            speed=float(cfg.get("google_tts_speed", 1.15)),
        )
    elif engine == "gemini":
        synthesize_gemini_tts(
            script_text,
            mp3_path,
            model=cfg.get("gemini_model", "gemini-2.5-flash-preview-tts"),
            voice_a=cfg.get("gemini_voice_a", "Kore"),
            voice_b=cfg.get("gemini_voice_b", "Puck"),
            mode=cfg.get("gemini_mode", "single"),
            speed=float(cfg.get("gemini_speed", 1.15)),
        )
    else:
        asyncio.run(
            synthesize_dialogue_mp3(
                script_text, mp3_path, voice_a=voice, voice_b=voice_b, rate=rate
            )
        )

    size_bytes = mp3_path.stat().st_size
    duration_sec = estimate_mp3_duration_seconds(mp3_path)
    duration_str = format_duration(duration_sec)
    published_at = dt.datetime.now(TAIPEI_TZ).replace(microsecond=0).isoformat()

    title = args.title or f"{args.date}｜每日國際政經新聞"
    summary = args.summary or f"{args.date} 國際政治、外交、金融與總體經濟重大新聞播報。"

    episodes = [e for e in load_episodes() if e.get("date") != args.date]
    episodes.insert(
        0,
        {
            "date": args.date,
            "title": title,
            "summary": summary,
            "filename": filename,
            "bytes": size_bytes,
            "duration_seconds": duration_sec,
            "duration": duration_str,
            "voice": voice,
            "v": int(dt.datetime.now(TAIPEI_TZ).timestamp()),
            "published_at": published_at,
        },
    )
    episodes.sort(key=lambda e: e["date"], reverse=True)

    max_ep = int(cfg.get("max_episodes", 60))
    if len(episodes) > max_ep:
        removed = episodes[max_ep:]
        episodes = episodes[:max_ep]
        for old in removed:
            old_mp3 = EPISODES_DIR / old["filename"]
            if old_mp3.is_file():
                old_mp3.unlink()

    save_episodes(episodes)
    write_feed_and_index(cfg, episodes)

    pushed = False
    if args.push:
        git_push_docs(args.date)
        pushed = True

    base_url = cfg["base_url"].rstrip("/")
    print(
        json.dumps(
            {
                "status": "published",
                "date": args.date,
                "mp3_path": str(mp3_path),
                "bytes": size_bytes,
                "duration": duration_str,
                "feed_path": str(FEED_PATH),
                "rss_url": f"{base_url}/feed.xml",
                "audio_url": f"{base_url}/episodes/{filename}",
                "pushed": pushed,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def cmd_rebuild_feed(_args: argparse.Namespace) -> None:
    cfg = load_config()
    episodes = load_episodes()
    write_feed_and_index(cfg, episodes)
    print(
        json.dumps(
            {
                "status": "rebuilt",
                "episode_count": len(episodes),
                "feed_path": str(FEED_PATH),
                "rss_url": f"{cfg['base_url'].rstrip('/')}/feed.xml",
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def cmd_init_config(args: argparse.Namespace) -> None:
    cfg = load_config()
    if args.base_url:
        cfg["base_url"] = args.base_url.rstrip("/")
    if args.voice:
        cfg["voice"] = args.voice
    if args.title:
        cfg["podcast_title"] = args.title
    save_config(cfg)
    episodes = load_episodes()
    write_feed_and_index(cfg, episodes)
    print(
        json.dumps(
            {
                "status": "configured",
                "base_url": cfg["base_url"],
                "rss_url": f"{cfg['base_url']}/feed.xml",
                "voice": cfg["voice"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Daily News Podcast TTS & GitHub Pages RSS publisher"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_pub = sub.add_parser("publish", help="Generate MP3 and update RSS feed")
    p_pub.add_argument("--date", required=True, help="Episode date (YYYY-MM-DD)")
    p_pub.add_argument("--script", required=True, help="Path to UTF-8 spoken script text file")
    p_pub.add_argument("--title", help="Episode title")
    p_pub.add_argument("--summary", help="Episode summary/show notes")
    p_pub.add_argument("--engine", choices=["edge", "gemini", "google_tts"], help="TTS engine (edge, gemini, or google_tts)")
    p_pub.add_argument("--voice", help="Host A edge-tts voice (e.g. zh-TW-HsiaoYuNeural)")
    p_pub.add_argument("--voice-b", help="Host B edge-tts voice (e.g. zh-TW-YunJheNeural)")
    p_pub.add_argument("--rate", help="Speech rate (e.g. +15%%, +20%%)")
    p_pub.add_argument("--push", action="store_true", help="Commit & push docs/ to GitHub")
    p_pub.set_defaults(func=cmd_publish)

    p_reb = sub.add_parser("rebuild-feed", help="Regenerate docs/feed.xml and docs/index.html")
    p_reb.set_defaults(func=cmd_rebuild_feed)

    p_cfg = sub.add_parser("init-config", help="Update podcast_config.json and rebuild RSS")
    p_cfg.add_argument("--base-url", help="GitHub Pages URL (e.g. https://USER.github.io/daily-news-podcast)")
    p_cfg.add_argument("--voice", help="Default edge-tts voice")
    p_cfg.add_argument("--title", help="Podcast channel title")
    p_cfg.set_defaults(func=cmd_init_config)

    return parser


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
