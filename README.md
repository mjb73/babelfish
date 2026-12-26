# Babelfish

Speak or drop audio in one language; get the transcript, a translation, and the
translation spoken back. Styled after Qwen4 Strata Studio: dark slate ground, teal
accent, one control rail and two editable output panes.

**Repo:** [github.com/mjb73/babelfish](https://github.com/mjb73/babelfish) (public)

    audio ──faster-whisper large-v3-turbo──> transcript ──Ollama──> translation ──edge-tts──> mp3
    mic   ──faster-whisper small, rolling──────^        (live mode streams the same path)

- **ASR** — faster-whisper `large-v3-turbo`, 99 languages, auto-detect. Local copy in
  `models/large-v3-turbo` (1.6 GB). Loads on the first job, unloads after 10 idle
  minutes; falls back to CPU int8 when the GPU is busy.
- **Live ASR** — a second, smaller model: `small` int8 on CPU, in `models/small` (464 MB).
  It runs at ~9× realtime on this box (7.7 s of speech in 0.86 s) and never touches the
  GPU, which is shared with games and llama.cpp; a live loop cannot queue behind them.
  Live sessions also run on their own worker pool so they never block file jobs.
- **Translation** — an Ollama model. `translategemma:12b` is the local default: Google's
  TranslateGemma 12B (Q4_K_M, 7.3 GB, `models/translategemma/`, registered with
  `ollama create` from the GGUF), 55 languages, ~35 tok/s on the 4060 Ti, no cloud round
  trip. Setup lists it alongside your cloud models — local ones are tagged `· local`,
  `…-cloud` ones sort below, and the model in use is pinned first. Any Ollama model works:
  TranslateGemma gets its own prompt shape (one user turn, "Text: …", no system role),
  general chat models keep the translator system prompt. Long transcripts are chunked at
  sentence boundaries.
- **Speech** — edge-tts, 300+ Microsoft neural voices, filtered by target language.
  Synthesis is chunked (≤420 chars at sentence boundaries) and stitched with ffmpeg, so a
  long translation reports progress per part instead of one silent wait for the whole text.

## Install

    python3 -m venv venv
    ./venv/bin/pip install -r requirements.txt

Needs ffmpeg on `PATH` and a running [Ollama](https://ollama.com) for translation. ASR
models are downloaded on first use into `models/`; nothing else needs configuring.

    ./start.sh

`applib` — the small server/jobs/store library this app is built on — is vendored under
`vendor/applib` (MIT), so no separate install is required; an existing `pip install applib`
takes precedence over the bundled copy.

## Progress

Both steps are chunked and report where they are, in the status line next to the gauge:

    translating English → German (146 words, 962 chars)     5%
    translating part 1 of 2 into German (0 of 961 chars)    5%
    translating part 2 of 2 into German (656 of 961 chars) 38%
    translated 2 part(s), 961 chars                        72%
    speaking the German translation · part 1 of 4 (0 of 1171 chars)   72%
    …                                                      96%
    saving                                                100%

Translation splits at ≤700 chars (about four sentences) so the first part lands in a
couple of seconds; speech splits at ≤420. A text-only run (Retranslate, pasted text)
runs 5→72 % translating, 72→96 % speaking, instead of pretending an ASR phase happened.

## Use

Start from the launcher card or `./start.sh`. Then either drop an audio file, tap the
drop zone to pick one, or press **● Record** and speak.

Open **http://127.0.0.1:7914/** on the machine running the server. Microphone, speaker and
recording need a secure origin: over a plain `http://` LAN or tailnet IP the browser removes
`navigator.mediaDevices` entirely, so the Devices lists stay empty and Record cannot open a
mic. To use it from another device, publish the port over https — e.g.
`tailscale serve --bg --https=8445 http://127.0.0.1:7914`, which gives a valid certificate
with nothing to manage.

- **Record** captures from the chosen microphone; **Live** translates while you speak.
  In live mode the mic is streamed to the server as 16 kHz PCM, the transcript fills as the
  words settle (dim tail = still being decided) and each finished sentence is translated
  — and spoken, if Audio out is on — while you are still talking. Stop ends the session
  and files it in History like any other job. The hint under the buttons shows the level the
  server is receiving (`live · -9 dBFS`) and turns red with "microphone is silent" if nothing
  usable arrives, so a dead or muted input is visible instead of looking like a broken app.
  The browser will not name *any* device until the microphone is allowed, so the app asks on
  your first click (or press **Enable access**); if the names still read `Microphone 1` /
  `Speaker 1`, the permission was blocked — allow it from the address-bar icon and reload. Names come from PipeWire with the
  transport attached — `soundcore Select 2S · Bluetooth speaker`,
  `Jabra SPEAK 510 USB · USB headset mic` vs `· Bluetooth headset`, `NVIDIA AD106M · HDMI/DP 3`
  — instead of the raw `High Definition Audio Controller Pro 7` strings the browser reports.
- Everything is remembered: languages, the voice chosen *per target language*, audio-out, the
  translator model, mic and speaker. Reopening the app also brings back the last transcript,
  translation and audio from History (paused), labelled `restored last result`.
- **Retranslate** re-runs the translation from the (editable) transcript — Ctrl/Cmd+Enter.
- **Speak** re-voices the (editable) translation without translating again.
- Every rail section folds from its header, and the `‹` button folds the whole rail to a
  58 px strip — at 1440 px that takes each pane from 514 to 655 px wide. Below 900 px wide the
  rail stacks above the panes, the buttons sit three across and the page scrolls.
- **History** keeps the last 200 jobs with their audio.

## Files

    server.py        routes + pipeline (applib.server / applib.jobs)
    index.html       UI (shared 4-theme glass bundle)
    app.js           client logic
    styles.css       app-only additions
    audio/           generated mp3s
    data/history.json
    models/large-v3-turbo/   file transcription (GPU, on demand)
    models/small/            live transcription (CPU int8, always resident)
    models/translategemma/   TranslateGemma GGUF + Modelfile (local translation)
    vendor/applib/           bundled applib (stdlib helpers for server/jobs/store)

## Notes

- `av==18.0.0` is pinned: av 19 removed `metadata_errors`, which faster-whisper 1.2
  passes to `av.open` — without the pin every transcription dies with a TypeError.
- A `.wav` upload used to fail: the temp copy was named `<stem>.wav`, i.e. the same file
  ffmpeg was asked to write, so `convert()` raised "Output … same as Input" and the job died
  with `SameFileError`. The working wav is now `<stem>-16k.wav`.
- ctranslate2 loads cuBLAS **lazily**, so a missing `libcublas.so.12` (easy to hit when the
  system CUDA is 13) does not fail at `WhisperModel()` — the device fallback never sees it and
  the job dies mid-transcribe. The venv now carries `nvidia-cublas-cu12` + `nvidia-cudnn-cu12`
  and `_load_cu12_libs()` `RTLD_GLOBAL`s them before the first load; `transcribe()` still
  retries once on CPU int8 if the GPU gives up mid-job, and the status line says why.
- Live capture asks for `echoCancellation:false, noiseSuppression:false, autoGainControl:true`.
  With the browser defaults, Chrome's echo canceller gated the Jabra's mic down to *digital
  silence* (-120 dBFS) while PipeWire handed the same node -21 dBFS — the whole pipeline looked
  dead while it was faithfully sending zeros. File recording still uses the default processing.
- Port 7914, bound to 0.0.0.0 for the tailnet card.

## Backup

**Last backup:** 2026-12-26 11:14 (hourly) · 2026-12-26 08:56 (48 h) · 2026-12-21 21:57 (weekly) · 2026-12-26 07:59 (GitHub)

- Mirrored off-machine hourly to `mjb_server@oldmacmini:/home/mjb_server/backups/python-project-backups/babelfish/` — venvs, `.git`, `__pycache__` and logs excluded; full copies land in `python-project-backup-48H/` and `python-project-backup-weekly/` beside it
- Second copy pulled hourly by oldmacmini's own Backup Sync to `/mnt/storage/python project backups/babelfish/`, with its own 48 h and weekly full copies
- Source tree `~/personal-files/python-projects/babelfish`
- Code is in the GitHub repo `mjb73/babelfish`, last pushed 2026-12-11 12:39 by the weekly git-push job
