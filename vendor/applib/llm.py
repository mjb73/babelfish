"""ComfyUI and Ollama client helpers.

These are the four things every generator app re-implemented: list the LoRAs on
disk, POST a workflow, poll until it finishes, and cancel it.  The polling
routine keeps the lesson from ``qwen-edit-studio-styled``: a render that lands
in the last second of the budget is *not* a failure, so it looks one final time
after the deadline before raising.
"""
from __future__ import annotations

import copy
import json
import mimetypes
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any, Sequence

if TYPE_CHECKING:                                     # a type-only import
    from .proc import ManagedProcess

__all__ = ["scan_models", "scan_loras", "calc_dimensions", "workflow_from_template",
           "set_workflow_input", "find_output_image", "save_input_image", "ensure_comfyui",
           "comfy_submit", "comfy_poll", "comfy_interrupt", "comfy_queue",
           "comfy_fetch_file", "comfy_output_images", "comfy_upload_image",
           "comfy_object_info", "comfy_schema", "comfy_preflight", "comfy_schema_diff",
           "comfy_guard", "comfy_guard_reset", "ComfyContractError", "comfy_main",
           "DEFAULT_COMFY", "DEFAULT_COMFY_SCHEMA"]

DEFAULT_COMFY = "http://127.0.0.1:8188"
DEFAULT_COMFY_SCHEMA = os.environ.get("APPLIB_COMFY_SCHEMA",
                                      "~/comfy/contract/nodes.schema.json")
_UNSET = object()                     # distinguishes "not passed" from default=None
MODEL_EXTS = (".safetensors", ".ckpt", ".pt", ".pth", ".bin", ".gguf")


def scan_models(root: str | os.PathLike, *, extensions: tuple[str, ...] = MODEL_EXTS,
                recursive: bool = True) -> list[str]:
    """Relative POSIX paths of model files under ``root``, sorted.

    Paths are relative to ``root`` with ``/`` separators, which is the form
    ComfyUI node inputs expect regardless of platform.
    """
    base = Path(root).expanduser()
    if not base.is_dir():
        return []
    found: list[str] = []
    walker = base.rglob("*") if recursive else base.glob("*")
    for entry in walker:
        if entry.is_file() and entry.suffix.lower() in extensions:
            found.append(entry.relative_to(base).as_posix())
    return sorted(set(found))


def scan_loras(root: str | os.PathLike, *,
               extensions: tuple[str, ...] = MODEL_EXTS) -> dict[str, Any]:
    """Catalogue a ComfyUI ``models/loras`` tree.

    Returns ``{"all": [...], "by_folder": {folder: [...]}, "root": [...]}`` where
    ``all`` starts with the sentinel ``"none"`` so it can populate a dropdown
    directly.  Replaces the global-mutating ``scan_loras()`` found in five apps.

    >>> sorted(scan_loras("/nonexistent").keys())
    ['all', 'by_folder', 'root']
    """
    base = Path(root).expanduser()
    all_loras: list[str] = ["none"]
    by_folder: dict[str, list[str]] = {}
    root_loras: list[str] = []
    if base.is_dir():
        for entry in sorted(base.iterdir()):
            if entry.is_dir():
                found = [f"{entry.name}/{rel}"
                         for rel in scan_models(entry, extensions=extensions)]
                if found:
                    by_folder[entry.name] = found
                    all_loras.extend(found)
            elif entry.suffix.lower() in extensions:
                root_loras.append(entry.name)
                all_loras.append(entry.name)
    return {"all": sorted(set(all_loras)), "by_folder": by_folder,
            "root": sorted(root_loras)}


# --------------------------------------------------------------------------- #
# workflow construction
#
# Transport above, contract below — this is the middle: turning (megapixels,
# aspect ratio, a template graph) into the dict that /prompt accepts.  Ten apps
# re-derived `build_workflow` and six re-wrote the megapixel maths; both were
# subtly wrong in different ways (some snapped to 8, some to 64, some not at all,
# and one used the same dimension for both sides of a 21:9 render).
# --------------------------------------------------------------------------- #
def calc_dimensions(megapixels: float, ratio: float | str | tuple[float, float] = 1.0,
                    *, multiple: int = 64, min_side: int = 64) -> tuple[int, int]:
    """Pixel ``(width, height)`` for a megapixel budget and an aspect ratio.

    ``ratio`` takes ``1.7778``, ``"16:9"`` or ``(16, 9)``.  Both sides are floored
    to a multiple of ``multiple`` (64 by default — the latent grid most SD/Flux
    pipelines want; pass ``multiple=8`` for the looser ones) and never below
    ``min_side``.  Flooring rather than rounding keeps the result inside the
    megapixel budget the caller asked for.

    >>> calc_dimensions(1.0, 1.0)
    (960, 960)
    >>> calc_dimensions(1.0, "16:9")
    (1280, 704)
    """
    try:
        budget = float(megapixels)
    except (TypeError, ValueError):
        raise ValueError(f"megapixels must be a number, got {megapixels!r}") from None
    if budget <= 0:
        raise ValueError(f"megapixels must be > 0, got {megapixels}")
    if isinstance(ratio, str):
        from .imaging import parse_aspect_ratio             # local: imaging is optional
        width_units, height_units = parse_aspect_ratio(ratio)
    elif isinstance(ratio, (tuple, list)):
        if len(ratio) != 2:
            raise ValueError(f"ratio needs two numbers, got {ratio!r}")
        width_units, height_units = float(ratio[0]), float(ratio[1])
    else:
        width_units, height_units = float(ratio), 1.0
    if width_units <= 0 or height_units <= 0:
        raise ValueError(f"ratio must be positive, got {ratio!r}")
    aspect = width_units / height_units
    total = budget * 1_000_000
    width = int((total * aspect) ** 0.5)
    height = int((total / aspect) ** 0.5)
    step = max(1, int(multiple))
    width = max(int(min_side), (width // step) * step)
    height = max(int(min_side), (height // step) * step)
    return width, height


def set_workflow_input(workflow: dict, node_id: str | int, name: str, value: Any) -> dict:
    """Set one input of one node in an API-format workflow, in place.

    ``name="class_type"`` retypes the node.  A missing node is a ``KeyError``: a
    typo in a node id is the failure mode that used to reach ComfyUI as a 400.
    """
    node = workflow.get(node_id)
    if node is None:
        node = workflow.get(str(node_id))
    if not isinstance(node, dict):
        available = ", ".join(sorted(str(k) for k in workflow)) or "none"
        raise KeyError(f"workflow has no node {node_id!r} (nodes: {available})")
    if name == "class_type":
        node["class_type"] = value
        return workflow
    key = name[len("inputs."):] if name.startswith("inputs.") else name
    inputs = node.setdefault("inputs", {})
    if not isinstance(inputs, dict):
        raise ValueError(f"node {node_id!r} has a non-dict 'inputs'")
    inputs[key] = value
    return workflow


def workflow_from_template(template: dict | str | os.PathLike,
                           overrides: dict[str, Any] | None = None
                           ) -> dict[str, Any]:
    """Deep-copy an API-format workflow and apply ``{"node.input": value}`` changes.

    ``template`` is a dict or a path to a JSON export (a UI export wrapping the
    graph in ``{"prompt": {...}}`` is unwrapped).  Use it the way the corpus apps
    used ``build_workflow``: keep one known-good graph next to the app, then set
    only the inputs that vary.  Keys with no dot replace the whole node.

    >>> tpl = {"3": {"class_type": "KSampler", "inputs": {"steps": 20}}}
    >>> workflow_from_template(tpl, {"3.steps": 8})["3"]["inputs"]["steps"]
    8
    >>> tpl["3"]["inputs"]["steps"]          # the template is untouched
    20
    """
    if isinstance(template, (str, os.PathLike)):
        raw = json.loads(Path(template).expanduser().read_text())
    else:
        raw = template
    if isinstance(raw.get("prompt"), dict):
        raw = raw["prompt"]
    workflow = copy.deepcopy(raw)
    for path, value in (overrides or {}).items():
        node_id, _, input_name = str(path).partition(".")
        if not input_name:
            if not isinstance(value, dict):
                raise ValueError(f"override {path!r} replaces a node and needs a dict")
            workflow[node_id] = copy.deepcopy(value)
            continue
        set_workflow_input(workflow, node_id, input_name, value)
    return workflow


def find_output_image(outputs: dict) -> str | None:
    """Filename of the first image in a ``comfy_poll`` ``outputs`` dict, or None.

    The keys are node ids and the useful parts are nested one level down
    (``{"9": {"images": [{"filename": ...}]}}``); this walks that shape so a
    caller does not have to know its own graph's node numbering.
    """
    for node_output in (outputs or {}).values():
        if not isinstance(node_output, dict):
            continue
        for key in ("images", "gifs", "videos"):
            entries = node_output.get(key)
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if isinstance(entry, dict) and entry.get("filename"):
                    return str(entry["filename"])
    return None


def save_input_image(pil_img, input_dir: str | os.PathLike | None = None, *,
                     prefix: str = "input", filename: str | None = None,
                     fmt: str = "PNG") -> str:
    """Save a PIL image into ComfyUI's ``input/`` dir; returns the bare filename.

    A reference image must live in *ComfyUI's* input directory for ``LoadImage``
    to resolve it, which is why apps hand-rolled this four times and got the
    timestamp format different each time.  ``input_dir`` defaults to
    ``$APPLIB_COMFY_INPUT``, then ``~/comfy/ComfyUI/input``.  The returned name is
    what you feed to ``LoadImage``; pass ``filename`` to overwrite a stable name
    (``None`` gives ``<prefix>_<timestamp>.png``).
    """
    if pil_img is None:
        raise ValueError("save_input_image got no image")
    from .text import safe_filename                       # local: keep import graph flat
    directory = input_dir or os.environ.get("APPLIB_COMFY_INPUT") \
        or (Path.home() / "comfy" / "ComfyUI" / "input")
    target_dir = Path(directory).expanduser()
    target_dir.mkdir(parents=True, exist_ok=True)
    if filename:
        name = safe_filename(filename)
    else:
        stamp = time.strftime("%Y%m%d_%H%M%S") + f"_{int(time.time() * 1000) % 1000:03d}"
        name = f"{prefix}_{stamp}.{fmt.lower()}"
    if not name.lower().endswith("." + fmt.lower()):
        name = f"{name}.{fmt.lower()}"
    pil_img.save(target_dir / name, fmt)
    return name


def comfy_fetch_file(filename: str, host: str = DEFAULT_COMFY, *, subfolder: str = "",
                     folder_type: str = "output", timeout: float = 60.0,
                     ) -> tuple[bytes, str] | None:
    """Download one ComfyUI artifact via ``/view``: ``(bytes, content_type)``.

    Returns None if the file is missing, so a caller can skip a stale history
    entry instead of 500ing.  This is the bytes form — use it to proxy an image
    through your own server.  For saving to disk use
    :func:`comfy_output_images`.
    """
    if not filename:
        return None
    query = [("filename", filename), ("type", folder_type), ("subfolder", subfolder)]
    url = f"{host.rstrip('/')}/view?" + urllib.parse.urlencode(query)
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.read(), resp.headers.get("Content-Type", "image/png")
    except urllib.error.HTTPError:
        return None
    except (urllib.error.URLError, TimeoutError, OSError):
        return None


def comfy_output_images(outputs: dict, dest: str | os.PathLike,
                        host: str = DEFAULT_COMFY, *, timeout: float = 60.0,
                        ) -> list[Path]:
    """Save every image/gif/video in a ``comfy_poll`` result into ``dest``.

    ``comfy_poll`` returns ComfyUI's raw ``outputs`` dict, whose useful parts are
    nested one level down (``{"9": {"images": [{"filename", "subfolder", "type"}]}}``)
    — this walks that shape so the poll result is directly usable.  Files land as
    ``dest/<subfolder>/<filename>``; returns the paths written, skipping
    anything that fails to download.

    >>> comfy_output_images({}, "/tmp")          # empty history is not an error
    []
    """
    base = Path(dest).expanduser()
    base.mkdir(parents=True, exist_ok=True)
    saved: list[Path] = []
    seen: set[str] = set()
    for node_output in (outputs or {}).values():
        if not isinstance(node_output, dict):
            continue
        for key in ("images", "gifs", "videos"):
            entries = node_output.get(key)
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                name = entry.get("filename")
                if not name or name in seen:
                    continue
                seen.add(name)
                asset = comfy_fetch_file(name, host, subfolder=entry.get("subfolder", ""),
                                         folder_type=entry.get("type", "output"),
                                         timeout=timeout)
                if asset is None:
                    continue
                blob, _ctype = asset
                target = base / entry.get("subfolder", "") / Path(name).name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(blob)
                saved.append(target)
    return saved


def comfy_upload_image(path: str | os.PathLike, host: str = DEFAULT_COMFY, *,
                       subfolder: str = "", overwrite: bool = True,
                       timeout: float = 120.0) -> str:
    """Upload a local image to ComfyUI's input dir; returns its name there.

    A render landing in an app's output dir cannot be fed back into a workflow —
    ComfyUI resolves ``LoadImage`` names against *its* input dir — so a result
    has to be uploaded before it can become a reference image.  Returns the
    filename ComfyUI assigned.

    >>> comfy_upload_image("portrait.png")   # doctest: +SKIP
    'portrait.png'
    """
    src = Path(path).expanduser()
    blob = src.read_bytes()
    ctype = mimetypes.guess_type(src.name)[0] or "image/png"
    boundary = "----applib" + uuid.uuid4().hex
    parts: list[bytes] = [
        f"--{boundary}\r\n".encode(),
        f'Content-Disposition: form-data; name="image"; filename="{src.name}"\r\n'.encode(),
        f"Content-Type: {ctype}\r\n\r\n".encode(),
        blob,
        b"\r\n",
    ]
    for field_name, value in (("subfolder", subfolder),
                              ("overwrite", "true" if overwrite else "false")):
        if value != "":
            parts += [
                f"--{boundary}\r\n".encode(),
                f'Content-Disposition: form-data; name="{field_name}"\r\n\r\n'.encode(),
                f"{value}\r\n".encode(),
            ]
    parts.append(f"--{boundary}--\r\n".encode())
    body = b"".join(parts)
    req = urllib.request.Request(
        f"{host.rstrip('/')}/upload/image", data=body, method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.load(resp)
    name = payload.get("name")
    if not name:
        raise RuntimeError(f"ComfyUI rejected the upload: {payload}")
    return name


def ollama_chat(model: str, prompt: str, *, host: str | None = None,
                system: str | None = None, temperature: float | None = None,
                json_format: bool = False, timeout: float = 300.0,
                num_predict: int | None = None, budget_retries: int = 2,
                default: Any = _UNSET) -> str:
    """One-shot text generation from Ollama; returns the reply text.

    Uses ``/api/chat`` with a single user message, which covers both the
    ``/api/generate`` and ``/api/chat`` call sites in the corpus.

    Reasoning models spend the token budget on hidden thinking first, so a reply
    can come back empty with ``done_reason="length"``.  The budget is doubled and
    the call retried (``budget_retries`` times) rather than silently returning
    nothing — the fix from ``drama3-tts-studio`` that the other apps lacked.

    Pass ``default`` to get that value back on failure instead of an exception
    (the corpus pattern for "keep going without the model").  With ``json_format``
    Ollama is asked for JSON, but the result is still returned as text — parse it
    at the call site.
    """
    from .system import DEFAULT_OLLAMA                  # avoid a module-level cycle
    base = (host or DEFAULT_OLLAMA).rstrip("/")
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})

    options: dict[str, Any] = {}
    if temperature is not None:
        options["temperature"] = temperature
    budget = num_predict or max(4096, len(prompt) * 2)
    options["num_predict"] = budget

    last: Exception | None = None
    empty_reply = ""
    for _budget_attempt in range(budget_retries + 1):
        payload: dict[str, Any] = {"model": model, "stream": False,
                                   "messages": messages, "options": dict(options)}
        if json_format:
            payload["format"] = "json"
        try:
            data = _post_json(f"{base}/api/chat", payload, timeout)
        except (urllib.error.URLError, TimeoutError, OSError, RuntimeError) as exc:
            last = exc
            break
        content = ((data.get("message") or {}).get("content") or "").strip()
        if content:
            return content
        empty_reply = content
        if data.get("done_reason") == "length":
            options["num_predict"] = options["num_predict"] * 2
            continue
        break
    if default is not _UNSET:
        return default if last else empty_reply
    if last is not None:
        raise RuntimeError(f"ollama_chat failed: {last}") from last
    return empty_reply


def _post_json(url: str, payload: dict, timeout: float) -> dict:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def _get_json(url: str, timeout: float) -> dict:
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.load(resp)


def comfy_submit(workflow: dict, host: str = DEFAULT_COMFY,
                 *, client_id: str | None = None, timeout: float = 30.0) -> str:
    """Queue an API-format workflow and return its ``prompt_id``."""
    payload: dict[str, Any] = {"prompt": workflow}
    if client_id:
        payload["client_id"] = client_id
    result = _post_json(f"{host.rstrip('/')}/prompt", payload, timeout)
    prompt_id = result.get("prompt_id")
    if not prompt_id:
        raise RuntimeError(f"ComfyUI rejected the workflow: {result.get('error') or result}")
    return prompt_id


def comfy_queue(host: str = DEFAULT_COMFY, *, timeout: float = 10.0) -> dict:
    """Current queue state: ``{"queue_running": [...], "queue_pending": [...]}``."""
    return _get_json(f"{host.rstrip('/')}/queue", timeout)


def comfy_interrupt(host: str = DEFAULT_COMFY, *, timeout: float = 10.0) -> bool:
    """Ask ComfyUI to cancel the running job.  True if the request was accepted."""
    try:
        _post_json(f"{host.rstrip('/')}/interrupt", {}, timeout)
        return True
    except Exception:
        return False


def ensure_comfyui(*, host: str = DEFAULT_COMFY,
                   launch: Sequence[str] | str | None = None,
                   root: str | os.PathLike | None = None,
                   ready_url: str | None = None, timeout: float = 120.0,
                   log_path: str | os.PathLike | None = None
                   ) -> "ManagedProcess | None":
    """Make sure ComfyUI answers at ``host``; starts it if not.  Returns a handle.

    Four apps wrote "if not running: Popen(...); sleep(20)" and then failed on the
    first request because ComfyUI was still importing torch.  Here the launch is a
    :class:`applib.proc.ManagedProcess` with a readiness wait on ``/system_stats``,
    and a crash fails in seconds with the log tail attached — a missing model file
    is the usual reason.

    Returns ``None`` when the server was already up, otherwise the
    ``ManagedProcess`` so the caller can ``.stop()`` it or tail its log.  ``launch``
    is a full argv (or a shell-free string command); without it, ``root`` must
    contain ``main.py`` and the current interpreter runs it.
    """
    from .system import comfyui_running
    from .proc import ManagedProcess
    if comfyui_running(host):
        return None
    base = Path(root).expanduser() if root else None
    if launch is None:
        if base is None:
            raise ValueError("ensure_comfyui needs launch= or root=")
        main_py = base / "main.py"
        if not main_py.is_file():
            raise FileNotFoundError(f"{main_py} does not exist")
        cmd: list[str] = [sys.executable, str(main_py)]
    else:
        cmd = [launch] if isinstance(launch, str) else list(launch)
    proc = ManagedProcess(
        cmd, cwd=str(base) if base else None,
        log_path=log_path or (base / "comfyui.log" if base else None),
        ready_url=ready_url or f"{host.rstrip('/')}/system_stats",
        ready_timeout=timeout, name="comfyui")
    proc.start()
    if not proc.wait_ready():
        tail = proc.log_tail(25)
        proc.stop()
        raise RuntimeError(f"ComfyUI did not answer {host} within {timeout:.0f}s"
                           + (f"\n--- log tail ---\n{tail}" if tail else ""))
    return proc


def _finished_outputs(entry: Any) -> dict | None:
    """Outputs of a finished ``/history`` entry; None while it is still running.

    A history entry can exist before the render is done (some front-ends create it
    on submit), so ``{"completed": False}`` and ``status_str: "running"`` must keep
    the poll waiting.  An entry with outputs but no status block at all is an older
    server that only writes history on completion — that counts as done.
    Raises ``RuntimeError`` when the status carries an execution error.
    """
    if not isinstance(entry, dict):
        return None
    status = entry.get("status")
    if not isinstance(status, dict) or not status:
        outputs = entry.get("outputs")
        return outputs if outputs else None
    if status.get("status_str") == "error":
        raise RuntimeError(f"ComfyUI execution error: {status.get('messages')}")
    if status.get("status_str") == "success" or status.get("completed") is True:
        return entry.get("outputs", {})
    return None


def comfy_poll(prompt_id: str, host: str = DEFAULT_COMFY, *, timeout: float = 300.0,
               interval: float = 1.0, grace: float = 1.0) -> dict:
    """Block until ``prompt_id`` finishes; return its ``outputs`` dict.

    Raises ``TimeoutError`` if it has not finished after ``timeout`` plus a final
    ``grace`` re-check (a render that completes in the last second otherwise
    gets reported as a failure while its images sit on disk).

    Raises ``RuntimeError`` if the history entry carries an execution error.  A
    history entry that exists but is not finished — ``completed: false`` or
    ``status_str: "running"`` — is *not* treated as a result: that used to return
    an empty ``outputs`` dict and look like a successful render.
    """
    base = host.rstrip("/")
    deadline = time.monotonic() + timeout
    while True:
        try:
            history = _get_json(f"{base}/history/{prompt_id}", timeout=10.0)
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"ComfyUI history request failed: HTTP {exc.code}") from exc
        outputs = _finished_outputs(history.get(prompt_id))
        if outputs is not None:
            return outputs
        if time.monotonic() >= deadline:
            break
        time.sleep(interval)

    if grace:
        time.sleep(grace)
        try:
            history = _get_json(f"{base}/history/{prompt_id}", timeout=10.0)
        except Exception:                       # noqa: BLE001 - the deadline already passed
            history = {}
        outputs = _finished_outputs(history.get(prompt_id))
        if outputs is not None:
            return outputs
    raise TimeoutError(f"prompt {prompt_id[:8]} did not finish within {timeout}s")


# --------------------------------------------------------------------------- #
# contract: does this workflow still fit the server it will run on?
#
# Everything above is the happy path — submit, wait, fetch.  This section is the
# guard in front of it.  A workflow is a dict of ``class_type`` names and input
# names, and both are owned by ComfyUI *core and its custom-node packs*, not by
# the app.  When a pack renames an input, ``/prompt`` answers with a 400 several
# seconds into a job and the app reports "render failed" with no clue why.
#
# ``/object_info`` knows the truth.  Capture it once at a version that works
# (:func:`comfy_schema`), commit that file, and every later failure becomes a
# diff you can read in a second.
# --------------------------------------------------------------------------- #
def _trim_spec(value: Any) -> dict[str, Any]:
    """One ``/object_info`` input entry reduced to what a contract cares about.

    A combo's choice list (every LoRA, every checkpoint) churns constantly and
    must not read as a contract change, so it is kept as a count.
    """
    kind = value[0] if isinstance(value, (list, tuple)) and value else value
    opts = (value[1] if isinstance(value, (list, tuple)) and len(value) > 1
            and isinstance(value[1], dict) else {})
    spec: dict[str, Any] = {}
    if isinstance(kind, (list, tuple)):
        spec["type"] = "COMBO"
        spec["choices"] = len(kind)
    else:
        spec["type"] = str(kind)
    if "default" in opts and not isinstance(opts["default"], (list, dict)):
        spec["default"] = opts["default"]
    return spec


def _split_inputs(entry: dict) -> tuple[dict, dict]:
    """``(required, optional)`` input dicts from either a live or trimmed entry."""
    if not isinstance(entry, dict):
        return {}, {}
    if "input" in entry:                       # live /object_info shape
        block = entry.get("input") or {}
        req = block.get("required") or {}
        opt = block.get("optional") or {}
        return ({k: _trim_spec(v) for k, v in req.items()},
                {k: _trim_spec(v) for k, v in opt.items()})
    return entry.get("required") or {}, entry.get("optional") or {}      # trimmed


def _registry_view(entry: dict) -> dict[str, Any]:
    """Normalise a live or trimmed node entry to ``{required, optional, outputs}``."""
    req, opt = _split_inputs(entry)
    if isinstance(entry, dict) and "input" in entry:
        outputs = len(entry.get("output") or [])
    else:
        outputs = entry.get("outputs") if isinstance(entry, dict) else None
    return {"required": req, "optional": opt, "outputs": outputs}


def comfy_object_info(host: str = DEFAULT_COMFY, *, nodes: list[str] | None = None,
                      timeout: float = 120.0, cache: str | os.PathLike | None = None,
                      refresh: bool = False,
                      cache_ttl: float | None = None) -> dict[str, dict]:
    """The server's node registry, optionally narrowed to ``nodes``.

    Pass ``nodes`` when you know the vocabulary you care about: the full
    document is megabytes on a 3,000-node install, while ``/object_info/<name>``
    is a few hundred bytes per node and 404s exactly the renamed or removed
    ones.  ``cache`` keeps the answer on disk so a later run can diff against
    it without a server (``refresh=True`` re-reads the live server; ``cache_ttl``
    seconds stops a stale file from being trusted indefinitely).

    Nodes that do not exist on ``host`` are simply absent from the result.
    """
    base = host.rstrip("/")
    path = Path(cache).expanduser() if cache else None
    if path and path.is_file() and not refresh:
        fresh = True
        if cache_ttl is not None:
            try:
                fresh = (time.time() - path.stat().st_mtime) <= cache_ttl
            except OSError:
                fresh = False
        if fresh:
            try:
                cached = json.loads(path.read_text())
            except (OSError, json.JSONDecodeError):
                cached = None                      # a torn cache is not fatal
            if isinstance(cached, dict) and (nodes is None or
                                            set(nodes) <= set(cached)):
                return cached
    if nodes:
        info: dict[str, dict] = {}
        for name in dict.fromkeys(nodes):
            try:
                part = _get_json(f"{base}/object_info/{urllib.parse.quote(name)}",
                                 timeout)
            except urllib.error.HTTPError as exc:
                exc.close()
                continue                           # not registered here
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                raise RuntimeError(f"ComfyUI unreachable at {base}: {exc}") from exc
            if isinstance(part, dict) and name in part:
                info[name] = part[name]
    else:
        try:
            info = _get_json(f"{base}/object_info", timeout)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RuntimeError(f"ComfyUI unreachable at {base}: {exc}") from exc
    if path:
        from .store import save_json                 # local: keeps the import graph flat
        save_json(path, info)                        # atomic: a killed snapshot must not tear
    return info


def _class_types(workflow_or_nodes: Any) -> list[str]:
    """The distinct class types in a workflow dict, or an iterable of names."""
    if isinstance(workflow_or_nodes, dict):
        names = {str(n["class_type"]) for n in workflow_or_nodes.values()
                 if isinstance(n, dict) and n.get("class_type")}
        return sorted(names)
    return sorted({str(n) for n in workflow_or_nodes})


def comfy_schema(workflow_or_nodes: Any, host: str = DEFAULT_COMFY, *,
                 object_info: dict | None = None, timeout: float = 120.0) -> dict:
    """A trimmed contract snapshot of every node a workflow (or app) uses.

    Save the result next to the app and commit it.  Comparing a later server
    against it (:func:`comfy_schema_diff`) answers "what changed?" instead of
    "why did the render 400?".
    """
    names = _class_types(workflow_or_nodes)
    info = object_info if object_info is not None else comfy_object_info(
        host, nodes=names, timeout=timeout)
    snap: dict[str, Any] = {"captured": time.strftime("%Y-%m-%dT%H:%M:%S"),
                            "host": host, "nodes": {}}
    for name in names:
        entry = info.get(name)
        if not isinstance(entry, dict):
            continue
        req, opt = _split_inputs(entry)
        snap["nodes"][name] = {
            "required": req,
            "optional": opt,
            "outputs": _registry_view(entry)["outputs"],
            "output_name": entry.get("output_name") or [],
            "category": entry.get("category", ""),
        }
    return snap


def _load_schema(schema: Any) -> dict:
    """Accept a snapshot dict or a path to one."""
    if isinstance(schema, dict):
        return schema
    return json.loads(Path(schema).expanduser().read_text())


def _node_inputs(node: dict) -> tuple[dict, list[str]]:
    """``(inputs, stray_keys)`` for one API-format node.

    ComfyUI reads ``node["inputs"]`` (``execution.py``: ``get_input_data(node["inputs"], …)``)
    — the nested form is the only one the server accepts.  Apps that hand-build a
    flat ``{"class_type": …, "steps": 20}`` dict look plausible and fail only at
    submit time, so the stray keys are worth reporting rather than silently
    validating.
    """
    inputs = node.get("inputs")
    if isinstance(inputs, dict):
        stray = sorted(k for k in node if k not in ("class_type", "inputs", "_meta"))
        return inputs, stray
    return {}, sorted(k for k in node if k not in ("class_type", "_meta"))


def comfy_preflight(workflow: dict, host: str = DEFAULT_COMFY, *,
                    object_info: dict | None = None, schema: Any = None,
                    offline: bool = False, timeout: float = 120.0) -> list[str]:
    """Everything wrong with ``workflow`` *before* it reaches ``/prompt``.

    Returns human-readable problems (empty list means it will be accepted), so
    an app can surface "AusBoss renamed this node" instead of a bare 400.  Live
    ``/object_info`` is the reference when reachable; pass ``schema`` (or let it
    fall back to that snapshot) to validate with ComfyUI stopped — which is what
    makes this usable in a test suite.

    Checks: unregistered ``class_type``, missing required inputs, links to nodes
    that do not exist, links into an output slot the source node does not have,
    and parameters parked outside ``inputs``.  Extras the server merely ignores
    (a UI-only widget such as ``control_after_generate``, autogrow sub-inputs,
    stray keys beside ``inputs``) come back prefixed ``warning: `` — a caller
    should gate on the others and may surface these quietly.
    """
    if not isinstance(workflow, dict) or not workflow:
        return ["workflow is empty or not a dict"]
    problems: list[str] = []
    if object_info is None and not offline:
        try:
            object_info = comfy_object_info(host, nodes=_class_types(workflow),
                                            timeout=timeout)
        except RuntimeError as exc:
            object_info = None
            if schema is None:
                problems.append(f"{exc} — and no schema snapshot to fall back on")
    if schema is not None:
        snapshot = _load_schema(schema).get("nodes") or {}
    else:
        snapshot = {}
    registry = dict(snapshot)                      # trimmed entries
    for name, entry in (object_info or {}).items():   # live entries win
        if isinstance(entry, dict):
            registry[name] = entry
    if not registry:
        return problems + [f"no node registry for {host} — pass object_info, a "
                           f"schema snapshot, or drop offline=True"]

    for node_id, node in workflow.items():
        if not isinstance(node, dict):
            problems.append(f"node {node_id}: not a dict")
            continue
        class_type = node.get("class_type")
        if not class_type:
            problems.append(f"node {node_id}: no class_type")
            continue
        if class_type not in registry:
            if registry:
                problems.append(
                    f"node {node_id}: class_type '{class_type}' is not registered "
                    f"on {host} — the custom-node pack providing it is missing, "
                    f"renamed or disabled")
            continue
        view = _registry_view(registry[class_type])
        inputs, stray = _node_inputs(node)
        if not isinstance(node.get("inputs"), dict):
            if stray:
                problems.append(
                    f"node {node_id} ({class_type}): parameters {stray[:4]} sit outside "
                    f"'inputs' — ComfyUI reads node['inputs'], so this node would "
                    f"submit with no parameters at all")
            continue
        if stray:
            problems.append(f"warning: node {node_id} ({class_type}): unexpected key(s) "
                            f"{stray[:4]} beside 'inputs' — the server ignores them")
        given = set(inputs)
        declared = {**view["required"], **view["optional"]}
        autogrow = {name for name, spec in declared.items()
                    if str((spec or {}).get("type", "")).startswith("COMFY_AUTOGROW")}
        for name in view["required"]:
            if name in autogrow:
                continue      # min may be 0, and its sub-inputs are images.image_1, …
            if name not in given:
                problems.append(f"node {node_id} ({class_type}): missing required "
                                f"input '{name}'")
        unknown = []
        for name in given:
            if name in declared:
                continue
            if "." in name and name.split(".", 1)[0] in declared:
                continue                      # autogrow sub-input
            unknown.append(name)
        for name in sorted(unknown):
            # The server iterates its *declared* inputs only (execution.py
            # validate_prompt), so an extra key is ignored, not rejected — a
            # warning, and usually a UI widget that leaked into the API payload.
            problems.append(f"warning: node {node_id} ({class_type}): '{name}' is not an "
                            f"input of this node on {host} — ignored by the server "
                            f"(UI-only widget, or renamed: check for a missing "
                            f"required input too)")

    for node_id, node in workflow.items():
        if not isinstance(node, dict):
            continue
        for name, value in _node_inputs(node)[0].items():
            if not isinstance(value, (list, tuple)):
                continue
            if len(value) != 2 or not isinstance(value[1], int):
                continue
            source = value[0]
            if str(source) not in {str(k) for k in workflow}:
                problems.append(f"node {node_id} ({node.get('class_type')}) input "
                                f"'{name}' links to node {source}, which is not in "
                                f"the workflow")
                continue
            source_node = workflow.get(source)
            if not isinstance(source_node, dict):
                source_node = workflow.get(str(source))
            source_class = (source_node.get("class_type")
                            if isinstance(source_node, dict) else None)
            if not source_class or source_class not in registry:
                continue
            outputs = _registry_view(registry[source_class])["outputs"]
            if isinstance(outputs, int) and not 0 <= value[1] < outputs:
                problems.append(f"node {node_id} ({node.get('class_type')}) input "
                                f"'{name}' takes output {value[1]} of node "
                                f"{source} ({source_class}), which has "
                                f"{outputs} output(s)")
    return problems


def comfy_schema_diff(schema: Any, host: str = DEFAULT_COMFY, *,
                      object_info: dict | None = None, include_combos: bool = False,
                      timeout: float = 120.0) -> dict:
    """Compare a committed snapshot with what ``host`` serves now.

    ``{"missing": [...], "changed": {node: {...}}}`` — a node in ``missing``
    means its pack is gone or was renamed; a node in ``changed`` lists the exact
    input names added, removed or retyped since the snapshot was taken.  Combo
    *contents* are ignored (they change whenever a model file is added) unless
    ``include_combos`` is set.
    """
    snapshot = _load_schema(schema)
    want = snapshot.get("nodes") or {}
    info = object_info if object_info is not None else comfy_object_info(
        host, nodes=list(want), timeout=timeout)
    report: dict[str, Any] = {"host": host, "checked": len(want), "missing": [],
                              "changed": {}}
    for name, before in sorted(want.items()):
        after = info.get(name)
        if not isinstance(after, dict):
            report["missing"].append(name)
            continue
        view = _registry_view(after)
        delta: dict[str, Any] = {}
        for group in ("required", "optional"):
            old, new = before.get(group) or {}, view[group]
            gone = sorted(set(old) - set(new))
            added = sorted(set(new) - set(old))
            if gone:
                delta[f"removed_{group}"] = gone
            if added:
                delta[f"added_{group}"] = added
            retyped = {}
            for key in sorted(set(old) & set(new)):
                old_spec, new_spec = old[key], new[key]
                if old_spec.get("type") != new_spec.get("type"):
                    retyped[key] = [old_spec.get("type"), new_spec.get("type")]
                elif (include_combos and old_spec.get("choices") is not None
                      and old_spec.get("choices") != new_spec.get("choices")):
                    retyped[key] = [f"COMBO({old_spec.get('choices')})",
                                    f"COMBO({new_spec.get('choices')})"]
            if retyped:
                delta["retyped"] = retyped
        if "outputs" in before and before["outputs"] != view["outputs"]:
            delta["outputs"] = [before["outputs"], view["outputs"]]
        if delta:
            report["changed"][name] = delta
    return report


class ComfyContractError(RuntimeError):
    """A workflow that will not run on the target ComfyUI, with the reason."""


_GUARD_CACHE: dict[tuple[str, tuple[str, ...]], tuple[float, dict]] = {}
DEFAULT_GUARD_TTL = 300.0          # seconds a cached node registry stays trusted


def comfy_guard_reset() -> None:
    """Forget every cached node registry.

    Call it after installing or updating a custom-node pack, and in tests: the
    cache is keyed by (host, node names) and a pack that arrives mid-session used
    to keep preflight failing until the process restarted.
    """
    _GUARD_CACHE.clear()


def comfy_guard(workflow: dict, host: str = DEFAULT_COMFY, *, schema: Any = None,
                strict: bool = True, timeout: float = 60.0,
                ttl: float | None = DEFAULT_GUARD_TTL) -> list[str]:
    """Preflight a workflow and raise :class:`ComfyContractError` if it is doomed.

    The one-liner for an app's submit path::

        comfy_guard(workflow, COMFY_HOST)     # names the node and input, or returns
        comfy_submit(workflow, COMFY_HOST)

    The registry is fetched once per ``ttl`` seconds for a given node vocabulary
    (default 300), so the check costs one `/object_info` burst at the first render
    and nothing after — but a newly installed pack is noticed without a restart.
    ``ttl=0`` disables caching entirely; ``ttl=None`` caches for the process life.
    :func:`comfy_guard_reset` clears it on demand.
    If the server is unreachable it validates against ``schema`` — by default the
    committed snapshot at :data:`DEFAULT_COMFY_SCHEMA` when that file exists — so
    a stopped ComfyUI still produces a useful message instead of a connection error.

    Set ``APPLIB_COMFY_PREFLIGHT=0`` to bypass (a stale snapshot should never make
    an app unable to render).  ``strict=False`` returns the problems instead of
    raising, for a caller that wants to log and continue.
    """
    if os.environ.get("APPLIB_COMFY_PREFLIGHT", "1").strip().lower() in ("0", "off", "false", "no"):
        return []
    if schema is None:
        default = Path(DEFAULT_COMFY_SCHEMA).expanduser()
        schema = default if default.is_file() else None
    names = tuple(_class_types(workflow))
    key = (host, names)
    cached = _GUARD_CACHE.get(key)
    info: dict | None = None
    if cached is not None:
        fetched_at, cached_info = cached
        if ttl is None or (time.monotonic() - fetched_at) < ttl:
            info = cached_info
    if info is None:
        try:
            info = comfy_object_info(host, nodes=list(names), timeout=timeout)
        except RuntimeError:
            info = {}
        if info and (ttl is None or ttl > 0):
            _GUARD_CACHE[key] = (time.monotonic(), info)
    problems = comfy_preflight(workflow, host, object_info=info or None, schema=schema,
                              offline=not info, timeout=timeout)
    fatal = [p for p in problems if not p.startswith("warning:")]
    if fatal and strict:
        raise ComfyContractError(
            f"workflow does not fit ComfyUI at {host}:\n  - " + "\n  - ".join(fatal) +
            "\n(fix the node pack, or set APPLIB_COMFY_PREFLIGHT=0 to submit anyway)")
    return problems


def comfy_main(argv: list[str] | None = None) -> int:
    """CLI: ``applib-comfy preflight|snapshot|diff|doctor``.

    ``preflight <workflow.json...>``  validate against the live server, falling
    back to the snapshot; exit 1 if anything is wrong, so a launcher or a
    wrapper script can refuse to start a doomed render.
    ``snapshot <workflow.json...> -o out.json``  write the contract snapshot.
    ``diff``  what changed on the server since the snapshot.
    ``doctor``  one screen: reachable, version, node counts, diff summary.
    """
    import argparse
    parser = argparse.ArgumentParser(prog="applib-comfy", add_help=True)
    parser.add_argument("command", choices=["preflight", "snapshot", "diff", "doctor"])
    parser.add_argument("workflows", nargs="*", help="API-format workflow JSON files")
    parser.add_argument("--host", default=DEFAULT_COMFY)
    parser.add_argument("--schema", default=DEFAULT_COMFY_SCHEMA)
    parser.add_argument("-o", "--out", default="", help="snapshot output path")
    parser.add_argument("--offline", action="store_true",
                        help="use only the snapshot, never the server")
    args = parser.parse_args(argv)
    schema_path = Path(args.schema).expanduser()

    def load(path: str) -> dict:
        return json.loads(Path(path).expanduser().read_text())

    if args.command == "preflight":
        if not args.workflows:
            parser.error("preflight needs at least one workflow JSON")
        failed = False
        for path in args.workflows:
            workflow = load(path)
            if isinstance(workflow.get("prompt"), dict):
                workflow = workflow["prompt"]              # exported wrapper
            problems = comfy_preflight(
                workflow, args.host, offline=args.offline,
                schema=schema_path if schema_path.is_file() else None)
            label = Path(path).name
            fatal = [p for p in problems if not p.startswith("warning:")]
            if fatal:
                failed = True
                print(f"{label}: {len(fatal)} problem(s)")
            elif problems:
                print(f"{label}: ok ({len(problems)} warning(s))")
            else:
                print(f"{label}: ok")
            for problem in problems:
                print(f"  - {problem}")
        return 1 if failed else 0

    if args.command == "snapshot":
        if not args.workflows:
            parser.error("snapshot needs at least one workflow JSON")
        names: list[str] = []
        for path in args.workflows:
            workflow = load(path)
            names += _class_types(workflow.get("prompt") if isinstance(
                workflow.get("prompt"), dict) else workflow)
        snap = comfy_schema(sorted(set(names)), args.host)
        out = Path(args.out).expanduser() if args.out else schema_path
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(snap, indent=1))
        print(f"{len(snap['nodes'])} of {len(set(names))} node(s) captured -> {out}")
        return 0

    if not schema_path.is_file():
        print(f"no snapshot at {schema_path} — run: applib-comfy snapshot <workflow.json>")
        return 2
    if args.command == "doctor":
        try:
            info = comfy_object_info(args.host, timeout=10.0)
            print(f"server : {args.host} up, {len(info)} node classes")
        except RuntimeError as exc:
            print(f"server : {exc}")
            info = {}
        report = comfy_schema_diff(schema_path, args.host,
                                   object_info=info if info else None)
        print(f"snapshot: {schema_path} ({report['checked']} node(s))")
        if report["missing"]:
            print(f"MISSING : {', '.join(report['missing'])}")
        for name, delta in report["changed"].items():
            print(f"CHANGED : {name} {json.dumps(delta, sort_keys=True)}")
        if not report["missing"] and not report["changed"]:
            print("contract: intact")
        return 1 if (report["missing"] or report["changed"]) else 0

    report = comfy_schema_diff(schema_path, args.host)
    print(json.dumps(report, indent=1))
    return 1 if (report["missing"] or report["changed"]) else 0
