#!/usr/bin/env python3
"""
Regression Tests for Packaging, Fail-Closed Validation, HTTP/SSE Server,
Python/JS Parity, ZIP Central Directory Parsing, Encoding, and Env Isolation.
"""

import concurrent.futures
import http.client
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zlib
from unittest import mock

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.abspath(os.path.join(SCRIPT_DIR, ".."))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from scripts.bid_protest_analyzer import BidProtestAnalyzer, TimelinessCalculator
from scripts.build_dashboard import (
    compute_dashboard_payload,
    create_dashboard_server,
    detect_host_system_theme,
    render_dashboard_html,
    serve_dashboard,
)
from scripts.corpus_indexer import (
    ProcurementCorpusIndexer,
    extract_text_from_file,
    extract_text_from_pdf,
    format_compact_currency,
    format_currency,
    parse_flexible_date,
)
from scripts.generate_protest_filing import generate_formal_filing
from scripts.search_diagnostics import LocalCorpusEngine, run_diagnostics

TEMPLATE_PATH = os.path.join(ROOT_DIR, "resources", "templates", "dashboard_template.html")
SYNTHETIC_DIR = os.path.join(ROOT_DIR, "synthetic_data")


def _extract_js_block(start_marker: str, end_marker: str) -> str:
    with open(TEMPLATE_PATH, "r", encoding="utf-8") as f:
        html_src = f.read()
    i = html_src.index(start_marker)
    j = html_src.index(end_marker, i)
    return html_src[i:j]


def _build_bit3_docx_bytes(paragraphs: list) -> bytes:
    """Builds a valid ZIP (.docx) using bit-3 streaming data descriptor (local compSize == 0)."""
    p_xml = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{p_xml}</w:body></w:document>"
    ).encode("utf-8")

    name_bytes = b"word/document.xml"
    crc = zlib.crc32(doc_xml) & 0xFFFFFFFF
    compressor = zlib.compressobj(level=6, method=zlib.DEFLATED, wbits=-zlib.MAX_WBITS)
    comp_data = compressor.compress(doc_xml) + compressor.flush()

    # Local File Header with General Purpose Bit 3 set (0x0008) and zeroed sizes/CRC
    local_hdr = struct.pack(
        "<IHHHHHIIIHH",
        0x04034B50,
        20,
        0x0008,  # bit 3: streaming data descriptor
        8,       # deflate
        0,
        0,
        0,       # crc32 in descriptor
        0,       # compSize = 0 in local header
        0,       # uncompSize = 0 in local header
        len(name_bytes),
        0,
    ) + name_bytes

    data_desc = struct.pack("<IIII", 0x08074B50, crc, len(comp_data), len(doc_xml))
    cd_offset = len(local_hdr) + len(comp_data) + len(data_desc)

    cd_hdr = struct.pack(
        "<IHHHHHHIIIHHHHHII",
        0x02014B50,
        20,
        20,
        0x0008,
        8,
        0,
        0,
        crc,
        len(comp_data),
        len(doc_xml),
        len(name_bytes),
        0,
        0,
        0,
        0,
        0,
        0,  # localHeaderOffset
    ) + name_bytes

    eocd = struct.pack(
        "<IHHHHIIH",
        0x06054B50,
        0,
        0,
        1,
        1,
        len(cd_hdr),
        cd_offset,
        0,
    )
    return local_hdr + comp_data + data_desc + cd_hdr + eocd


class TestPackaging(unittest.TestCase):
    def test_setuptools_pep517_metadata_build(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            code = (
                "import os, setuptools.build_meta as bm; "
                f"os.chdir({ROOT_DIR!r}); "
                f"print(bm.prepare_metadata_for_build_wheel({tmpdir!r}))"
            )
            proc = subprocess.run(
                [sys.executable, "-W", "error::setuptools.SetuptoolsDeprecationWarning", "-c", code],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, f"PEP 517 build failed:\n{proc.stdout}\n{proc.stderr}")
            self.assertIn(".dist-info", proc.stdout)


class TestDashboardServer(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.dash_path = os.path.join(self.tmpdir.name, "dashboard.html")
        self.server, self.stop_event = create_dashboard_server(
            dashboard_path=self.dash_path,
            data_dir=SYNTHETIC_DIR,
            file_paths=[],
            grounds_json=None,
            index_json=None,
            port=0,
        )
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.stop_event.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.tmpdir.cleanup()

    def _post_raw(self, body: bytes, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            hdrs = {"Content-Type": "application/json"}
            if headers:
                hdrs.update(headers)
            conn.request("POST", "/api/analyze", body=body, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw)
        finally:
            conn.close()

    def test_api_analyze_empty_documents_does_not_leak_synthetic_data(self):
        status, data = self._post_raw(json.dumps({"documents": []}).encode("utf-8"))
        self.assertEqual(status, 200)
        self.assertEqual(data["grounds"], [])
        self.assertEqual(data["procurement_index"]["documents_manifest"], [])
        self.assertNotEqual(data["procurement_index"]["solicitation_id"], "HHS-CMS-2026-CLOUD-009")
        self.assertEqual(data["deadlines"]["cica_stay_deadline"], "Not Provided")
        self.assertEqual(data["search_diagnostics"]["details"], [])

    def test_api_analyze_fail_closed_on_malformed_requests(self):
        for payload in (
            b"{not-valid-json",
            b"[]",
            json.dumps({}).encode("utf-8"),
            json.dumps({"documents": "not-a-list"}).encode("utf-8"),
            json.dumps({"documents": [{"filename": "", "content": "x"}]}).encode("utf-8"),
            json.dumps({"documents": [], "overrides": "bad"}).encode("utf-8"),
            json.dumps({"documents": [], "overrides": {"debriefing_concluded": "2026-02-30"}}).encode("utf-8"),
        ):
            status, body = self._post_raw(payload)
            self.assertEqual(status, 400, f"Expected 400 for {payload!r}, got {status}: {body}")
            self.assertIn("error", body)

    def test_api_analyze_honors_ui_overrides_and_manual_roles(self):
        req = {
            "documents": [
                {
                    "filename": "notes.txt",
                    "role": "solicitation",
                    "content": "General technical specification for cloud platform.",
                }
            ],
            "overrides": {
                "solicitation_id": "CUSTOM-RFP-2026-999",
                "debriefing_concluded": "September 18, 2026",
                "protester_name": "Orion Defense Corp",
                "protester_price": "$55,000,000",
                "awardee_name": "Helios Systems",
                "awardee_price": "48500000",
            },
        }
        status, data = self._post_raw(json.dumps(req).encode("utf-8"))
        self.assertEqual(status, 200)
        idx = data["procurement_index"]
        self.assertEqual(idx["solicitation_id"], "CUSTOM-RFP-2026-999")
        self.assertEqual(idx["offerors"]["protester"]["name"], "Orion Defense Corp")
        self.assertEqual(idx["offerors"]["protester"]["evaluated_price"], 55000000.0)
        self.assertEqual(idx["offerors"]["awardee"]["name"], "Helios Systems")
        self.assertEqual(idx["offerors"]["awardee"]["evaluated_price"], 48500000.0)
        self.assertEqual(idx["documents_manifest"][0]["role"], "solicitation")
        self.assertEqual(data["deadlines"]["cica_stay_iso"], "2026-09-23")

    def test_concurrent_get_and_atomic_write(self):
        def fetch_root():
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            try:
                conn.request("GET", "/")
                resp = conn.getresponse()
                body = resp.read().decode("utf-8")
                return resp.status, body
            finally:
                conn.close()

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: fetch_root(), range(8)))

        for status, body in results:
            self.assertEqual(status, 200)
            self.assertTrue(body.lstrip().startswith("<!DOCTYPE html>"))
            self.assertTrue(body.rstrip().endswith("</html>"))

        with open(self.dash_path, "r", encoding="utf-8") as f:
            disk_html = f.read()
        self.assertTrue(disk_html.rstrip().endswith("</html>"))

    def test_sse_shutdown_does_not_hang(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", "/events")
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)

        t0 = time.monotonic()
        self.stop_event.set()
        self.server.shutdown()
        self.thread.join(timeout=3.0)
        elapsed = time.monotonic() - t0
        conn.close()
        self.assertFalse(self.thread.is_alive())
        self.assertLess(elapsed, 2.5)

    def test_invalid_port_rejected(self):
        with self.assertRaises(ValueError):
            serve_dashboard(self.dash_path, SYNTHETIC_DIR, [], None, None, port=0)
        with self.assertRaises(ValueError):
            serve_dashboard(self.dash_path, SYNTHETIC_DIR, [], None, None, port=70000)


class TestFailClosedCLIAndOverrides(unittest.TestCase):
    def test_grounds_and_index_json_fail_closed_and_empty_list(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            missing = os.path.join(tmpdir, "does_not_exist.json")
            bad_obj = os.path.join(tmpdir, "obj.json")
            bad_arr = os.path.join(tmpdir, "arr.json")
            empty_arr = os.path.join(tmpdir, "empty.json")
            valid_idx = os.path.join(tmpdir, "idx.json")

            with open(bad_obj, "w", encoding="utf-8") as f:
                json.dump({"not": "a list"}, f)
            with open(bad_arr, "w", encoding="utf-8") as f:
                json.dump(["not", "a", "dict"], f)
            with open(empty_arr, "w", encoding="utf-8") as f:
                json.dump([], f)
            with open(valid_idx, "w", encoding="utf-8") as f:
                json.dump({"solicitation_id": "IDX-OVERRIDE-777"}, f)

            with self.assertRaises(FileNotFoundError):
                BidProtestAnalyzer(data_dir=SYNTHETIC_DIR, index_override_path=missing).load_corpus()
            with self.assertRaises(ValueError):
                BidProtestAnalyzer(data_dir=SYNTHETIC_DIR, index_override_path=bad_arr).load_corpus()
            with self.assertRaises(FileNotFoundError):
                BidProtestAnalyzer(data_dir=SYNTHETIC_DIR, grounds_override_path=missing).run_investigation()
            with self.assertRaises(ValueError):
                BidProtestAnalyzer(data_dir=SYNTHETIC_DIR, grounds_override_path=bad_obj).run_investigation()

            # Explicit empty [] overrides heuristics and yields 0 grounds
            zero_analyzer = BidProtestAnalyzer(data_dir=SYNTHETIC_DIR, grounds_override_path=empty_arr)
            self.assertEqual(zero_analyzer.run_investigation(), [])

            # generate_protest_filing honors --index-json
            filing_out = os.path.join(tmpdir, "filing.md")
            txt = generate_formal_filing(SYNTHETIC_DIR, filing_out, index_json=valid_idx)
            self.assertIn("IDX-OVERRIDE-777", txt)

    def test_cli_empty_flags_fail_closed_and_cwd_independent(self):
        cmds = [
            [sys.executable, os.path.join(ROOT_DIR, "scripts", "corpus_indexer.py"), "--data", ""],
            [sys.executable, os.path.join(ROOT_DIR, "scripts", "corpus_indexer.py"), "--output", ""],
            [sys.executable, os.path.join(ROOT_DIR, "scripts", "bid_protest_analyzer.py"), "--output", ""],
            [sys.executable, os.path.join(ROOT_DIR, "scripts", "bid_protest_analyzer.py"), "--json-output", ""],
            [sys.executable, os.path.join(ROOT_DIR, "scripts", "build_dashboard.py"), "--port", "0"],
            [sys.executable, os.path.join(ROOT_DIR, "scripts", "generate_protest_filing.py"), "--output", ""],
        ]
        for cmd in cmds:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
            self.assertNotEqual(proc.returncode, 0, f"Expected non-zero exit for {cmd}")

        # Running from an external CWD without --data resolves repo synthetic_data cleanly
        with tempfile.TemporaryDirectory() as ext_cwd:
            out_idx = os.path.join(ext_cwd, "idx.json")
            proc = subprocess.run(
                [sys.executable, os.path.join(ROOT_DIR, "scripts", "corpus_indexer.py"), "--output", out_idx],
                cwd=ext_cwd,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(os.path.isfile(out_idx))

    def test_duplicate_basenames_and_missing_files_and_recursive_search(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            s1 = os.path.join(tmpdir, "sub1")
            s2 = os.path.join(tmpdir, "sub2")
            os.makedirs(s1)
            os.makedirs(s2)
            f1 = os.path.join(s1, "rfp.md")
            f2 = os.path.join(s2, "rfp.md")
            fj = os.path.join(s2, "meta.json")
            with open(f1, "w", encoding="utf-8") as f:
                f.write("First solicitation alpha mandatory requirement shall operate continuously.")
            with open(f2, "w", encoding="utf-8") as f:
                f.write("Second solicitation beta mandatory requirement shall verify uptime.")
            with open(fj, "w", encoding="utf-8") as f:
                json.dump({"note": "nested json record shall preserve evidence"}, f)

            indexer = ProcurementCorpusIndexer(data_dir=None, file_paths=[f1, f2])
            docs = indexer.load_documents()
            self.assertEqual(len(docs), 2)

            with self.assertRaises(FileNotFoundError):
                ProcurementCorpusIndexer(data_dir=None, file_paths=[os.path.join(tmpdir, "missing.md")]).load_documents()

            with self.assertRaises(FileNotFoundError):
                ProcurementCorpusIndexer(data_dir=os.path.join(tmpdir, "no_dir"), file_paths=[f1]).load_documents()

            # search_diagnostics traverses subdirectories recursively and includes .json
            engine = LocalCorpusEngine(data_dir=tmpdir)
            self.assertEqual(len(engine.documents), 3)
            with self.assertRaises(FileNotFoundError):
                LocalCorpusEngine(data_dir=os.path.join(tmpdir, "missing_dir"))

            # Empty directory does not fall back to BENCHMARK_QUERIES
            empty_dir = os.path.join(tmpdir, "empty")
            os.makedirs(empty_dir)
            diag = run_diagnostics(empty_dir)
            self.assertEqual(diag["details"], [])
            self.assertEqual(diag["optimized"]["total"], 0)

    def test_helper_scripts_do_not_write_on_import(self):
        with tempfile.TemporaryDirectory() as ext_cwd:
            code = (
                f"import sys; sys.path.insert(0, {ROOT_DIR!r}); "
                "import scripts.build_docs, scripts.build_synthetic_data"
            )
            proc = subprocess.run(
                [sys.executable, "-c", code],
                cwd=ext_cwd,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(os.listdir(ext_cwd), [])


class TestDatesKeyPersonnelAndFormatting(unittest.TestCase):
    def test_invalid_dates_rejected_and_missing_dates_not_fabricated(self):
        self.assertIsNone(parse_flexible_date("2026-02-30"))
        self.assertIsNone(parse_flexible_date("February 99, 2026"))
        self.assertIsNone(parse_flexible_date("02/29/2026"))
        self.assertEqual(parse_flexible_date("2028-02-29"), "2028-02-29")
        self.assertEqual(parse_flexible_date("September 18, 2026"), "2026-09-18")

        with tempfile.TemporaryDirectory() as tmpdir:
            with open(os.path.join(tmpdir, "debrief.md"), "w", encoding="utf-8") as f:
                f.write("# POST-AWARD DEBRIEFING\nDATE OF DEBRIEFING DELIVERY: 2026-02-30\n")
            analyzer = BidProtestAnalyzer(data_dir=tmpdir)
            analyzer.load_corpus()
            dl = analyzer.get_deadlines()
            self.assertEqual(dl["cica_stay_deadline"], "Not Provided")
            self.assertIsNone(dl["cica_stay_iso"])
            filing = generate_formal_filing(tmpdir, os.path.join(tmpdir, "out.md"))
            self.assertNotIn("2026-04-15", filing)
            self.assertNotIn("2026-08-10", filing)

        dl_none = TimelinessCalculator.calculate_deadlines(None)
        self.assertEqual(dl_none["cica_stay_deadline"], "Not Provided")

    def test_key_personnel_regex_excludes_markdown_reference_headings(self):
        indexer = ProcurementCorpusIndexer(data_dir=SYNTHETIC_DIR)
        indexer.load_documents()
        matrix = indexer.extract_evaluation_matrix()
        awd_staff = matrix["offerors"]["awardee"]["metrics"]["personnel"]
        self.assertEqual(len(awd_staff), 3)
        for person in awd_staff:
            self.assertNotIn("Reference", person["role"])
        cmp_ids = [r["id"] for r in matrix["compliance_rows"]]
        self.assertNotIn("CMP-07", cmp_ids)
        self.assertNotIn("CMP-08", cmp_ids)

    def test_negative_currency_formatting(self):
        self.assertEqual(format_currency(-12300000.0), "-$12,300,000.00")
        self.assertEqual(format_compact_currency(-46800000.0), "-$46.80M")
        self.assertEqual(format_compact_currency(-2500.0), "-$2.5K")
        self.assertEqual(format_compact_currency(-42.0), "-$42")


class TestEncodingAndSubprocessSafety(unittest.TestCase):
    def test_bom_json_html_unescape_and_csv_pipe_escape(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            bom_json = os.path.join(tmpdir, "meta.json")
            with open(bom_json, "wb") as f:
                f.write(b"\xef\xbb\xbf" + json.dumps({"solicitation_id": "BOM-SOL-2026"}).encode("utf-8"))

            bad_json = os.path.join(tmpdir, "broken.json")
            with open(bad_json, "w", encoding="utf-8") as f:
                f.write("{broken")

            html_path = os.path.join(tmpdir, "rfp.html")
            with open(html_path, "w", encoding="utf-8") as f:
                f.write("<html><body><p>Value &gt;= $50,000,000 &amp; FedRAMP High</p></body></html>")

            csv_path = os.path.join(tmpdir, "matrix.csv")
            with open(csv_path, "w", encoding="utf-8") as f:
                f.write('Factor,Notes\n"Factor 1","Line 1\nLine 2 | pipe"\n')

            idx = ProcurementCorpusIndexer(data_dir=None, file_paths=[bom_json])
            idx.load_documents()
            self.assertEqual(idx.extract_evaluation_matrix()["solicitation_id"], "BOM-SOL-2026")

            with self.assertRaises(ValueError):
                ProcurementCorpusIndexer(data_dir=None, file_paths=[bad_json]).load_documents()

            html_txt = extract_text_from_file(html_path)
            self.assertIn(">= $50,000,000 & FedRAMP High", html_txt)

            csv_txt = extract_text_from_file(csv_path)
            self.assertIn("Line 1 Line 2 \\| pipe", csv_txt)
            self.assertEqual(len(csv_txt.splitlines()), 3)

    def test_pdftotext_uses_double_dash_and_utf8(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_path = os.path.join(tmpdir, "-leading-dash.pdf")
            with open(pdf_path, "wb") as f:
                f.write(b"%PDF-1.4\n")
            fake_proc = mock.Mock(returncode=0, stdout="Extracted PDF content")
            with mock.patch("scripts.corpus_indexer._get_pdf_reader_cls", return_value=None), \
                 mock.patch("scripts.corpus_indexer.subprocess.run", return_value=fake_proc) as run_mock:
                out = extract_text_from_pdf(pdf_path)
            self.assertEqual(out, "Extracted PDF content")
            args, kwargs = run_mock.call_args
            self.assertEqual(args[0][:3], ["pdftotext", "-layout", "--"])
            self.assertEqual(kwargs.get("encoding"), "utf-8")
            self.assertEqual(kwargs.get("errors"), "replace")

    def test_windows_cp1252_stdout_does_not_crash(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            doc = os.path.join(tmpdir, "rfp.md")
            with open(doc, "w", encoding="utf-8") as f:
                f.write("# SOLICITATION NO. UNICODE-2026-01\n## Title: Cloud Mesh \u2713 Verified\n")
            env = os.environ.copy()
            env["PYTHONIOENCODING"] = "cp1252"
            out_idx = os.path.join(tmpdir, "idx.json")
            out_md = os.path.join(tmpdir, "report.md")
            out_js = os.path.join(tmpdir, "audit.json")

            p1 = subprocess.run(
                [sys.executable, os.path.join(ROOT_DIR, "scripts", "corpus_indexer.py"), "--data", tmpdir, "--output", out_idx],
                env=env,
                capture_output=True,
                timeout=15,
            )
            self.assertEqual(p1.returncode, 0, p1.stderr.decode("utf-8", errors="replace"))

            p2 = subprocess.run(
                [
                    sys.executable,
                    os.path.join(ROOT_DIR, "scripts", "bid_protest_analyzer.py"),
                    "--data", tmpdir,
                    "--output", out_md,
                    "--json-output", out_js,
                    "--verbose",
                ],
                env=env,
                capture_output=True,
                timeout=15,
            )
            self.assertEqual(p2.returncode, 0, p2.stderr.decode("utf-8", errors="replace"))


class TestBrowserJSParityAndDocx(unittest.TestCase):
    def setUp(self):
        if shutil.which("node") is None:
            self.skipTest("Node.js not installed")

    def test_js_dates_timezone_parity_and_roman_and_diagnostics(self):
        js_helpers = _extract_js_block("const MONTH_MAP_JS =", "function runClientSideAudit(")
        runner = (
            js_helpers
            + "\n"
            + """
            const out = {
              named: parseFlexDateJS('September 18, 2026'),
              invalidFeb: parseFlexDateJS('2026-02-30'),
              invalidNamed: parseFlexDateJS('February 99, 2026'),
              dlValid: calcDeadlinesJS('September 14, 2026', 'September 18, 2026'),
              dlInvalid: calcDeadlinesJS('not-a-date', '2026-02-30'),
              roman9: toRomanJS(9),
              roman10: toRomanJS(10),
              diagEmpty: computeClientDiagnosticsJS([]),
              diagShort: computeClientDiagnosticsJS([{ filename: 'a.md', content: 'hi' }]),
              ratingsMissing: extractFactorRatingsJS('No ratings table here', 'Alpha', 'Beta', [{ id: 'Factor 1' }])
            };
            console.log(JSON.stringify(out));
            """
        )
        env = os.environ.copy()
        env["TZ"] = "Asia/Tokyo"
        proc = subprocess.run(
            ["node", "-e", runner],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res = json.loads(proc.stdout)
        self.assertEqual(res["named"], "2026-09-18")
        self.assertIsNone(res["invalidFeb"])
        self.assertIsNone(res["invalidNamed"])
        self.assertEqual(res["dlValid"]["cica_stay_iso"], "2026-09-23")
        self.assertEqual(res["dlValid"]["gao_statutory_iso"], "2026-09-28")
        self.assertEqual(res["dlInvalid"]["cica_stay_deadline"], "Not Provided")
        self.assertIsNone(res["dlInvalid"]["cica_stay_iso"])
        self.assertEqual(res["roman9"], "IX")
        self.assertEqual(res["roman10"], "X")
        self.assertEqual(res["diagEmpty"]["details"], [])
        self.assertEqual(res["diagEmpty"]["optimized"]["accuracy"], 0)
        self.assertEqual(res["diagShort"]["details"], [])
        self.assertEqual(res["ratingsMissing"]["prot"]["Factor 1"], "N/A")
        self.assertEqual(res["ratingsMissing"]["awd"]["Factor 1"], "N/A")

    def test_js_docx_central_directory_bit3_extraction(self):
        docx_bytes = _build_bit3_docx_bytes([
            "SOLICITATION NO. BIT3-DOCX-2026",
            "Mandatory minimum uptime availability of 99.99%.",
        ])
        js_docx = _extract_js_block("async function extractDocxBrowser(", "async function extractPdfBrowser(")
        with tempfile.TemporaryDirectory() as tmpdir:
            docx_path = os.path.join(tmpdir, "streaming_bit3.docx")
            with open(docx_path, "wb") as f:
                f.write(docx_bytes)
            runner = (
                "const fs = require('fs');\n"
                + js_docx
                + f"\n(async () => {{ const b = fs.readFileSync({docx_path!r}); "
                + "const ab = b.buffer.slice(b.byteOffset, b.byteOffset + b.byteLength); "
                + "const txt = await extractDocxBrowser(ab); console.log(JSON.stringify(txt)); })();"
            )
            proc = subprocess.run(["node", "-e", runner], capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            extracted = json.loads(proc.stdout)
            self.assertIn("SOLICITATION NO. BIT3-DOCX-2026", extracted)
            self.assertIn("99.99%", extracted)

    def test_js_run_client_side_audit_nine_grounds_and_no_synthetic_leakage(self):
        js_fmt = _extract_js_block("function fmtCompactCurrency(", "function hexToRgb(")
        js_engine = _extract_js_block("function parseDollarJS(", "/* =====================================================================\n         7. CORPUS LOADER")
        runner = (
            "const AppState = { data: { system_theme: 'light', grounds: [] } };\n"
            "const document = { getElementById: () => ({ value: '' }) };\n"
            + js_fmt
            + "\n"
            + js_engine
            + """
            const minimal = runClientSideAudit([
              { filename: 'memo.md', role: 'supplemental', role_label: 'Supplemental', content: 'Simple neutral memo with no prices or dates.' }
            ]);
            const nine = runClientSideAudit([
              {
                filename: 'rfp.md', role: 'solicitation', role_label: 'RFP',
                content: 'SOLICITATION NO. ALL9-2026\\nFactor 1: Tech\\nFactor 2: Staff\\nFactor 3: Past Perf\\nFactor 4: Price\\nMinimum of 10 years experience. Minimum 99.99% availability.'
              },
              {
                filename: 'awardee.md', role: 'awardee_proposal', role_label: 'Awardee',
                content: '**Awardee**: Beta Systems\\n**Submitted Price**: $10,000,000\\nProposed 99.90% availability and only 4 years of total cloud experience.'
              },
              {
                filename: 'tet.md', role: 'tet_report', role_label: 'TET',
                content: 'Significant Weakness: Alpha did not propose an unstated bridge. Disparate treatment on identical feature. Commercial retail past performance non-relevant. Unequal discussions FAR 15.306. Unmitigated OCI. Cost realism flaw FAR 15.404-1(d). Best value tradeoff.'
              }
            ]);
            console.log(JSON.stringify({
              minimalProtPrice: minimal.procurement_index.offerors.protester.evaluated_price,
              minimalAwdPrice: minimal.procurement_index.offerors.awardee.evaluated_price,
              minimalCica: minimal.deadlines.cica_stay_deadline,
              minimalRating: minimal.procurement_index.offerors.protester.factor_ratings['Factor 1'],
              nineIds: nine.grounds.map(g => g.count_id)
            }));
            """
        )
        proc = subprocess.run(["node", "-e", runner], capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res = json.loads(proc.stdout)
        self.assertEqual(res["minimalProtPrice"], 0)
        self.assertEqual(res["minimalAwdPrice"], 0)
        self.assertEqual(res["minimalCica"], "Not Provided")
        self.assertEqual(res["minimalRating"], "N/A")
        self.assertEqual(len(res["nineIds"]), 9)
        self.assertEqual(res["nineIds"][-1], "COUNT IX")
        self.assertFalse(any("undefined" in cid for cid in res["nineIds"]))


class TestAmbientEnvIsolation(unittest.TestCase):
    def test_detect_host_system_theme_isolated_from_ambient_env(self):
        with mock.patch("scripts.build_dashboard.platform.system", return_value="Linux"), \
             mock.patch("scripts.build_dashboard.subprocess.run", side_effect=OSError("no gsettings")), \
             mock.patch("scripts.build_dashboard.os.path.isfile", return_value=False):
            with mock.patch.dict(os.environ, {"GTK_THEME": "Adwaita:dark"}, clear=False):
                self.assertEqual(detect_host_system_theme(), "dark")
            with mock.patch.dict(os.environ, {"GTK_THEME": ""}, clear=False):
                self.assertEqual(detect_host_system_theme(), "light")


class TestP0SecurityAndCrashRegressions(unittest.TestCase):
    def test_embedded_dashboard_json_escapes_html_script_breakout(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            doc_path = os.path.join(tmpdir, "notes.md")
            payload_text = "Comment <!-- <script>alert(1)</script> --> & more"
            with open(doc_path, "w", encoding="utf-8") as f:
                f.write(payload_text)
            html_out = render_dashboard_html(data_dir=tmpdir, system_theme="light")
            m = re.search(
                r'<script id="embedded-audit-data" type="application/json">(.*?)</script>',
                html_out,
                re.DOTALL,
            )
            self.assertIsNotNone(m)
            raw_json = m.group(1)
            self.assertNotIn("<", raw_json)
            self.assertNotIn(">", raw_json)
            self.assertNotIn("&", raw_json)
            parsed = json.loads(raw_json)
            self.assertEqual(
                parsed["procurement_index"]["documents_manifest"][0]["content"],
                payload_text,
            )

    def test_svg_weight_rank_escaped_against_xss(self):
        with open(TEMPLATE_PATH, "r", encoding="utf-8") as f:
            tpl = f.read()
        self.assertIn("escapeHtml(f.weight_rank)", tpl)
        self.assertNotIn("Rank #' + f.weight_rank + '</text>'", tpl)
        if shutil.which("node") is not None:
            js_esc = _extract_js_block("function escapeHtml(", "function fmtCompactCurrency(")
            js_rating = _extract_js_block("function ratingToNumeric(", "/* =====================================================================\n         3. RENDER KPI")
            js_svg = _extract_js_block("function computeFactorRatingShift(", "/* =====================================================================\n         5. 3D EVIDENTIARY")
            runner = (
                "const fakeWrap = { innerHTML: '' };\n"
                "const fakeFoot = { textContent: '' };\n"
                "const document = { getElementById: (id) => id === 'tradeoff-svg-container' ? fakeWrap : fakeFoot };\n"
                "const AppState = { resolvedTheme: 'light', chartMode: 'shift', data: { grounds: [], procurement_index: {\n"
                "  offerors: { protester: { name: 'Alpha', factor_ratings: {} }, awardee: { name: 'Beta', factor_ratings: {} } },\n"
                "  factors: [{ id: 'Factor 1', name: 'Tech', weight_rank: '</text><image href=x onerror=alert(1)><text>' }]\n"
                "} } };\n"
                + js_esc + "\n" + js_rating + "\n" + js_svg + "\n"
                + "renderTradeoffSVG(); console.log(fakeWrap.innerHTML);\n"
            )
            proc = subprocess.run(["node", "-e", runner], capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertNotIn("<image", proc.stdout)
            self.assertIn("&lt;image", proc.stdout)

    def test_unstated_criteria_whitespace_match_does_not_crash(self):
        for body in (
            "# TECHNICAL EVALUATION TEAM\nSignificant Weakness: failure to include  .\n",
            '# TECHNICAL EVALUATION TEAM\nOfferor did not propose "   ".\n',
            "# TECHNICAL EVALUATION TEAM\nOfferor did not propose   ",
        ):
            analyzer = BidProtestAnalyzer()
            analyzer.load_from_memory({"tet_report.md": body})
            grounds = analyzer.run_investigation()
            self.assertIsInstance(grounds, list)

    def test_api_analyze_rejects_negative_price_nan_and_malformed_overrides(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            dash_path = os.path.join(tmpdir, "dashboard.html")
            server, stop_event = create_dashboard_server(
                dashboard_path=dash_path,
                data_dir=SYNTHETIC_DIR,
                file_paths=[],
                grounds_json=None,
                index_json=None,
                port=0,
            )
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                bad_bodies = [
                    json.dumps({"documents": [], "overrides": {"protester_price": "-$500"}}).encode("utf-8"),
                    b'{"documents": [], "overrides": {"protester_price": NaN}}',
                    b'{"documents": [], "overrides": {"awardee_price": Infinity}}',
                    json.dumps({"documents": [{"filename": "g.json", "content": '[{"count_id": "COUNT I"}]'}]}).encode("utf-8"),
                    json.dumps({"documents": [{"filename": "i.json", "content": '{"solicitation_id": "X", "offerors": null}'}]}).encode("utf-8"),
                ]
                for raw in bad_bodies:
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    try:
                        conn.request(
                            "POST",
                            "/api/analyze",
                            body=raw,
                            headers={"Content-Type": "application/json", "Content-Length": str(len(raw))},
                        )
                        resp = conn.getresponse()
                        body = json.loads(resp.read().decode("utf-8"))
                        self.assertEqual(resp.status, 400, f"Expected 400 for {raw!r}, got {resp.status}: {body}")
                        self.assertIn("error", body)
                    finally:
                        conn.close()
            finally:
                stop_event.set()
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)


class TestP1P2Regressions(unittest.TestCase):
    def test_strict_override_validation_and_bom_body_on_api_analyze(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            dash_path = os.path.join(tmpdir, "dashboard.html")
            server, stop_event = create_dashboard_server(
                dashboard_path=dash_path,
                data_dir=SYNTHETIC_DIR,
                file_paths=[],
                grounds_json=None,
                index_json=None,
                port=0,
            )
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                def post(raw_bytes):
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    try:
                        conn.request(
                            "POST",
                            "/api/analyze",
                            body=raw_bytes,
                            headers={"Content-Type": "application/json", "Content-Length": str(len(raw_bytes))},
                        )
                        resp = conn.getresponse()
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                    finally:
                        conn.close()

                bad_requests = [
                    {"documents": [], "overrides": {"protester_price": "10,00"}},
                    {"documents": [], "overrides": {"protester_price": "foo -$500"}},
                    {"documents": [], "overrides": {"awardee_price": "($500)"}},
                    {"documents": [], "overrides": {"awardee_price": "100-200"}},
                    {"documents": [], "overrides": {"protester_price": ["$500"]}},
                    {"documents": [], "overrides": {"solicitation_id": 123}},
                    {"documents": [], "overrides": {"debriefing_concluded": ["2026-09-18"]}},
                    {"documents": [], "overrides": {"debriefing_concluded": "not a date 2026-09-18"}},
                    {"documents": [{"filename": "meta.json", "content": '{"solicitation_id": "X", "extra": NaN}'}]},
                    {"documents": [{"filename": "g.json", "content": json.dumps([{
                        "count_id": "COUNT I", "title": "T", "category_code": "GR-01",
                        "far_citation": "FAR 15.305", "gao_precedent": "B-1",
                        "factual_basis": "F", "agency_error": "E",
                        "prejudice_analysis": "P", "agency_defense_rebuttal": "R",
                        "viability_score": True,
                    }])}]},
                    {"documents": [{"filename": "g.json", "content": json.dumps([{
                        "count_id": "COUNT I", "title": "T", "category_code": "GR-01",
                        "far_citation": "FAR 15.305", "gao_precedent": "B-1",
                        "factual_basis": "F", "agency_error": "E",
                        "prejudice_analysis": "P", "agency_defense_rebuttal": "R",
                        "viability_score": 90, "source_citations": "not-a-list",
                    }])}]},
                ]
                for payload in bad_requests:
                    status, body = post(json.dumps(payload).encode("utf-8"))
                    self.assertEqual(status, 400, f"Expected 400 for {payload!r}, got {status}: {body}")
                    self.assertIn("error", body)

                # Valid UTF-8 BOM body with 50M and explicit 0 price override
                valid_bom = b"\xef\xbb\xbf" + json.dumps({
                    "documents": [],
                    "overrides": {"protester_price": "50M", "awardee_price": 0, "debriefing_concluded": "2026-09-18"},
                }).encode("utf-8")
                status, data = post(valid_bom)
                self.assertEqual(status, 200, data)
                self.assertEqual(data["procurement_index"]["offerors"]["protester"]["evaluated_price"], 50_000_000.0)
                self.assertEqual(data["procurement_index"]["offerors"]["awardee"]["evaluated_price"], 0.0)
            finally:
                stop_event.set()
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)

    def test_index_and_grounds_override_validation_and_reload_resets_state(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            nan_idx = os.path.join(tmpdir, "nan_idx.json")
            with open(nan_idx, "w", encoding="utf-8") as f:
                f.write('{"solicitation_id": "X", "bad": NaN}')
            with self.assertRaises(ValueError):
                BidProtestAnalyzer(data_dir=SYNTHETIC_DIR, index_override_path=nan_idx).load_corpus()

            for bad_idx in (
                {"offerors": {"protester": {"name": "   "}, "awardee": {"name": "B"}}},
                {"offerors": {"protester": {"name": "A", "evaluated_price": "bad"}, "awardee": {"name": "B"}}},
                {"factors": "not-a-list"},
                {"debriefing": {"received_date": "2026-02-30"}},
                {"non_price_vs_price_weight": 42},
            ):
                p = os.path.join(tmpdir, "bad_idx.json")
                with open(p, "w", encoding="utf-8") as f:
                    json.dump(bad_idx, f)
                with self.assertRaises(ValueError):
                    BidProtestAnalyzer(data_dir=SYNTHETIC_DIR, index_override_path=p).load_corpus()

            # Flexible date string in --index-json works in get_deadlines()
            flex_idx = os.path.join(tmpdir, "flex_idx.json")
            with open(flex_idx, "w", encoding="utf-8") as f:
                json.dump({"debriefing": {"received_date": "September 14, 2026", "answers_delivered": "September 18, 2026"}}, f)
            a_flex = BidProtestAnalyzer(data_dir=SYNTHETIC_DIR, index_override_path=flex_idx)
            a_flex.load_corpus()
            self.assertEqual(a_flex.get_deadlines()["cica_stay_iso"], "2026-09-23")

            # Reloading analyzer clears stale investigation grounds
            a_reload = BidProtestAnalyzer(data_dir=SYNTHETIC_DIR)
            self.assertEqual(len(a_reload.run_investigation()), 5)
            a_reload.load_from_memory({"memo.md": "Clean neutral procurement memo."})
            report = a_reload.generate_report()
            self.assertEqual(a_reload.grounds, [])
            self.assertIn("0 independent protest counts", report)

            # Reloading indexer and search engine drops deleted files
            doc_a = os.path.join(tmpdir, "doc_a.md")
            doc_b = os.path.join(tmpdir, "doc_b.md")
            for p in (doc_a, doc_b):
                with open(p, "w", encoding="utf-8") as f:
                    f.write("Mandatory requirement shall operate continuously.")
            idx_dir = os.path.join(tmpdir, "corpus")
            os.makedirs(idx_dir)
            shutil.copy(doc_a, os.path.join(idx_dir, "doc_a.md"))
            shutil.copy(doc_b, os.path.join(idx_dir, "doc_b.md"))

            indexer = ProcurementCorpusIndexer(data_dir=idx_dir)
            self.assertEqual(len(indexer.load_documents()), 2)
            engine = LocalCorpusEngine(data_dir=idx_dir)
            self.assertEqual(len(engine.documents), 2)
            os.unlink(os.path.join(idx_dir, "doc_b.md"))
            self.assertEqual(list(indexer.load_documents().keys()), ["doc_a.md"])
            engine.load_corpus()
            self.assertEqual(list(engine.documents.keys()), ["doc_a.md"])
            self.assertEqual(engine.search("mandatory", top_k=0), [])
            self.assertEqual(engine.search("mandatory", top_k=-1), [])

            with self.assertRaises(ValueError):
                indexer.export_index("   ")

    def test_corpus_parser_edge_cases_handles_and_metrics(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            # PDF handle closed when using reader_cls and TJ unescaping in stdlib fallback
            pdf_path = os.path.join(tmpdir, "sample.pdf")
            with open(pdf_path, "wb") as f:
                f.write(b"%PDF-1.4\nstream\n[(Section \\(L.3\\) \\\\ SLA)] TJ\nendstream\n")

            closed_flag = {"closed": False}

            class FakeReader:
                def __init__(self, stream):
                    self.stream = stream
                    self.pages = [mock.Mock(extract_text=lambda: "Page text from stream")]

            with mock.patch("scripts.corpus_indexer._get_pdf_reader_cls", return_value=FakeReader):
                orig_open = open

                def tracking_open(path, mode="r", *args, **kwargs):
                    fh = orig_open(path, mode, *args, **kwargs)
                    if path == pdf_path and "b" in mode:
                        orig_close = fh.close

                        def wrapped_close():
                            closed_flag["closed"] = True
                            return orig_close()

                        fh.close = wrapped_close
                    return fh

                with mock.patch("builtins.open", side_effect=tracking_open):
                    txt = extract_text_from_pdf(pdf_path)
            self.assertEqual(txt, "Page text from stream")
            self.assertTrue(closed_flag["closed"])

            with mock.patch("scripts.corpus_indexer._get_pdf_reader_cls", return_value=None), \
                 mock.patch("scripts.corpus_indexer.subprocess.run", side_effect=FileNotFoundError):
                fallback_txt = extract_text_from_pdf(pdf_path)
            self.assertIn("Section (L.3) \\ SLA", fallback_txt)

            # Disambiguated basename must not overwrite an existing non-colliding relative name
            root_d = os.path.join(tmpdir, "root_d")
            other_d = os.path.join(tmpdir, "other_d")
            os.makedirs(os.path.join(root_d, "sub1"))
            os.makedirs(os.path.join(other_d, "sub1"))
            os.makedirs(os.path.join(other_d, "sub2"))
            p_root = os.path.join(root_d, "sub1", "rfp.md")
            p_o1 = os.path.join(other_d, "sub1", "rfp.md")
            p_o2 = os.path.join(other_d, "sub2", "rfp.md")
            for p, content in ((p_root, "root"), (p_o1, "o1"), (p_o2, "o2")):
                with open(p, "w", encoding="utf-8") as f:
                    f.write(content)
            docs = ProcurementCorpusIndexer(data_dir=root_d, file_paths=[p_o1, p_o2]).load_documents()
            self.assertEqual(len(docs), 3)

            # Whitespace/punctuation candidate name, $XX.XM fallback price, 10x SLA downtime, non_relevant PP
            self.assertFalse(ProcurementCorpusIndexer._same_entity("   ", "Apex"))
            idx = ProcurementCorpusIndexer()
            idx.load_from_memory({
                "rfp.md": (
                    "# SOLICITATION NO. EDGE-2026-01\n"
                    "Minimum monthly availability of 99.99%.\n"
                    "Factor 3: Past Performance value >= $50,000,000.\n"
                ),
                "awardee_proposal.md": (
                    "**Offeror**: Beta Systems\n"
                    "Target SLA: monthly availability of 99.90% uptime.\n"
                    "1. **Lead Architect: , Ph.D.**\n"
                    "   - Experience: 4 years cloud engineering.\n"
                    "### 3.1 Reference 1: Commercial Portal\n"
                    "- Value: $60,000,000.00\n"
                    "- Relevance: non-federal commercial retail.\n"
                ),
                "ssdd.md": (
                    "# SOURCE SELECTION DECISION\n"
                    "I hereby select **Beta Systems** for award in the amount of $82.2M.\n"
                ),
            })
            mat = idx.extract_evaluation_matrix()
            self.assertEqual(mat["offerors"]["awardee"]["evaluated_price"], 82_200_000.0)
            sla_row = next(r for r in mat["compliance_rows"] if r["id"] == "CMP-01")
            self.assertIn("10x downtime", sla_row["variance"])
            pp_row = next(r for r in mat["compliance_rows"] if r["id"] == "CMP-PP1")
            self.assertEqual(pp_row["status"], "CRITICAL")
            self.assertEqual(pp_row["variance"], "Non-Relevant Scope")

    def test_dashboard_atomic_write_permissions_and_cache_in_data_dir(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            rfp = os.path.join(tmpdir, "rfp.md")
            with open(rfp, "w", encoding="utf-8") as f:
                f.write("# SOLICITATION NO. CACHE-2026-01\nMinimum 99.99% uptime.\n")
            dash_inside = os.path.join(tmpdir, "dashboard.html")

            with mock.patch("scripts.build_dashboard.render_dashboard_html", wraps=render_dashboard_html) as spy:
                server, stop_event = create_dashboard_server(
                    dashboard_path=dash_inside,
                    data_dir=tmpdir,
                    file_paths=[],
                    grounds_json=None,
                    index_json=None,
                    port=0,
                )
                port = server.server_address[1]
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    for _ in range(3):
                        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                        try:
                            conn.request("GET", "/")
                            resp = conn.getresponse()
                            resp.read()
                            self.assertEqual(resp.status, 200)
                        finally:
                            conn.close()
                    self.assertEqual(spy.call_count, 1)
                finally:
                    stop_event.set()
                    server.shutdown()
                    server.server_close()
                    thread.join(timeout=3)

            if os.name != "nt":
                mode = os.stat(dash_inside).st_mode & 0o777
                self.assertEqual(mode, 0o644)

    def test_js_override_parity_json_guard_svg_label_and_aria(self):
        with open(os.path.join(ROOT_DIR, "dashboard.html"), "r", encoding="utf-8") as f:
            html_out = f.read()
        for token in (
            'role="tab"',
            'aria-selected="true"',
            'aria-expanded="false"',
            'aria-controls="corpus-drawer"',
            'aria-sort="ascending"',
        ):
            self.assertIn(token, html_out, f"Missing accessibility attribute {token}")

        if shutil.which("node") is None:
            return

        js_fmt = _extract_js_block("function fmtCompactCurrency(", "function hexToRgb(")
        js_engine = _extract_js_block("function parseDollarJS(", "/* =====================================================================\n         7. CORPUS LOADER")
        js_esc = _extract_js_block("function escapeHtml(", "function fmtCompactCurrency(")
        js_rating = _extract_js_block("function ratingToNumeric(", "/* =====================================================================\n         3. RENDER KPI")
        js_svg = _extract_js_block("function computeFactorRatingShift(", "/* =====================================================================\n         5. 3D EVIDENTIARY")

        runner = (
            "const AppState = { resolvedTheme: 'light', chartMode: 'tradeoff', data: { system_theme: 'light', grounds: [], procurement_index: {\n"
            "  offerors: { protester: { name: 'Alpha', evaluated_price: 20e6, factor_ratings: { 'Factor 1': 'Good' } },\n"
            "              awardee: { name: 'Beta', evaluated_price: 18e6, factor_ratings: { 'Factor 1': 'Good' } } },\n"
            "  factors: [{ id: 'Factor 1', name: 'Tech', weight_rank: 1 }]\n"
            "} } };\n"
            "let fakeOverrides = {};\n"
            "const fakeWrap = { innerHTML: '' };\n"
            "const fakeFoot = { textContent: '' };\n"
            "const document = { getElementById: (id) => {\n"
            "  if (id === 'tradeoff-svg-container') return fakeWrap;\n"
            "  if (id === 'chart-foot-left') return fakeFoot;\n"
            "  return { value: fakeOverrides[id] || '' };\n"
            "} };\n"
            + js_esc + "\n" + js_fmt + "\n" + js_rating + "\n" + js_svg + "\n" + js_engine + "\n"
            + """
            renderTradeoffSVG();
            const compliantSvg = fakeWrap.innerHTML;
            const results = {
              compliantSvgHasLawful: compliantSvg.includes('Lawful 4.00'),
              compliantSvgHasIneligible: compliantSvg.includes('Ineligible'),
              dollarNeg: parseDollarJS('-$500'),
              dollar50M: parseDollarJS('50M'),
              errNegPrice: false,
              errCommaPrice: false,
              errBadDate: false,
              errBrokenJson: false,
              zeroPriceVal: null,
            };
            const memo = [{ filename: 'm.md', role: 'supplemental', role_label: 'S', content: 'Neutral memo' }];
            try { fakeOverrides = { 'override-prot-price': '-$500' }; runClientSideAudit(memo); } catch (_) { results.errNegPrice = true; }
            try { fakeOverrides = { 'override-prot-price': '10,00' }; runClientSideAudit(memo); } catch (_) { results.errCommaPrice = true; }
            try { fakeOverrides = { 'override-debrief-end': '2026-02-30' }; runClientSideAudit(memo); } catch (_) { results.errBadDate = true; }
            try { fakeOverrides = {}; runClientSideAudit([{ filename: 'bad.json', role: 'structured_bundle', role_label: 'JSON', content: '{broken' }]); } catch (_) { results.errBrokenJson = true; }
            fakeOverrides = { 'override-prot-price': '0' };
            const zeroRes = runClientSideAudit([{ filename: 'p.md', role: 'protester_proposal', role_label: 'P', content: 'Submitted Price: $10,000,000' }]);
            results.zeroPriceVal = zeroRes.procurement_index.offerors.protester.evaluated_price;
            console.log(JSON.stringify(results));
            """
        )
        proc = subprocess.run(["node", "-e", runner], capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res = json.loads(proc.stdout)
        self.assertTrue(res["compliantSvgHasLawful"])
        self.assertFalse(res["compliantSvgHasIneligible"])
        self.assertIsNone(res["dollarNeg"])
        self.assertEqual(res["dollar50M"], 50_000_000)
        self.assertTrue(res["errNegPrice"])
        self.assertTrue(res["errCommaPrice"])
        self.assertTrue(res["errBadDate"])
        self.assertTrue(res["errBrokenJson"])
        self.assertEqual(res["zeroPriceVal"], 0)


if __name__ == "__main__":
    unittest.main()
