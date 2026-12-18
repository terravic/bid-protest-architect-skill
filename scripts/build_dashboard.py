#!/usr/bin/env python3
"""
Standalone Dashboard Builder & Live SSE Server (build_dashboard.py)

Compiles empirical procurement audit data from any user-supplied directory or
file list into a standalone interactive HTML dashboard (`dashboard.html`)
adhering to DESIGN.md, with native host OS theme detection and optional
HTTP + Server-Sent Events (SSE) live streaming.
"""

import argparse
import json
import math
import os
import platform
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.abspath(os.path.join(SCRIPT_DIR, ".."))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from scripts.bid_protest_analyzer import BidProtestAnalyzer
from scripts.corpus_indexer import (
    DEFAULT_DATA_DIR,
    SUPPORTED_EXTENSIONS,
    configure_safe_stdio,
    derive_short_name,
    parse_dollar_amount,
    parse_flexible_date,
    resolve_cli_data_dir,
)
from scripts.search_diagnostics import (
    LocalCorpusEngine,
    evaluate_diagnostics,
)

TEMPLATE_PATH = os.path.join(ROOT_DIR, "resources", "templates", "dashboard_template.html")
MAX_ANALYZE_BODY_BYTES = 25 * 1024 * 1024
_SERVER_THEME_TTL_SECS = 30.0


def _detect_macos_theme() -> str:
    proc = subprocess.run(
        ["defaults", "read", "-g", "AppleInterfaceStyle"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=2,
    )
    return "dark" if "dark" in proc.stdout.lower() else "light"


def _detect_windows_theme() -> str:
    import winreg  # type: ignore

    personalize_subkey = "\\".join(["Software", "Windows", "CurrentVersion", "Themes", "Personalize"])
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, personalize_subkey) as key:
        use_light_theme, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
    return "light" if int(use_light_theme) == 1 else "dark"


def _detect_linux_theme() -> str:
    if "dark" in os.environ.get("GTK_THEME", "").lower():
        return "dark"

    for cmd in (
        ["gsettings", "get", "org.gnome.desktop.interface", "color-scheme"],
        ["gsettings", "get", "org.gnome.desktop.interface", "gtk-theme"],
    ):
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=2,
            )
            if proc.returncode == 0 and "dark" in proc.stdout.lower():
                return "dark"
        except Exception:
            pass

    kde_cfg = os.path.expanduser("~/.config/kdeglobals")
    if os.path.isfile(kde_cfg):
        with open(kde_cfg, "r", encoding="utf-8", errors="ignore") as f:
            if "dark" in f.read().lower():
                return "dark"
    return "light"


def detect_host_system_theme() -> str:
    """Queries native OS dark/light preference as headless webview fallback (DESIGN.md Sec. 3)."""
    sys_name = platform.system().lower()
    try:
        if sys_name == "darwin":
            return _detect_macos_theme()
        if sys_name == "windows":
            return _detect_windows_theme()
        return _detect_linux_theme()
    except Exception:
        return "light"


_STRICT_PRICE_RE = re.compile(
    r"^\$?\s*(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?\s*(?:million|billion|m|b|k)?$",
    re.IGNORECASE,
)
_STRICT_DATE_RE = re.compile(
    r"^(?:20\d{2}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])|"
    r"(?:0?[1-9]|1[0-2])/(?:0?[1-9]|[12]\d|3[01])/20\d{2}|"
    r"(?:January|February|March|April|May|June|July|August|September|October|November|December|"
    r"Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.?\s+\d{1,2},?\s+20\d{2})$",
    re.IGNORECASE,
)


def _parse_override_price(raw: Any, field_name: str) -> Optional[float]:
    if raw is None:
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        if not math.isfinite(raw) or raw < 0:
            raise ValueError(f"{field_name} must be a finite non-negative number")
        return float(raw)
    if not isinstance(raw, str):
        raise ValueError(f"{field_name} must be a string or finite non-negative number")
    text = raw.strip()
    if not text:
        return None
    if text.startswith("-"):
        raise ValueError(f"{field_name} must be non-negative")
    if not _STRICT_PRICE_RE.fullmatch(text):
        raise ValueError(f"Invalid currency value for {field_name}: {raw!r}")
    parsed = parse_dollar_amount(text if "$" in text else f"${text}")
    if parsed is None:
        raise ValueError(f"Invalid currency value for {field_name}: {raw!r}")
    return parsed


def _optional_override_str(overrides: Dict[str, Any], key: str) -> str:
    raw = overrides.get(key)
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError(f"Override '{key}' must be a string")
    return raw.strip()


def _apply_ui_overrides(procurement_index: Dict[str, Any], overrides: Dict[str, Any]) -> None:
    """Applies validated UI metadata overrides onto an extracted procurement index."""
    sol_id = _optional_override_str(overrides, "solicitation_id")
    if sol_id:
        procurement_index["solicitation_id"] = sol_id

    offerors = procurement_index.setdefault("offerors", {})
    prot = offerors.setdefault("protester", {"name": "Protester Offeror", "short_name": "Protester"})
    awd = offerors.setdefault("awardee", {"name": "Awardee Offeror", "short_name": "Awardee"})

    for role_key, party in (("protester", prot), ("awardee", awd)):
        name_val = _optional_override_str(overrides, f"{role_key}_name")
        if name_val:
            party["name"] = name_val
            party["short_name"] = derive_short_name(name_val)
        price_val = _parse_override_price(overrides.get(f"{role_key}_price"), f"{role_key}_price")
        if price_val is not None:
            party["evaluated_price"] = price_val

    deb_end_text = _optional_override_str(overrides, "debriefing_concluded")
    if deb_end_text:
        iso_end = parse_flexible_date(deb_end_text) if _STRICT_DATE_RE.fullmatch(deb_end_text) else None
        if not iso_end:
            raise ValueError(f"Invalid date for debriefing_concluded: {deb_end_text!r}")
        deb = procurement_index.setdefault("debriefing", {})
        tl = procurement_index.setdefault("timeline", {})
        deb["answers_delivered"] = iso_end
        tl["answers_delivered"] = iso_end
        if not deb.get("received_date"):
            deb["received_date"] = iso_end
            tl["debriefing_received"] = iso_end


def compute_dashboard_payload(
    data_dir: Optional[str] = DEFAULT_DATA_DIR,
    file_paths: Optional[List[str]] = None,
    grounds_json: Optional[str] = None,
    index_json: Optional[str] = None,
    in_memory_docs: Optional[Dict[str, str]] = None,
    overrides: Optional[Dict[str, Any]] = None,
    role_overrides: Optional[Dict[str, str]] = None,
    system_theme: Optional[str] = None,
) -> Dict[str, Any]:
    """Runs the complete indexing, 8-ground audit, deadline, and retrieval pipeline."""
    analyzer = BidProtestAnalyzer(
        data_dir=None if in_memory_docs is not None else data_dir,
        file_paths=None if in_memory_docs is not None else file_paths,
        grounds_override_path=grounds_json,
        index_override_path=index_json,
    )
    if in_memory_docs is not None:
        analyzer.load_from_memory(in_memory_docs, role_overrides=role_overrides)
    else:
        analyzer.load_corpus()

    if overrides:
        _apply_ui_overrides(analyzer.procurement_index, overrides)

    grounds = analyzer.run_investigation()
    deadlines = analyzer.get_deadlines()
    diagnostics = evaluate_diagnostics(LocalCorpusEngine(documents=analyzer.corpus_files))

    return {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "system_theme": system_theme if system_theme is not None else detect_host_system_theme(),
        "procurement_index": analyzer.procurement_index,
        "grounds": [g.to_dict() for g in grounds],
        "taxonomy_audit": analyzer.taxonomy_audit,
        "deadlines": deadlines,
        "search_diagnostics": diagnostics,
    }


def render_dashboard_html(
    data_dir: Optional[str] = DEFAULT_DATA_DIR,
    file_paths: Optional[List[str]] = None,
    grounds_json: Optional[str] = None,
    index_json: Optional[str] = None,
    system_theme: Optional[str] = None,
) -> str:
    """Renders standalone dashboard HTML string with embedded empirical audit payload."""
    try:
        with open(TEMPLATE_PATH, "r", encoding="utf-8") as f:
            template_html = f.read()
    except FileNotFoundError as exc:
        raise FileNotFoundError(
            "Dashboard template missing at resources/templates/dashboard_template.html"
        ) from exc

    payload = compute_dashboard_payload(
        data_dir=data_dir,
        file_paths=file_paths,
        grounds_json=grounds_json,
        index_json=index_json,
        system_theme=system_theme,
    )

    serialized = (
        json.dumps(payload, ensure_ascii=True, allow_nan=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )
    return template_html.replace("__DASHBOARD_DATA_JSON__", serialized)


def atomic_write_text(output_path: str, content: str) -> None:
    """Atomically writes text to output_path via a same-directory temp file and os.replace."""
    abs_out = os.path.abspath(output_path)
    out_dir = os.path.dirname(abs_out)
    os.makedirs(out_dir, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=out_dir,
            prefix=".dashboard_",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_path = tf.name
            tf.write(content)
            tf.flush()
        if os.name != "nt":
            os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, abs_out)
    except Exception:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def _validate_port(port: int, min_port: int = 1) -> int:
    if isinstance(port, bool) or not isinstance(port, int) or not (min_port <= port <= 65535):
        raise ValueError(f"--port must be between {min_port} and 65535, got {port!r}")
    return port


def _snapshot_corpus_state(
    data_dir: Optional[str],
    file_paths: Optional[List[str]],
    extra_paths: Tuple[Optional[str], ...],
    exclude_paths: Tuple[Optional[str], ...] = (),
) -> Tuple[float, int, int]:
    """Returns (max_mtime, file_count, total_size) across corpus, override, and template inputs."""
    latest = 0.0
    file_count = 0
    total_size = 0
    excluded = {os.path.normcase(os.path.abspath(p)) for p in exclude_paths if p}

    def _record_stat(st: os.stat_result) -> None:
        nonlocal latest, file_count, total_size
        latest = max(latest, st.st_mtime)
        file_count += 1
        total_size += st.st_size

    def _record_file(path: str) -> None:
        if os.path.normcase(os.path.abspath(path)) in excluded:
            return
        try:
            st = os.stat(path)
        except OSError:
            return
        if stat.S_ISREG(st.st_mode):
            _record_stat(st)

    def _record_path(path: Optional[str]) -> None:
        if not path:
            return
        if os.path.normcase(os.path.abspath(path)) in excluded:
            return
        try:
            st = os.stat(path)
        except OSError:
            return
        if stat.S_ISREG(st.st_mode):
            _record_stat(st)
        elif stat.S_ISDIR(st.st_mode):
            for root, _, files in os.walk(path):
                for fn in files:
                    if fn.lower().endswith(SUPPORTED_EXTENSIONS):
                        _record_file(os.path.join(root, fn))

    _record_path(data_dir)
    for fp in file_paths or []:
        _record_path(fp)
    for extra in extra_paths:
        if extra:
            _record_file(extra)
    return (latest, file_count, total_size)


class _HttpRequestError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _reject_nonstandard_json_constant(token: str) -> None:
    raise _HttpRequestError(400, f"Invalid JSON numeric constant: {token}")


def _parse_analyze_payload(raw_body: str) -> Tuple[Dict[str, str], Dict[str, str], Optional[Dict[str, Any]]]:
    try:
        req = json.loads(raw_body, parse_constant=_reject_nonstandard_json_constant)
    except json.JSONDecodeError as exc:
        raise _HttpRequestError(400, f"Malformed JSON body: {exc.msg}") from exc

    if not isinstance(req, dict):
        raise _HttpRequestError(400, "Request body must be a JSON object")

    docs_list = req.get("documents")
    if not isinstance(docs_list, list):
        raise _HttpRequestError(400, "'documents' must be a JSON array")

    docs_map: Dict[str, str] = {}
    role_overrides: Dict[str, str] = {}
    for idx, entry in enumerate(docs_list):
        if not isinstance(entry, dict):
            raise _HttpRequestError(400, f"documents[{idx}] must be a JSON object")
        fname = entry.get("filename")
        content = entry.get("content")
        if not isinstance(fname, str) or not fname.strip() or not isinstance(content, str):
            raise _HttpRequestError(
                400, f"documents[{idx}] requires non-empty string 'filename' and string 'content'"
            )
        docs_map[fname] = content
        role = entry.get("role")
        if isinstance(role, str) and role.strip():
            role_overrides[fname] = role.strip()

    overrides = req.get("overrides")
    if overrides is not None and not isinstance(overrides, dict):
        raise _HttpRequestError(400, "'overrides' must be a JSON object when provided")

    return docs_map, role_overrides, overrides


def build_dashboard_html(
    output_path: str = "dashboard.html",
    data_dir: Optional[str] = DEFAULT_DATA_DIR,
    file_paths: Optional[List[str]] = None,
    grounds_json: Optional[str] = None,
    index_json: Optional[str] = None,
) -> str:
    """Renders and atomically writes standalone dashboard.html."""
    if not output_path or not str(output_path).strip():
        raise ValueError("--output must be a non-empty file path")
    final_html = render_dashboard_html(
        data_dir=data_dir,
        file_paths=file_paths,
        grounds_json=grounds_json,
        index_json=index_json,
    )
    atomic_write_text(output_path, final_html)
    return output_path


def create_dashboard_server(
    dashboard_path: str,
    data_dir: Optional[str],
    file_paths: Optional[List[str]],
    grounds_json: Optional[str],
    index_json: Optional[str],
    port: int = 8765,
) -> Tuple[ThreadingHTTPServer, threading.Event]:
    """Creates a ThreadingHTTPServer with atomic GET /, SSE /events, and fail-closed POST /api/analyze."""
    # Allow port 0 for OS-assigned ephemeral ports (used by tests); CLI --serve requires >= 1.
    _validate_port(port, min_port=0)

    stop_event = threading.Event()
    render_lock = threading.Lock()
    theme_lock = threading.Lock()
    theme_cache: Dict[str, Any] = {"value": None, "ts": 0.0}
    html_cache: Dict[str, Any] = {"key": None, "body": None}

    def _get_cached_theme() -> str:
        with theme_lock:
            now = time.monotonic()
            if theme_cache["value"] is None or (now - theme_cache["ts"]) > _SERVER_THEME_TTL_SECS:
                theme_cache["value"] = detect_host_system_theme()
                theme_cache["ts"] = now
            return theme_cache["value"]

    def _get_rendered_html_bytes() -> bytes:
        with render_lock:
            snap = _snapshot_corpus_state(
                data_dir,
                file_paths,
                (grounds_json, index_json, TEMPLATE_PATH),
                exclude_paths=(dashboard_path,),
            )
            theme = _get_cached_theme()
            cache_key = (snap, theme)
            if html_cache["body"] is not None and html_cache["key"] == cache_key and os.path.isfile(dashboard_path):
                return html_cache["body"]
            html_text = render_dashboard_html(
                data_dir, file_paths, grounds_json, index_json, system_theme=theme
            )
            atomic_write_text(dashboard_path, html_text)
            body = html_text.encode("utf-8")
            html_cache["key"] = cache_key
            html_cache["body"] = body
            return body

    class DashboardRequestHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, body_obj: Any) -> None:
            out = json.dumps(body_obj, ensure_ascii=True, allow_nan=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def _handle_dashboard_page(self) -> None:
            try:
                body = _get_rendered_html_bytes()
            except Exception as exc:
                self._send_json(500, {"error": f"Failed to render dashboard: {exc}"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _handle_sse_stream(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            last_seen = _snapshot_corpus_state(
                data_dir, file_paths, (grounds_json, index_json), exclude_paths=(dashboard_path,)
            )
            try:
                while not stop_event.is_set():
                    if stop_event.wait(1.5):
                        break
                    cur = _snapshot_corpus_state(
                        data_dir, file_paths, (grounds_json, index_json), exclude_paths=(dashboard_path,)
                    )
                    if cur != last_seen:
                        try:
                            payload = compute_dashboard_payload(
                                data_dir, file_paths, grounds_json, index_json, system_theme=_get_cached_theme()
                            )
                            msg = f"event: audit_update\ndata: {json.dumps(payload, ensure_ascii=True, allow_nan=False)}\n\n"
                        except (ValueError, OSError):
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                            continue
                        last_seen = cur
                        self.wfile.write(msg.encode("utf-8"))
                        self.wfile.flush()
                    else:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                return

        def do_GET(self) -> None:
            route = urlsplit(self.path).path
            if route in ("/", "/dashboard.html"):
                self._handle_dashboard_page()
                return
            if route == "/events":
                self._handle_sse_stream()
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            if urlsplit(self.path).path != "/api/analyze":
                self.send_response(404)
                self.end_headers()
                return

            raw_len = self.headers.get("Content-Length")
            try:
                length = int(raw_len) if raw_len is not None else -1
            except ValueError:
                self._send_json(400, {"error": "Invalid Content-Length header"})
                return
            if length < 0:
                self._send_json(400, {"error": "Missing or negative Content-Length header"})
                return
            if length > MAX_ANALYZE_BODY_BYTES:
                self._send_json(413, {"error": f"Request body exceeds {MAX_ANALYZE_BODY_BYTES} bytes limit"})
                return

            raw = self.rfile.read(length).decode("utf-8-sig", errors="replace")
            try:
                docs_map, role_overrides, overrides = _parse_analyze_payload(raw)
                payload = compute_dashboard_payload(
                    in_memory_docs=docs_map,
                    overrides=overrides,
                    role_overrides=role_overrides or None,
                    system_theme=_get_cached_theme(),
                )
            except _HttpRequestError as exc:
                self._send_json(exc.status, {"error": exc.message})
                return
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except Exception as exc:
                self._send_json(500, {"error": f"Failed to analyze corpus: {exc}"})
                return

            self._send_json(200, payload)

    server = ThreadingHTTPServer(("127.0.0.1", port), DashboardRequestHandler)
    server.daemon_threads = True
    return server, stop_event


def serve_dashboard(
    dashboard_path: str,
    data_dir: Optional[str],
    file_paths: Optional[List[str]],
    grounds_json: Optional[str],
    index_json: Optional[str],
    port: int = 8765,
) -> None:
    """Serves dashboard.html over HTTP with live SSE (/events) and /api/analyze."""
    _validate_port(port, min_port=1)
    server, stop_event = create_dashboard_server(
        dashboard_path, data_dir, file_paths, grounds_json, index_json, port
    )
    print(f"Serving live Bid Protest Dashboard at http://127.0.0.1:{port}/dashboard.html?sse=1")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        server.server_close()


def main() -> None:
    configure_safe_stdio()
    parser = argparse.ArgumentParser(description="Build standalone interactive Bid Protest Audit Dashboard")
    parser.add_argument("--data", default=None, help="Directory or file path to procurement corpus (default: synthetic_data)")
    parser.add_argument("--files", nargs="*", default=[], help="Additional explicit procurement files (.md/.txt/.docx/.pdf/.csv/.html/.json)")
    parser.add_argument("--grounds-json", default=None, help="Optional JSON file with validated protest grounds")
    parser.add_argument("--index-json", default=None, help="Optional JSON file overriding procurement metadata")
    parser.add_argument("--output", default="dashboard.html", help="Output path for standalone dashboard.html")
    parser.add_argument("--serve", action="store_true", help="Serve dashboard over HTTP with live SSE streaming")
    parser.add_argument("--port", type=int, default=8765, help="Port for --serve mode (1-65535)")

    args = parser.parse_args()
    if not args.output or not args.output.strip():
        parser.error("--output must be a non-empty file path")
    try:
        _validate_port(args.port, min_port=1)
        target_dir = resolve_cli_data_dir(args.data, args.files)
    except ValueError as exc:
        parser.error(str(exc))

    out = build_dashboard_html(
        output_path=args.output,
        data_dir=target_dir,
        file_paths=args.files,
        grounds_json=args.grounds_json,
        index_json=args.index_json,
    )
    print(f"Standalone interactive dashboard generated: {out}")

    if args.serve:
        serve_dashboard(out, target_dir, args.files, args.grounds_json, args.index_json, args.port)


if __name__ == "__main__":
    main()
