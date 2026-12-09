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
FIRST_PIECE = 110    # the first piece is short, so the voice starts quickly
SECOND_PIECE = 180   # and the second is ready before the first has been heard
ROUNDS = 4           # tries per piece before it is given up (each try may race two voices)

# a piece with nothing to say ("." or "—") makes the voice service answer "no audio"
_SPEAKABLE = re.compile(r"\w")

# How long to wait for SOUND, not for a whole piece. Measured 7 Dec 2026: a 300-character
# piece normally takes 1.1 s, but the first one on a cold connection gave its first
# audio after 6.1 s and finished after 16 s — and was fine. 0.1.8–0.2.0 cut every piece
# that was not COMPLETE after 6 s, so a cold start or a slower network failed every try,
# the error escaped and the stream broke off mid-sentence: 3 runs in 6 stopped half way.
FIRST_AUDIO_S = 12   # the service has said nothing at all by now: it is not coming
GAP_S = 10           # it went quiet in the middle of a piece
HEDGE_S = 4          # the piece the listener is waiting for is this late: race a second try

# It is the VOICE that is overloaded, not the service. Measured 9 Dec 2026, one sentence:
# both Andrews refused half the time or took 8-18 s, while Brian, Guy, Christopher, Eric,
# Roger, Steffan, Ryan, Thomas and Borislav answered 45 of 45 in 1-2.5 s. Until then the
# spare for Andrew was the other Andrew — the same queue. So the spare is another speaker,
# and after a refusal answers start on it for a quarter of an hour.
SPARE = ("en-US-BrianNeural", "en-US-ChristopherNeural")
FALLBACK_FOR_S = 15 * 60
_REFUSED_AT = {}                    # voice -> time.monotonic() of its last refusal


class _Quiet(Exception):
    """The service went silent: no first audio, or a long gap inside a piece."""


def _usable(voice: str) -> str:
    import time                                          # noqa: PLC0415
    at = _REFUSED_AT.get(voice)
    return fallback_voice(voice) if at and time.monotonic() - at < FALLBACK_FOR_S else voice


def fallback_voice(voice: str) -> str:
    """The voice to use when this one will not answer. English only: there is no second
    male Bulgarian voice, and that one has not been seen to refuse."""
    if not voice.startswith("en-"):
        return voice
    return SPARE[1] if voice == SPARE[0] else SPARE[0]


def _fatal(exc) -> bool:
    """A refusal that waiting will not fix: Microsoft answering 403 means edge-tts needs
    updating. Everything else (no audio, silence, a dropped connection) is worth a retry."""
    return "403" in str(exc) and "Handshake" in type(exc).__name__


async def _attempt(part, voice, rate, volume, pitch) -> bytes:
    """One try at one piece, judged by progress: there must be sound within
    FIRST_AUDIO_S and never a silence longer than GAP_S."""
    comm = edge_tts.Communicate(part, voice, rate=rate, volume=volume, pitch=pitch)
    agen = comm.stream()
    buf, limit = bytearray(), FIRST_AUDIO_S
    try:
        while True:
            try:
                msg = await asyncio.wait_for(agen.__anext__(), limit)
            except StopAsyncIteration:
                break
            except asyncio.TimeoutError:
                raise _Quiet(f"no sound for {limit} s") from None
            if msg["type"] == "audio":
                buf.extend(msg["data"])
                limit = GAP_S
    finally:
        try:
            await agen.aclose()
        except Exception:                                        # noqa: BLE001
            pass
    if not buf:
        raise edge_tts.exceptions.NoAudioReceived("no audio received")
    return bytes(buf)


async def _race(part, voices, rate, volume, pitch, critical=lambda: True):
    """Try the first voice. If it is refused, or it is still not done HEDGE_S seconds
    after the listener came to need it (`critical()`), start the second voice too and
    take whichever finishes first. Returns (bytes, voice) or raises the last error."""
    import time                                          # noqa: PLC0415
    first = asyncio.create_task(_attempt(part, voices[0], rate, volume, pitch))
    running = {first: voices[0]}
    errors = []
    try:
        if len(voices) > 1:
            needed_since = None
            while True:
                done, _ = await asyncio.wait({first}, timeout=0.25)
                if done and first.exception() is None:
                    break                                # made it alone
                now = time.monotonic()
                if critical():
                    needed_since = needed_since or now
                if done or (needed_since and now - needed_since >= HEDGE_S):
                    second = asyncio.create_task(_attempt(part, voices[1], rate, volume, pitch))
                    running[second] = voices[1]
                    break
        while running:
            done, _ = await asyncio.wait(set(running), return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                v = running.pop(t)
                if t.exception() is None:
                    return t.result(), v
                errors.append((v, t.exception()))
                if _fatal(t.exception()):
                    raise t.exception()
        v, e = errors[-1]
        raise e
    finally:
        for t in running:
            t.cancel()


async def _piece(part, voice, rate, volume, pitch, sem, state=None, index=0):
    """One piece, whole, or b"" if every try failed — never an exception for a passing
    fault: one lost sentence is better than a voice that stops for good. A 403 (edge-tts
    needs updating) is raised, because no retry fixes it."""
    import time                                          # noqa: PLC0415
    state = state if state is not None else {}
    async with sem:
        for rnd in range(ROUNDS):
            v = state.get("voice") or voice
            other = voice if v != voice else fallback_voice(voice)
            voices = [v] + ([other] if other != v else [])
            # Only the piece the listener is waiting for gets a second, racing try — and
            # only once they are waiting for it: the rest are ahead of time anyway, and
            # more connections at once make refusals likelier.
            try:
                data, used = await _race(part, voices, rate, volume, pitch,
                                         lambda: state.get("next", 0) >= index)
                if used != voice:
                    _REFUSED_AT[voice] = time.monotonic()
                    state["voice"] = used
                return data
            except Exception as e:                               # noqa: BLE001
                if _fatal(e):
                    raise
                state["last_error"] = e
                if v == voice and other != v:
                    _REFUSED_AT[voice] = time.monotonic()
                    state["voice"] = other
                if rnd < ROUNDS - 1:
                    await asyncio.sleep(1 + 2 * rnd)             # 1, 3, 5 s
    state["skipped"] = state.get("skipped", 0) + 1
    return b""


async def stream_synth(text, voice: str, rate: str, volume: str = "+0%", pitch: str = "+0Hz",
                       stats=None):
    """Yield MP3 bytes, in order, fast enough that playback never runs dry.

    The text is cut into short pieces at sentence boundaries, and a few are synthesised
    at once, ahead of where the listener is. Each piece is a complete set of MP3 frames,
    so they play back to back as one stream. Pieces are yielded strictly in order; a
    listener who stops cancels the rest.

    A piece that cannot be made is skipped, not fatal — `stats["skipped"]` says how many,
    so the caller does not cache an answer with a hole in it. Only when nothing at all
    could be made is the last error raised, so the dashboard can say why.
    """
    stats = stats if stats is not None else {}
    sem = asyncio.Semaphore(PARALLEL)
    parts = [p for p in chunks(text, PIECE) if _SPEAKABLE.search(p)]
    # A piece is sent when it is whole, so the first one decides how long the silence is
    # after pressing a button: measured 7 Dec 2026, a 230-character first piece arrived
    # after 5.0 s. A short first piece — about one sentence — starts the voice sooner,
    # and the longer ones behind it are made while it plays.
    for at, size in enumerate((FIRST_PIECE, SECOND_PIECE)):
        if at < len(parts) and len(parts[at]) > size:
            head = chunks(parts[at], size)
            if len(head) > 1:
                parts[at:at + 1] = [head[0], " ".join(head[1:])]
    state = {"voice": _usable(voice), "next": 0}
    tasks = [asyncio.create_task(_piece(p, voice, rate, volume, pitch, sem, state, i))
             for i, p in enumerate(parts)]
    made = 0
    try:
        for i, t in enumerate(tasks):
            state["next"] = i
            data = await t
            if data:
                made += 1
                yield data
        stats["skipped"] = state.get("skipped", 0)
        stats["voice"] = state.get("voice")
        if parts and not made:
            raise state.get("last_error") or edge_tts.exceptions.NoAudioReceived("no audio received")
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
