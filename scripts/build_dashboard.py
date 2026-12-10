#!/usr/bin/env python3
"""
Standalone Dashboard Builder & Live SSE Server (build_dashboard.py)

Compiles empirical procurement audit data from any user-supplied directory or
file list into a standalone interactive HTML dashboard (`dashboard.html`)
adhering to DESIGN.md, with native host OS theme detection and optional
HTTP + Server-Sent Events (SSE) live streaming.
"""

import os
import sys
import json
import time
import platform
import argparse
import tempfile
import threading
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, Any, List, Optional, Tuple

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.abspath(os.path.join(SCRIPT_DIR, ".."))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from scripts.bid_protest_analyzer import BidProtestAnalyzer
from scripts.corpus_indexer import (
    DEFAULT_DATA_DIR,
    configure_safe_stdio,
    parse_dollar_amount,
    parse_flexible_date,
    resolve_cli_data_dir,
)
from scripts.search_diagnostics import (
    LocalCorpusEngine,
    clean_text,
    evaluate_diagnostics,
    run_diagnostics,
)

TEMPLATE_PATH = os.path.join(ROOT_DIR, "resources", "templates", "dashboard_template.html")
MAX_ANALYZE_BODY_BYTES = 25 * 1024 * 1024


def detect_host_system_theme() -> str:
    """Queries native OS dark/light preference as headless webview fallback (DESIGN.md Sec. 3)."""
    sys_name = platform.system().lower()
    try:
        if sys_name == "darwin":
            res = subprocess.run(
                ["defaults", "read", "-g", "AppleInterfaceStyle"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=2,
            )
            return "dark" if "dark" in res.stdout.lower() else "light"

        if sys_name == "windows":
            import winreg  # type: ignore

            personalize_subkey = "\\".join(["Software", "Windows", "CurrentVersion", "Themes", "Personalize"])
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, personalize_subkey) as key:
                    val, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
                return "light" if int(val) == 1 else "dark"
            except Exception:
                return "light"

        gtk_env = os.environ.get("GTK_THEME", "").lower()
        if "dark" in gtk_env:
            return "dark"

        for cmd in (
            ["gsettings", "get", "org.gnome.desktop.interface", "color-scheme"],
            ["gsettings", "get", "org.gnome.desktop.interface", "gtk-theme"],
        ):
            try:
                res = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=2,
                )
                if res.returncode == 0 and "dark" in res.stdout.lower():
                    return "dark"
            except Exception:
                pass

        kde_cfg = os.path.expanduser("~/.config/kdeglobals")
        if os.path.isfile(kde_cfg):
            with open(kde_cfg, "r", encoding="utf-8", errors="ignore") as f:
                if "dark" in f.read().lower():
                    return "dark"
    except Exception:
        pass
    return "light"


def _parse_override_price(raw: Any, field_name: str) -> Optional[float]:
    if raw is None:
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        if raw < 0:
            raise ValueError(f"{field_name} must be non-negative")
        return float(raw)
    text = str(raw).strip()
    if not text:
        return None
    parsed = parse_dollar_amount(text if "$" in text else f"${text}")
    if parsed is None:
        raise ValueError(f"Invalid currency value for {field_name}: {raw!r}")
    return parsed


def _apply_ui_overrides(procurement_index: Dict[str, Any], overrides: Dict[str, Any]) -> None:
    """Applies validated UI metadata overrides onto an extracted procurement index."""
    sol_id = str(overrides.get("solicitation_id") or "").strip()
    if sol_id:
        procurement_index["solicitation_id"] = sol_id

    offerors = procurement_index.setdefault("offerors", {})
    prot = offerors.setdefault("protester", {"name": "Protester Offeror", "short_name": "Protester"})
    awd = offerors.setdefault("awardee", {"name": "Awardee Offeror", "short_name": "Awardee"})

    prot_name = str(overrides.get("protester_name") or "").strip()
    if prot_name:
        prot["name"] = prot_name
        prot["short_name"] = prot_name.split()[0].rstrip(",")

    awd_name = str(overrides.get("awardee_name") or "").strip()
    if awd_name:
        awd["name"] = awd_name
        awd["short_name"] = awd_name.split()[0].rstrip(",")

    prot_price = _parse_override_price(overrides.get("protester_price"), "protester_price")
    if prot_price is not None:
        prot["evaluated_price"] = prot_price

    awd_price = _parse_override_price(overrides.get("awardee_price"), "awardee_price")
    if awd_price is not None:
        awd["evaluated_price"] = awd_price

    raw_deb_end = overrides.get("debriefing_concluded")
    if raw_deb_end is not None and str(raw_deb_end).strip():
        iso_end = parse_flexible_date(str(raw_deb_end).strip())
        if not iso_end:
            raise ValueError(f"Invalid date for debriefing_concluded: {raw_deb_end!r}")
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
) -> Dict[str, Any]:
    """Runs the complete indexing, 8-ground audit, deadline, and retrieval pipeline."""
    analyzer = BidProtestAnalyzer(
        data_dir=None if in_memory_docs is not None else data_dir,
        file_paths=None if in_memory_docs is not None else file_paths,
        grounds_override_path=grounds_json,
        index_override_path=index_json,
    )
    if in_memory_docs is not None:
        analyzer.indexer.load_from_memory(in_memory_docs, role_overrides=role_overrides)
        analyzer.corpus_files = analyzer.indexer.documents
        analyzer.procurement_index = analyzer.indexer.extract_evaluation_matrix()
    else:
        analyzer.load_corpus()

    if overrides:
        _apply_ui_overrides(analyzer.procurement_index, overrides)

    grounds = analyzer.run_investigation()
    deadlines = analyzer.get_deadlines()

    if in_memory_docs is not None:
        engine = LocalCorpusEngine(data_dir=None)
        engine.documents = dict(analyzer.corpus_files)
        engine.clean_docs = {k: clean_text(v) for k, v in engine.documents.items()}
        diagnostics = evaluate_diagnostics(engine)
    else:
        diagnostics = run_diagnostics(data_dir, file_paths=file_paths)

    return {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "system_theme": detect_host_system_theme(),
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
) -> str:
    """Renders standalone dashboard HTML string with embedded empirical audit payload."""
    if not os.path.isfile(TEMPLATE_PATH):
        raise FileNotFoundError("Dashboard template missing at resources/templates/dashboard_template.html")

    payload = compute_dashboard_payload(
        data_dir=data_dir,
        file_paths=file_paths,
        grounds_json=grounds_json,
        index_json=index_json,
    )

    with open(TEMPLATE_PATH, "r", encoding="utf-8") as f:
        template_html = f.read()

    serialized = json.dumps(payload, ensure_ascii=True).replace("</", "<\\/")
    return template_html.replace("__DASHBOARD_DATA_JSON__", serialized)


def atomic_write_text(output_path: str, content: str) -> None:
    """Atomically writes text to output_path via a same-directory temp file and os.replace."""
    abs_out = os.path.abspath(output_path)
    out_dir = os.path.dirname(abs_out) or "."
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
        os.replace(tmp_path, abs_out)
    except Exception:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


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
    if not isinstance(port, int) or not (0 <= port <= 65535):
        raise ValueError(f"--port must be between 0 and 65535, got {port!r}")

    stop_event = threading.Event()
    render_lock = threading.Lock()

    def _safe_mtime(path: str) -> float:
        try:
            return os.path.getmtime(path)
        except OSError:
            return 0.0

    def snapshot_mtime() -> float:
        latest = 0.0
        if data_dir and os.path.exists(data_dir):
            if os.path.isfile(data_dir):
                latest = max(latest, _safe_mtime(data_dir))
            else:
                for root, _, files in os.walk(data_dir):
                    for fn in files:
                        latest = max(latest, _safe_mtime(os.path.join(root, fn)))
        for fp in file_paths or []:
            if fp and os.path.exists(fp):
                latest = max(latest, _safe_mtime(fp))
        for extra in (grounds_json, index_json):
            if extra and os.path.exists(extra):
                latest = max(latest, _safe_mtime(extra))
        return latest

    class DashboardRequestHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, body_obj: Any) -> None:
            out = json.dumps(body_obj, ensure_ascii=True).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def do_GET(self) -> None:
            if self.path == "/" or self.path.startswith("/dashboard.html") or self.path.startswith("/?"):
                try:
                    with render_lock:
                        html_text = render_dashboard_html(data_dir, file_paths, grounds_json, index_json)
                        atomic_write_text(dashboard_path, html_text)
                    body = html_text.encode("utf-8")
                except Exception as exc:
                    self._send_json(500, {"error": f"Failed to render dashboard: {exc}"})
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path.startswith("/events"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                last_seen = snapshot_mtime()
                try:
                    while not stop_event.is_set():
                        if stop_event.wait(1.5):
                            break
                        cur = snapshot_mtime()
                        if cur > last_seen:
                            last_seen = cur
                            payload = compute_dashboard_payload(data_dir, file_paths, grounds_json, index_json)
                            msg = f"event: audit_update\ndata: {json.dumps(payload, ensure_ascii=True)}\n\n"
                            self.wfile.write(msg.encode("utf-8"))
                            self.wfile.flush()
                        else:
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return
                return

            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            if self.path != "/api/analyze":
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

            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            try:
                req = json.loads(raw)
            except json.JSONDecodeError as exc:
                self._send_json(400, {"error": f"Malformed JSON body: {exc.msg}"})
                return

            if not isinstance(req, dict):
                self._send_json(400, {"error": "Request body must be a JSON object"})
                return

            docs_list = req.get("documents")
            if not isinstance(docs_list, list):
                self._send_json(400, {"error": "'documents' must be a JSON array"})
                return

            docs_map: Dict[str, str] = {}
            role_overrides: Dict[str, str] = {}
            for idx, entry in enumerate(docs_list):
                if not isinstance(entry, dict):
                    self._send_json(400, {"error": f"documents[{idx}] must be a JSON object"})
                    return
                fname = entry.get("filename")
                content = entry.get("content")
                if not isinstance(fname, str) or not fname.strip() or not isinstance(content, str):
                    self._send_json(400, {"error": f"documents[{idx}] requires non-empty string 'filename' and string 'content'"})
                    return
                docs_map[fname] = content
                role = entry.get("role")
                if isinstance(role, str) and role.strip():
                    role_overrides[fname] = role.strip()

            overrides = req.get("overrides")
            if overrides is not None and not isinstance(overrides, dict):
                self._send_json(400, {"error": "'overrides' must be a JSON object when provided"})
                return

            try:
                payload = compute_dashboard_payload(
                    in_memory_docs=docs_map,
                    overrides=overrides,
                    role_overrides=role_overrides or None,
                )
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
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
    if not (1 <= port <= 65535):
        raise ValueError(f"--port must be between 1 and 65535, got {port}")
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
    if not (1 <= args.port <= 65535):
        parser.error(f"--port must be between 1 and 65535, got {args.port}")
    try:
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
