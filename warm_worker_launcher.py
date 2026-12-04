"""Warm standby launcher for Agni voice workers.

Why this exists
---------------
Starting ``python -m livekit_poc.audio_subscriber`` for every call pays for
the interpreter start and every heavy import (livekit, openai, elevenlabs,
deepgram, numpy, the app's DB/RAG modules ...) while the caller waits.

This launcher is started in advance by ``AgentSessionManager``.  It:

1. Pre-imports the third-party / app modules the real worker imports
   (found by reading the worker's source, not by importing it).
2. Creates a "ready" marker file and then idles, waiting for ONE line of
   JSON on stdin: ``{"env": {"AGNI_SESSION_...": "..."}}``.
3. Applies those variables to ``os.environ`` and runs the real worker
   module exactly as ``python -m`` would.

The worker module itself, and anything in its own package (``livekit_poc``),
is deliberately NOT imported early, so code there that reads
``AGNI_SESSION_*`` at import time still sees the real session values.

If the parent process dies before a session is assigned, stdin reaches EOF
and the launcher exits, so no orphan workers are left behind.

Environment (set by the manager):
    AGNI_WARM_TARGET      worker module, default livekit_poc.audio_subscriber
    AGNI_WARM_READY_FILE  marker file created once pre-loading is done
    AGNI_WARM_DEBUG=1     print modules that could not be pre-imported
"""

from __future__ import annotations

import ast
import importlib
import importlib.machinery
import importlib.util
import json
import os
import queue
import runpy
import sys
import threading
import time
from pathlib import Path

DEFAULT_TARGET = "livekit_poc.audio_subscriber"


def _log(message: str) -> None:
    print(f"[WARM] {message}", flush=True)


def _read_handoff(handoff: "queue.Queue[bytes | None]") -> None:
    """Block on stdin: first line = session config, EOF = parent is gone."""
    try:
        line = sys.stdin.buffer.readline()
    except Exception:
        line = b""

    handoff.put(line or None)


def _find_source(module_name: str) -> str | None:
    """Locate a module's .py file without importing it or its parents."""
    parts = module_name.split(".")
    search_path = None
    spec = None

    for index in range(len(parts)):
        fullname = ".".join(parts[: index + 1])
        spec = importlib.machinery.PathFinder.find_spec(fullname, search_path)

        if spec is None:
            return None

        search_path = spec.submodule_search_locations

    if spec is not None and spec.origin and spec.origin.endswith(".py"):
        return spec.origin

    return None


def _module_level_imports(tree: ast.AST):
    """Yield import statements that run at import time.

    Imports inside functions and classes are skipped: they are lazy on
    purpose and may pull in optional, heavy packages.
    """
    stack = list(ast.iter_child_nodes(tree))

    while stack:
        node = stack.pop()

        if isinstance(node, (ast.Import, ast.ImportFrom)):
            yield node
            continue

        if isinstance(
            node,
            (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda),
        ):
            continue

        stack.extend(ast.iter_child_nodes(node))


def _modules_to_preload(target: str) -> list[str]:
    source_path = _find_source(target)

    if source_path is None:
        return []

    own_package = target.split(".")[0]

    try:
        tree = ast.parse(Path(source_path).read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return []

    names: list[str] = []

    for node in _module_level_imports(tree):
        if isinstance(node, ast.Import):
            candidates = [alias.name for alias in node.names]

        elif node.level == 0 and node.module:
            candidates = [node.module]
            candidates += [
                f"{node.module}.{alias.name}"
                for alias in node.names
                if alias.name != "*"
            ]

        else:
            continue

        for name in candidates:
            top = name.split(".")[0]

            if top in {own_package, "__future__", "__main__"}:
                continue

            if name not in names:
                names.append(name)

    return names


def _preload(target: str) -> tuple[int, list[str]]:
    loaded = 0
    failed: list[str] = []

    for name in _modules_to_preload(target):
        try:
            # "from pkg import attr" also lists pkg.attr; only import it
            # when it really is a submodule.
            if "." in name and name.rsplit(".", 1)[0] in sys.modules:
                if importlib.util.find_spec(name) is None:
                    continue

            importlib.import_module(name)
            loaded += 1

        except Exception as exc:  # noqa: BLE001 - preload must never crash
            failed.append(f"{name} ({type(exc).__name__})")

    return loaded, failed


def main() -> int:
    started = time.monotonic()

    target = os.environ.get("AGNI_WARM_TARGET") or DEFAULT_TARGET
    ready_file = os.environ.get("AGNI_WARM_READY_FILE")

    handoff: "queue.Queue[bytes | None]" = queue.Queue()
    threading.Thread(
        target=_read_handoff,
        args=(handoff,),
        daemon=True,
        name="warm-handoff-reader",
    ).start()

    loaded, failed = _preload(target)

    if ready_file:
        try:
            Path(ready_file).write_text("ready", encoding="utf-8")
        except OSError:
            pass

    _log(
        f"standby ready | target={target} | preloaded={loaded} "
        f"| skipped={len(failed)} | {time.monotonic() - started:.2f}s"
    )

    if failed and os.environ.get("AGNI_WARM_DEBUG") == "1":
        _log("not preloaded: " + ", ".join(failed))

    line = handoff.get()

    if line is None:
        _log("parent closed the pipe before assignment; exiting")
        return 0

    try:
        config = json.loads(line.decode("ascii"))
        session_env = config.get("env", {})

        if not isinstance(session_env, dict):
            raise ValueError("'env' must be an object")

    except (ValueError, UnicodeDecodeError) as exc:
        _log(f"invalid session config ({exc}); exiting")
        return 2

    os.environ.update({str(k): str(v) for k, v in session_env.items()})

    if ready_file:
        try:
            Path(ready_file).unlink(missing_ok=True)
        except OSError:
            pass

    _log(
        f"session assigned after {time.monotonic() - started:.2f}s "
        f"standby | starting {target}"
    )

    runpy.run_module(target, run_name="__main__", alter_sys=True)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
