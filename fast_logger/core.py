"""
Fast Logger - A simple, no-fuss logging setup for Python applications.

New in 0.2.0:
  • Colored console output      (color_output=True)
  • Structured JSON log format  (json_format=True)
  • Async-safe logging          (async_safe=True)  — non-blocking via QueueHandler
"""

import json
import logging
import logging.handlers
import sys
import threading
import time
import gzip
import os
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import wraps
from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler
from pathlib import Path
from queue import Queue
from typing import Any, Callable, Generator, Iterable, Optional, Union

try:
    from rich.console import Console
    from rich.traceback import install as install_rich_traceback
    from rich.panel import Panel
    import rich.pretty

    RICH_AVAILABLE = True
except ImportError:
    RICH_AVAILABLE = False

from .formatters import format_sql, format_json, format_http
from .masking import SecretMasker, SecretMaskingFilter, get_masking_filter
from .sysinfo import get_system_info

try:
    from .fastapi import request_id_ctx_var

    HAS_CONTEXT_VAR = True
except ImportError:
    HAS_CONTEXT_VAR = False


# ---------------------------------------------------------------------------
# ANSI color codes (no third-party deps)
# ---------------------------------------------------------------------------

_RESET = "\033[0m"
_BOLD = "\033[1m"


class ColorFormatter(logging.Formatter):
    """Formatter that wraps the level name (and optionally the whole line) in ANSI color."""

    def __init__(self, fmt: str, theme: Any = None):
        super().__init__(fmt)
        if theme is None:
            from .themes import get_theme

            theme = get_theme("default")
        self.theme = theme

    def format(self, record: logging.LogRecord) -> str:
        color = self.theme.colors.get(record.levelno, "")
        icon = self.theme.icons.get(record.levelno, "")
        record = logging.makeLogRecord(record.__dict__)  # shallow copy
        record.levelname = f"{color}{_BOLD}{icon} {record.levelname}{_RESET}"
        formatted = super().format(record)
        # Colorize the whole output line for visual impact
        return f"{color}{formatted}{_RESET}"


# ---------------------------------------------------------------------------
# JSON formatter
# ---------------------------------------------------------------------------


class JsonFormatter(logging.Formatter):
    """Emits each log record as a single-line JSON object."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(
                record.created, tz=timezone.utc
            ).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "module": record.module,
            "funcName": record.funcName,
            "threadName": record.threadName,
            "process": record.process,
            "filename": record.filename,
            "line": record.lineno,
            "message": record.getMessage(),
        }

        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        elif record.exc_text:
            payload["exc_info"] = record.exc_text

        if record.stack_info:
            payload["stack_info"] = self.formatStack(record.stack_info)

        # Merge any extra fields the caller passed in
        for key, value in record.__dict__.items():
            if key not in {
                "name",
                "msg",
                "args",
                "levelname",
                "levelno",
                "pathname",
                "filename",
                "module",
                "lineno",
                "funcName",
                "created",
                "msecs",
                "relativeCreated",
                "thread",
                "threadName",
                "processName",
                "process",
                "exc_info",
                "exc_text",
                "stack_info",
                "message",
                "taskName",
                "_fl_masked",
            }:
                try:
                    json.dumps(value)  # only include JSON-serialisable extras
                    payload[key] = value
                except (TypeError, ValueError):
                    payload[key] = str(value)

        return json.dumps(payload, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Main FastLogger class
# ---------------------------------------------------------------------------


class FastLogger:
    """
    A zero-fuss, production-ready logger with:
      • RotatingFileHandler (file rotation out of the box)
      • Optional colored console output   (color_output=True)
      • Optional JSON structured logging  (json_format=True)
      • Optional async-safe mode          (async_safe=True)
    """

    def __init__(
        self,
        name: str = "app",
        level: Union[int, str] = logging.INFO,
        log_folder: str = "logs",
        max_file_size_mb: int = 50,
        backup_count: int = 3,
        log_format: Optional[str] = None,
        console_output: bool = True,
        base_path: Optional[str] = None,
        # --- new in 0.2.0 ---
        color_output: bool = False,
        json_format: bool = False,
        async_safe: bool = False,
        # --- new in 0.3.0 ---
        mask_secrets: bool = False,
        secrets: Optional[Iterable[Any]] = None,
        secret_keys: Optional[Iterable[str]] = None,
        secret_patterns: Optional[Iterable[str]] = None,
        # --- new in 0.4.0 / 0.5.0 ---
        compress_backups: bool = False,
        pretty_exceptions: bool = True,
        theme: str = "default",
        safe_keys: Optional[Iterable[str]] = None,
        # Internal params for context binding
        _existing_logger: Optional[logging.Logger] = None,
        _bound_kwargs: Optional[dict[str, Any]] = None,
        _listener: Optional[QueueListener] = None,
    ):
        self.name = name
        self.level = self._parse_level(level)
        self.log_folder = log_folder
        self.max_file_size_mb = max_file_size_mb
        self.backup_count = backup_count
        self.console_output = console_output
        self.base_path = base_path
        self.color_output = color_output and sys.stdout.isatty()
        self.json_format = json_format
        self.async_safe = async_safe
        self.mask_secrets = mask_secrets
        self.compress_backups = compress_backups
        self.pretty_exceptions = pretty_exceptions
        self.theme_name = theme

        from .themes import get_theme

        self.theme = get_theme(theme)

        if self.pretty_exceptions and RICH_AVAILABLE:
            # Never dump local variables of uncaught exceptions when the user
            # asked for secret masking: they go straight to stderr unfiltered.
            install_rich_traceback(show_locals=not self.mask_secrets)

        self._bound_kwargs = _bound_kwargs or {}

        # The base logging string, including some extra diagnostic info
        # (funcName, threadName, process) for debugging.
        self.log_format = log_format or (
            "%(asctime)s - %(name)s [%(filename)s:%(lineno)d] "
            "[P:%(process)d T:%(threadName)s] - %(levelname)s - %(message)s"
        )

        self._logger: Optional[logging.Logger] = None
        self._queue: Optional[Queue[Any]] = None
        self._listener: Optional[QueueListener] = _listener

        self._mask_filter: Optional[SecretMaskingFilter] = None
        if _existing_logger:
            self._logger = _existing_logger
            self._mask_filter = get_masking_filter(_existing_logger)
            if self._mask_filter is not None:
                if secrets:
                    self._mask_filter.masker.add_secrets(*secrets)
                if secret_keys:
                    self._mask_filter.masker.add_secret_keys(*secret_keys)
        else:
            if self.mask_secrets:
                self._mask_filter = SecretMaskingFilter(
                    SecretMasker(
                        secrets=secrets,
                        secret_keys=secret_keys,
                        secret_patterns=secret_patterns,
                        safe_keys=safe_keys,
                    )
                )
            self._setup_logger()

        # If Rich is available and we're writing to a TTY console in color mode,
        # enable pretty printing globally (traceback hook already respects pretty_exceptions).
        if RICH_AVAILABLE and self.color_output and not _existing_logger:
            rich.pretty.install()

    @classmethod
    def from_config(
        cls, name: str = "fast_logger", path: Optional[str] = None
    ) -> "FastLogger":
        """
        Instantiate FastLogger from configuration files.
        Looks for `fast_logger.json` or `pyproject.toml` (under [tool.fast-logger]).
        """
        from pathlib import Path
        import json

        config = {}
        search_paths = (
            [Path(path)]
            if path
            else [Path.cwd() / "fast_logger.json", Path.cwd() / "pyproject.toml"]
        )

        for p in search_paths:
            if not p.exists():
                continue
            if p.suffix == ".json":
                with open(p, "r", encoding="utf-8") as f:
                    config = json.load(f)
                break
            elif p.suffix == ".toml":
                try:
                    import tomllib  # type: ignore[import-not-found]
                except ImportError:
                    try:
                        import tomli as tomllib  # type: ignore[import-not-found,no-redef]
                    except ImportError:
                        continue
                with open(p, "rb") as f:
                    data = tomllib.load(f)
                    config = data.get("tool", {}).get("fast-logger", {})
                if config:
                    break

        import inspect

        valid_params = set(inspect.signature(cls.__init__).parameters.keys()) - {"self"}
        filtered_config = {k: v for k, v in config.items() if k in valid_params}
        return cls(name=name, **filtered_config)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_level(level: Union[int, str]) -> int:
        if isinstance(level, str):
            return getattr(logging, level.upper(), logging.INFO)
        return level

    def _get_log_directory(self) -> Path:
        if self.base_path:
            base = Path(self.base_path)
        else:
            import inspect

            current_dir = Path(__file__).parent
            for frame_info in inspect.stack():
                caller_file = Path(frame_info.filename)
                if caller_file.parent != current_dir:
                    base = caller_file.parent if caller_file.exists() else Path.cwd()
                    break
            else:
                base = Path.cwd()

        log_dir = base / self.log_folder
        log_dir.mkdir(parents=True, exist_ok=True)
        return log_dir

    def _make_formatter(self, *, color: bool = False) -> logging.Formatter:
        """Return the appropriate formatter instance."""
        if self.json_format:
            return JsonFormatter()
        if color and self.color_output:
            return ColorFormatter(self.log_format, theme=self.theme)
        return logging.Formatter(self.log_format)

    def _setup_logger(self) -> None:
        self._logger = logging.getLogger(self.name)
        for existing_handler in list(self._logger.handlers):
            try:
                existing_handler.close()
            except Exception:
                pass
        self._logger.handlers.clear()
        self._logger.setLevel(self.level)
        self._logger.propagate = False

        # Replace any masking filter left over from a previous instance with
        # the same name, then install ours at the logger level so it covers
        # every handler, including ones the user adds later.
        for old in [
            f for f in self._logger.filters if isinstance(f, SecretMaskingFilter)
        ]:
            self._logger.removeFilter(old)
        if self._mask_filter is not None:
            self._logger.addFilter(self._mask_filter)

        real_handlers: list[logging.Handler] = []

        log_dir = self._get_log_directory()
        log_file = log_dir / f"{self.name}.log"
        file_handler = RotatingFileHandler(
            str(log_file),
            maxBytes=self.max_file_size_mb * 1024 * 1024,
            backupCount=self.backup_count,
            encoding="utf-8",
        )

        if self.compress_backups:

            def _gzip_rotator(source: str, dest: str) -> None:
                with open(source, "rb") as f_in:
                    with gzip.open(dest, "wb") as f_out:
                        f_out.writelines(f_in)
                os.remove(source)

            def _gzip_namer(default_name: str) -> str:
                return default_name + ".gz"

            file_handler.rotator = _gzip_rotator
            file_handler.namer = _gzip_namer

        file_handler.setLevel(self.level)
        file_handler.setFormatter(self._make_formatter(color=False))
        real_handlers.append(file_handler)

        if self.console_output:
            console_handler = logging.StreamHandler(sys.stdout)
            console_handler.setLevel(self.level)
            console_handler.setFormatter(self._make_formatter(color=True))
            real_handlers.append(console_handler)

        # Also mask on the handlers themselves so records propagated from
        # child loggers (e.g. logging.getLogger(f"{name}.sub")) are covered.
        if self._mask_filter is not None:
            for handler in real_handlers:
                handler.addFilter(self._mask_filter)

        if self.async_safe:
            self._queue = Queue(maxsize=-1)  # unbounded
            queue_handler = QueueHandler(self._queue)
            queue_handler.setLevel(self.level)
            if self._mask_filter is not None:
                queue_handler.addFilter(self._mask_filter)
            self._logger.addHandler(queue_handler)

            self._listener = QueueListener(
                self._queue,
                *real_handlers,
                respect_handler_level=True,
            )
            self._listener.start()
        else:
            for handler in real_handlers:
                self._logger.addHandler(handler)

    def _log(self, level_method: str, message: str, *args: Any, **kwargs: Any) -> None:
        if not self._logger:
            return

        extra = dict(kwargs.pop("extra", None) or {})
        if self._bound_kwargs:
            extra.update(self._bound_kwargs)

        if HAS_CONTEXT_VAR:
            req_id = request_id_ctx_var.get("")
            if req_id:
                extra["correlation_id"] = req_id

        if extra:
            if self._mask_filter is not None:
                extra = self._mask_filter.masker.mask_mapping(extra)
            kwargs["extra"] = extra

            # If not using JSON format, we append bound context below the message
            if not self.json_format and extra:
                context_str = "\n".join(f"  {k}={v}" for k, v in extra.items())
                if args:
                    # Escape '%' so stdlib logging's `msg % args` doesn't choke
                    # on percent signs inside extra/bound values.
                    context_str = context_str.replace("%", "%%")
                if message.strip():
                    message = f"{message}\n\n{context_str}\n"
                else:
                    message = f"{context_str}\n"

        # Point filename/lineno/funcName at the caller instead of core.py:_log.
        kwargs.setdefault("stacklevel", 3)

        # Secret masking happens in SecretMaskingFilter, *after* ``args`` are
        # merged into the message and covering tracebacks and extras.
        getattr(self._logger, level_method)(message, *args, **kwargs)

    def add_secret(self, *values: Any) -> None:
        """
        Register exact secret values (API keys, access tokens, ...) that must
        never appear in log output. Requires ``mask_secrets=True``.
        """
        if self._mask_filter is None:
            raise RuntimeError("add_secret() requires mask_secrets=True")
        self._mask_filter.masker.add_secrets(*values)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def get_logger(self) -> logging.Logger:
        """Return the underlying :class:`logging.Logger`."""
        assert self._logger is not None
        return self._logger

    def stop(self) -> None:
        """
        Gracefully shut down the async listener and close its handlers.
        """
        if (
            self._listener is not None
            and getattr(self._listener, "_thread", None) is not None
        ):
            handlers = getattr(self._listener, "handlers", ())
            self._listener.stop()
            for handler in handlers:
                try:
                    handler.close()
                except Exception:
                    pass
            self._listener = None

    def bind(self, **kwargs: Any) -> "FastLogger":
        """
        Returns a new FastLogger instance that automatically injects the provided
        kwargs into every log record (useful for request_id, user_id, etc).
        """
        new_kwargs = {**self._bound_kwargs, **kwargs}
        return FastLogger(
            name=self.name,
            level=self.level,
            log_folder=self.log_folder,
            max_file_size_mb=self.max_file_size_mb,
            backup_count=self.backup_count,
            log_format=self.log_format,
            console_output=self.console_output,
            base_path=self.base_path,
            color_output=self.color_output,
            json_format=self.json_format,
            async_safe=self.async_safe,
            mask_secrets=self.mask_secrets,
            compress_backups=self.compress_backups,
            pretty_exceptions=self.pretty_exceptions,
            theme=self.theme_name,
            _existing_logger=self._logger,
            _bound_kwargs=new_kwargs,
            _listener=self._listener,
        )

    @contextmanager
    def timer(self, name: str, level: str = "INFO") -> Generator[None, None, None]:
        """Context manager to easily time blocks of code."""
        start = time.perf_counter()
        try:
            yield
        finally:
            elapsed = (time.perf_counter() - start) * 1000
            self._log(level.lower(), f"{name}\n\n{elapsed:.2f} ms")

    def trace(
        self, func: Optional[Callable[..., Any]] = None, level: str = "DEBUG"
    ) -> Any:
        """Decorator to automatically log entry, exit, and execution time of a function."""

        def decorator(f: Callable[..., Any]) -> Callable[..., Any]:
            @wraps(f)
            def wrapper(*args: Any, **kwargs: Any) -> Any:
                args_str = ", ".join(map(repr, args))
                kwargs_str = ", ".join(f"{k}={v!r}" for k, v in kwargs.items())
                all_args = ", ".join(filter(None, [args_str, kwargs_str]))

                self._log(level.lower(), f"Entering {f.__name__}({all_args})")
                start = time.perf_counter()
                try:
                    result = f(*args, **kwargs)
                    return result
                finally:
                    elapsed = (time.perf_counter() - start) * 1000
                    self._log(
                        level.lower(), f"Exiting {f.__name__} (Time: {elapsed:.2f} ms)"
                    )

            return wrapper

        if func is None:
            return decorator
        return decorator(func)

    def profile(
        self, func: Optional[Callable[..., Any]] = None, level: str = "INFO"
    ) -> Any:
        """Decorator to profile a function's execution using cProfile."""

        def decorator(f: Callable[..., Any]) -> Callable[..., Any]:
            @wraps(f)
            def wrapper(*args: Any, **kwargs: Any) -> Any:
                import cProfile
                import pstats
                import io

                pr = cProfile.Profile()
                pr.enable()
                try:
                    result = f(*args, **kwargs)
                finally:
                    pr.disable()
                    s = io.StringIO()
                    ps = pstats.Stats(pr, stream=s).sort_stats("cumulative")
                    ps.print_stats(10)  # Top 10 lines
                    self._log(
                        level.lower(), f"Profile for {f.__name__}:\n{s.getvalue()}"
                    )
                return result

            return wrapper

        if func is None:
            return decorator
        return decorator(func)

    def use(self, plugin_name: str, target: Any = None) -> "FastLogger":
        """Activate a named plugin.

        Simple plugins (no target needed)::

            logger.use("fastapi")   # patches FastAPI.__init__ globally
            logger.use("requests")
            logger.use("sqlalchemy")
            logger.use("openai")

        Target plugins (pass the object to patch)::

            logger.use("flask", flask_app)
            logger.use("redis", redis_client)
            logger.use("celery", celery_app)
        """
        from .plugins import load_plugin

        load_plugin(self, plugin_name, target)
        return self

    # Render features that use Rich if available -----------------------

    def table(self, data: Any, title: str = "", level: str = "INFO") -> None:
        """Logs a table. Uses Rich formatting if installed, otherwise stringifies."""
        if RICH_AVAILABLE:
            from rich.table import Table

            if isinstance(data, list) and len(data) > 0 and isinstance(data[0], dict):
                table_obj = Table(title=title if title else None)
                for key in data[0].keys():
                    table_obj.add_column(str(key))
                for row in data:
                    table_obj.add_row(*[str(row.get(k, "")) for k in data[0].keys()])
            else:
                table_obj = data

            console = Console(force_terminal=self.color_output)
            with console.capture() as capture:
                console.print(table_obj)
            self._log(level.lower(), "\n" + capture.get())
        else:
            self._log(level.lower(), str(data))

    def watch(self, var_name: str, var_value: Any, level: str = "DEBUG") -> None:
        """Logs a variable name, type, and value cleanly."""
        if RICH_AVAILABLE:
            from rich.pretty import Pretty

            console = Console(force_terminal=self.color_output)
            with console.capture() as capture:
                console.print(
                    f"[bold cyan]{var_name}[/bold cyan] ({type(var_value).__name__}) =",
                    Pretty(var_value),
                )
            self._log(level.lower(), "\n" + capture.get())
        else:
            self._log(
                level.lower(),
                f"WATCH: {var_name} ({type(var_value).__name__}) = {var_value!r}",
            )

    def diff(self, old: Any, new: Any, level: str = "INFO") -> None:
        """Logs a diff of two dictionaries or strings."""
        if RICH_AVAILABLE:
            from .formatters import format_diff

            console = Console(force_terminal=self.color_output)
            with console.capture() as capture:
                console.print(format_diff(old, new))
            self._log(level.lower(), "\n" + capture.get())
        else:
            from .formatters import format_diff

            self._log(level.lower(), f"\n{format_diff(old, new)}")

    def panel(self, text: str, title: str = "", level: str = "INFO") -> None:
        """Wraps text in a stylish panel (uses Rich if available)."""
        if RICH_AVAILABLE:
            console = Console(force_terminal=self.color_output)
            with console.capture() as capture:
                console.print(Panel(text, title=title, border_style="cyan"))
            self._log(level.lower(), "\n" + capture.get())
        else:
            border = "-" * 50
            header = f"--- {title} ---" if title else border
            self._log(level.lower(), f"\n{header}\n{text}\n{border}")

    def sysinfo(self, level: str = "INFO") -> None:
        """Logs system and environment information."""
        info = get_system_info()
        self._log(level.lower(), f"System Info: {json.dumps(info, indent=2)}")

    def sql(self, query: str, level: str = "INFO") -> None:
        """Formats and logs a SQL query."""
        formatted = format_sql(query)
        if RICH_AVAILABLE and not isinstance(formatted, str):
            console = Console(force_terminal=self.color_output)
            with console.capture() as capture:
                console.print(formatted)
            self._log(level.lower(), "\n" + capture.get())
        else:
            self._log(level.lower(), f"\n{formatted}")

    def json(self, data: dict[str, Any], level: str = "INFO") -> None:
        """Formats and logs a JSON dictionary."""
        formatted = format_json(data)
        if RICH_AVAILABLE and not isinstance(formatted, str):
            console = Console(force_terminal=self.color_output)
            with console.capture() as capture:
                console.print(formatted)
            self._log(level.lower(), "\n" + capture.get())
        else:
            self._log(level.lower(), f"\n{formatted}")

    def http(self, req_resp: Any, level: str = "INFO") -> None:
        """Formats and logs an HTTP request/response or dictionary payload."""
        formatted = format_http(req_resp)
        if RICH_AVAILABLE and not isinstance(formatted, str):
            console = Console(force_terminal=self.color_output)
            with console.capture() as capture:
                console.print(formatted)
            self._log(level.lower(), "\n" + capture.get())
        else:
            self._log(level.lower(), f"\n{formatted}")

    def inspect(self, obj: Any, level: str = "INFO") -> None:
        """Inspects an object structure."""
        if RICH_AVAILABLE:
            from .formatters import format_inspect

            console = Console(force_terminal=self.color_output)
            with console.capture() as capture:
                console.print(format_inspect(obj))
            self._log(level.lower(), "\n" + capture.get())
        else:
            from .formatters import format_inspect

            self._log(level.lower(), f"\n{format_inspect(obj)}")

    @contextmanager
    def catch(
        self, message: str = "An error occurred", reraise: bool = True
    ) -> Generator[None, None, None]:
        """
        Context manager that catches exceptions, logs a rich traceback with
        heuristic cause suggestions and IDE-clickable file links, then optionally
        re-raises.
        """
        try:
            yield
        except Exception as e:
            from .exceptions import format_rich_traceback

            tb_str = format_rich_traceback(
                e,
                include_locals=True,
                masker=self._mask_filter.masker if self._mask_filter else None,
            )
            self._log("error", f"{message}\n{tb_str}")
            if reraise:
                raise

    # Convenience log-level methods -----------------------------------

    def debug(self, message: str, *args: Any, **kwargs: Any) -> None:
        self._log("debug", message, *args, **kwargs)

    def info(self, message: str, *args: Any, **kwargs: Any) -> None:
        self._log("info", message, *args, **kwargs)

    def success(self, message: str, *args: Any, **kwargs: Any) -> None:
        # Success maps to info in stdlib logging, but could use a distinct format/icon
        self._log("info", message, *args, **kwargs)

    def warning(self, message: str, *args: Any, **kwargs: Any) -> None:
        self._log("warning", message, *args, **kwargs)

    def error(self, message: str, *args: Any, **kwargs: Any) -> None:
        self._log("error", message, *args, **kwargs)

    def critical(self, message: str, *args: Any, **kwargs: Any) -> None:
        self._log("critical", message, *args, **kwargs)

    def exception(self, message: str, *args: Any, **kwargs: Any) -> None:
        self._log("exception", message, *args, **kwargs)

    # Context manager support (useful for async_safe=True) ------------
    @contextmanager
    def progress(self, *args: Any, **kwargs: Any) -> Generator[Any, None, None]:
        """Provides a progress bar context manager using rich.progress."""
        if RICH_AVAILABLE:
            from rich.progress import Progress

            with Progress(*args, **kwargs) as p:
                yield p
        else:

            class DummyProgress:
                def add_task(self, *a: Any, **k: Any) -> int:
                    return 1

                def update(self, *a: Any, **k: Any) -> None:
                    pass

                def advance(self, *a: Any, **k: Any) -> None:
                    pass

            yield DummyProgress()

    def tree(self, title: str, data: Union[dict[str, Any], list[Any], Any]) -> None:
        """Logs a hierarchical tree."""
        if RICH_AVAILABLE:
            from rich.tree import Tree

            def build_tree(t: Tree, obj: Any) -> None:
                if isinstance(obj, dict):
                    for k, v in obj.items():
                        branch = t.add(f"[bold blue]{k}[/bold blue]")
                        build_tree(branch, v)
                elif isinstance(obj, list):
                    for i, item in enumerate(obj):
                        branch = t.add(f"[green][{i}][/green]")
                        build_tree(branch, item)
                else:
                    t.add(str(obj))

            t = Tree(f"[bold red]{title}[/bold red]")
            build_tree(t, data)
            console = Console(force_terminal=self.color_output)
            with console.capture() as capture:
                console.print(t)
            self._log("info", f"\n{capture.get()}")
        else:
            self._log("info", f"{title}:\n{json.dumps(data, indent=2, default=str)}")

    def markdown(self, markup: str) -> None:
        """Renders and logs a markdown string."""
        if RICH_AVAILABLE:
            from rich.markdown import Markdown

            console = Console(force_terminal=self.color_output)
            with console.capture() as capture:
                console.print(Markdown(markup))
            self._log("info", f"\n{capture.get()}")
        else:
            self._log("info", f"\n{markup}")

    def benchmark(
        self,
        title: str,
        func: Callable[..., Any],
        iterations: int = 100,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """Executes a function multiple times and logs the performance metrics."""
        if iterations < 1:
            iterations = 1
        times = []
        result = None
        for _ in range(iterations):
            start = time.perf_counter()
            result = func(*args, **kwargs)
            times.append(time.perf_counter() - start)

        avg_time = (sum(times) / iterations) * 1000
        fastest = min(times) * 1000
        slowest = max(times) * 1000

        msg = (
            f"Benchmark '{title}'\n\n"
            f"Min\n{fastest:.2f} ms\n\n"
            f"Max\n{slowest:.2f} ms\n\n"
            f"Average\n{avg_time:.2f} ms\n\n"
            f"Calls\n{iterations}"
        )
        self._log("info", msg)
        return result

    def curl(self, request: dict[str, Any]) -> None:
        """Logs an equivalent cURL command for an HTTP request dictionary."""
        method = request.get("method", "GET").upper()
        url = request.get("url", "")
        headers = request.get("headers", {})
        body = request.get("body", "")

        curl_parts = [f"curl -X {method}"]
        for k, v in headers.items():
            curl_parts.append(f"-H '{k}: {v}'")
        if body:
            if isinstance(body, dict):
                body_str = json.dumps(body)
            else:
                body_str = str(body)
            # escape single quotes for bash
            body_str = body_str.replace("'", "'\\''")
            curl_parts.append(f"-d '{body_str}'")
        curl_parts.append(f"'{url}'")

        curl_cmd = " \\\n  ".join(curl_parts)

        if RICH_AVAILABLE:
            from rich.syntax import Syntax

            console = Console(force_terminal=self.color_output)
            with console.capture() as capture:
                console.print(Syntax(curl_cmd, "bash", theme="monokai", word_wrap=True))
            self._log("info", f"cURL Command:\n{capture.get()}")
        else:
            self._log("info", f"cURL Command:\n{curl_cmd}")

    def screenshot(self, filename: str = "screenshot.png") -> None:
        """Takes a screenshot of the desktop and logs the save path."""
        try:
            from PIL import ImageGrab

            img = ImageGrab.grab()
            log_dir = self._get_log_directory()
            path = log_dir / filename
            img.save(path)
            self._log("info", f"Screenshot successfully captured and saved to {path}")
        except ImportError:
            self._log(
                "error",
                "Pillow is required for screenshot logging (pip install Pillow)",
            )
        except Exception as e:
            self._log("error", f"Failed to capture screenshot: {e}")

    # ------------------------------------------------------------------
    # Patch / Plugin helpers
    # ------------------------------------------------------------------

    def patch_fastapi(self, app: Any) -> None:
        """Attach FastLoggerMiddleware directly to an existing FastAPI app instance."""
        from .plugins.fastapi import patch_app

        patch_app(app, self)

    def patch_flask(self, app: Any) -> None:
        """Attach request/response logging hooks to an existing Flask app instance."""
        from .plugins.flask import patch_flask as _patch_flask

        _patch_flask(app, self)

    def patch_redis(self, client: Any) -> None:
        """Wrap a Redis client's execute_command to log every command with latency."""
        from .plugins.redis import patch_redis as _patch_redis

        _patch_redis(client, self)

    def patch_openai(self) -> None:
        """Monkey-patch openai to log model, tokens, latency, and cost per call."""
        from .plugins.openai import patch_openai as _patch_openai

        _patch_openai(self)

    def patch_celery(self, app: Any) -> None:
        """Connect FastLogger to Celery task signals for lifecycle logging."""
        from .plugins.celery import patch_celery as _patch_celery

        _patch_celery(app, self)

    def patch_requests(self) -> None:
        """Monkey-patches the requests library to automatically log all outgoing HTTP calls."""
        try:
            import requests

            if hasattr(requests.Session, "_fast_logger_patched") or hasattr(
                requests.Session, "_fast_logger_plugin_patched"
            ):
                return

            original_request = requests.Session.request

            def new_request(sess: Any, method: str, url: str, **kwargs: Any) -> Any:
                start = time.perf_counter()
                self._log("info", f"Network Request START: {method} {url}")
                try:
                    resp = original_request(sess, method, url, **kwargs)
                    elapsed = time.perf_counter() - start
                    self._log(
                        "info",
                        f"Network Request SUCCESS: {method} {url} [{resp.status_code}] ({elapsed:.3f}s)",
                    )
                    return resp
                except Exception as e:
                    elapsed = time.perf_counter() - start
                    self._log(
                        "error",
                        f"Network Request FAILED: {method} {url} - {str(e)} ({elapsed:.3f}s)",
                    )
                    raise

            requests.Session.request = new_request  # type: ignore
            setattr(requests.Session, "_fast_logger_patched", True)
            self._log(
                "info", "Requests library successfully patched for network logging."
            )
        except ImportError:
            self._log("error", "The 'requests' library is not installed.")

    # ------------------------------------------------------------------
    # Export helpers
    # ------------------------------------------------------------------

    def export_html(self, source: str, output: Optional[str] = None) -> str:
        """Export a recorded .fl session to a self-contained HTML report.

        Args:
            source: Path to the .fl session file.
            output: Output HTML path. Defaults to ``<source>.html``.

        Returns:
            Path to the generated HTML file.
        """
        from .export import export_html as _export_html

        out = output or (source.rsplit(".", 1)[0] + ".html")
        _export_html(source, out)
        self.info(f"HTML report exported to {out}")
        return out

    def export_markdown(self, source: str, output: Optional[str] = None) -> str:
        """Export a recorded .fl session to a Markdown report.

        Args:
            source: Path to the .fl session file.
            output: Output MD path. Defaults to ``<source>.md``.

        Returns:
            Path to the generated Markdown file.
        """
        from .export import export_markdown as _export_markdown

        out = output or (source.rsplit(".", 1)[0] + ".md")
        _export_markdown(source, out)
        self.info(f"Markdown report exported to {out}")
        return out

    # ------------------------------------------------------------------
    # Async timeline
    # ------------------------------------------------------------------

    def async_timeline(self, title: str) -> Any:
        """Async context manager to measure and log execution blocks as a timeline.

        Usage::

            async with logger.async_timeline("LLM call"):
                response = await openai_client.chat(...)
        """
        import contextlib

        @contextlib.asynccontextmanager  # type: ignore[arg-type]
        async def _ctx() -> Any:  # type: ignore[misc]
            start = time.perf_counter()
            self._log("info", f"Timeline [{title}] START")
            try:
                yield
            finally:
                elapsed = (time.perf_counter() - start) * 1000
                self._log("info", f"Timeline [{title}] END ({elapsed:.1f}ms)")

        return _ctx()

    @contextmanager
    def span(self, span_name: str) -> Generator[Any, None, None]:
        """Context manager for distributed OpenTelemetry tracing."""
        try:
            from opentelemetry import trace as otel_trace  # type: ignore

            tracer: Any = otel_trace.get_tracer(self.name)
        except ImportError:
            tracer = None

        # Outside the ``try``: an ImportError raised by the caller's own block
        # must not be taken for a missing opentelemetry.
        if tracer is None:
            yield None
            return
        with tracer.start_as_current_span(span_name) as span_obj:
            yield span_obj

    @contextmanager
    def timeline(self, title: str) -> Generator[None, None, None]:
        """Context manager to measure and log execution blocks as a timeline."""
        start = time.perf_counter()
        self._log("info", f"Timeline [{title}] START")
        try:
            yield
        finally:
            elapsed = time.perf_counter() - start
            self._log("info", f"Timeline [{title}] END ({elapsed:.3f}s)")

    def record(self, capacity: int = 1000) -> "FastLogger":
        """Start recording logs into memory for later saving."""
        self.info(f"Session recording started (capacity={capacity} logs)")
        if not hasattr(self, "_memory_handler"):
            from logging.handlers import MemoryHandler

            self._memory_handler = MemoryHandler(
                capacity, flushLevel=logging.CRITICAL + 10, target=None
            )
            self._memory_handler.setFormatter(JsonFormatter())
            self._memory_handler.setLevel(logging.DEBUG)
            if self._logger:
                self._logger.addHandler(self._memory_handler)
        return self

    def save(self, filepath: str = "bug.fl") -> None:
        """Save recorded logs to a file."""
        if hasattr(self, "_memory_handler"):
            with open(filepath, "w", encoding="utf-8") as f:
                for record in self._memory_handler.buffer:
                    f.write(self._memory_handler.format(record) + "\n")
            self.info(f"Session saved to {filepath}")
            self._memory_handler.buffer.clear()
        else:
            self.warning("No session recording active. Call logger.record() first.")

    def __enter__(self) -> "FastLogger":
        return self

    def __exit__(self, *_: Any) -> None:
        self.stop()


# ---------------------------------------------------------------------------
# Module-level convenience functions (unchanged public surface)
# ---------------------------------------------------------------------------


def setup_logger(name: str, **kwargs: Any) -> logging.Logger:
    """
    One-liner: return a configured :class:`logging.Logger`.

    Args:
        name:     Logger name.
        **kwargs: Forwarded to :class:`FastLogger`.
    """
    return FastLogger(name, **kwargs).get_logger()


def get_logger(name: str, **kwargs: Any) -> FastLogger:
    """
    Return a :class:`FastLogger` instance (fluent interface).

    Args:
        name:     Logger name.
        **kwargs: Forwarded to :class:`FastLogger`.
    """
    return FastLogger(name, **kwargs)


def quick_logger(name: str, level: str = "INFO") -> logging.Logger:
    """
    Minimal one-liner — sensible defaults, no config needed.

    Args:
        name:  Logger name.
        level: Logging level string.
    """
    return setup_logger(name, level=level)
