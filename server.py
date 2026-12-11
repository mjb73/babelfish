#!/usr/bin/env python3
"""Babelfish — speech in one language, text and speech out in another.

Pipeline: audio ──faster-whisper──> transcript ──Ollama──> translation ──edge-tts──> audio

All plumbing (routing, multipart, job pool, SSE, static serving, settings) comes
from applib; what lives here is the pipeline and its routes.

    ./venv/bin/python server.py
"""
from __future__ import annotations

import asyncio
import gc
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

# Hermes/linuxbrew export an LD_LIBRARY_PATH that makes system ffmpeg load the
# brew libcurl and die with "undefined symbol: ngtcp2_conn_get_tls_early_data_rejected2".
# Child processes inherit this env, so drop it before anything shells out.
os.environ.pop("LD_LIBRARY_PATH", None)

from applib.audio import convert
from applib.jobs import JobRunner
from applib.llm import ollama_chat
from applib.proc import find_free_port, kill_port
from applib.server import Handler, Upload, serve
from applib.store import JsonStore, load_json, save_json
from applib.system import ollama_models
from applib.text import safe_filename
from applib.web import serve_shared, serve_static, stream_sse

APP_NAME = "Babelfish"
APP_DIR = Path(__file__).resolve().parent
AUDIO_DIR = APP_DIR / "audio"
DATA_DIR = APP_DIR / "data"
AUDIO_DIR.mkdir(exist_ok=True)
DATA_DIR.mkdir(exist_ok=True)

PORT = int(os.environ.get("PORT") or find_free_port(7914))
SETTINGS = JsonStore(APP_DIR / "settings.json",
                     default={"model": "deepseek-v4.1-flash:cloud",
                              "source": "auto", "target": "es",
                              "voice": "", "tts": True,
                              "mic": "", "speaker": "",
                              "voices": {}})
HISTORY = JsonStore(DATA_DIR / "history.json", default={"entries": []})
VOICES_FILE = DATA_DIR / "voices.json"

RUNNER = JobRunner(max_workers=1, keep=40, name="babelfish")
# Live sessions are long-lived; they must never queue behind a file job.
LIVE_RUNNER = JobRunner(max_workers=4, keep=8, name="babelfish-live")

WHISPER_MODEL = "large-v3-turbo"
WHISPER_DIR = APP_DIR / "models" / "large-v3-turbo"
IDLE_UNLOAD_S = 600          # hand the GPU back after ten quiet minutes
MAX_UPLOAD = 300 * 1024 * 1024
MAX_TEXT = 20000

# ── languages ────────────────────────────────────────────────────────────────
# Whisper's 99 language codes.  Also the UI's source/target vocabulary; whether a
# language can be *spoken* depends on edge-tts having a voice for it.
LANGUAGES = {
    "af": "Afrikaans", "am": "Amharic", "ar": "Arabic", "as": "Assamese",
    "az": "Azerbaijani", "ba": "Bashkir", "be": "Belarusian", "bg": "Bulgarian",
    "bn": "Bengali", "bo": "Tibetan", "br": "Breton", "bs": "Bosnian",
    "ca": "Catalan", "cs": "Czech", "cy": "Welsh", "da": "Danish",
    "de": "German", "el": "Greek", "en": "English", "es": "Spanish",
    "et": "Estonian", "eu": "Basque", "fa": "Persian", "fi": "Finnish",
    "fo": "Faroese", "fr": "French", "gl": "Galician", "gu": "Gujarati",
    "ha": "Hausa", "haw": "Hawaiian", "he": "Hebrew", "hi": "Hindi",
    "hr": "Croatian", "ht": "Haitian Creole", "hu": "Hungarian", "hy": "Armenian",
    "id": "Indonesian", "is": "Icelandic", "it": "Italian", "ja": "Japanese",
    "jw": "Javanese", "ka": "Georgian", "kk": "Kazakh", "km": "Khmer",
    "kn": "Kannada", "ko": "Korean", "la": "Latin", "lb": "Luxembourgish",
    "ln": "Lingala", "lo": "Lao", "lt": "Lithuanian", "lv": "Latvian",
    "mg": "Malagasy", "mi": "Maori", "mk": "Macedonian", "ml": "Malayalam",
    "mn": "Mongolian", "mr": "Marathi", "ms": "Malay", "mt": "Maltese",
    "my": "Myanmar", "ne": "Nepali", "nl": "Dutch", "nn": "Norwegian Nynorsk",
    "no": "Norwegian", "oc": "Occitan", "pa": "Punjabi", "pl": "Polish",
    "ps": "Pashto", "pt": "Portuguese", "ro": "Romanian", "ru": "Russian",
    "sa": "Sanskrit", "sd": "Sindhi", "si": "Sinhala", "sk": "Slovak",
    "sl": "Slovenian", "sn": "Shona", "so": "Somali", "sq": "Albanian",
    "sr": "Serbian", "su": "Sundanese", "sv": "Swedish", "sw": "Swahili",
    "ta": "Tamil", "te": "Telugu", "tg": "Tajik", "th": "Thai",
    "tk": "Turkmen", "tl": "Tagalog", "tr": "Turkish", "tt": "Tatar",
    "uk": "Ukrainian", "ur": "Urdu", "uz": "Uzbek", "vi": "Vietnamese",
    "yi": "Yiddish", "yo": "Yoruba", "zh": "Chinese",
}

# Preferred edge-tts locale per language, so "Chinese" defaults to a Mandarin
# voice instead of the first zh-* entry (which is Cantonese).
LOCALE_PREF = {
    "zh": "zh-CN", "en": "en-US", "es": "es-ES", "pt": "pt-BR", "fr": "fr-FR",
    "de": "de-DE", "ar": "ar-SA", "it": "it-IT", "ja": "ja-JP", "ko": "ko-KR",
    "ru": "ru-RU", "hi": "hi-IN", "nl": "nl-NL", "sv": "sv-SE", "da": "da-DK",
    "fi": "fi-FI", "no": "nb-NO", "pl": "pl-PL", "tr": "tr-TR", "th": "th-TH",
    "vi": "vi-VN", "id": "id-ID", "cs": "cs-CZ", "el": "el-GR", "he": "he-IL",
    "hu": "hu-HU", "ro": "ro-RO", "sk": "sk-SK", "uk": "uk-UA", "bg": "bg-BG",
    "hr": "hr-HR", "ta": "ta-IN", "te": "te-IN", "bn": "bn-IN", "ur": "ur-PK",
    "fa": "fa-IR", "ms": "ms-MY", "sw": "sw-KE", "af": "af-ZA", "ca": "ca-ES",
    "sr": "sr-RS", "sl": "sl-SI", "lt": "lt-LT", "lv": "lv-LV", "et": "et-EE",
    "tl": "fil-PH",
}

# Verified against the live edge-tts list; anything missing falls back to the first
# adult female voice for that language.
DEFAULT_VOICES = {
    "en": "en-US-AriaNeural", "es": "es-ES-ElviraNeural", "fr": "fr-FR-YvetteNeural",
    "de": "de-DE-TanjaNeural", "it": "it-IT-ElsaNeural", "pt": "pt-BR-FranciscaNeural",
    "ru": "ru-RU-SvetlanaNeural", "ja": "ja-JP-NanamiNeural", "ko": "ko-KR-SunHiNeural",
    "zh": "zh-CN-XiaoxiaoNeural", "ar": "ar-SA-ZariyahNeural", "hi": "hi-IN-SwaraNeural",
    "nl": "nl-NL-ColetteNeural", "pl": "pl-PL-ZofiaNeural", "tr": "tr-TR-EmelNeural",
    "sv": "sv-SE-SofieNeural", "da": "da-DK-ChristelNeural", "fi": "fi-FI-NooraNeural",
    "no": "nb-NO-PernilleNeural", "cs": "cs-CZ-VlastaNeural", "el": "el-GR-AthinaNeural",
    "he": "he-IL-HilaNeural", "hu": "hu-HU-NoemiNeural", "ro": "ro-RO-AlinaNeural",
    "sk": "sk-SK-ViktoriaNeural", "uk": "uk-UA-PolinaNeural", "bg": "bg-BG-KalinaNeural",
    "hr": "hr-HR-GabrijelaNeural", "th": "th-TH-PremwadeeNeural", "vi": "vi-VN-HoaiMyNeural",
    "id": "id-ID-GadisNeural", "ms": "ms-MY-YasminNeural", "ta": "ta-IN-PallaviNeural",
    "te": "te-IN-ShrutiNeural", "bn": "bn-IN-TanishaaNeural", "ur": "ur-PK-UzmaNeural",
    "fa": "fa-IR-DilaraNeural", "sw": "sw-KE-ZuriNeural", "af": "af-ZA-AdriNeural",
    "ca": "ca-ES-JoanaNeural", "sr": "sr-RS-SophieNeural", "sl": "sl-SI-PetraNeural",
    "lt": "lt-LT-OnaNeural", "lv": "lv-LV-EveritaNeural", "et": "et-EE-AnuNeural",
    "tl": "fil-PH-BlessicaNeural",
}

CHILD_VOICES = ("AnaNeural", "Xiaoyou", "Xiaoshuang")

# ── whisper (lazy, GPU) ──────────────────────────────────────────────────────
_whisper = None
_whisper_lock = threading.Lock()
_whisper_state = "cold"        # cold | loading | ready | error
_whisper_error = ""
_whisper_device = ""
_whisper_used = 0.0


def _load_cu12_libs() -> bool:
    """Preload the CUDA 12 cuBLAS/cuDNN that ctranslate2 was built against.

    A CUDA 13 system only has libcublas.so.13, so `WhisperModel(device="cuda")` dies with
    "Library libcublas.so.12 is not found". The venv's nvidia-*-cu12 wheels carry the right
    sonames; load them RTLD_GLOBAL so ctranslate2's own dlopen finds them.
    """
    import ctypes
    import glob
    import sys
    patterns = (
        "python*/site-packages/nvidia/cublas/lib/libcublas.so.12*",
        "python*/site-packages/nvidia/cublas/lib/libcublasLt.so.12*",
        "python*/site-packages/nvidia/cudnn/lib/libcudnn*.so.9*",
    )
    root = Path(sys.prefix) / "lib"
    loaded = 0
    for pattern in patterns:
        for path in sorted(glob.glob(str(root / pattern))):
            try:
                ctypes.CDLL(path, mode=ctypes.RTLD_GLOBAL)
                loaded += 1
            except OSError:
                pass
    if loaded:
        return True
    try:
        ctypes.CDLL("libcublas.so.12", mode=ctypes.RTLD_GLOBAL)
        return True
    except OSError:
        return False


def get_whisper():

    """Load large-v3-turbo on first use.  One model, one lock: jobs are serialised.

    CUDA first, CPU int8 when the card is busy — this box shares the GPU with
    games and llama.cpp, and a busy card must not turn into a failed job.
    """
    global _whisper, _whisper_state, _whisper_error, _whisper_device, _whisper_used
    with _whisper_lock:
        if _whisper is None:
            from faster_whisper import WhisperModel
            _whisper_state = "loading"
            # A local copy first: the in-process HF download can sit at zero
            # bytes behind the VPN while a plain snapshot_download flies.
            source = str(WHISPER_DIR) if (WHISPER_DIR / "model.bin").exists() \
                else WHISPER_MODEL
            _whisper_error = ""
            use_cuda = _load_cu12_libs()
            if not use_cuda:
                _whisper_error = "CUDA 12 libraries not installed; using CPU"
            try:
                if not use_cuda:
                    raise RuntimeError("no cuBLAS 12")
                _whisper = WhisperModel(source, device="cuda", compute_type="float16")
                _whisper_device = "cuda"
            except Exception as exc:                       # noqa: BLE001
                _whisper_error = f"GPU unavailable ({exc}); using CPU"
                _whisper = WhisperModel(source, device="cpu", compute_type="int8")
                _whisper_device = "cpu"
            _whisper_state = "ready"
        _whisper_used = time.time()
        return _whisper


def transcribe(asr, path: str, **kwargs):
    """Transcribe, falling back to CPU once if the GPU stack turns out to be unusable.

    ctranslate2 loads cuBLAS lazily — a missing/wrong libcublas does not fail at
    WhisperModel(), only at the first transcribe — so the device fallback in
    get_whisper() cannot see it.
    """
    global _whisper, _whisper_device, _whisper_error
    try:
        return asr.transcribe(path, **kwargs)
    except Exception as exc:                              # noqa: BLE001
        if _whisper_device != "cuda":
            raise
        _whisper_error = f"GPU transcribe failed ({exc}); using CPU"
        from faster_whisper import WhisperModel
        with _whisper_lock:
            source = str(WHISPER_DIR) if (WHISPER_DIR / "model.bin").exists() \
                else WHISPER_MODEL
            _whisper = WhisperModel(source, device="cpu", compute_type="int8")
            _whisper_device = "cpu"
            asr = _whisper
        return asr.transcribe(path, **kwargs)


def unload_whisper() -> bool:
    """Drop the ASR model and its VRAM.  The GPU is shared with games."""
    global _whisper, _whisper_state
    with _whisper_lock:
        if _whisper is None:
            return False
        _whisper = None
        _whisper_state = "cold"
    gc.collect()
    try:
        import torch
        torch.cuda.empty_cache()
    except Exception:                                       # noqa: BLE001
        pass
    return True


def _idle_watchdog() -> None:
    while True:
        time.sleep(30)
        if _whisper is not None and time.time() - _whisper_used > IDLE_UNLOAD_S:
            if RUNNER.active() == 0:
                unload_whisper()


def preload() -> None:
    """Kept for an explicit "load now" click — never at startup (shared GPU)."""
    try:
        get_whisper()
    except Exception:                                       # noqa: BLE001
        pass


# ── edge-tts voices ──────────────────────────────────────────────────────────
_voices: list[dict] = []
_voices_lock = threading.Lock()


def _fetch_voices() -> list[dict]:
    import edge_tts

    async def go():
        return await edge_tts.list_voices()

    raw = asyncio.run(go())
    return [{"short": v["ShortName"], "locale": v["Locale"],
             "gender": v["Gender"], "name": v.get("FriendlyName", "")}
            for v in raw if v.get("ShortName")]


def load_voices() -> list[dict]:
    """Disk cache first (works offline), network refresh in the background."""
    global _voices
    with _voices_lock:
        if _voices:
            return _voices
    cached = load_json(VOICES_FILE, default=None)
    if isinstance(cached, list) and cached:
        with _voices_lock:
            _voices = cached
    return _voices


def refresh_voices() -> None:
    global _voices
    try:
        fetched = _fetch_voices()
    except Exception:                                       # noqa: BLE001
        return
    if not fetched:
        return
    with _voices_lock:
        _voices = fetched
    save_json(VOICES_FILE, fetched)


def voices_for(lang: str) -> list[dict]:
    """edge-tts voices for a language code, best locale first."""
    pref = LOCALE_PREF.get(lang)
    found = [v for v in load_voices() if v["locale"].lower().split("-")[0] == lang]
    found.sort(key=lambda v: (v["locale"] != pref,
                              "Neural" not in v["name"],
                              "Multilingual" in v["name"],
                              v["short"]))
    return found


def default_voice(lang: str) -> str:
    """The voice the UI starts on: a known-good natural one, never a child voice.

    edge-tts sorts alphabetically, which makes en-US-AnaNeural (a child voice) the
    first female English pick — a bad first impression of the whole app.
    """
    names = {v["short"] for v in voices_for(lang)}
    preferred = DEFAULT_VOICES.get(lang)
    if preferred and preferred in names:
        return preferred
    for voice in voices_for(lang):
        if voice["gender"] != "Female":
            continue
        if any(chip in voice["short"] for chip in CHILD_VOICES):
            continue
        return voice["short"]
    found = voices_for(lang)
    return found[0]["short"] if found else ""


# ── pipeline ─────────────────────────────────────────────────────────────────
_SENT_END = re.compile(r"(?<=[.!?。！？])\s+|\n{2,}")


def _translate_chunks(text: str, limit: int = 700) -> list[str]:
    """Split on paragraph/sentence boundaries so each LLM call stays well fed.

    700 chars is roughly four sentences: long enough that the model keeps context, short
    enough that the first part is on screen in a second or two and the bar moves visibly.
    """
    pieces, current = [], ""
    for piece in _SENT_END.split(text):
        if not piece:
            continue
        if current and len(current) + len(piece) + 1 > limit:
            pieces.append(current)
            current = piece
        else:
            current = (current + " " + piece).strip()
    if current:
        pieces.append(current)
    return pieces or [text]


TRANSLATE_SYSTEM = (
    "You are a professional translator. Translate the user's text into {target}. "
    "Reply with the translation only — no notes, no preamble, no quotes, no romanization. "
    "Preserve paragraph breaks, punctuation and formatting; keep proper nouns, numbers "
    "and units as they are. If the text is already in the target language, return it "
    "unchanged."
)


def is_translation_model(model: str) -> bool:
    return "translategemma" in (model or "").lower()


def translate_request(model: str, text: str, target_name: str,
                      live: bool = False) -> tuple[str | None, str]:
    """Return (system, user) for the model at hand.

    TranslateGemma is tuned on one plain instruction inside a user turn and has no
    system role at all, so it gets the instruction and the text in a single message;
    a general chat model does better with the role-setting system prompt, and running
    speech wants a slightly different one from a document.
    """
    if is_translation_model(model):
        return None, (f"Translate the following text into {target_name}. "
                      f"Reply with ONLY the translation.\n\nText: {text}")
    template = LIVE_SYSTEM if live else TRANSLATE_SYSTEM
    return template.format(target=target_name), text


def translate_text(text: str, target_name: str, model: str, job=None,
                   span: tuple[float, float] = (50, 80)) -> str:
    """Translate chunk by chunk, reporting a percentage and a character count per chunk.

    Chunking is what keeps the wait short: the first sentence is on screen while the
    rest is still being translated, and a long transcript cannot time out as one call.
    """
    chunks = _translate_chunks(text)
    lo, hi = span
    out = []
    total_chars = sum(len(c) for c in chunks) or 1
    done_chars = 0
    for i, chunk in enumerate(chunks, start=1):
        if job is not None:
            job.check_cancelled()
            job.report(pct=round(lo + (hi - lo) * (i - 1) / len(chunks), 1),
                       message=f"translating part {i} of {len(chunks)} into {target_name} "
                               f"({done_chars} of {total_chars} chars)",
                       force=True)
        system, prompt = translate_request(model, chunk, target_name)
        result = ollama_chat(model, prompt, system=system, temperature=0.3,
                             num_predict=max(512, len(chunk) * 3), timeout=300,
                             default=None)
        if not result:
            raise RuntimeError(f"translation failed — model {model} returned nothing")
        out.append(result.strip())
        done_chars += len(chunk)
    if job is not None:
        job.report(pct=hi, message=f"translated {len(chunks)} part(s), {done_chars} chars",
                   force=True)
    return "\n\n".join(out)


PORT_SHORT = {
    "front microphone": "front mic",
    "rear microphone": "rear mic",
    "headset microphone": "headset mic",
    "analog output": "analog out",
    "digital output (s/pdif)": "S/PDIF out",
    "digital input (s/pdif)": "S/PDIF in",
    "hdmi / displayport": "HDMI",
    "speaker": "speaker",
    "headphones": "headphones",
    "line out": "line out",
}

_PULSE = {"at": 0.0, "data": None}


def _squeeze(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip(" ,-·")


def _product(desc: str) -> str:
    """'AD106M High Definition Audio Controller Pro 7' -> 'AD106M'."""
    s = desc
    s = re.sub(r"\b(High Definition )?Audio Controller\b", "Audio", s, flags=re.I)
    s = re.sub(r"\b(Analog|Digital) Stereo\b", "", s, flags=re.I)
    s = re.sub(r"\b(Stereo|Mono)\b", "", s, flags=re.I)
    s = re.sub(r"\bpro-output.*$", "", s, flags=re.I)
    s = re.sub(r"\((IEC958|HDMI)\)", "", s, flags=re.I)
    s = re.sub(r"\[[^\]]*\]", "", s)
    s = re.sub(r"\bPro( \d+)?$", "", s, flags=re.I)
    if not re.search(r"\bHD Audio\s*$", s, re.I):
        s = re.sub(r"\s*Audio\s*$", "", s, flags=re.I)
    return _squeeze(s)


def _short_port(port: str) -> str:
    if not port:
        return ""
    return PORT_SHORT.get(port.strip().lower(), port.strip().lower())


def friendly_audio_label(device: dict, kind: str) -> str:
    """A name a person can pick from: the product plus how it is connected.

    PipeWire's raw descriptions give 'Jabra SPEAK 510 USB' for both the USB and the
    Bluetooth path, and 'AD106M High Definition Audio Controller Pro 7' for an HDMI
    port; the browser hands us those strings verbatim.
    """
    props = device.get("properties") or {}
    name = device.get("name") or ""
    desc = device.get("description") or ""
    bus = (props.get("device.bus") or "").lower()
    form = props.get("device.form_factor") or ""
    ports = device.get("ports") or []
    port = ports[0].get("description", "") if ports else ""
    monitor = re.search(r"\[([A-Za-z0-9\-_. ]+)\]", desc)
    card = props.get("alsa.card_name") or ""

    if bus == "bluetooth":
        return f"{_squeeze(desc)} · Bluetooth {form or 'audio'}"

    if bus == "usb":
        base = _product(desc.split("[")[0])
        hint = _short_port(port) or ("speaker out" if kind == "sink" else "mic")
        return f"{base} · USB {hint}"

    if "pro-output" in name or "hdmi" in name:
        num = re.search(r"pro-output-(\d+)", name)
        base = _product(desc.split("[")[0])
        if "nvidia" in card.lower() and "nvidia" not in base.lower():
            base = "NVIDIA " + base
        if monitor:
            return f"{base} HDMI · {_squeeze(monitor.group(1))}"
        return f"{base} · HDMI/DP {num.group(1) if num else '?'}"

    if "iec958" in name:
        return f"{_product(desc)} · S/PDIF"

    base = _product(desc)
    hint = _short_port(port)
    return f"{base} · {hint}" if hint else base


def pulse_devices() -> dict:
    """Sinks and sources as PipeWire sees them, with a friendly label each.

    The browser's `label` is the PipeWire description, so the UI matches on that and
    shows the label; the device *id* still decides what actually gets opened.
    """
    now = time.time()
    if _PULSE["data"] is not None and now - _PULSE["at"] < 4:
        return _PULSE["data"]

    pactl = shutil.which("pactl") or "/usr/bin/pactl"
    out = {"inputs": [], "outputs": []}
    for kind, key in (("sinks", "outputs"), ("sources", "inputs")):
        try:
            raw = subprocess.run([pactl, "-f", "json", "list", kind],
                                 capture_output=True, text=True, timeout=4).stdout
            devices = json.loads(raw or "[]")
        except Exception:                                   # noqa: BLE001
            devices = []
        for device in devices:
            name = device.get("name") or ""
            desc = device.get("description") or ""
            if kind == "sources" and (".monitor" in name or desc.startswith("Monitor of")):
                continue            # loopbacks, not microphones
            out[key].append({
                "id": name,
                "description": desc,
                "label": friendly_audio_label(device, "sink" if kind == "sinks" else "source"),
                "bus": (device.get("properties") or {}).get("device.bus") or "",
                "state": device.get("state") or "",
            })
    _PULSE.update(at=now, data=out)
    return out


def voice_for(target: str, requested: str) -> str:
    """A voice that actually speaks `target`, or its default.

    The UI can submit a voice from the previous language if the target select is
    changed and Translate is pressed before the new voice list arrives; speaking
    French text in a Spanish voice is worse than ignoring the request.
    """
    available = {v["short"] for v in voices_for(target)}
    if requested and requested in available:
        return requested
    return default_voice(target)


def _tts_chunks(text: str, limit: int = 420) -> list[str]:
    """Split text into speakable pieces so long text starts playing sooner.

    Sentence boundaries first; a single over-long sentence is cut at a clause so no
    request to the voice service carries thousands of characters.
    """
    import re
    sentences = re.split(r"(?<=[.!?…])\s+", text.strip())
    chunks: list[str] = []
    buf = ""
    for sentence in sentences:
        if not sentence:
            continue
        while len(sentence) > limit * 1.6:              # one huge run-on sentence
            cut = max(sentence.rfind(", ", 0, limit), sentence.rfind("; ", 0, limit))
            cut = cut + 1 if cut > limit // 3 else limit
            piece, sentence = sentence[:cut].strip(), sentence[cut:].strip()
            if buf:
                chunks.append(buf)
                buf = ""
            chunks.append(piece)
        if buf and len(buf) + len(sentence) + 1 > limit:
            chunks.append(buf)
            buf = sentence
        else:
            buf = (buf + " " + sentence).strip() if buf else sentence
    if buf:
        chunks.append(buf)
    return [c for c in chunks if c.strip()]


def speak(text: str, voice: str, dest: Path, job=None,
          span: tuple[float, float] = (0, 1), label: str = "speaking") -> None:
    """Synthesise in chunks and stitch the mp3s, reporting progress per chunk.

    One request for a whole transcript means one long silence and no idea whether it is
    working; per-chunk synthesis reports a percentage and starts producing audio early.
    """
    import edge_tts

    if job is not None:
        job.check_cancelled()
    chunks = _tts_chunks(text)
    if not chunks:
        chunks = [text]
    lo, hi = span
    dest.parent.mkdir(parents=True, exist_ok=True)
    parts: list[Path] = []
    total_chars = sum(len(c) for c in chunks) or 1
    done_chars = 0
    try:
        for i, chunk in enumerate(chunks, start=1):
            if job is not None:
                job.check_cancelled()
                job.report(pct=round(lo + (hi - lo) * (i - 1) / len(chunks), 1),
                           message=f"{label} · part {i} of {len(chunks)} "
                                   f"({done_chars} of {total_chars} chars)",
                           force=True)
            part = dest.with_suffix(f".part{i}.mp3")
            asyncio.run(edge_tts.Communicate(chunk, voice, rate="+0%").save(str(part)))
            if not part.exists() or part.stat().st_size < 500:
                raise RuntimeError(f"speech synthesis produced no audio (part {i})")
            parts.append(part)
            done_chars += len(chunk)
        if len(parts) == 1:
            parts[0].replace(dest)
        else:
            listing = dest.with_suffix(".concat.txt")
            listing.write_text("".join(f"file '{p}'\n" for p in parts))
            proc = subprocess.run(
                ["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
                 "-i", str(listing), "-c", "copy", str(dest)],
                capture_output=True, text=True)
            listing.unlink(missing_ok=True)
            if proc.returncode != 0 or not dest.exists():
                raise RuntimeError(f"could not join the audio: {(proc.stderr or '')[:200]}")
        if not dest.exists() or dest.stat().st_size < 500:
            raise RuntimeError("speech synthesis produced no audio")
    finally:
        for part in parts:
            if part.exists() and part != dest:
                part.unlink(missing_ok=True)
        if job is not None:
            job.report(pct=hi, message=f"{label} · done ({done_chars} chars)", force=True)


def _collect_segments(job, segments, info) -> tuple[str, list[dict]]:
    """Walk the whisper generator once: progress frames + plain segments."""
    duration = float(getattr(info, "duration", 0) or 0) or 1.0
    parts, payload = [], []
    for seg in segments:
        job.check_cancelled()
        text = (seg.text or "").strip()
        end = float(seg.end or 0)
        if text:
            parts.append(text)
            payload.append({"start": round(float(seg.start or 0), 2),
                            "end": round(end, 2), "text": text})
        job.report(pct=5 + 43 * min(1.0, end / duration),
                   message=f"transcribing {min(end, duration):.0f}s / {duration:.0f}s")
    return " ".join(parts).strip(), payload


def run_job(job, *, audio_path: str | None, transcript: str | None,
            filename: str, source: str, target: str, voice: str,
            do_tts: bool, model: str) -> dict:
    """Audio (or an edited transcript) → translation → speech."""
    started = time.time()
    text = (transcript or "").strip()
    detected = ""
    probability = None
    segments: list[dict] = []

    if audio_path:
        job.report(pct=2, message="loading speech model", force=True)
        source_path = Path(audio_path)
        # A .wav upload would otherwise "convert" onto itself, which ffmpeg refuses.
        wav = str(source_path.with_name(source_path.stem + "-16k.wav"))
        try:
            convert(audio_path, wav, sample_rate=16000, channels=1)
        except Exception:                                  # noqa: BLE001
            if source_path.suffix.lower() == ".wav":
                shutil.copyfile(audio_path, wav)
            else:
                raise
        asr = get_whisper()
        lang = None if source in ("", "auto") else source
        segs, info = transcribe(asr, wav, **{
            "language": lang, "beam_size": 5, "vad_filter": True,
            "vad_parameters": {"min_silence_duration_ms": 500},
        })
        detected = info.language or (lang or "")
        probability = round(float(getattr(info, "language_probability", 0) or 0), 3)
        text, segments = _collect_segments(job, segs, info)

    job.check_cancelled()
    if not text:
        raise RuntimeError("no speech recognised in the audio")

    src_key = detected or ("" if source in ("", "auto") else source)
    src_name = LANGUAGES.get(src_key) or ("Auto" if not src_key else src_key)
    target_name = LANGUAGES.get(target, target)
    # A text-only run (Retranslate / pasted text) has no ASR phase, so the bar starts at 5
    # rather than sitting at 50 waiting for a transcript that will never come.
    trans_span = (50, 80) if audio_path else (5, 72)
    job.report(pct=trans_span[0], message=f"translating {src_name} → {target_name} "
               f"({len(text.split())} words, {len(text)} chars)", force=True)
    translation = translate_text(text, target_name, model, job=job, span=trans_span)

    audio_name = ""
    chosen_voice = ""
    if do_tts:
        job.check_cancelled()
        chosen_voice = voice_for(target, voice)
        if not chosen_voice:
            raise RuntimeError(f"no text-to-speech voice for {target_name}")
        stem = safe_filename(Path(filename).stem or "babelfish", default="babelfish", max_len=48)
        audio_name = f"{stem}-{uuid.uuid4().hex[:6]}.mp3"
        speak(translation, chosen_voice, AUDIO_DIR / audio_name, job=job,
              span=(80, 96) if audio_path else (72, 96),
              label=f"speaking the {target_name} translation")

    job.report(pct=97, message="saving", force=True)
    entry = {
        "id": job.id,
        "when": datetime.now().isoformat(timespec="seconds"),
        "filename": filename,
        "source": detected or source,
        "source_name": src_name,
        "source_confidence": probability,
        "target": target,
        "target_name": target_name,
        "voice": chosen_voice,
        "text": text,
        "translation": translation,
        "segments": segments,
        "audio": f"/audio/{audio_name}" if audio_name else "",
        "seconds": round(time.time() - started, 1),
    }
    _save_history(entry)
    return entry


def _save_history(entry: dict) -> None:
    data = HISTORY.get("entries", []) or []
    data.insert(0, entry)
    HISTORY.set("entries", data[:200])


def speak_job(job, *, text: str, voice: str, filename: str, target: str) -> dict:
    """Re-speak edited text without translating it again."""
    started = time.time()
    text = (text or "").strip()
    if not text:
        raise RuntimeError("nothing to speak")
    job.report(pct=5, message=f"preparing {len(text)} chars of speech", force=True)
    chosen_voice = voice_for(target, voice)
    if not chosen_voice:
        raise RuntimeError(f"no text-to-speech voice for {LANGUAGES.get(target, target)}")
    stem = safe_filename(Path(filename).stem or "babelfish", default="babelfish", max_len=48)
    audio_name = f"{stem}-{uuid.uuid4().hex[:6]}.mp3"
    speak(text, chosen_voice, AUDIO_DIR / audio_name, job=job, span=(8, 94),
          label=f"speaking ({LANGUAGES.get(target, target)})")
    job.report(pct=97, message="saving", force=True)
    return {"audio": f"/audio/{audio_name}", "voice": chosen_voice, "text": text,
            "seconds": round(time.time() - started, 1)}


# ── live translation ────────────────────────────────────────────────────────
# The mic is streamed to the server as raw 16 kHz mono int16. A worker keeps a
# rolling window of the tail of that audio, transcribes it, and commits only the
# segments that ended comfortably before "now" — the rest is shown as pending and
# may still change. Committed sentences go to the LLM one at a time, so text and
# speech arrive while the speaker is still talking.
LIVE_RATE = 16000
LIVE_MODEL_DIR = APP_DIR / "models" / "small"
LIVE_SETTLE = 0.9           # a segment ending this far from the mic head is stable
LIVE_MAX_SECONDS = 30 * 60
LIVE_ORPHAN_SECONDS = 20          # no audio posts at all for this long → the tab is gone

_live_model = None
_live_model_lock = threading.Lock()
LIVE_SESSIONS: dict[str, "LiveSession"] = {}
LIVE_SESSIONS_LOCK = threading.Lock()


def get_live_model():
    """Small multilingual model on CPU: it has to keep up with speech, and the
    card belongs to games/llama.cpp, so a 244M int8 model beats a better one."""
    global _live_model
    with _live_model_lock:
        if _live_model is None:
            from faster_whisper import WhisperModel
            source = str(LIVE_MODEL_DIR) if (LIVE_MODEL_DIR / "model.bin").exists() else "small"
            _live_model = WhisperModel(source, device="cpu", compute_type="int8",
                                       cpu_threads=8)
        return _live_model


LIVE_SYSTEM = (
    "You are a live interpreter. Translate the user's text into {target}. "
    "Reply with the translation only — no notes, no preamble, no quotes. "
    "The text is one sentence or two of running speech; keep it natural and spoken."
)


class LiveSession:
    def __init__(self, *, source: str, target: str, model: str, voice: str, do_tts: bool):
        import numpy as np
        self.id = ""
        self.job = None
        self.source, self.target, self.model = source, target, model
        self.voice, self.do_tts = voice, do_tts
        self.audio = np.zeros(0, dtype="float32")
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.offset = 0.0            # seconds committed so far
        self.transcript = ""
        self.pending = ""
        self.translation = ""
        self.sent_input = 0          # characters of transcript already translated
        self.language = None if source in ("", "auto") else source
        self.detected = ""
        self.frames = 0
        self.started = time.time()
        self.peak = 0.0
        self.level_updated = time.time()
        self.last_audio = self.level_updated
        self.last_head = 0.0

    # -- audio in ---------------------------------------------------------- #
    def add_audio(self, pcm: bytes) -> float:
        import numpy as np
        data = np.frombuffer(pcm, dtype="<i2").astype("float32") / 32768.0
        with self.lock:
            if len(self.audio) < LIVE_MAX_SECONDS * LIVE_RATE:
                self.audio = np.concatenate([self.audio, data])
            # what the server actually received, in dBFS — a silent mic is the most
            # common reason "live does nothing", and it is invisible from the transcript
            level = float(np.abs(data).max()) if len(data) else 0.0
            self.peak = max(level, self.peak * 0.85)
            self.level_updated = time.time()
            self.last_audio = self.level_updated
            return len(self.audio) / LIVE_RATE

    def snapshot(self, start: float):
        with self.lock:
            return self.audio[int(start * LIVE_RATE):].copy(), len(self.audio) / LIVE_RATE

    # -- text out ---------------------------------------------------------- #
    def state(self, **extra) -> dict:
        import math
        level = 20 * math.log10(self.peak) if self.peak > 0 else -120.0
        payload = {"transcript": self.transcript, "pending": self.pending,
                   "translation": self.translation, "detected": self.detected,
                   "level": round(level, 1),
                   "stale": (time.time() - self.level_updated) > 4.0}
        payload.update(extra)
        return payload


def _sentence_cut(text: str) -> int:
    """Index just past the last sentence end, or -1."""
    cut = -1
    for mark in ".!?。！？…":
        cut = max(cut, text.rfind(mark))
    return cut + 1 if cut >= 0 else -1


def _drop_overlap(committed: str, added: str, window: int = 8) -> str:
    """Drop words at the start of ``added`` that repeat the end of ``committed``.

    The rolling window re-hears the last fraction of a second, and small whisper models
    sometimes re-say a whole phrase at a window edge ("dog. dog.", "…small businesses.
    bureaucratical and leave small businesses"). Longest suffix/prefix match wins.
    """
    norm = lambda w: w.strip(".,!?;:—-").lower()
    old = committed.split()[-window:]
    new = added.split()
    for size in range(min(window, len(old), len(new)), 0, -1):
        if [norm(w) for w in old[-size:]] == [norm(w) for w in new[:size]]:
            return " ".join(new[size:])
    return added


def _live_translate(sess: LiveSession, force: bool = False) -> None:
    """Translate whatever part of the committed transcript is now complete.

    ``force`` (used when the session ends) takes the tail even without a sentence
    break — nobody is going to say the rest of that sentence.
    """
    job = sess.job
    tail = sess.transcript[sess.sent_input:]
    if not tail.strip():
        return
    cut = _sentence_cut(tail)
    if cut <= 0:
        if not force and len(tail) < 90:   # nobody paused; keep the words flowing anyway
            return
        cut = len(tail) if force else tail.rfind(" ")
        if cut <= 0:
            return
    chunk = tail[:cut].strip()
    if not chunk:
        return
    sess.sent_input += cut
    target_name = LANGUAGES.get(sess.target, sess.target)
    if job is not None:
        job.check_cancelled()
    system, prompt = translate_request(sess.model, chunk, target_name, live=True)
    result = ollama_chat(sess.model, prompt, system=system,
                         temperature=0.3, num_predict=max(256, len(chunk) * 3),
                         timeout=120, default=None)
    if not result:
        return
    sess.translation = (sess.translation + " " + result.strip()).strip()
    if sess.do_tts:
        voice = voice_for(sess.target, sess.voice)
        if voice:
            name = f"live-{uuid.uuid4().hex[:8]}.mp3"
            try:
                speak(result.strip(), voice, AUDIO_DIR / name, job=job)
                if job is not None:
                    job.report(pct=None, message="speaking", force=True,
                               live=sess.state(audio=f"/audio/{name}", voice=voice))
            except Exception:                               # noqa: BLE001
                pass                    # audio is a bonus, the text already landed


def live_loop(sess: LiveSession) -> None:
    job = sess.job
    model = get_live_model()
    job.report(pct=0, message="listening", force=True, live=sess.state())
    while not sess.stopped.is_set():
        if job.cancelled:
            break
        # The page posts audio every 250 ms even in silence, so a gap means its tab is
        # gone (reload, crash, laptop asleep). Finalise instead of leaving a session that
        # keeps a whisper thread alive and can never be stopped from the UI again.
        if time.time() - sess.last_audio > LIVE_ORPHAN_SECONDS:
            job.report(pct=None, message="client gone — closing the session", force=True,
                       live=sess.state())
            sess.stopped.set()
            break
        total_head = sess.snapshot(0.0)[1]
        # Only run the model when there is new audio: without this, silence (or any
        # window where nothing commits) re-transcribes the same tail in a tight loop.
        if total_head - sess.last_head < 0.4 or total_head - sess.offset < 0.5:
            time.sleep(0.12)
            continue
        sess.last_head = total_head
        start = max(0.0, sess.offset - 0.4)
        window, head = sess.snapshot(start)
        # A rolling window starts mid-phrase; giving the model the words it has already
        # committed keeps it continuing instead of re-saying the boundary word.
        prompt = " ".join(sess.transcript.split()[-12:]) or None
        try:
            segments, info = model.transcribe(
                window, language=sess.language, beam_size=1, vad_filter=True,
                word_timestamps=True, condition_on_previous_text=False,
                initial_prompt=prompt,
                vad_parameters={"min_silence_duration_ms": 300},
            )
            segments = list(segments)
        except Exception as exc:                            # noqa: BLE001
            job.report(pct=None, message=f"speech model error: {exc}", force=True)
            time.sleep(0.5)
            continue
        if not sess.detected:
            sess.detected = getattr(info, "language", "") or ""
            if sess.language is None and sess.detected:
                sess.language = sess.detected   # stop re-detecting on every window
        horizon = head - LIVE_SETTLE
        # Commit per word: a window re-transcribes ~0.4 s of already-committed audio,
        # and committing whole segments there duplicated the boundary word.
        stable, rest, last_end = [], [], None
        for seg in segments:
            words = list(getattr(seg, "words", None) or [])
            if not words:
                text = (seg.text or "").strip()
                if not text:
                    continue
                end_abs = start + float(seg.end or 0)
                if end_abs <= sess.offset + 0.05:
                    continue
                if end_abs <= horizon:
                    stable.append(" " + text)
                    last_end = end_abs
                else:
                    rest.append(" " + text)
                continue
            for word in words:
                token = word.word or ""
                if not token:
                    continue
                end_abs = start + float(word.end or 0)
                if end_abs <= sess.offset + 0.05:
                    continue                    # already in the transcript
                if end_abs <= horizon:
                    stable.append(token)
                    last_end = end_abs
                else:
                    rest.append(token)
        sess.frames += 1
        if stable:
            added = "".join(stable).strip()
            added = _drop_overlap(sess.transcript, added)
            if added:
                sess.transcript = (sess.transcript + (" " if sess.transcript else "") + added).strip()
            if last_end is not None:
                sess.offset = max(sess.offset, last_end)
            sess.pending = "".join(rest).strip()
            job.report(pct=None, message="listening", force=True, live=sess.state())
            _live_translate(sess)
            job.report(pct=None, message="listening", force=True, live=sess.state())
        else:
            sess.pending = "".join(rest).strip()
            job.report(pct=None, message="listening", force=True, live=sess.state())

    # Final flush: with the mic closed the settle horizon can never advance again, so
    # anything still pending has to be transcribed one last time and committed.
    tail_audio, _head = sess.snapshot(sess.offset)
    if len(tail_audio) > LIVE_RATE * 0.3:
        try:
            segments, _info = model.transcribe(
                tail_audio, language=sess.language, beam_size=1, vad_filter=True,
                word_timestamps=True, condition_on_previous_text=False)
            parts = []
            for seg in segments:
                for word in (getattr(seg, "words", None) or []):
                    token = word.word or ""
                    if token and sess.offset + float(word.end or 0) > sess.offset + 0.05:
                        parts.append(token)
            rest = "".join(parts).strip()
        except Exception:                                  # noqa: BLE001
            rest = ""
        if rest:
            rest = _drop_overlap(sess.transcript, rest)
        if rest:
            sess.transcript = (sess.transcript + " " + rest).strip()
        sess.pending = ""
        job.report(pct=None, message="finishing", force=True, live=sess.state())
    _live_translate(sess, force=True)


def live_job(job, sess: LiveSession) -> dict:
    # The session is registered by the worker itself: submit() returns before the
    # route can store it, and a fast worker would otherwise run before the id exists.
    sess.job = job
    sess.id = job.id
    with LIVE_SESSIONS_LOCK:
        LIVE_SESSIONS[job.id] = sess
    try:
        live_loop(sess)
    except Exception as exc:                                # noqa: BLE001
        job.report(pct=None, message=f"live failed: {exc}", force=True)
        raise
    finally:
        with LIVE_SESSIONS_LOCK:
            LIVE_SESSIONS.pop(job.id, None)

    text = sess.transcript.strip()
    if not text:
        job.report(pct=100, message="stopped — nothing recognised", force=True,
                   live=sess.state())
        return {"text": "", "translation": ""}
    src_key = sess.detected or ("" if sess.source in ("", "auto") else sess.source)
    entry = {
        "id": job.id,
        "when": datetime.now().isoformat(timespec="seconds"),
        "filename": "live session",
        "source": src_key,
        "source_name": LANGUAGES.get(src_key) or ("Auto" if not src_key else src_key),
        "source_confidence": None,
        "target": sess.target,
        "target_name": LANGUAGES.get(sess.target, sess.target),
        "voice": voice_for(sess.target, sess.voice) if sess.do_tts else "",
        "text": text,
        "translation": sess.translation.strip(),
        "segments": [],
        "audio": "",
        "seconds": round(time.time() - sess.started, 1),
    }
    _save_history(entry)
    job.report(pct=100, message="stopped", force=True,
               live=sess.state(entry=entry))
    return entry


# ── HTTP ─────────────────────────────────────────────────────────────────────
class App(Handler):
    max_body = MAX_UPLOAD + 1024 * 1024

    @Handler.route("GET", "/api/status")
    def status(self):
        return {"ok": True, "name": APP_NAME, "port": PORT,
                "asr": _whisper_state, "asr_model": WHISPER_MODEL,
                "asr_device": _whisper_device,
                "asr_error": _whisper_error,
                "voices": len(load_voices()),
                "busy": RUNNER.active() > 0}

    @Handler.route("GET", "/api/languages")
    def languages(self):
        langs = [{"code": code, "name": name, "tts": bool(voices_for(code))}
                 for code, name in LANGUAGES.items()]
        langs.sort(key=lambda x: x["name"])
        return {"ok": True, "languages": langs}

    @Handler.route("GET", "/api/voices")
    def voices(self):
        lang = (self.query.get("lang") or [""])[0]
        if not lang:
            return {"ok": True, "voices": load_voices(), "default": ""}
        return {"ok": True, "voices": voices_for(lang), "default": default_voice(lang)}

    @Handler.route("GET", "/api/models")
    def models(self):
        names = []
        try:
            for mdl in ollama_models() or []:
                name = mdl.get("name") if isinstance(mdl, dict) else str(mdl)
                if name:
                    names.append(name)
        except Exception:                                  # noqa: BLE001
            names = []
        current = SETTINGS.get("model", "deepseek-v4.1-flash:cloud")
        if current not in names:
            names.insert(0, current)
        return {"ok": True, "models": names, "current": current}

    @Handler.route("POST", "/api/translate")
    def translate(self):
        """Text in (or an edited transcript) → translation, optionally speech."""
        body = self.body_json(default={})
        text = str(body.get("text") or "").strip()
        if not text:
            self.json({"ok": False, "error": "no text"}, status=400)
            return
        if len(text) > MAX_TEXT:
            self.json({"ok": False, "error": "text too long"}, status=400)
            return
        target = str(body.get("target") or SETTINGS.get("target", "es"))
        if target not in LANGUAGES:
            self.json({"ok": False, "error": f"unknown target language '{target}'"}, status=400)
            return
        source = str(body.get("source") or "auto")
        job = RUNNER.submit(
            run_job, audio_path=None, transcript=text,
            filename=str(body.get("filename") or "text"),
            source=source, target=target,
            voice=str(body.get("voice") or ""), do_tts=bool(body.get("tts", True)),
            model=str(body.get("model") or SETTINGS.get("model")),
            name=f"text → {LANGUAGES.get(target, target)}")
        return {"ok": True, "id": job.id, "source": source, "target": target,
                "target_name": LANGUAGES.get(target, target)}

    @Handler.route("POST", "/api/speak")
    def speak_route(self):
        body = self.body_json(default={})
        text = str(body.get("text") or "").strip()
        if not text:
            self.json({"ok": False, "error": "no text"}, status=400)
            return
        if len(text) > MAX_TEXT:
            self.json({"ok": False, "error": "text too long"}, status=400)
            return
        job = RUNNER.submit(speak_job, text=text,
                            voice=str(body.get("voice") or ""),
                            filename=str(body.get("filename") or "speech"),
                            target=str(body.get("target") or SETTINGS.get("target", "es")),
                            name="speak")
        return {"ok": True, "id": job.id}

    @Handler.route("POST", "/api/upload")
    def upload(self):
        form = self.body_form(max_bytes=MAX_UPLOAD)
        upload_file = form.get("audio")
        if not isinstance(upload_file, Upload) or not upload_file.size:
            self.json({"ok": False, "error": "no audio file"}, status=400)
            return
        target = str(form.get("target") or SETTINGS.get("target", "es"))
        source = str(form.get("source") or "auto")
        voice = str(form.get("voice") or "")
        do_tts = str(form.get("tts", "1")).lower() not in ("0", "false", "off")
        model = str(form.get("model") or SETTINGS.get("model"))
        name = safe_filename(upload_file.filename or "upload", default="upload", max_len=60)
        staged = DATA_DIR / "incoming" / (uuid.uuid4().hex[:8] + "_" + name)
        upload_file.save(staged)
        job = RUNNER.submit(run_job, audio_path=str(staged), transcript=None,
                            filename=name, source=source, target=target,
                            voice=voice, do_tts=do_tts, model=model,
                            name=f"{name} → {LANGUAGES.get(target, target)}")
        return {"ok": True, "id": job.id}

    @Handler.route("GET", "/api/jobs")
    def jobs(self):
        return {"ok": True, "jobs": RUNNER.jobs(limit=15)}

    @Handler.route("GET", "/api/jobs/{job_id}")
    def job(self, job_id):
        snapshot = RUNNER.status(job_id) or LIVE_RUNNER.status(job_id)
        if snapshot is None:
            self.json({"ok": False, "error": "unknown job"}, status=404)
            return
        return snapshot

    @Handler.route("POST", "/api/live/start")
    def live_start(self):
        body = self.body_json(default={})
        source = str(body.get("source") or SETTINGS.get("source") or "auto")
        target = str(body.get("target") or SETTINGS.get("target") or "es")
        model = str(body.get("model") or SETTINGS.get("model"))
        voice = str(body.get("voice") or SETTINGS.get("voice") or "")
        do_tts = bool(body.get("tts", SETTINGS.get("tts", True)))
        sess = LiveSession(source=source, target=target, model=model,
                           voice=voice, do_tts=do_tts)
        job = LIVE_RUNNER.submit(live_job, sess)
        sess.id = job.id
        sess.job = job
        with LIVE_SESSIONS_LOCK:
            LIVE_SESSIONS.setdefault(job.id, sess)
        return {"ok": True, "id": job.id, "rate": LIVE_RATE}

    @Handler.route("GET", "/api/live/active")
    def live_active(self):
        """Sessions still running — a reloaded page uses this to reclaim a stranded one."""
        out = []
        with LIVE_SESSIONS_LOCK:
            items = list(LIVE_SESSIONS.items())
        for sid, sess in items:
            job = getattr(sess, "job", None)
            if job is None or getattr(job, "state", "") != "running":
                continue
            out.append({
                "id": sid,
                "seconds": round(len(sess.audio) / LIVE_RATE, 1),
                "chars": len(sess.transcript),
                "source": sess.source, "target": sess.target,
                "idle": round(time.time() - sess.last_audio, 1),
            })
        return {"ok": True, "sessions": out}

    @Handler.route("POST", "/api/live/{session_id}/audio")
    def live_audio(self, session_id):
        with LIVE_SESSIONS_LOCK:
            sess = LIVE_SESSIONS.get(session_id)
        if sess is None:
            return {"ok": False, "error": "no such live session"}
        pcm = self.body_bytes(max_bytes=2 * LIVE_RATE * 10)
        seconds = sess.add_audio(pcm)
        return {"ok": True, "seconds": round(seconds, 2)}

    @Handler.route("GET", "/api/live/{session_id}/debug")
    def live_debug(self, session_id):
        with LIVE_SESSIONS_LOCK:
            sess = LIVE_SESSIONS.get(session_id)
        if sess is None:
            return {"ok": False, "error": "no such live session"}
        import math
        with sess.lock:
            seconds = len(sess.audio) / LIVE_RATE
        return {"ok": True, "seconds": round(seconds, 2), "offset": round(sess.offset, 2),
                "frames": sess.frames, "level_dbfs": round(20 * math.log10(sess.peak), 1)
                if sess.peak > 0 else -120.0,
                "idle_s": round(time.time() - sess.level_updated, 1),
                "chars": len(sess.transcript), "pending": sess.pending,
                "language": sess.language, "detected": sess.detected,
                "model": sess.model, "target": sess.target}

    @Handler.route("POST", "/api/live/{session_id}/stop")
    def live_stop(self, session_id):
        with LIVE_SESSIONS_LOCK:
            sess = LIVE_SESSIONS.get(session_id)
        if sess is None:
            return {"ok": False, "error": "no such live session"}
        sess.stopped.set()
        return {"ok": True, "text": sess.transcript, "translation": sess.translation}

    @Handler.route("GET", "/api/events/{job_id}")
    def events(self, job_id):
        frames = RUNNER.sse(job_id) or LIVE_RUNNER.sse(job_id)
        if frames is None:
            self.json({"ok": False, "error": "unknown job"}, status=404)
            return
        stream_sse(self, frames)

    @Handler.route("POST", "/api/cancel")
    def cancel(self):
        body = self.body_json(default={})
        job_id = body.get("id")
        ids = [job_id] if job_id else [j["id"] for j in RUNNER.jobs(limit=50)
                                       if j["state"] in ("queued", "running", "cancelling")]
        return {"ok": True, "cancelled": sum(1 for i in ids if RUNNER.cancel(i))}

    @Handler.route("POST", "/api/preload")
    def preload_route(self):
        job = RUNNER.submit(lambda j: {"device": (get_whisper(), _whisper_device)[1],
                                       "state": _whisper_state},
                            name="load speech model")
        return {"ok": True, "id": job.id}

    @Handler.route("POST", "/api/unload")
    def unload(self):
        return {"ok": True, "unloaded": unload_whisper()}

    @Handler.route("GET", "/api/history")
    def history(self):
        return {"ok": True, "entries": (HISTORY.get("entries", []) or [])[:100]}

    @Handler.route("POST", "/api/history/delete")
    def history_delete(self):
        body = self.body_json(default={})
        entry_id = str(body.get("id") or "")
        entries = HISTORY.get("entries", []) or []
        keep = []
        for entry in entries:
            if entry.get("id") == entry_id:
                audio = entry.get("audio") or ""
                if audio:
                    try:
                        (AUDIO_DIR / Path(audio).name).unlink()
                    except OSError:
                        pass
            else:
                keep.append(entry)
        HISTORY.set("entries", keep)
        return {"ok": True, "deleted": len(entries) - len(keep)}

    @Handler.route("GET", "/api/settings")
    def get_settings(self):
        return {"ok": True, "settings": SETTINGS.load()}

    @Handler.route("GET", "/api/devices")
    def get_devices(self):
        """The audio devices this machine has, with names a person can read."""
        return {"ok": True, **pulse_devices()}

    @Handler.route("POST", "/api/settings")
    def set_settings(self):
        body = self.body_json(default={})
        for key in ("model", "source", "target", "voice", "tts", "mic", "speaker"):
            if key not in body:
                continue
            value = body[key]
            if key in ("mic", "speaker"):
                # device ids are opaque strings; empty means "system default"
                SETTINGS.set(key, "" if value is None else str(value)[:200])
            else:
                SETTINGS.set(key, value)
        if "voices" in body:
            # remembered choice per target language: {"es": "es-ES-ElviraNeural", ...}
            current = SETTINGS.get("voices") or {}
            incoming = body.get("voices")
            if isinstance(incoming, dict):
                merged = dict(current) if isinstance(current, dict) else {}
                for lang, voice in list(incoming.items())[:120]:
                    if isinstance(lang, str) and isinstance(voice, str):
                        merged[lang[:8]] = voice[:80]
                SETTINGS.set("voices", dict(list(merged.items())[:120]))
        return {"ok": True, "settings": SETTINGS.load()}

    # -- static ------------------------------------------------------------ #
    def do_GET(self):                                      # noqa: N802
        if serve_shared(self, self.path_only):
            return
        if not self.path_only.startswith("/api/") \
                and serve_static(self, self.path_only, APP_DIR):
            return
        super().do_GET()

    def do_HEAD(self):                                     # noqa: N802
        self.do_GET()


def main() -> None:
    if kill_port(PORT, wait=2.0):
        print(f"killed stale listener on {PORT}", flush=True)
    threading.Thread(target=load_voices, daemon=True).start()
    threading.Thread(target=refresh_voices, daemon=True).start()
    # No startup preload: the GPU is shared with games, so the ASR model loads on
    # the first job and unloads after ten idle minutes.
    threading.Thread(target=_idle_watchdog, daemon=True).start()
    print(f"Babelfish on http://127.0.0.1:{PORT}", flush=True)
    serve(App, port=PORT, open_browser=False, host="0.0.0.0")


if __name__ == "__main__":
    main()
