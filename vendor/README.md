# vendor/applib

A snapshot of [applib](https://github.com/mjb73/applib) — the stdlib-first helper library
Babelfish is built on (HTTP handler, job runner, JSON store, ffmpeg wrappers, Ollama client,
logging, web helpers). Vendored so a clone of this repo runs with nothing but
`pip install -r requirements.txt`.

- Source: `~/personal-files/python-projects/app-lib` at commit `d6d1a07`, version `1.0.0`
- Licence: MIT — Copyright (c) 2026 Michael Bayes (same terms as this repo's `LICENSE`)
- Omitted: `applib/data/*.json.gz`, the 6.6 MB code-corpus index. Only the optional
  `applib-find` CLI reads it; nothing in this app touches it.

`start.sh` puts this directory on `PYTHONPATH` only when the interpreter cannot already
`import applib`, so a development install of applib still wins locally.

Do not edit these files here — change them in the app-lib repo and re-copy.
