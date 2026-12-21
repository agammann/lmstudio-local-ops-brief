import unittest
import contextlib
import io
import getpass
import json
import os
import tempfile
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from ops_brief import NoRedirects, main, post_json, response_content, save_result, validate_brief


class BriefValidationTests(unittest.TestCase):
    def setUp(self):
        self.brief = {
            "reported_facts": ["First response takes about 45 seconds."],
            "unknowns": ["GPU placement has not been checked."],
            "next_checks": ["Inspect the loaded model and runtime state."],
            "priority": "normal",
            "handoff_note": "Capture model-load timing before changing settings.",
        }

    def test_local_refusal_overrides_valid_content(self):
        message = {"content": json.dumps(self.brief), "refusal": "Declined"}
        reply = {"choices": [{"finish_reason": "stop", "message": message}]}
        with self.assertRaisesRegex(ValueError, "declined"):
            response_content(reply, "lmstudio")

    def test_accepts_complete_brief(self):
        self.assertEqual(validate_brief(self.brief), self.brief)

    def test_changed_measurements_warn_only_on_stderr(self):
        for field, text in [("reported_facts", "First response took 450 seconds."),
                            ("handoff_note", "Latency rose from 0 ms to 80 ms."),
                            ("handoff_note", "Latency rose to 45 ms."),
                            ("handoff_note", "Investigate the 5-minute delay."),
                            ("reported_facts", "First response took 1,450 seconds.")]:
            with self.subTest(field=field), tempfile.TemporaryDirectory() as tmp:
                brief = dict(self.brief)
                brief[field] = [text] if field == "reported_facts" else text
                reply = {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(brief)}}]}
                args = ["ops_brief.py", "--model", "fixture", "--incident", "Private: 45 seconds, 20 ms to 80 ms."]
                output = Path(tmp) / "brief.json"
                if field == "handoff_note":
                    args.extend(["--output", str(output)])
                with patch("sys.argv", args), patch("ops_brief.post_json", return_value=reply), \
                        contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(main(), 0)
                self.assertIn("Human review", err.getvalue())
                self.assertNotIn("Private", err.getvalue())
                if field == "handoff_note":
                    self.assertEqual(out.getvalue(), f"Saved {output}\n")
                    record = json.loads(output.read_text(encoding="utf-8"))
                else:
                    record = json.loads(out.getvalue())
                self.assertEqual(record["brief"], brief)

    def test_grounded_measurements_do_not_warn(self):
        self.brief["handoff_note"] = "First response: 45s. Later: 2\u20133 seconds. CPU: 13%. Reboot: 5 mins. Retry: 6 mins."
        reply = {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(self.brief)}}]}
        args = ["ops_brief.py", "--model", "fixture", "--incident", "45 seconds, then 2-3 seconds. CPU: 13 percent. Reboot: 5 minutes. Retry: 6-minute wait."]
        with patch("sys.argv", args), patch("ops_brief.post_json", return_value=reply), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(), 0)
        self.assertEqual(err.getvalue(), "")

    def test_rejects_invented_field(self):
        self.brief["root_cause"] = "Unknown"
        with self.assertRaises(ValueError):
            validate_brief(self.brief)

    def test_rejects_empty_checks(self):
        self.brief["next_checks"] = []
        with self.assertRaises(ValueError):
            validate_brief(self.brief)

    def test_failed_save_preserves_previous_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "brief.json"
            output.write_text("previous result")
            with patch("ops_brief.os.replace", side_effect=OSError("Fixture write failure")):
                with self.assertRaises(OSError):
                    save_result(output, "replacement")
            self.assertEqual(output.read_text(), "previous result")
            self.assertEqual(list(Path(tmp).iterdir()), [output])

    def test_rejects_unsupported_priority(self):
        self.brief["priority"] = "critical"
        with self.assertRaises(ValueError):
            validate_brief(self.brief)

    def test_rejects_incomplete_but_valid_json(self):
        reply = {"choices": [{"finish_reason": "length", "message": {"content": json.dumps(self.brief)}}]}
        with self.assertRaisesRegex(ValueError, "output limit"):
            response_content(reply, "lmstudio")
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "existing.json"
            output.write_text("previous result")
            with patch("sys.argv", ["ops_brief.py", "--model", "fixture", "--output", str(output)]), \
                    patch("ops_brief.post_json", return_value=reply), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main(), 1)
            self.assertEqual(output.read_text(), "previous result")

    def test_hosted_request_uses_visitor_key_fixed_endpoint_and_no_storage(self):
        reply = {"status": "completed", "model": "gpt-5.4", "output": [{"type": "message", "content": [
            {"type": "output_text", "text": json.dumps(self.brief)}]}]}
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.argv", ["ops_brief.py", "--provider", "openai", "--incident", "Exact note."]), \
                patch.dict(os.environ, {"OPENAI_API_KEY": "fixture-visitor-key"}), \
                patch("ops_brief.post_json", return_value=reply) as send, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(main(), 0)
        args, kwargs = send.call_args
        self.assertEqual(args[:2], ("https://api.openai.com", "/v1/responses"))
        self.assertFalse(args[2]["store"])
        self.assertEqual(args[2]["input"][1]["content"], "Exact note.")
        self.assertTrue(args[2]["text"]["format"]["strict"])
        self.assertEqual(kwargs["api_key"], "fixture-visitor-key")
        self.assertNotIn("fixture-visitor-key", out.getvalue() + err.getvalue())
        self.assertEqual(json.loads(out.getvalue())["provider"], "openai")
        self.assertIn("Human review", err.getvalue())

    def test_missing_or_malformed_hosted_key_makes_no_request(self):
        for key in ("", "secret\ninvalid"):
            with self.subTest(key_present=bool(key)), \
                    patch("sys.argv", ["ops_brief.py", "--provider", "openai"]), \
                    patch.dict(os.environ, {"OPENAI_API_KEY": key}), \
                    patch("sys.stdin.isatty", return_value=False), patch("ops_brief.post_json") as send, \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit) as result:
                    main()
                self.assertEqual(result.exception.code, 2)
                send.assert_not_called()
                self.assertNotIn("secret", err.getvalue())

    def test_empty_and_oversized_notes_make_no_request(self):
        for note in ("  ", "x" * 4001):
            with self.subTest(length=len(note)), \
                    patch("sys.argv", ["ops_brief.py", "--model", "fixture", "--incident", note]), \
                    patch("ops_brief.post_json") as send, contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    main()
                send.assert_not_called()

    def test_insecure_key_prompt_fails_before_request(self):
        with patch("sys.argv", ["ops_brief.py", "--provider", "openai"]), \
                patch.dict(os.environ, {"OPENAI_API_KEY": ""}), \
                patch("sys.stdin.isatty", return_value=True), \
                patch("ops_brief.getpass.getpass", side_effect=getpass.GetPassWarning), \
                patch("ops_brief.post_json") as send, contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as result:
                main()
            self.assertEqual(result.exception.code, 2)
            send.assert_not_called()

    def test_local_connection_failure_shows_setup_and_preserves_output(self):
        for options, endpoint, bind in [
            ([], "127.0.0.1:1234", "127.0.0.1"),
            (["--url", "http://[::1]:4321/private-prefix"], "[::1]:4321/...", "::1"),
        ]:
            with self.subTest(endpoint=endpoint), tempfile.TemporaryDirectory() as tmp:
                output = Path(tmp) / "brief.json"
                output.write_text("previous result")
                args = ["ops_brief.py", "--model", "ops-brief", "--output", str(output),
                        "--incident", "private-note", *options]
                failure = urllib.error.URLError(ConnectionRefusedError("private-detail"))
                with patch("sys.argv", args), patch("ops_brief.post_json", side_effect=failure) as send, \
                        contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(main(), 1)
                send.assert_called_once()
                message = err.getvalue()
                self.assertIn(f"http://{endpoint}/v1/chat/completions", message)
                port = 4321 if options else 1234
                self.assertIn(f"lms server start --port {port} --bind {bind}", message)
                self.assertIn("lms load qwen3-4b-instruct-2507", message)
                self.assertIn("--identifier ops-brief", message)
                self.assertIn("lms ps", message)
                self.assertNotIn("private-", message)
                self.assertEqual(out.getvalue(), "")
                self.assertEqual(output.read_text(), "previous result")

    def test_url_credentials_rejected_without_echo_or_request(self):
        args = ["ops_brief.py", "--model", "fixture", "--url", "http://user:private-value@localhost:1234"]
        with patch("sys.argv", args), patch("ops_brief.post_json") as send, \
                contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as result:
            main()
        self.assertEqual(result.exception.code, 2)
        self.assertNotIn("private-value", err.getvalue())
        send.assert_not_called()

    def test_local_opener_disables_automatic_proxy_resolution(self):
        for url in ("http://127.0.0.1:1234", "http://localhost:1234", "http://[::1]:1234"):
            with self.subTest(url=url), patch("ops_brief.urllib.request.build_opener") as build:
                build.return_value.open.return_value.__enter__.return_value.read.return_value = b'{}'
                self.assertEqual(post_json(url, "/v1/chat/completions", {}), {})
                handlers = build.call_args.args
                self.assertEqual([handler.proxies for handler in handlers
                                  if isinstance(handler, urllib.request.ProxyHandler)], [{}])
                self.assertTrue(any(isinstance(handler, NoRedirects) for handler in handlers))

    def test_hosted_opener_preserves_default_proxy_selection(self):
        with patch("ops_brief.urllib.request.build_opener") as build:
            build.return_value.open.return_value.__enter__.return_value.read.return_value = b'{}'
            self.assertEqual(post_json("https://api.openai.com", "/v1/responses", {},
                                      api_key="fixture-visitor-key"), {})
            handlers = build.call_args.args
            self.assertFalse(any(isinstance(handler, urllib.request.ProxyHandler) for handler in handlers))
            self.assertTrue(any(isinstance(handler, NoRedirects) for handler in handlers))

    def test_rejects_redirect_without_requesting_its_destination(self):
        paths = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                paths.append(self.path)
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(302)
                self.send_header("Location", "/redirected")
                self.end_headers()

            def do_GET(self):
                paths.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{}')

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                with self.assertRaisesRegex(ValueError, "redirects"):
                    post_json(f"http://127.0.0.1:{server.server_port}", "/v1/chat/completions", {})
                self.assertEqual(paths, ["/v1/chat/completions"])
            finally:
                server.shutdown()
                worker.join()

    def test_hosted_incomplete_and_refused_outputs_are_not_saved(self):
        for reply in ({"status": "incomplete"}, {"status": "completed", "output": [
                {"type": "message", "content": [{"type": "refusal", "refusal": "Fixture"}]}]}):
            with self.subTest(reply=reply), self.assertRaises(ValueError):
                response_content(reply, "openai")


if __name__ == "__main__":
    unittest.main()

