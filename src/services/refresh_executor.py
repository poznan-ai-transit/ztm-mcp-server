from __future__ import annotations

import logging
import traceback
from collections.abc import Callable
from multiprocessing import get_context
from multiprocessing.connection import Connection
from threading import Event
from typing import TypeVar

from logging_config import logger

T = TypeVar("T")


class RefreshStopped(Exception):
    """The service stopped while waiting for a refresh."""


class RefreshWorkerExited(RuntimeError):
    """The worker exited without returning a result."""


class _WorkerLogHandler(logging.Handler):
    def __init__(self, connection: Connection) -> None:
        super().__init__()
        self.connection = connection

    def emit(self, record: logging.LogRecord) -> None:
        details = record.__dict__.copy()
        details["msg"] = record.getMessage()
        details["args"] = None
        if record.exc_info:
            details["exc_text"] = logging.Formatter().formatException(record.exc_info)
        details["exc_info"] = None
        self.connection.send(("log", details))


def _serve(connection: Connection, level: int, initializer, initargs: tuple) -> None:
    logger.handlers = [_WorkerLogHandler(connection)]
    logger.setLevel(level)
    logger.propagate = False
    with connection:
        try:
            if initializer is not None:
                initializer(*initargs)
            while True:
                function, args = connection.recv()
                try:
                    value = function(*args)
                except Exception:
                    connection.send(("error", traceback.format_exc()))
                else:
                    connection.send(("result", value))
        except (EOFError, BrokenPipeError):
            return


class RefreshWorker:
    """One spawned process with an interruptible wait for refresh results."""

    def __init__(self, stop_event: Event, *, initializer=None, initargs: tuple = ()) -> None:
        self.stop_event = stop_event
        context = get_context("spawn")
        self.connection, child = context.Pipe()
        self.process = context.Process(
            target=_serve,
            args=(child, logger.getEffectiveLevel(), initializer, initargs),
        )
        try:
            if stop_event.is_set():
                raise RefreshStopped()
            self.process.start()
        except BaseException:
            self.connection.close()
            self.process.close()
            raise
        finally:
            child.close()

    def run(self, function: Callable[..., T], *args) -> T:
        if self.stop_event.is_set():
            raise RefreshStopped()
        try:
            self.connection.send((function, args))
            while not self.stop_event.is_set():
                if not self.connection.poll(0.1):
                    continue
                kind, value = self.connection.recv()
                if kind == "log":
                    logger.handle(logging.makeLogRecord(value))
                elif self.stop_event.is_set():
                    break
                elif kind == "error":
                    raise RuntimeError(value)
                else:
                    return value
        except (EOFError, OSError) as exc:
            raise RefreshWorkerExited("Refresh worker exited before sending a result") from exc
        raise RefreshStopped()

    def shutdown(self) -> None:
        self.connection.close()
        if self.process.is_alive():
            self.process.terminate()
            self.process.join(timeout=1)
            if self.process.is_alive():
                self.process.kill()
        self.process.join()
        self.process.close()

    def __enter__(self) -> RefreshWorker:
        return self

    def __exit__(self, *exc_info) -> None:
        self.shutdown()
