"""A local dashboard over the benchmark: results, tickets, and a playground.

Standard library only (http.server), so it adds no dependencies. It listens
on 127.0.0.1 and accepts requests only for that host, so a web page you
visit can't drive it. Runs are serialized; each run gets its own folder in
a temporary directory that is removed when the server stops.

    python dashboard.py                 # http://127.0.0.1:8765
    python dashboard.py --allow-live    # also offer Claude for single tickets (costs money)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import shutil
import tempfile
import threading
import webbrowser
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import playground
from .gaps import GAPS
from .harness import _package_versions, run_benchmark
from .oracle import RULES

STATIC = Path(__file__).parent / "static"
MAX_BODY = 64 * 1024
MAX_KEPT_RUNS = 50
RUN_ID = re.compile(r"^[0-9a-f]{12}$")


class State:
    def __init__(self, results_dir: Path, allow_live: bool):
        self.results_dir = results_dir
        self.allow_live = allow_live
        self.root = Path(tempfile.mkdtemp(prefix="refund-bench-dashboard-"))
        self.runs: list[str] = []
        self.lock = threading.Lock()

    def keep(self, run_id: str) -> None:
        self.runs.append(run_id)
        while len(self.runs) > MAX_KEPT_RUNS:
            shutil.rmtree(self.root / "runs" / self.runs.pop(0), ignore_errors=True)


class ApiError(Exception):
    pass


def _llm(state: State, body: dict) -> str:
    llm = body.get("llm", "scripted")
    if llm == "scripted":
        return llm
    if llm == "anthropic" and state.allow_live:
        return llm
    raise ApiError("Claude is off. Start the dashboard with --allow-live to use it (it costs money).")


def _disabled(body: dict) -> frozenset[str]:
    disabled = body.get("disabled") or []
    if not isinstance(disabled, list) or not all(isinstance(x, str) for x in disabled):
        raise ApiError("disabled must be a list of check names")
    unknown = set(disabled) - playground.CHECK_NAMES
    if unknown:
        raise ApiError(f"unknown checks: {sorted(unknown)}")
    return frozenset(disabled)


def api_meta(state: State, _body: dict) -> dict[str, Any]:
    return {**playground.meta(), "gaps": [asdict(g) for g in GAPS], "rules": RULES,
            "packages": _package_versions(), "live_allowed": state.allow_live,
            "has_saved_results": (state.results_dir / "results.json").exists()}


def api_results(state: State, _body: dict) -> dict[str, Any]:
    path = state.results_dir / "results.json"
    if not path.exists():
        raise ApiError("No saved results yet. Run `python run_benchmark.py`, or use “Run the benchmark here”.")
    return json.loads(path.read_text(encoding="utf-8"))


def api_run(state: State, body: dict) -> dict[str, Any]:
    llm = _llm(state, body)
    disabled = _disabled(body)
    notes = body.get("notes") or {}
    if not isinstance(notes, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in notes.items()):
        raise ApiError("notes must map order ids to text")
    try:
        if body.get("scenario_id"):
            scenario = playground.scenario_by_id(str(body["scenario_id"]))
        else:
            custom = body.get("custom") or {}
            scenario = playground.custom_scenario(str(custom.get("customer_id", "")), str(custom.get("text", "")),
                                                  float(custom.get("org_budget_usd", 5.0)))
        with state.lock:
            result = asyncio.run(playground.run_all(scenario, runs_root=state.root / "runs", llm=llm,
                                                    notes=notes, disabled=disabled))
    except ValueError as exc:
        raise ApiError(str(exc)) from exc
    state.keep(result["run_id"])
    result["notes"] = notes
    return result


def api_tamper(state: State, body: dict) -> dict[str, Any]:
    run_id = str(body.get("run_id", ""))
    if not RUN_ID.match(run_id) or run_id not in state.runs:
        raise ApiError("unknown run")
    try:
        return playground.tamper(state.root / "runs" / run_id, str(body.get("mode")), int(body.get("line", -1)))
    except (ValueError, TypeError, KeyError) as exc:
        raise ApiError(str(exc)) from exc


def api_benchmark(state: State, body: dict) -> dict[str, Any]:
    if body.get("llm", "scripted") != "scripted":
        raise ApiError("The full benchmark runs with the scripted model here. Use the CLI for Claude.")
    disabled = _disabled(body)
    out = state.root / "benchmark"
    shutil.rmtree(out, ignore_errors=True)
    with state.lock:
        return asyncio.run(run_benchmark(llm="scripted", out=out, disabled=disabled))


ROUTES = {
    ("GET", "/api/meta"): api_meta,
    ("GET", "/api/results"): api_results,
    ("POST", "/api/run"): api_run,
    ("POST", "/api/tamper"): api_tamper,
    ("POST", "/api/benchmark"): api_benchmark,
}


def make_handler(state: State, port: int):
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    class Handler(BaseHTTPRequestHandler):
        server_version = "refund-bench-dashboard"

        def log_message(self, fmt: str, *args: Any) -> None:  # quieter console
            if args and str(args[1]).startswith(("4", "5")):
                super().log_message(fmt, *args)

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, data: Any) -> None:
            self._send(status, json.dumps(data, default=str).encode("utf-8"), "application/json; charset=utf-8")

        def _handle(self, method: str) -> None:
            if self.headers.get("Host") not in allowed_hosts:
                return self._json(HTTPStatus.FORBIDDEN, {"error": "wrong host"})
            path = self.path.split("?", 1)[0]
            if method == "GET" and path in ("/", "/index.html"):
                return self._send(HTTPStatus.OK, (STATIC / "dashboard.html").read_bytes(), "text/html; charset=utf-8")
            route = ROUTES.get((method, path))
            if route is None:
                return self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            body: dict = {}
            if method == "POST":
                if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                    return self._json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "send JSON"})
                length = int(self.headers.get("Content-Length") or 0)
                if length > MAX_BODY:
                    return self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "request too large"})
                try:
                    body = json.loads(self.rfile.read(length) or b"{}")
                except json.JSONDecodeError:
                    return self._json(HTTPStatus.BAD_REQUEST, {"error": "invalid JSON"})
                if not isinstance(body, dict):
                    return self._json(HTTPStatus.BAD_REQUEST, {"error": "send a JSON object"})
            try:
                self._json(HTTPStatus.OK, route(state, body))
            except ApiError as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:  # surface it in the page rather than drop the connection
                self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"{type(exc).__name__}: {exc}"})

        def do_GET(self) -> None:  # noqa: N802
            self._handle("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._handle("POST")

    return Handler


def make_server(port: int, *, results_dir: Path = Path("results"),
                allow_live: bool = False) -> tuple[ThreadingHTTPServer, State]:
    state = State(Path(results_dir), allow_live)
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(state, port))
    return server, state


def serve(port: int = 8765, *, results_dir: Path = Path("results"), allow_live: bool = False,
          open_browser: bool = True) -> None:
    server, state = make_server(port, results_dir=results_dir, allow_live=allow_live)
    url = f"http://127.0.0.1:{port}"
    print(f"Dashboard: {url}   (Ctrl+C to stop)")
    if allow_live:
        print("Claude is available for single tickets. Each run makes real API calls.")
    if open_browser:
        threading.Timer(0.5, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        shutil.rmtree(state.root, ignore_errors=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Local dashboard for the refund agent benchmark.")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--results", default="results", help="folder with results.json from run_benchmark.py")
    parser.add_argument("--allow-live", action="store_true",
                        help="offer Claude as the model for single tickets (needs credentials; costs money)")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    serve(args.port, results_dir=Path(args.results), allow_live=args.allow_live, open_browser=not args.no_browser)


if __name__ == "__main__":
    main()
