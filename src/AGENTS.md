# Source Rules (`src/`)

Scoped rules for `src/octop_browser/`. Supplements root [AGENTS.md](../AGENTS.md).

- **Pure CDP only:** `CDPClient` over `websockets`; no Playwright/Selenium. Dependencies stay `websockets`, `aiohttp`, `pydantic`, `mcp`.
- **Never hardcode `localhost`:** read `cfg.cdp_host` in every HTTP probe/launcher path.
- **Refs:** `RefCache` refs are invalidated on navigation — any new navigation-class action (`navigate` / `go_back` / `go_forward` / `reload` and similar) must clear the cache.
- **Settings:** `OctopSettings` fields use `default_factory` so each instantiation re-reads env; tests build a fresh `OctopSettings()`. Do not add env vars to the MCP tool `inputSchema`.
- **Login persistence:** go through `ProfileManager` / `Profile`; no ad-hoc cookie/auth paths.
- **Token estimate:** keep `len(content) // 4` for any new action that builds text content.
- **Style:** ruff line length 88 (`E F I N W`), `mypy --strict` (py3.11), `from __future__ import annotations`.
- **Skills:** keep `skills/octop-browser/SKILL.md` and `skills/octop-browser-zh/SKILL.md` in sync when env vars, modes, or the action list change.

Call chain, env var table, mode resolution, DOM levels, hooks: [architecture.md](../docs/dev/architecture.md).
