"""Search the mined function index.

The index is the other half of the library: 3,600 functions that already exist
somewhere in the corpus.  Before writing a helper, search for it.

    applib-find "kill port"
    applib-find gpu --core
    applib-find sse --domain web
    applib-find thumbnails --apps prompt-assistant-assets --full
    applib-find --show llm-quality-comparer/server.py:669
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

__all__ = ["load_index", "load_assets", "search", "main"]

#: ``lang`` values the front-end index understands; ``py`` is the Python index.
LANGS = ("py", "js", "html", "css")

_ASSETS_ENV = "APPLIB_ASSETS"

def _index_candidates() -> list[Path]:
    """Search order, resolved at call time so APPLIB_INDEX set later still works."""
    configured = os.environ.get("APPLIB_INDEX")
    candidates = [Path(p) for p in (configured,) if p]
    candidates.append(Path(__file__).resolve().parent.parent / "index" / "functions.json.gz")
    candidates.append(Path.home() / "personal-files/python-projects/app-lib/index/functions.json.gz")
    return candidates


def _packaged_index() -> Path | None:
    """The index shipped inside the wheel (``applib/data/functions.json.gz``).

    An editable install has the repo next door, but `pip install applib` from a
    wheel does not — without this, `applib-find` was broken for every non-editable
    install because the package shipped no data at all.
    """
    try:
        from importlib.resources import files
        resource = files("applib") / "data" / "functions.json.gz"
    except (ImportError, ModuleNotFoundError, TypeError):
        return None
    try:
        if not resource.is_file():
            return None
        return Path(str(resource))
    except (OSError, TypeError):
        return None
WEIGHTS = {"name": 6.0, "purpose": 3.0, "docstring": 1.5, "signature": 1.2,
           "calls": 1.0, "string_constants": 1.0, "app": 0.8, "file": 0.5}


def load_index(path: str | Path | None = None) -> dict:
    """Load ``index/functions.json``, searching the usual locations."""
    packaged = _packaged_index()
    candidates = ([Path(path)] if path else []) + _index_candidates()
    if packaged is not None:
        candidates.append(packaged)
    expanded: list[Path] = []
    for candidate in candidates:
        expanded.append(candidate)
        if candidate.suffix == ".json":
            expanded.append(candidate.with_suffix(".json.gz"))
    for candidate in expanded:
        if candidate.is_file():
            if candidate.suffix == ".gz":
                import gzip
                with gzip.open(candidate, "rt", encoding="utf-8") as fh:
                    return json.load(fh)
            with candidate.open(encoding="utf-8") as fh:
                return json.load(fh)
    raise FileNotFoundError(
        "no index found — run `python3 tools/scan.py` in the app-lib repo, or set "
        "APPLIB_INDEX=/path/to/functions.json")


def _asset_candidates() -> list[Path]:
    configured = os.environ.get(_ASSETS_ENV)
    candidates = [Path(p) for p in (configured,) if p]
    candidates.append(Path(__file__).resolve().parent.parent / "index" / "assets.json.gz")
    candidates.append(Path.home() / "personal-files/python-projects/app-lib/index/assets.json.gz")
    return candidates


def load_assets(path: str | Path | None = None) -> dict:
    """Load ``index/assets.json`` — declarations mined from the corpus's JS/HTML/CSS.

    Same record shape as the Python index, plus ``lang`` (js/html/css) and ``kind``
    (function/arrow/method/class/css-token).  Raises ``FileNotFoundError`` when the
    front-end index has not been built, which is a plain "run applib-rebuild".
    """
    candidates = ([Path(path)] if path else []) + _asset_candidates()
    expanded: list[Path] = []
    for candidate in candidates:
        expanded.append(candidate)
        if candidate.suffix == ".json":
            expanded.append(candidate.with_suffix(".json.gz"))
    packaged = _packaged_asset()
    if packaged is not None:
        expanded.append(packaged)
    for candidate in expanded:
        if candidate.is_file():
            if candidate.suffix == ".gz":
                import gzip
                with gzip.open(candidate, "rt", encoding="utf-8") as fh:
                    return json.load(fh)
            with candidate.open(encoding="utf-8") as fh:
                return json.load(fh)
    raise FileNotFoundError(
        "no front-end index found — run `python3 tools/scan.py` in the app-lib repo, "
        f"or set {_ASSETS_ENV}=/path/to/assets.json")


def _packaged_asset() -> Path | None:
    """The JS/CSS index shipped inside the wheel, if there is one."""
    try:
        from importlib.resources import files
        resource = files("applib") / "data" / "assets.json.gz"
        if resource.is_file():
            return Path(str(resource))
    except (ImportError, ModuleNotFoundError, TypeError, OSError):
        return None
    return None


def _tokens(query: str) -> list[str]:
    return [t for t in re.split(r"[^a-z0-9]+", query.lower()) if t]


def search(query: str, *, index: dict | None = None, core: bool = False,
           domain: str | None = None, apps: str | None = None,
           effects: str | None = None, limit: int = 20,
           include_vendored: bool = False, dedupe: bool = True,
           lang: str | None = None) -> list[dict]:
    """Rank corpus functions against ``query``.

    A function must match every token somewhere (name, purpose, docstring,
    signature, helpers, strings, app) and is then scored by where the tokens hit
    and by how many apps already duplicate it.  Returns up to ``limit`` records,
    each with an added ``score``.

    ``lang`` selects the index: ``None``/``"py"`` searches Python only (the old
    behaviour), ``"js"``/``"css"``/``"html"`` search the front-end index, ``"all"``
    searches both — which is how you find out that seven apps already have the
    ``_fetchJSON`` you are about to write.
    """
    if lang is None or lang in ("py", "python"):
        wanted: set[str] | None = {"py"}       # the documented default: Python only
    elif lang == "all":
        wanted = None
    else:
        wanted = {lang}
    want_python = wanted is None or "py" in wanted
    want_assets = wanted is None or "py" not in wanted
    records: list[dict] = []
    if want_python:
        pool = index if index is not None else load_index()
        records.extend(pool["functions"])
    if want_assets:
        records.extend(load_assets()["functions"])
    tokens = _tokens(query)
    app_filter = {a.strip().lower() for a in apps.split(",")} if apps else None
    results: list[dict] = []
    for fn in records:
        if wanted and (fn.get("lang") or "py") not in wanted:
            continue
        if not fn.get("own_code") and not include_vendored:
            continue
        if core and fn.get("verdict") != "core":
            continue
        if domain and fn.get("domain") != domain:
            continue
        if app_filter and fn.get("app", "").lower() not in app_filter:
            continue
        if effects:
            wanted = {e.strip() for e in effects.split(",")}
            if not wanted <= set(fn.get("effects") or []):
                continue
        haystacks = {
            "name": fn.get("name", "").lower(),
            "purpose": (fn.get("purpose") or "").lower(),
            "docstring": (fn.get("docstring") or "").lower(),
            "signature": (fn.get("signature") or "").lower(),
            "calls": " ".join(fn.get("calls") or []).lower(),
            "string_constants": " ".join(fn.get("string_constants") or []).lower(),
            "app": fn.get("app", "").lower(),
            "file": fn.get("file", "").lower(),
        }
        score = 0.0
        matched_all = True
        for token in tokens:
            best = 0.0
            for field, text in haystacks.items():
                if token in text:
                    best = max(best, WEIGHTS[field])
            if best == 0.0:
                matched_all = False
                break
            score += best
        if not matched_all:
            continue
        score += min(fn.get("reuse_apps", 1), 8) * 0.5
        if fn.get("verdict") == "core":
            score += 2.0
        if not fn.get("is_private"):
            score += 0.5
        record = dict(fn)
        record["score"] = round(score, 2)
        results.append(record)
    results = _dedupe(results) if dedupe else results
    results.sort(key=lambda r: (-r["score"], r.get("loc", 999), r["file"]))
    return results[:limit]


def _dedupe(rows: list[dict]) -> list[dict]:
    """Collapse identical name+signature copies into one row carrying all apps."""
    groups: dict[tuple[str, str], list[dict]] = {}
    for row in rows:
        groups.setdefault((row["name"], row.get("signature") or ""), []).append(row)
    merged: list[dict] = []
    for members in groups.values():
        if len(members) == 1:
            record = dict(members[0])
            record["also_in"] = []
            merged.append(record)
            continue
        # representative: best score, then the one with the most documentation
        members.sort(key=lambda r: (-r["score"], -len(r.get("docstring") or ""),
                                    r.get("loc", 999)))
        record = dict(members[0])
        record["also_in"] = sorted({m["app"] for m in members[1:]})
        record["app_count"] = len({m["app"] for m in members})
        merged.append(record)
    return merged


def _print_rows(rows: list[dict], *, full: bool = False) -> None:
    if not rows:
        print("no matches")
        return
    for i, r in enumerate(rows, 1):
        print(f"\n{i:2d}. {r['name']}   [{r['app']}]  in {r.get('reuse_apps', 1)} apps"
              f"  ·  {r.get('verdict', '?')}  ·  score {r['score']}")
        print(f"    {r.get('purpose', '')}")
        print(f"    in   : {r.get('signature') or '—'}")
        print(f"    out  : {r.get('returns') or '—'}")
        if r.get("also_in"):
            print(f"    also in: {', '.join(r['also_in'])}")
        if r.get("module_globals_read"):
            print(f"    globals read (must become args): {', '.join(r['module_globals_read'])}")
        if r.get("effects"):
            print(f"    effects: {', '.join(r['effects'])}")
        print(f"    at   : {r['file']}:{r['line']}")
        if full:
            print("    " + "-" * 66)
            for line in (r.get("source") or "").splitlines():
                print("    " + line)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="applib-find", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("query", nargs="*", help="words to search for")
    ap.add_argument("--core", action="store_true", help="only functions proven in 4+ apps")
    ap.add_argument("--domain", help="filter by domain (web, store, system, imaging, "
                                     "audio, llm, fs, net, text, misc)")
    ap.add_argument("--apps", help="comma-separated app names")
    ap.add_argument("--effects", help="comma-separated required effects, e.g. writes_file,http")
    ap.add_argument("--lang", choices=(*LANGS, "all"),
                    help="search the front-end index instead of the Python one "
                         "(js/html/css), or 'all' for both")
    ap.add_argument("--limit", type=int, default=12)
    ap.add_argument("--full", action="store_true", help="print the source of each hit")
    ap.add_argument("--show", metavar="FILE:LINE", help="print one function's source")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    args = ap.parse_args(argv)

    index = load_index()
    assets = None
    if args.lang and args.lang != "py":
        assets = load_assets()
    if args.show:
        target = args.show.rsplit(":", 1)[0]
        line = args.show.rsplit(":", 1)[1] if ":" in args.show else ""
        pool = index["functions"] + (assets["functions"] if assets else [])
        for fn in pool:
            if fn["file"].endswith(target) and (not line or str(fn["line"]) == line):
                print(f"# {fn['name']}  ({fn['file']}:{fn['line']})")
                print(f"# {fn.get('purpose', '')}")
                print(fn.get("source", ""))
                return 0
        print(f"no function at {args.show}", file=sys.stderr)
        return 1

    rows = search(" ".join(args.query), index=index, core=args.core, domain=args.domain,
                  apps=args.apps, effects=args.effects, limit=args.limit,
                  lang=args.lang)
    if args.json:
        print(json.dumps(rows, indent=1))
    else:
        _print_rows(rows, full=args.full)
        summary = index["summary"]
        print(f"\n{summary['functions_own']} own-code functions indexed from "
              f"{summary['apps_own']} apps · {summary['clusters_multi_app']} cross-app clusters")
        if args.lang and args.lang != "py" and assets:
            front = assets["summary"]
            print(f"{front['declarations']} front-end declarations from "
                  f"{front['apps']} apps · {front['clusters_multi_app']} cross-app clusters")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
