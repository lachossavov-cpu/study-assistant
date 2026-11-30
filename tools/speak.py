#!/usr/bin/env python3
"""Text -> speech (MP3) using edge-tts neural voices.

Usage:
  python tools/speak.py --in reports/2026-09-07.md
  python tools/speak.py --text "Здравей" --voice bg-BG-BorislavNeural --play
  echo "text" | python tools/speak.py --out reports/x.mp3
"""
import argparse
import asyncio
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

import edge_tts

sys.path.insert(0, str(Path(__file__).resolve().parent))
from paths import HOME as ROOT  # noqa: E402 - one user's data, not the program folder
CONFIG = ROOT / "config.json"
CHUNK = 2800


def cfg():
    if CONFIG.exists():
        return json.loads(CONFIG.read_text(encoding="utf-8"))
    return {}


def strip_markdown(text: str) -> str:
    """Turn a markdown report into something that sounds right when spoken."""
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"~~~.*?~~~", " ", text, flags=re.S)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"https?://\S+", " ", text)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"^\s{0,3}#{1,6}\s*", "", text, flags=re.M)
    text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)
    text = re.sub(r"(?<!\w)\*([^*\n]+)\*(?!\w)", r"\1", text)
    text = re.sub(r"^\s*[-*+]\s+", "", text, flags=re.M)
    text = re.sub(r"^\s*\d+[.)]\s+", "", text, flags=re.M)
    text = re.sub(r"^\s*\|.*$", " ", text, flags=re.M)
    text = re.sub(r"^\s*[-=_]{3,}\s*$", " ", text, flags=re.M)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def chunks(text: str, size: int = CHUNK):
    """Split on paragraph, then sentence, then word boundaries.

    Every character comes out the other side. The previous version truncated any
    sentence longer than `size` with `sent[:size]`, silently dropping the rest —
    whole passages were simply never spoken.
    """
    parts, buf = [], ""

    def flush():
        nonlocal buf
        if buf.strip():
            parts.append(buf.strip())
        buf = ""

    def add(piece, sep):
        nonlocal buf
        if not buf:
            buf = piece
        elif len(buf) + len(sep) + len(piece) <= size:
            buf += sep + piece
        else:
            flush()
            buf = piece

    for para in re.split(r"\n\s*\n", text):
        para = para.strip()
        if not para:
            continue
        if len(para) <= size:
            add(para, "\n\n")
            continue
        for sent in re.split(r"(?<=[.!?…])\s+", para):
            if len(sent) <= size:
                add(sent, " ")
                continue
            # one sentence longer than the limit — break on spaces, never mid-word
            for word in sent.split(" "):
                while len(word) > size:  # a single absurd token; nothing else to do
                    flush()
                    parts.append(word[:size])
                    word = word[size:]
                add(word, " ")
    flush()
    return parts or [text[:size]]


PIECE = 300          # characters per piece synthesised on its own
PARALLEL = 3         # pieces synthesised at the same time
# Measured 30 Nov 2026: the service refused the same sentence for about a minute, then
# took it. Three quick retries (0.8 s, 1.6 s) gave up inside that window.
RETRIES = 5

# a piece with nothing to say ("." or "—") makes the voice service answer "no audio"
_SPEAKABLE = re.compile(r"\w")


# A refusal takes about 3 s to arrive, and the refusals come in spells. So after one,
# answers for the next quarter of an hour start on the fallback voice straight away.
FALLBACK_FOR_S = 15 * 60
# a 300-character piece takes about 1.5 s; one that is not done in this long is not coming
PIECE_TIMEOUT_S = 6
_REFUSED_AT = {}                    # voice -> time.monotonic() of its last refusal


def _usable(voice: str) -> str:
    import time                                          # noqa: PLC0415
    at = _REFUSED_AT.get(voice)
    return fallback_voice(voice) if at and time.monotonic() - at < FALLBACK_FOR_S else voice


def fallback_voice(voice: str) -> str:
    """en-US-AndrewMultilingualNeural → en-US-AndrewNeural; any other voice stays."""
    return voice.replace("MultilingualNeural", "Neural") if "MultilingualNeural" in voice else voice


async def _piece(part, voice, rate, volume, pitch, sem, state=None):
    """One piece, whole. Retried when the service answers with no audio, which it does
    now and then under load; a real refusal (403) is raised at once.

    The multilingual voices are the ones that refuse: measured 30 Nov 2026,
    AndrewMultilingual refused 11 of 16, plain Andrew 8 of 8 fine. Waiting it out cost
    1+2+4 s per piece — 172 s for a long answer. So one refusal switches this whole answer
    (`state`, shared by its pieces) to the same speaker without "Multilingual": a Dutch
    name read a little worse beats a voice that stops.
    """
    state = state if state is not None else {}
    async with sem:
        for attempt in range(RETRIES):
            buf = bytearray()
            v = state.get("voice") or voice
            async def one():
                comm = edge_tts.Communicate(part, v, rate=rate, volume=volume, pitch=pitch)
                async for msg in comm.stream():
                    if msg["type"] == "audio":
                        buf.extend(msg["data"])
            try:
                # a refusal does not always come back as one: some just hang
                await asyncio.wait_for(one(), PIECE_TIMEOUT_S)
                return bytes(buf)
            except (edge_tts.exceptions.NoAudioReceived, asyncio.TimeoutError):
                if attempt == RETRIES - 1:
                    raise
                if v != fallback_voice(voice):
                    import time                          # noqa: PLC0415
                    _REFUSED_AT[voice] = time.monotonic()
                    state["voice"] = fallback_voice(voice)   # straight away, no wait
                    if attempt == 0:
                        continue
                elif fallback_voice(voice) != voice:
                    # The plain voice refuses in spells too (seen: three in a row, then
                    # fine). Go back and forth between the two rather than wait on one.
                    state["voice"] = voice
                await asyncio.sleep(2 ** attempt)          # 2, 4, 8 s after the first
    return b""


async def stream_synth(text, voice: str, rate: str, volume: str = "+0%", pitch: str = "+0Hz"):
    """Yield MP3 bytes, in order, fast enough that playback never runs dry.

    The voice service no longer keeps up with speech. Measured on a real 1150-character
    brief: 92 s of audio took 179 s to arrive (0.53x real time) with gaps of up to 14 s,
    so the player kept catching up with it and the voice stuttered and broke off.

    So the text is cut into short pieces at sentence boundaries, and a few are
    synthesised at once, ahead of where the listener is. Measured on the same brief:
    first sound after 1.9 s instead of 5.2 s, and no silence at all while it plays.
    Each piece is a complete set of MP3 frames, so they play back to back as one stream.

    Pieces are yielded strictly in order; a listener who stops cancels the rest.
    """
    sem = asyncio.Semaphore(PARALLEL)
    parts = [p for p in chunks(text, PIECE) if _SPEAKABLE.search(p)]
    state = {"voice": _usable(voice)}            # the voice this answer actually uses
    tasks = [asyncio.create_task(_piece(p, voice, rate, volume, pitch, sem, state)) for p in parts]
    try:
        for t in tasks:
            data = await t
            if data:
                yield data
    finally:
        for t in tasks:
            t.cancel()


async def synth(text, out: Path, voice: str, rate: str, volume: str, pitch: str):
    out.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    with out.open("wb") as fh:
        async for data in stream_synth(text, voice, rate, volume, pitch):
            fh.write(data)
            written += len(data)
    if written == 0:
        raise RuntimeError("no audio produced")
    return written


def voice_for(c, lang=None):
    """Voice for a language, from config.languages — `report.voice` no longer exists."""
    rep = c.get("report", {})
    langs = c.get("languages", {})
    lang = lang or rep.get("language", "en")
    entry = langs.get(lang) or langs.get("en") or {}
    return entry.get("voice", "en-US-AndrewMultilingualNeural")


def main():
    c = cfg()
    rep = c.get("report", {})
    p = argparse.ArgumentParser(description="Speak a report with a neural voice.")
    src = p.add_mutually_exclusive_group()
    src.add_argument("--in", dest="infile", help="input .md/.txt file")
    src.add_argument("--text", help="literal text to speak")
    p.add_argument("--out", help="output .mp3 (default: reports/<stem>.mp3)")
    p.add_argument("--lang", help="language code from config.json (default: report.language)")
    p.add_argument("--voice", default=None, help="override the language's voice")
    p.add_argument("--rate", default=rep.get("rate", "+0%"))
    p.add_argument("--volume", default="+0%")
    p.add_argument("--pitch", default="+0Hz")
    p.add_argument("--raw", action="store_true", help="do not strip markdown")
    p.add_argument("--play", action="store_true", help="open in the default player")
    a = p.parse_args()
    a.voice = a.voice or voice_for(c, a.lang)

    if a.text:
        text, stem = a.text, datetime.now().strftime("speak-%Y%m%d-%H%M%S")
    elif a.infile:
        src_path = Path(a.infile)
        if not src_path.is_absolute():
            src_path = ROOT / src_path
        text, stem = src_path.read_text(encoding="utf-8"), src_path.stem
    else:
        text, stem = sys.stdin.read(), datetime.now().strftime("speak-%Y%m%d-%H%M%S")

    if not a.raw:
        text = strip_markdown(text)
    if not text.strip():
        sys.exit("nothing to speak")

    out = Path(a.out) if a.out else ROOT / "reports" / f"{stem}.mp3"
    if not out.is_absolute():
        out = ROOT / out

    print(f"voice={a.voice} rate={a.rate} chars={len(text)}", file=sys.stderr)
    size = asyncio.run(synth(text, out, a.voice, a.rate, a.volume, a.pitch))
    print(f"{out}")
    print(f"  {size/1024:.0f} KB", file=sys.stderr)
    if a.play:
        os.startfile(str(out))


if __name__ == "__main__":
    main()
