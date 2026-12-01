"""Local live dashboard for one worker. Reads the cache; never calls the coordinator.

``rhexas worker --dashboard`` serves this in a daemon thread. ``rhexas worker-dashboard``
serves it in its own process and attaches to a worker that is already running.
The bind address is 127.0.0.1 unless ``--dashboard-host`` says otherwise.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .images import cutout_jpeg, resolve_pixels
from .live import (
    LOG_NAME,
    PACE_MODES,
    Store,
    load_star,
    read_live_batch,
    read_log_tail,
    redact,
    sky_for,
    snapshot,
    status_snapshot,
)
from .present import (
    cycle_star,
    fresh_logs,
    mission_cands,
    mission_hist,
    mission_lc,
    mission_logs,
    mission_state,
    mode_event,
    sectors_payload,
)

_STATIC = Path(__file__).resolve().parent / "static"
_PORT_SPAN = 50
_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/img/triskelion.svg": ("img/triskelion.svg", "image/svg+xml"),
    "/img/favicon.svg": ("img/favicon.svg", "image/svg+xml"),
    "/img/favicon-32.png": ("img/favicon.svg", "image/svg+xml"),
    "/img/favicon-192.png": ("img/favicon.svg", "image/svg+xml"),
    "/favicon.ico": ("img/favicon.svg", "image/svg+xml"),
    "/sectors": ("sectors.html", "text/html; charset=utf-8"),
    "/vetting": ("vetting.html", "text/html; charset=utf-8"),
    "/batches": ("batches.html", "text/html; charset=utf-8"),
    "/discoveries": ("discoveries.html", "text/html; charset=utf-8"),
    "/candidates": ("candidates.html", "text/html; charset=utf-8"),
    "/review": ("review.html", "text/html; charset=utf-8"),
}


def dumps_safe(payload) -> bytes:
    """JSON for the browser. Tokens are redacted again on the way out."""
    try:
        text = json.dumps(payload, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        text = '{"version":1,"error":"state unreadable","candidates":[],"lifetime":{}}'
    return redact(text).encode("utf-8")


def fallback_resources(cfg) -> dict:
    """Numbers from config, used until the worker has written its own. No token."""
    from .live import public_coordinator_url
    worker = cfg.worker
    return {
        "procs": worker.procs,
        "threads": worker.threads,
        "priority": worker.priority,
        "max_cache_gb": worker.max_cache_gb,
        "queue_max": worker.queue_max,
        "min_free_gb": worker.min_free_gb,
        "coordinator_url": public_coordinator_url(worker.coordinator_url),
        "vetting_enabled": bool(getattr(getattr(cfg, "vetting", None), "enabled", False)),
        "vetting": {
            "enabled": bool(getattr(getattr(cfg, "vetting", None), "enabled", False)),
            "radius_arcsec": float(getattr(getattr(cfg, "vetting", None), "radius_arcsec", 15.0)),
            "timeout_s": float(getattr(getattr(cfg, "vetting", None), "timeout_s", 20.0)),
            "cache_max_mb": float(getattr(getattr(cfg, "vetting", None), "cache_max_mb", 200.0)),
        },
        "review": {
            "concurrent": bool(getattr(getattr(cfg, "review", None), "concurrent", True)),
            "blas_threads": int(getattr(getattr(cfg, "review", None), "blas_threads", 1)),
        },
        "processed_limit_gb": getattr(worker, "processed_limit_gb", 20.0),
    }


def resolve_bind(host: str | None, port: int | None) -> tuple[str, int]:
    """Default 127.0.0.1:8080. ``port`` 0 asks the OS for a free port."""
    chosen_host = (host or "").strip() or "127.0.0.1"
    chosen_port = 8080 if port is None else int(port)
    if not (0 <= chosen_port <= 65535):
        raise ValueError(f"dashboard port out of range: {chosen_port}")
    return chosen_host, chosen_port


def page_host(host: str) -> str:
    """Address a browser on this machine can open."""
    if host in {"0.0.0.0", "::", ""}:
        return "127.0.0.1"
    if ":" in host and not host.startswith("["):
        return f"[{host}]"
    return host


def _loopback(host: str) -> bool:
    return host in {"127.0.0.1", "localhost", "::1"}


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True
    # Leave the default False so a busy port stays busy and we can pick the next one.
    allow_reuse_address = False

    def __init__(self, server_address, handler):
        super().__init__(server_address, handler)
        self.dashboard_stop = threading.Event()


def bind_server(host: str, port: int, handler) -> tuple[DashboardServer, int]:
    """Bind ``port``, or the next free port in a short range. ``0`` is ephemeral."""
    if port == 0:
        httpd = DashboardServer((host, 0), handler)
        return httpd, int(httpd.server_address[1])
    last: Exception | None = None
    end = min(65535, port + _PORT_SPAN - 1)
    for candidate in range(port, end + 1):
        try:
            return DashboardServer((host, candidate), handler), candidate
        except OSError as exc:
            last = exc
    raise OSError(f"no free dashboard port from {port} to {end}") from last


def _static_bytes(name: str) -> bytes:
    root = _STATIC.resolve()
    path = (root / name).resolve()
    if path != root and root not in path.parents:
        raise FileNotFoundError(name)
    if not path.is_file():
        raise FileNotFoundError(name)
    data = path.read_bytes()
    if name.endswith(".html"):
        from rhexas import __version__
        data = data.replace(b"__APP_VERSION__", __version__.encode("ascii"))
    return data


def browser_url(host: str, port: int) -> str:
    """Page address with the app version in the query, so a new build is not a cached document."""
    from rhexas import __version__
    return f"http://{page_host(host)}:{port}/?v={__version__}"


class DashboardHooks:
    """Optional desktop services. The worker dashboard runs without them."""

    def __init__(self, setup=None, updates=None, mission_progress=None, science_shortlist=None,
                 coordinator_client=None):
        self.setup = setup
        self.updates = updates
        self.mission_progress = mission_progress
        self.science_shortlist = science_shortlist
        self.coordinator_client = coordinator_client


class SharedSnapshot:
    """One full snapshot build at a time; readers share the result briefly."""

    def __init__(self, *, max_age: float = 0.45):
        self._lock = threading.Lock()
        self._snap: dict | None = None
        self._at = 0.0
        self._max_age = max_age

    def get(self, cache: Path, fallback: dict | None) -> dict:
        now = time.time()
        with self._lock:
            if self._snap is not None and now - self._at < self._max_age:
                return self._snap
            self._snap = snapshot(cache, fallback=fallback)
            self._at = time.time()
            return self._snap


def make_handler(cache: Path, fallback: dict | None, services: DashboardHooks | None = None):
    cache = Path(cache)
    fallback = dict(fallback or {})
    services = services or DashboardHooks()
    vetting_on = bool(fallback.get("vetting_enabled"))
    shared_snap = SharedSnapshot()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            try:
                self._get()
            except Exception:
                self._try_send(500, b"error", "text/plain; charset=utf-8")

        def do_POST(self):
            try:
                self._post()
            except Exception:
                self._try_send(500, b"error", "text/plain; charset=utf-8")

        def do_PUT(self):
            self._try_send(405, b"read only", "text/plain; charset=utf-8")

        do_DELETE = do_PUT

        def _json(self, code: int, payload) -> None:
            self._send(code, dumps_safe(payload), "application/json; charset=utf-8")

        def _mission_progress(self) -> None:
            fetch = services.mission_progress
            if fetch is None:
                self._json(200, {"ok": False, "detail": "mission progress is not configured on this dashboard"})
                return
            try:
                payload = fetch()
            except Exception as exc:
                self._json(200, {"ok": False, "detail": str(exc)[:160]})
                return
            if isinstance(payload, dict):
                body = {"ok": True, **payload}
            else:
                body = {"ok": False, "detail": "unexpected coordinator response"}
            self._json(200, body)

        def _post(self):
            parts = urlsplit(self.path)
            path = parts.path or "/"
            if path == "/api/mode":
                self._post_mode()
                return
            if path == "/api/pause":
                self._post_pause()
                return
            if path == "/api/holdings/clear":
                self._post_clear()
                return
            if path == "/api/holdings/clear-finished":
                self._post_clear_finished()
                return
            if path == "/api/holdings/cap":
                self._post_cap()
                return
            if path == "/api/prefetch/sectors":
                self._post_sectors()
                return
            if path == "/api/retention/limit":
                self._post_retention_limit()
                return
            if path == "/api/retention/delete":
                self._post_retention_delete()
                return
            if path == "/api/setup/token":
                self._post_token()
                return
            if path == "/api/setup/device/start":
                self._post_device_start()
                return
            if path == "/api/setup/device/poll":
                self._post_device_poll()
                return
            if path == "/api/vetting/rerun":
                self._post_vetting_rerun()
                return
            if path == "/api/vetting/person-review":
                self._post_vetting_person_review()
                return
            if path == "/api/review/queue":
                self._post_review_queue()
                return
            if path == "/api/review/cancel":
                self._post_review_cancel()
                return
            self._drain()
            self._try_send(405, b"read only", "text/plain; charset=utf-8")

        def _read_json(self, limit: int):
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            raw = self._drain(limit=limit)
            if raw is None or ctype != "application/json":
                return None
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return None
            return data if isinstance(data, dict) else None

        def _post_mode(self):
            """Accept a picture-speed name and do not change the worker's load.

            Slow, Normal, and Realtime are stored in the browser. An older client
            may still post eco, live, or turbo. That name is remembered and is
            not applied to procs, threads, priority, or pause.
            """
            from .live import PACE_MODES
            from .visual import LEGACY_VISUAL, CYCLE_SECONDS
            data = self._read_json(256)
            raw = str(data.get("mode") or "").strip().lower() if data else ""
            visual = LEGACY_VISUAL.get(raw, raw)
            if visual not in CYCLE_SECONDS:
                self._try_send(400, b"mode must be slow, normal, or realtime", "text/plain; charset=utf-8")
                return
            if raw in PACE_MODES:
                try:
                    Store(cache).request_mode(raw)
                except Exception:
                    self._try_send(500, b"error", "text/plain; charset=utf-8")
                    return
            self._json(200, {"ok": True, "requested": visual, "effort": "unchanged"})

        def _post_pause(self):
            data = self._read_json(256)
            if data is None or "paused" not in data or not isinstance(data.get("paused"), bool):
                self._try_send(400, b'{"error":"paused must be true or false"}', "application/json; charset=utf-8")
                return
            try:
                paused = Store(cache).request_user_pause(data["paused"])
            except Exception:
                self._try_send(500, b"error", "text/plain; charset=utf-8")
                return
            self._json(200, {"ok": True, "paused": paused})

        def _post_token(self):
            gate = services.setup
            if gate is None:
                self._drain()
                self._json(404, {"error": "This page cannot save a token."})
                return
            data = self._read_json(4096)
            if data is None or "token" not in data:
                self._json(400, {"error": "Paste a token to continue."})
                return
            try:
                gate.save_pasted(data.get("token"))
            except Exception as exc:
                message = str(exc) if exc.__class__.__name__ == "TokenError" else "Could not save the token on this computer."
                self._json(400, {"error": message})
                return
            self._json(200, {"ok": True})

        def _post_device_start(self):
            gate = services.setup
            self._drain(limit=256)
            if gate is None:
                self._json(404, {"error": "Sign-in is not available on this page."})
                return
            try:
                payload = gate.begin_device()
            except Exception as exc:
                message = str(exc) if exc.__class__.__name__ == "DeviceError" else "Could not reach megarhexas.com. You can paste a token, or try again."
                self._json(502, {"error": message})
                return
            payload = dict(payload)
            payload["opened"] = _open_verification(payload.get("verification_uri"))
            self._json(200, payload)

        def _post_device_poll(self):
            gate = services.setup
            self._drain(limit=256)
            if gate is None:
                self._json(404, {"error": "Sign-in is not available on this page."})
                return
            try:
                payload = gate.poll_device()
            except Exception as exc:
                message = str(exc) if exc.__class__.__name__ == "DeviceError" else "Could not reach megarhexas.com. You can paste a token, or try again."
                self._json(502, {"error": message})
                return
            self._json(200, payload)

        def _drain(self, limit: int = 4096):
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return None
            if length < 0:
                return None
            if length > limit:
                self.rfile.read(length)
                return None
            if length == 0:
                return b""
            return self.rfile.read(length)

        def _get(self):
            parts = urlsplit(self.path)
            path = parts.path or "/"
            if path == "/events":
                query = parse_qs(parts.query)
                mode = (query.get("mode") or ["live"])[0]
                self._events(once="once" in query and "1" in query["once"], mode=mode)
                return
            if path == "/api/setup":
                gate = services.setup
                payload = gate.status() if gate is not None else {
                    "needs_token": False,
                    "signin": {"label": "Sign in with megarhexas.com"},
                }
                self._json(200, payload)
                return
            if path == "/api/update":
                board = services.updates
                if board is None:
                    from rhexas import __version__
                    payload = {"current": __version__, "offer": None}
                else:
                    payload = board.snapshot()
                self._json(200, payload)
                return
            if path == "/api/status":
                body = dumps_safe(status_snapshot(cache, fallback=fallback))
                self._send(200, body, "application/json; charset=utf-8")
                return
            if path == "/api/state":
                body = dumps_safe(shared_snap.get(cache, fallback))
                self._send(200, body, "application/json; charset=utf-8")
                return
            if path == "/api/mission":
                snap = shared_snap.get(cache, fallback)
                resources = snap.get("resources") if isinstance(snap.get("resources"), dict) else {}
                applied = str(resources.get("mode") or "live")
                if applied not in PACE_MODES:
                    applied = "live"
                star = cycle_star(snap)
                body = dumps_safe({
                    "state": mission_state(snap),
                    "lc": mission_lc(star) if isinstance(star, dict) else None,
                    "cands": mission_cands(snap),
                    "hist": mission_hist(snap),
                    "mode": mode_event(applied),
                    "sky_rev": snap.get("sky_rev") or "0:0",
                })
                self._send(200, body, "application/json; charset=utf-8")
                return
            if path == "/api/mission/progress":
                self._mission_progress()
                return
            if path == "/api/log":
                lines, size = read_log_tail(cache, limit=200)
                body = dumps_safe({"lines": lines, "size": size, "path": LOG_NAME})
                self._send(200, body, "application/json; charset=utf-8")
                return
            if path == "/sectors":
                try:
                    body = _static_bytes("sectors.html")
                except OSError:
                    self._send(404, b"not found", "text/plain; charset=utf-8")
                    return
                self._send(200, body, "text/html; charset=utf-8")
                return
            if path == "/api/holdings":
                self._json(200, self._holdings())
                return
            if path == "/api/retention":
                self._json(200, self._retention())
                return
            if path == "/api/sectors":
                snap = shared_snap.get(cache, fallback)
                body = dumps_safe(sectors_payload(snap, self.server.server_address[1]))
                self._send(200, body, "application/json; charset=utf-8")
                return
            if path == "/api/batches/catalog":
                from .batch_index import catalog

                self._json(200, catalog(cache, live_batch=read_live_batch(cache)))
                return
            if path == "/api/batches/view":
                from .batch_index import unit_view
                sector = self._query_int(parse_qs(parts.query), "sector")
                unit = self._query_int(parse_qs(parts.query), "unit")
                if sector is None or unit is None:
                    self._json(400, {"error": "sector and unit are required"})
                    return
                snap = shared_snap.get(cache, fallback)
                self._json(200, unit_view(cache, sector, unit, snap=snap))
                return
            if path == "/api/vetting":
                from .vetting.runner import status_payload
                self._json(200, status_payload(cache, vetting_on))
                return
            if path == "/api/vetting/detail":
                self._vetting_detail(parse_qs(parts.query))
                return
            if path == "/api/vetting/export":
                self._vetting_export(parse_qs(parts.query))
                return
            if path == "/api/review":
                self._review_status()
                return
            if path == "/api/review/detail":
                self._review_detail(parse_qs(parts.query))
                return
            if path in ("/api/detail", "/api/star"):
                self._star(parse_qs(parts.query), legacy=path == "/api/detail")
                return
            if path == "/api/sky":
                self._sky(parse_qs(parts.query))
                return
            if path == "/api/pixels":
                tic = (parse_qs(parts.query).get("tic") or ["0"])[0]
                try:
                    tic_i = int(tic)
                except ValueError:
                    tic_i = 0
                body = dumps_safe(resolve_pixels(cache, shared_snap.get(cache, fallback), tic_i))
                self._send(200, body, "application/json; charset=utf-8")
                return
            if path == "/api/cutout":
                self._cutout(parse_qs(parts.query))
                return
            if path.split("?", 1)[0] == "/candidates":
                from rhexas import __version__
                target = f"/vetting?v={__version__}"
                self.send_response(302)
                self.send_header("Location", target)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            spec = _FILES.get(path)
            if spec is None:
                self._send(404, b"not found", "text/plain; charset=utf-8")
                return
            try:
                body = _static_bytes(spec[0])
            except OSError:
                self._send(404, b"not found", "text/plain; charset=utf-8")
                return
            self._send(200, body, spec[1])

        def _query_int(self, query: dict, name: str):
            raw = (query.get(name) or [None])[0]
            if raw is None or raw == "":
                return None
            try:
                return int(raw)
            except (TypeError, ValueError):
                return None

        def _vetting_ids(self, source: dict):
            tic = source.get("tic") if not isinstance(source.get("tic"), list) else source.get("tic")
            sector = source.get("sector") if not isinstance(source.get("sector"), list) else source.get("sector")
            if isinstance(tic, list):
                tic = tic[0] if tic else None
            if isinstance(sector, list):
                sector = sector[0] if sector else None
            try:
                return int(tic), int(sector)
            except (TypeError, ValueError):
                return None, None

        def _vetting_detail(self, query: dict) -> None:
            from .vetting.runner import detail_payload
            tic, sector = self._query_int(query, "tic"), self._query_int(query, "sector")
            if tic is None or sector is None:
                self._json(400, {"available": False, "error": "tic and sector are required"})
                return
            self._json(200, detail_payload(cache, tic, sector, vetting_on))

        def _vetting_export(self, query: dict) -> None:
            from .vetting.runner import export_report
            tic, sector = self._query_int(query, "tic"), self._query_int(query, "sector")
            if tic is None or sector is None:
                self._json(400, {"ok": False, "error": "tic and sector are required"})
                return
            self._json(200, export_report(cache, tic, sector, vetting_on))

        def _post_vetting_rerun(self) -> None:
            from .vetting.runner import request_rerun
            data = self._read_json(400) or {}
            tic, sector = self._vetting_ids(data)
            if tic is None or sector is None:
                self._json(400, {"ok": False, "error": "tic and sector are required"})
                return
            self._json(200, request_rerun(cache, tic, sector, vetting_on))

        def _post_vetting_person_review(self) -> None:
            from .vetting.runner import save_person_review

            data = self._read_json(16_384) or {}
            tic, sector = self._vetting_ids(data)
            if tic is None or sector is None:
                self._json(400, {"ok": False, "error": "tic and sector are required"})
                return
            if "verdict" not in data:
                self._json(400, {"ok": False, "error": "verdict is required (or null to clear)"})
                return
            note = data.get("note")
            if note is not None and not isinstance(note, str):
                self._json(400, {"ok": False, "error": "note must be a string"})
                return
            payload = save_person_review(cache, tic, sector, data.get("verdict"), note=note or "")
            code = 400 if not payload.get("ok") else 200
            self._json(code, payload)

        def _review_hooks(self):
            from rhexas.config import ReviewConfig, VettingConfig

            fetch = getattr(services, "science_shortlist", None)
            factory = getattr(services, "coordinator_client", None)
            raw = fallback.get("vetting") if isinstance(fallback.get("vetting"), dict) else {}
            settings = VettingConfig(
                enabled=bool(raw.get("enabled", vetting_on)),
                radius_arcsec=float(raw.get("radius_arcsec", 15.0)),
                timeout_s=float(raw.get("timeout_s", 20.0)),
                cache_max_mb=float(raw.get("cache_max_mb", 200.0)),
            )
            raw_review = fallback.get("review") if isinstance(fallback.get("review"), dict) else {}
            review = ReviewConfig(
                concurrent=bool(raw_review.get("concurrent", True)),
                blas_threads=int(raw_review.get("blas_threads", 1)),
            )
            return fetch, factory, settings, review

        def _review_status(self) -> None:
            from .review.runner import ensure_runner, status_payload

            fetch, factory, settings, review = self._review_hooks()
            if factory:
                ensure_runner(cache, settings, review_settings=review, coordinator_factory=factory)
            self._json(200, status_payload(cache, fetch, settings, review))

        def _review_detail(self, query: dict) -> None:
            from .review.runner import detail_payload

            tic, sector = self._query_int(query, "tic"), self._query_int(query, "sector")
            if tic is None or sector is None:
                self._json(400, {"available": False, "error": "tic and sector are required"})
                return
            self._json(200, detail_payload(cache, tic, sector))

        def _post_review_queue(self) -> None:
            from .review.runner import ensure_runner, queue_from_request

            data = self._read_json(32_768) or {}
            items = data.get("candidates") or data.get("items") or []
            if not isinstance(items, list) or not items:
                self._json(400, {"ok": False, "error": "candidates list is required"})
                return
            normalized = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                try:
                    tic = int(item.get("tic"))
                    sector = int(item.get("sector"))
                except (TypeError, ValueError):
                    continue
                normalized.append({
                    "tic": tic,
                    "sector": sector,
                    "period": item.get("period"),
                    "t0": item.get("t0"),
                    "duration": item.get("duration"),
                    "depth": item.get("depth"),
                    "snr": item.get("snr"),
                    "sde": item.get("sde"),
                    "rank": item.get("rank"),
                    "ra": item.get("ra"),
                    "dec": item.get("dec"),
                })
            if not normalized:
                self._json(400, {"ok": False, "error": "no valid candidates"})
                return
            fetch, factory, settings, review = self._review_hooks()
            if factory:
                ensure_runner(cache, settings, review_settings=review, coordinator_factory=factory)
            self._json(200, queue_from_request(cache, normalized, settings, review, coordinator_factory=factory))

        def _post_review_cancel(self) -> None:
            from .review.runner import ensure_runner

            data = self._read_json(1024) or {}
            try:
                tic = int(data.get("tic"))
                sector = int(data.get("sector"))
            except (TypeError, ValueError):
                self._json(400, {"ok": False, "error": "tic and sector are required"})
                return
            _, factory, settings, review = self._review_hooks()
            runner = (
                ensure_runner(cache, settings, review_settings=review, coordinator_factory=factory)
                if factory else None
            )
            if runner is not None:
                runner.request_cancel(tic, sector)
            self._json(200, {"ok": True, "tic": tic, "sector": sector})

        def _star(self, query: dict, *, legacy: bool) -> None:
            tic_i = self._query_int(query, "tic")
            if tic_i is None:
                self._json(400, {"available": False, "missing": ["record"], "error": "tic is required"})
                return
            record = load_star(cache, tic_i, self._query_int(query, "sector"), self._query_int(query, "unit"))
            if legacy:
                record = dict(record)
                record["img"] = None
                record["transits"] = []
                record["star"] = {
                    "ra": record.get("ra"),
                    "dec": record.get("dec"),
                    "tmag": record.get("tmag"),
                }
                if record.get("available") and record.get("candidate"):
                    record["vet"] = {"verdict": "candidates, unverified"}
                elif record.get("available"):
                    record["vet"] = {"verdict": record.get("verdict")}
                else:
                    record["error"] = "not available"
            self._json(200, record)

        def _sky(self, query: dict) -> None:
            scope = str((query.get("scope") or ["sector"])[0] or "sector").lower()
            sector = None if scope == "all" else self._query_int(query, "sector")
            if scope != "all" and sector is None:
                batch = read_live_batch(cache)
                try:
                    sector = int(batch.get("sector") or 0) or None
                except (TypeError, ValueError):
                    sector = None
            self._json(200, sky_for(cache, sector))

        def _cutout(self, query: dict) -> None:
            try:
                tic = int((query.get("tic") or ["0"])[0])
                ra = float((query.get("ra") or ["nan"])[0])
                dec = float((query.get("dec") or ["nan"])[0])
            except (TypeError, ValueError):
                self._send(400, b"tic, ra, and dec are required", "text/plain; charset=utf-8")
                return
            try:
                body = cutout_jpeg(cache, tic, ra, dec)
            except Exception:
                body = None
            if not body:
                self._send(404, b"sky survey unavailable", "text/plain; charset=utf-8")
                return
            self._send(200, body, "image/jpeg")

        def _ev(self, name: str, payload) -> None:
            body = dumps_safe(payload)
            if name:
                self.wfile.write(b"event: " + name.encode("ascii") + b"\n")
            self.wfile.write(b"data: " + body + b"\n\n")

        def _events(self, *, once: bool, mode: str):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close" if once else "keep-alive")
            self.end_headers()
            sent_snapshot = False
            seen_logs: list = []
            seen = {}
            while True:
                try:
                    snap = shared_snap.get(cache, fallback)
                    if not sent_snapshot:
                        # The snapshot stays the first event so existing clients can poll one JSON object.
                        self.wfile.write(b"data: " + dumps_safe(snap) + b"\n\n")
                        sent_snapshot = True
                    resources = snap.get("resources") if isinstance(snap.get("resources"), dict) else {}
                    applied = str(resources.get("mode") or mode or "live")
                    if applied not in PACE_MODES:
                        applied = "live"
                    if applied != seen.get("mode"):
                        self._ev("mode", mode_event(applied))
                        seen["mode"] = applied
                    self._ev("state", mission_state(snap))
                    lines, _size = read_log_tail(cache, limit=400)
                    fresh = fresh_logs(seen_logs, lines)
                    if fresh:
                        self._ev("log", mission_logs(fresh))
                        seen_logs = list(lines)
                    cands = mission_cands(snap)
                    cand_key = tuple((row["tic"], row["score"]) for row in cands)
                    if cand_key != seen.get("cands"):
                        self._ev("cands", cands)
                        seen["cands"] = cand_key
                    hist = mission_hist(snap)
                    hist_key = (tuple(hist["sde"][0]), tuple(hist["snr"][0]))
                    if hist_key != seen.get("hist"):
                        self._ev("hist", hist)
                        seen["hist"] = hist_key
                    star = cycle_star(snap)
                    pointer = None if not isinstance(star, dict) or star.get("tic") is None else (
                        int(star["tic"]),
                        int(star.get("version") or 0),
                        star.get("sector"),
                        star.get("unit") if star.get("unit") is not None else star.get("unit_id"),
                    )
                    if pointer is not None and pointer != seen.get("star"):
                        self._ev("star", {
                            "tic": pointer[0],
                            "version": pointer[1],
                            "sector": pointer[2],
                            "unit": pointer[3],
                        })
                        seen["star"] = pointer
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    return
                except Exception:
                    return
                if once or self.server.dashboard_stop.wait(1.0):
                    self.close_connection = True
                    return

        def _worker_cfg(self):
            cap = fallback.get("max_cache_gb")
            queue_max = fallback.get("queue_max")
            min_free = fallback.get("min_free_gb")
            try:
                cap_gb = float(20 if cap is None else cap)
            except (TypeError, ValueError):
                cap_gb = 20.0
            try:
                queued = int(3 if queue_max is None else queue_max)
            except (TypeError, ValueError):
                queued = 3
            try:
                free_gb = float(5 if min_free is None else min_free)
            except (TypeError, ValueError):
                free_gb = 5.0
            return cap_gb, queued, free_gb

        def _holdings(self):
            from .holdings import holdings_view
            cap_gb, queued, free_gb = self._worker_cfg()
            return holdings_view(cache, configured_cap_gb=cap_gb, queue_max=queued, min_free_gb=free_gb)

        def _post_clear(self):
            from .holdings import clear_unit
            data = self._read_json(256)
            if not data or data.get("assignment_id") is None:
                self._json(400, {"ok": False, "error": "assignment_id is required"})
                return
            try:
                aid = int(data["assignment_id"])
            except (TypeError, ValueError):
                self._json(400, {"ok": False, "error": "assignment_id is required"})
                return
            result = clear_unit(cache, aid)
            self._json(200 if result.get("ok") else 409, result)

        def _post_clear_finished(self):
            from .holdings import clear_finished
            self._drain(limit=256)
            self._json(200, clear_finished(cache))

        def _post_cap(self):
            from .holdings import write_cap_gb
            data = self._read_json(256)
            if not data or data.get("max_cache_gb") is None:
                self._json(400, {"ok": False, "error": "max_cache_gb is required"})
                return
            try:
                cap = write_cap_gb(cache, float(data["max_cache_gb"]))
            except (TypeError, ValueError):
                self._json(400, {"ok": False, "error": "storage cap must be greater than 0"})
                return
            self._json(200, {"ok": True, "max_cache_gb": cap})

        def _retention(self):
            from .retention import active_sectors, maybe_enforce, processed_limit_gb, usage
            configured = fallback.get("processed_limit_gb")
            try:
                configured = float(configured) if configured is not None else None
            except (TypeError, ValueError):
                configured = None
            maybe_enforce(cache, configured, active=active_sectors(cache))
            return usage(cache, configured)

        def _post_sectors(self):
            from .holdings import write_download_sectors
            data = self._read_json(4096)
            if data is None or "sectors" not in data:
                self._json(400, {"ok": False, "error": "sectors is required"})
                return
            try:
                chosen = write_download_sectors(cache, data.get("sectors"))
            except ValueError as exc:
                self._json(400, {"ok": False, "error": str(exc)})
                return
            self._json(200, {"ok": True, "sectors": chosen})

        def _post_retention_limit(self):
            from .retention import active_sectors, enforce, write_processed_limit_gb
            data = self._read_json(256)
            if not data or data.get("processed_limit_gb") is None:
                self._json(400, {"ok": False, "error": "processed_limit_gb is required"})
                return
            try:
                limit = write_processed_limit_gb(cache, float(data["processed_limit_gb"]))
            except (TypeError, ValueError):
                self._json(400, {"ok": False, "error": "processed limit must be greater than 0"})
                return
            outcome = enforce(cache, limit, active=active_sectors(cache))
            self._json(200, {"ok": True, "processed_limit_gb": limit, "deleted": outcome.get("deleted") or []})

        def _post_retention_delete(self):
            from .retention import active_sectors, delete_sector
            data = self._read_json(256)
            if not data or data.get("sector") is None:
                self._json(400, {"ok": False, "error": "sector is required"})
                return
            try:
                sector = int(data["sector"])
            except (TypeError, ValueError):
                self._json(400, {"ok": False, "error": "sector is required"})
                return
            result = delete_sector(cache, sector, active=active_sectors(cache))
            self._json(200 if result.get("ok") else 409, result)

        def _send(self, code: int, body: bytes, content_type: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _try_send(self, code: int, body: bytes, content_type: str) -> None:
            try:
                self._send(code, body, content_type)
            except OSError:
                return

    return Handler


def _open_verification(uri) -> bool:
    """Open the sign-in page from the app, not from a delayed page script.

    A click handler that awaits the start call loses the user-gesture flag, so
    ``window.open`` is blocked. ``webbrowser`` is not.
    """
    if not isinstance(uri, str) or not uri.startswith(("https://", "http://")):
        return False
    try:
        return bool(webbrowser.open(uri))
    except Exception:
        return False


def _open_browser(url: str) -> None:
    try:
        webbrowser.open(url)
    except Exception as exc:
        print(f"could not open a browser for {url}: {exc}", flush=True)


def _announce(host: str, requested: int, chosen: int, url: str) -> None:
    print(f"worker dashboard {url}  (bind {host}:{chosen})", flush=True)
    if requested and chosen != requested:
        print(f"port {requested} was busy; using {chosen}", flush=True)
    if not _loopback(host):
        print("this dashboard is reachable from other machines on that address", flush=True)


def _polite() -> None:
    try:
        import psutil
        psutil.Process().nice(psutil.IDLE_PRIORITY_CLASS if os.name == "nt" else 19)
    except Exception:
        pass


def launch_in_thread(cache: Path, *, host: str | None, port: int | None, open_browser: bool,
                     fallback: dict | None = None, services: DashboardHooks | None = None) -> str:
    """Start the dashboard beside the worker. Returns the URL opened in the browser."""
    bind_host, requested = resolve_bind(host, port)
    httpd, chosen = bind_server(bind_host, requested, make_handler(cache, fallback, services))
    url = browser_url(bind_host, chosen)

    def _run() -> None:
        try:
            httpd.serve_forever(poll_interval=0.5)
        except Exception:
            return

    threading.Thread(target=_run, name="rhexas-worker-dashboard", daemon=True).start()
    _announce(bind_host, requested, chosen, url)
    if open_browser:
        _open_browser(url)
    return url


def run_attached(cfg, args) -> int:
    """``rhexas worker-dashboard``. Reads the cache only; the token is cleared before that."""
    import os
    from dataclasses import replace

    from .loop import cache_dir, resolve_worker

    env = {
        key: value for key, value in os.environ.items()
        if key not in {"RHEXAS_WORKER_TOKEN", "RHEXAS_WORKER_TOKEN_FILE"}
    }
    cfg = resolve_worker(
        cfg,
        coordinator=getattr(args, "coordinator", None),
        token="",
        token_file="",
        procs=getattr(args, "procs", None),
        threads=getattr(args, "threads", None),
        priority=getattr(args, "priority", None),
        max_cache_gb=getattr(args, "max_cache_gb", None),
        cache_dir_value=getattr(args, "cache_dir", None),
        environ=env,
    )
    cfg = replace(cfg, worker=replace(cfg.worker, token="", token_file=""))
    try:
        from .vetting.runner import ensure_runner
        ensure_runner(cache_dir(cfg), cfg.vetting)
    except Exception as exc:
        print(f"vetting did not start ({exc})", flush=True)
    return serve(
        cache_dir(cfg),
        host=getattr(args, "dashboard_host", None),
        port=getattr(args, "dashboard_port", None),
        open_browser=not getattr(args, "no_browser", False),
        fallback=fallback_resources(cfg),
    )


def serve(cache: Path, *, host: str | None, port: int | None, open_browser: bool,
          fallback: dict | None = None) -> int:
    """Block on the dashboard until Ctrl+C. Used by ``rhexas worker-dashboard``."""
    _polite()
    bind_host, requested = resolve_bind(host, port)
    try:
        httpd, chosen = bind_server(bind_host, requested, make_handler(cache, fallback))
    except OSError as exc:
        print(f"rhexas worker-dashboard: {exc}", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"rhexas worker-dashboard: {exc}", file=sys.stderr)
        return 2
    url = browser_url(bind_host, chosen)
    _announce(bind_host, requested, chosen, url)
    if open_browser:
        _open_browser(url)
    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\nworker dashboard stopped", flush=True)
        return 0
    finally:
        httpd.dashboard_stop.set()
        httpd.server_close()
    return 0
