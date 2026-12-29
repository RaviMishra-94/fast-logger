from typing import Any
import time


def patch(logger: Any) -> None:
    try:
        from sqlalchemy import event  # type: ignore
        from sqlalchemy.engine import Engine  # type: ignore

        if getattr(Engine, "_fast_logger_plugin_patched", False):
            return

        @event.listens_for(Engine, "before_cursor_execute")
        def before_cursor_execute(
            conn: Any,
            cursor: Any,
            statement: str,
            parameters: Any,
            context: Any,
            executemany: bool,
        ) -> None:
            conn.info.setdefault("query_start_time", []).append(time.perf_counter())
            logger.sql(statement, level="DEBUG")

        @event.listens_for(Engine, "after_cursor_execute")
        def after_cursor_execute(
            conn: Any,
            cursor: Any,
            statement: str,
            parameters: Any,
            context: Any,
            executemany: bool,
        ) -> None:
            times = conn.info.get("query_start_time", [])
            if not times:
                return
            start_time = times.pop(-1)
            elapsed = (time.perf_counter() - start_time) * 1000
            logger.debug(f"Query executed in {elapsed:.2f}ms")

        @event.listens_for(Engine, "handle_error")
        def handle_error(exception_context: Any) -> None:
            conn = getattr(exception_context, "connection", None)
            if conn is not None:
                times = conn.info.get("query_start_time", [])
                if times:
                    times.pop(-1)

        setattr(Engine, "_fast_logger_plugin_patched", True)
        logger.info(
            "Plugin 'sqlalchemy' active: Attached to sqlalchemy.engine.Engine events"
        )
    except ImportError:
        logger.warning("Plugin 'sqlalchemy' failed: 'sqlalchemy' library not found.")
