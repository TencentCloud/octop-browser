# AGENTS.md

Guidance for AI coding agents working in **`octop-browser`**: a pure-CDP Chrome wrapper (WebSocket, no Playwright) exposed as an async Python API, a stateless `browser_tool()` for AI frameworks, and an MCP server. Python (`mypy --strict`, ruff line length 88), managed with `uv`.

## Hard Boundaries & Non-Negotiables

- No Playwright or Selenium — dependencies stay `websockets`, `aiohttp`, `pydantic`, `mcp`.
- Never hardcode `localhost`; always read `cfg.cdp_host`.
- Any new navigation-class action must clear `RefCache` (refs are invalidated on navigation).
- Do not add env vars to the MCP tool `inputSchema`; they go through `mcpServers.<name>.env`.
- Login persistence goes through `ProfileManager` / `Profile` — no ad-hoc cookie/auth paths.
- Keep `skills/octop-browser/SKILL.md` and `skills/octop-browser-zh/SKILL.md` in sync with the public surface (env vars, modes, actions).
- Never push directly to `main` / `develop`; do not commit or push unless asked.

## Commands & Verification

| Purpose | Command |
|---------|---------|
| Enable pre-commit hook (once per clone) | `make install-hooks` |
| Full ship bar | `make all` (`format` + `lint` + `typecheck` + `test`) |
| Format / lint / typecheck | `make format` / `make lint` / `make typecheck` |
| Tests | `make test`, `uv run pytest tests/unit/ -q`, `uv run pytest tests/integration/ -v` (needs Chrome) |
| Dev setup / build / MCP server | `uv sync --extra dev` / `make build` / `make mcp` |

Run **`make install-hooks`** once per clone (`.githooks` runs `make all`; `make all` is a superset of `.pre-commit-config.yaml`). Bypass only in emergencies — never to land a red suite.

## Progressive Context (Read Before Editing)

| Area / Task | Read first |
|-------------|------------|
| Source code (`src/octop_browser/`) | [src/AGENTS.md](src/AGENTS.md) |
| Tests (`tests/`) | [tests/AGENTS.md](tests/AGENTS.md) |
| Call chain, `OctopSettings` env vars, mode resolution, DOM/refs, profiles, hooks | [docs/dev/architecture.md](docs/dev/architecture.md) |
| Lint/type settings, docs language, branching & release | [docs/dev/conventions-and-release.md](docs/dev/conventions-and-release.md) |
| Contributing | [CONTRIBUTING.md](CONTRIBUTING.md) |

## Workflow & Communication

- **Think before writing:** state assumptions, ask when unsure, and keep diffs minimal and surgical; remove orphan symbols you introduced.
- **Verifiable outcomes:** ship bar is `make all` green; include verification commands and results before saying "done".
- **Git:** feature PRs target `develop`; releases go `release/*` → `main` with `v*` tags (agent flow: `/publish <version>`).
- **Communication:** default to Chinese, lead with the conclusion, cite code as `` `path:line` ``, and mention out-of-scope issues briefly without expanding scope.
