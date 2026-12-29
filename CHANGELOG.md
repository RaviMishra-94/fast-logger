# Changelog

All notable changes to this project will be documented in this file.

## [1.0.3] - 2026-12-29

### Fixed
- **Masking no longer stops the program**: a named tuple, a container that holds itself, or an object whose `__str__` fails, in `extra=`/`bind()` or as an argument, raised out of `logger.info()` when `mask_secrets=True`.
- **A log call with the wrong placeholders shows no values**: `logger.info("token=%d", tok)` wrote the token as it was. The message is kept as the code has it, with the kind of error.
- **Exact secrets in every writing**: values given by `secrets=`/`add_secret()` are also found in addresses (`%2B`), form bodies and JSON, may be `bytes`, and a value too short to be masked gives a warning.
- **More forms**: JSON inside JSON, `b'...'` values, lists of header pairs, `key%3Dvalue`, `redis://:password@host`.
- **`span()`**: an `ImportError` raised inside the block came out as `RuntimeError: generator didn't stop after throw()`.
- **`stop()`** closes the handlers of the async listener, so no file is left open.
- **`fastlogger tail`** prints each line at once, also into a pipe.
- Brokers' numbers of instruments (`symboltoken`, `instrument_token`, `exchange_token`) stay readable.

### Added
- `safe_keys=[...]`: key names that end like a secret and hold none.

## [1.0.2] - 2026-12-29

### Fixed
- **Caller location (`stacklevel`)**: Log records now report the actual caller's `filename`, `lineno`, `funcName`, and `module` instead of `core.py:_log`.
- **`%` formatting with `extra`/`bind()`**: Escaped `%` in appended context values when positional `%s` args are passed so `logging` no longer crashes with `ValueError`/`TypeError`.
- **OpenAI plugin cost estimation**: Matched `_COST_TABLE` by longest prefix first so `gpt-4o-mini` and `o1-mini` use their own pricing instead of `gpt-4o` / `o1`.
- **Redis plugin `AUTH` redaction**: Redacted `AUTH` command credentials (`Redis AUTH ********`) so Redis passwords never leak into logs.
- **FastAPI plugin correlation IDs**: `FastLoggerMiddleware` now sets and resets `request_id_ctx_var` so `correlation_id` is automatically attached to logs during requests.
- **SQLAlchemy plugin**: Made `patch()` idempotent and added `handle_error` cleanup so failed queries don't leak `query_start_time` entries on pooled connections.
- **Requests plugin**: Logged exceptions before re-raising and shared the patch sentinel with `logger.patch_requests()` to prevent double-patching.
- **HTML & Markdown export**: Rendered `exc_info` (from `JsonFormatter`) in HTML reports, HTML-escaped `timestamp` and `level` to prevent XSS, and handled `None`/non-string messages safely.
- **`format_json`**: Passed `default=str` to `json.dumps` so `datetime`, `Path`, `UUID`, etc. don't raise `TypeError`.
- **Resource & config hygiene**: Closed old handlers before clearing on logger re-init, respected `pretty_exceptions=False` when `color_output=True`, and validated `speed_multiplier > 0` in `replay_logs`.

## [1.0.1] - 2026-12-29

### Fixed — secret masking (security)
`mask_secrets=True` previously only regex-scanned the raw message template, so many
common forms leaked. All of the following are now redacted:
- Unquoted values: `api_key=abc`, `password: abc`, `access_token=abc`, `?api_key=abc&...`
- More key names: `api_secret`, `client_secret`, `private_key`, `refresh_token`,
  `X-API-KEY`, `X-MBX-APIKEY`, `X-PrivateKey`, `signature`, `totp`, ... (any key ending in a sensitive word)
- `Authorization: token key:secret` / `Basic` / `Bearer` headers
- Secrets passed as `%s` arguments (`logger.info("token=%s", tok)`) — masking now runs
  after the message is rendered. This also fixes a crash when masking was combined with `%s` args.
- `extra=` and `bind()` context fields, in both text and JSON output
- Exception tracebacks (`logger.exception`), `logger.catch()` local variables, stack info
- Records from child loggers, async (`async_safe=True`) mode, and session recordings
- Well-known token formats: AWS key IDs, `sk-...`, GitHub, Slack, JWT, PEM private keys

### Added
- `secrets=[...]` and `logger.add_secret(value)`: always redact exact known values
  (e.g. broker API keys / access tokens), independent of context.
- `secret_keys=[...]` and `secret_patterns=[...]` for custom key names / regexes.
- `fast_logger.masking.SecretMaskingFilter` / `SecretMasker` for use with plain `logging`.
- With `mask_secrets=True`, the global rich traceback hook no longer prints local variables.

## [1.0.0] - 2026-07-11

### Added
- **1-Line Framework Plugins**: Auto-patching plugins for FastAPI (`patch_fastapi`), Flask (`patch_flask`), Redis (`patch_redis`), OpenAI (`patch_openai`), Celery (`patch_celery`), Requests (`patch_requests`), and SQLAlchemy (`patch_sqlalchemy`).
- **Heuristic Exception Diagnostics**: AI-like root cause suggestions and clickable IDE tracebacks (`fast_logger.exceptions`).
- **Session Recording & Export**: `.fl` session recording with `logger.record()`, `logger.save()`, and full HTML/Markdown report export (`fast_logger.export`).
- **Modular Color Themes**: Built-in visual themes (`default`, `cyberpunk`, `dracula`, `minimal`).
- **Developer Productivity Tools**: `@logger.catch()`, `@logger.trace()`, `@logger.profile()`, secret masking, and comprehensive CLI toolkit (`fastlogger doctor`, `tail`, `ui`, `replay`, `stats`, `timeline`, `benchmark`).

## [0.6.0] - 2026-07-10

### Added
- Log Viewer TUI (`python -m fast_logger.viewer`)
- Log Replay Tool (`python -m fast_logger.replay`)
- OpenTelemetry tracing support (`logger.span()`)
- Network request patching (`logger.patch_requests()`)
- Desktop screenshot logging (`logger.screenshot()`)
- Timeline / Gantt chart helper (`logger.timeline()`)
- Session recording and saving (`logger.record()`, `logger.save()`)
- Plugin architecture with auto-patching for FastAPI, SQLAlchemy, Requests
- Modular theme system (default, cyberpunk, dracula, minimal)
- Configuration file support (`fast_logger.json`, `pyproject.toml`)
- CLI tool (`fastlogger ui|tail|replay`)

### Fixed
- Timestamp parsing in `replay.py` and `timeline.py` (now uses ISO 8601)
- `save()` now clears the memory buffer to prevent duplicate entries
- `from_config()` gracefully ignores unknown config keys
- Plugin guards prevent double-patching for requests, FastAPI, and SQLAlchemy
- `record()` no longer pollutes session files with internal messages
- Replay stylize positions calculated dynamically instead of hardcoded
- Removed unused `Bar` import in `timeline.py`

## [0.5.0] - 2026-07-09

### Added
- Progress bars via `logger.progress()` (Rich-powered with fallback)
- Markdown rendering via `logger.markdown()`
- Tree view logging via `logger.tree()`
- Performance benchmarking via `logger.benchmark()`
- cURL command generator via `logger.curl()`
- Log rotation compression (`compress_backups=True`)
- Global rich exception handling (`pretty_exceptions=True`)

## [0.4.0] - 2026-07-08

### Added
- SQL query formatter (`logger.sql()`)
- JSON data formatter (`logger.json()`)
- HTTP request/response formatter (`logger.http()`)
- Object inspector (`logger.inspect()`)
- Exception catch context manager (`logger.catch()`)
- Diff viewer (`logger.diff()`)

## [0.3.0] - 2026-07-07

### Added
- Secret masking (`mask_secrets=True`)
- Variable watcher (`logger.watch()`)
- System telemetry (`logger.sysinfo()`)
- Panel formatting (`logger.panel()`)
- FastAPI correlation ID middleware (`FastAPILoggerMiddleware`)

## [0.2.0] - 2026-07-06

### Added
- Colored console output (`color_output=True`)
- Structured JSON log format (`json_format=True`)
- Async-safe logging (`async_safe=True`)
- Context binding (`logger.bind()`)
- Execution timing (`logger.timer()`)
- Function tracing decorator (`@logger.trace()`)
- Table formatting (`logger.table()`)
- Optional Rich support (`pip install "python-fast-logger[rich]"`)

## [0.1.0] - 2026-07-05

### Added
- Initial release
- `FastLogger` class with `RotatingFileHandler`
- Console output with configurable log levels
- `setup_logger()`, `get_logger()`, `quick_logger()` convenience functions
