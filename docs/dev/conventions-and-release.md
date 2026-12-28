# Conventions & Release (`octop-browser`)

## Project Conventions

- **Commit gate**: `make install-hooks` once per clone; `make all` must be green before every commit (the hook enforces it).
- **Docs language**: README is bilingual (`README.md` canonical English + `README_CN.md`); `CHANGELOG.md` and `CONTRIBUTING.md` are Chinese-only by deliberate choice.
- **ruff**: `line-length = 88`, lint selects `E F I N W`. Do not raise the line length to dodge wraps.
- **mypy**: `strict = true`, `python_version = "3.11"`. New code must type-check under strict mode; reach for `from __future__ import annotations` (already used everywhere) before adding `# type: ignore`.
- **No Playwright, no Selenium**: the dependency story is just `websockets`, `aiohttp`, `pydantic`, `mcp`. Don't add browser drivers.
- **`localhost` is never hardcoded** — always go through `cfg.cdp_host`. A dedicated regression hazard if you forget.
- **Repository URL** in docs is `https://github.com/TencentCloud/octop-browser.git`.
- `pytest-asyncio` runs in `asyncio_mode = "auto"` (set in `pyproject.toml`) — async test functions need no decorator. `tests/integration/conftest.py` skips the whole integration suite when `find_chrome()` returns None.

## Branching & Release

Follow the Octop-style flow documented in `CONTRIBUTING.md`:

```
feature/* ──PR──► develop ──► release/x.y.z ──PR──► main ──tag v*──► publish
```

Agent publish: `.cursor/skills/publish` (`/publish <version>`). Never push directly to `main`/`develop`. `make publish` is a local `uv publish` — prefer the `/publish` skill + Actions for public releases.
