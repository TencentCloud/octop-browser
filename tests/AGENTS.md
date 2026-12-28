# Test Rules (`tests/`)

Scoped rules for `octop-browser` tests. Supplements root [AGENTS.md](../AGENTS.md).

```bash
uv run pytest tests/unit/ -q                                   # unit tests, no Chrome required
uv run pytest tests/unit/test_mode.py -q                       # single file
uv run pytest tests/unit/test_settings.py::test_env_override_browser_mode -q   # single test
uv run pytest tests/integration/ -v                            # needs Chrome; auto-skipped without it
```

- `pytest-asyncio` runs with `asyncio_mode = "auto"`; async tests need no decorator.
- `tests/integration/conftest.py` skips the integration suite when `find_chrome()` returns None, so unit work stays green without Chrome.
- Env-dependent tests use `monkeypatch.setenv` and a fresh `OctopSettings()`; never mutate the module-level `settings` singleton.
- Ship bar is `make all`.
